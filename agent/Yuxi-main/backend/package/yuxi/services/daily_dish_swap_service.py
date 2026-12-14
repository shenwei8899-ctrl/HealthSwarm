"""参考餐单按原位置换一道菜，不重排整餐。"""

from functools import lru_cache
import copy
import asyncio
import re
from datetime import datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

from yuxi.services.reference_food_restrictions import coded_recipe_issue, resolve_reference_food_restrictions
from yuxi.services.health_nutrition_service import input_fingerprint
from yuxi.services.health_vision_types import HealthVisionError
from yuxi.services.meal_dish_service import dish_key, freeze_origin, read_origin


_SWAP_DOCS_BY_FP = {}
_PUBLIC_CATALOG_INDEX_CACHE = {}


def reset_swap_caches():
    """清理单菜候选的公共菜谱与公共商品内存缓存。"""
    prepared_swap_documents.cache_clear()
    _SWAP_DOCS_BY_FP.clear()
    _PUBLIC_CATALOG_INDEX_CACHE.clear()


async def swap_candidates(uid, family_id, day, version, *, meal_type=None, dish_key_filter=None):
    """一次回读全日或目标餐次候选，调用方按菜展示零至三张卡。"""
    from yuxi.repositories.family_repository import read_only_family_scope
    from yuxi.services.reference_recipe_presentation import defer_recipe_images

    with defer_recipe_images(), read_only_family_scope():
        from yuxi.services.daily_meal_plan_service import read_current_plan
        from yuxi.storage.postgres.manager import pg_manager

        require_today(day)
        async with pg_manager.get_async_session_context() as session:
            plan = await read_current_plan(
                uid,
                family_id,
                day,
                session=session,
                meal_type=meal_type,
                include_display=False,
            )
            require_version(plan, version)
            return {
                "date": str(day),
                "version": version,
                "needs_regeneration": plan.get("needs_regeneration", []),
                "meals": await plan_candidates(
                    session,
                    uid,
                    family_id,
                    plan,
                    meal_type=meal_type,
                    dish_key_filter=dish_key_filter,
                ),
            }


async def replace_dish(uid, family_id, day, data):
    """锁住当前日计划，只更新选中位置并保留幂等回执。"""
    from yuxi.services.reference_recipe_presentation import defer_recipe_images

    with defer_recipe_images():
        from yuxi.services.daily_meal_plan_service import current_row, read_current_plan
        from yuxi.storage.postgres.manager import pg_manager
        from yuxi.utils.datetime_utils import utc_now_naive

        require_today(day)
        fingerprint = input_fingerprint(data.model_dump(mode="json", exclude={"client_request_id"}))
        async with pg_manager.get_async_session_context() as session:
            row = await current_row(session, uid, family_id, day, lock=True)
            plan = await read_current_plan(uid, family_id, day, session=session)
            refs = copy.deepcopy(row.meal_sources) if row else {}
            receipts = refs.get("_swap_receipts", {})
            key = uid + ":" + str(data.client_request_id)
            if key in receipts:
                if receipts[key] != fingerprint:
                    raise HealthVisionError("swap_request_conflict", "同一换菜请求不能改选其他菜", 409)
                return plan
            require_version(plan, data.version)
            if data.meal_type in plan.get("needs_regeneration", []):
                raise HealthVisionError("swap_meal_needs_regeneration", "本餐资料已更新，请先重新安排", 409)
            if data.meal_type in blocked_meals(plan):
                raise HealthVisionError("roster_not_ready", "本餐已用餐或成员正在更新，保留原安排", 409)
            choices = await plan_candidates(
                session, uid, family_id, plan, meal_type=data.meal_type, dish_key_filter=data.dish_key
            )
            choice = next(
                (
                    c
                    for m in choices
                    if m["meal_type"] == data.meal_type
                    for d in m["dishes"]
                    if d["dish_key"] == data.dish_key
                    for c in d["candidates"]
                    if c["candidate_id"] == data.candidate_id
                ),
                None,
            )
            if choice is None:
                raise HealthVisionError("swap_candidate_changed", "候选已变化，请重新打开换一换", 409)
            meal = next(m for m in plan["meals"] if m["meal_type"] == data.meal_type)
            origins = [await freeze_origin(session, d["origin"]) for d in meal["meal"]["dishes"]]
            position = next(i for i, d in enumerate(meal["meal"]["dishes"]) if dish_key(d) == data.dish_key)
            anchor = origins[position]
            if anchor["source"]["kind"] == "replacement":
                anchor = anchor["anchor"]
            origins[position] = {
                "source": {"kind": "replacement", "id": str(uuid4()), "version": data.version + 1},
                "date": str(day),
                "meal_type": data.meal_type,
                "dish_key": dish_key(choice["dish"]),
                "anchor": anchor,
                "actor_uid": uid,
                "snapshot": choice["snapshot"],
            }
            refs[data.meal_type] = {
                "kind": "selection",
                "id": str(uuid4()),
                "version": data.version + 1,
                "dish_sources": origins,
                "member_ids": [m["id"] for m in meal["members"]],
            }
            receipts[key] = fingerprint
            refs["_swap_receipts"] = receipts
            row.meal_sources, row.version, row.updated_at = refs, data.version + 1, utc_now_naive()
            await session.flush()
            result = await read_current_plan(uid, family_id, day, session=session)
            updated_meal = next((item for item in result["meals"] if item["meal_type"] == data.meal_type), None)
            if updated_meal is not None:
                from yuxi.services.meal_archive_projection import merge_archive

                merge_archive(row, [updated_meal["meal"]], updated_meal["members"])
            await session.commit()
            return result


async def read_replacement(session, uid, family_id, origin, *, lock_family=None, defer_external=None):
    """回读时重验授权锚点、成员资料和新菜谱原文。"""
    from yuxi.services import reference_meal_plan_service as reference
    from yuxi.services.reference_meal_plan_service import (
        recipe_document,
        reference_restriction_conflict,
        require_reference_recipe_evidence,
    )
    from yuxi.services.reference_recipe_presentation import attach_recipe_products

    _, _, members, _ = await read_origin(
        session, uid, family_id, origin["anchor"], lock_family=lock_family, defer_external=defer_external
    )
    context, food_restrictions = await replacement_context(
        session, family_id, origin, members, lock_family=lock_family
    )
    saved = origin["snapshot"]
    dish = copy.deepcopy(saved["dish"])
    doc = await recipe_document(session, dish["file_id"], dish["chunk_id"])
    parsed = require_recipe_quotes(dish, doc, meal_type=origin["meal_type"])
    if any(doc[k] != dish["source"][k] for k in ("kb_id", "file_hash", "chunks_hash")):
        raise HealthVisionError("dish_source_changed", "替换菜谱来源已变化，请重新核对餐单", 409)
    restrictions = saved["restrictions"]
    if reference_restriction_conflict(doc["content"], restrictions):
        raise HealthVisionError("reference_restriction_conflict", "替换菜谱不符合当前成员限制", 422)
    if food_restrictions:
        require_reference_recipe_evidence(doc["content"], parsed, food_restrictions)

    meal = {"meal_type": origin["meal_type"], "dishes": [dish], "members": context["members"]}
    products = saved["product_matches"]
    if defer_external is not None:
        use_custom_media = reference.reference_meal_media is not reference._reference_meal_media_impl
        meal = (
            await reference.reference_meal_media(session, meal)
            if use_custom_media
            else await reference.reference_meal_db_media(session, meal)
        )
        target_dish = meal["dishes"][0]
        saved_products = copy.deepcopy(products)
        saved_restrictions = copy.deepcopy(food_restrictions)

        async def _finish_replacement(
            target=target_dish,
            items=saved_products,
            rules=saved_restrictions,
            needs_images=not use_custom_media,
        ):
            resolved_products = items
            if rules and items:
                resolved_products = await reference.current_reference_products(items, rules)
            if needs_images:
                await reference.attach_reference_meal_images({"dishes": [target]})
            updated = attach_recipe_products({"dishes": [target]}, resolved_products)["dishes"][0]
            target.clear()
            target.update(updated)

        defer_external.append(_finish_replacement)
    else:
        if food_restrictions and products:
            products = await reference.current_reference_products(products, food_restrictions)
        meal = attach_recipe_products(await reference.reference_meal_media(session, meal), products)
    source = {
        "meals": [meal],
        "members": context["members"],
        "source_owner": origin["actor_uid"],
        "product_matches": saved["product_matches"],
        "purchase_gaps": saved["purchase_gaps"],
        **({"food_restrictions": food_restrictions} if food_restrictions else {}),
    }
    return meal["dishes"][0], meal, context["members"], source


async def replacement_context(session, family_id, origin, members, *, lock_family=None):
    """展示和采购共享替换菜当前成员资料及限制编码校验。"""
    context = await meal_context(
        session, origin["actor_uid"], family_id, origin["date"], origin["meal_type"], members, lock_family=lock_family
    )
    saved = origin["snapshot"]
    if {"memory": {}, **context["sources"]} != {"memory": {}, **saved["context_sources"]}:
        raise HealthVisionError("dish_members_changed", "就餐成员资料已变化，请重新核对餐单", 409)
    food_restrictions = await resolve_reference_food_restrictions(context["members"])
    if food_restrictions != saved.get("food_restrictions", []):
        raise HealthVisionError("dish_members_changed", "食材限制编码已变化，请重新核对餐单", 409)
    return context, food_restrictions


async def plan_candidates(session, uid, family_id, plan, *, meal_type=None, dish_key_filter=None, lock_family=None):
    """每餐只为真实参考菜寻找同类型替代，不更改其他菜的验重规则。"""
    from yuxi.repositories.reference_variety_repository import reference_history
    from yuxi.services.daily_commerce_service import current_product_catalog, group_catalog_products
    from yuxi.services.reference_meal_plan_service import (
        recipe_document,
        reference_member_restrictions,
        reference_restriction_conflict,
        unverified_reference_restrictions,
        reference_recipe_media,
        eligible_reference_skus,
    )
    from yuxi.services.reference_recipe_variety import variety_context, dish_keys

    selected_meals = [meal for meal in plan["meals"] if meal_type is None or meal["meal_type"] == meal_type]
    if dish_key_filter and not meal_type:
        raise HealthVisionError("swap_target_invalid", "请指定要换菜的餐次", 422)
    if (
        meal_type
        and not selected_meals
        or dish_key_filter
        and not any(dish_key(dish) == dish_key_filter for meal in selected_meals for dish in meal["meal"]["dishes"])
    ):
        raise HealthVisionError("swap_target_changed", "原菜或餐次已变化，请重新读取餐单", 409)
    stale_meals = blocked_meals(plan)
    if all(meal["meal_type"] in stale_meals for meal in selected_meals):
        return [{"meal_type": meal["meal_type"], "dishes": []} for meal in selected_meals]

    documents, docs_by_kind, profiles_by_id = await _load_swap_documents(session)
    verified_documents = {}
    catalog = await current_product_catalog()
    products = catalog["items"]
    catalog_version = catalog.get("version")
    occupied = set().union(
        *(dish_keys(d) for m in plan["meals"] for d in m["meal"]["dishes"]),
        *(dish_keys(d) for d in plan.get("occupied_dishes", [])),
    )
    result = []
    for meal in selected_meals:
        if meal["meal_type"] in stale_meals:
            result.append({"meal_type": meal["meal_type"], "dishes": []})
            continue
        anchors = [d["origin"].get("anchor", d["origin"]) for d in meal["meal"]["dishes"]]
        if not any(a["source"]["kind"] == "reference" for a in anchors):
            result.append({"meal_type": meal["meal_type"], "dishes": []})
            continue
        context = await meal_context(
            session, uid, family_id, plan["date"], meal["meal_type"], meal["members"], lock_family=lock_family
        )
        food_restrictions = await resolve_reference_food_restrictions(context["members"])
        restrictions = reference_member_restrictions(context["members"], food_restrictions) + context.get(
            "memory_restrictions", []
        )
        policy = variety_context(
            await reference_history(session, context["selection"]), context["selection"], context["members"]
        )
        meal_excluded = set(policy.get("excluded_by_meal", {}).get(meal["meal_type"], policy["excluded"]))
        meal_excluded.update(occupied)
        policy["excluded"] = meal_excluded
        if not restrictions and not food_restrictions:
            safe_products = products
        else:
            safe_products = [
                p
                for p in products
                if not unverified_reference_restrictions(restrictions)
                and not reference_restriction_conflict(str(p), restrictions)
            ]
            if food_restrictions:
                eligible = eligible_reference_skus(
                    [sku for product in safe_products for sku in product["skus"]], food_restrictions
                )
                safe_products = group_catalog_products(eligible)
        from yuxi.services.reference_recipe_matching import ReferenceProductIndex

        if not restrictions and not food_restrictions and catalog_version and safe_products:
            cached_catalog = _PUBLIC_CATALOG_INDEX_CACHE.get(catalog_version)
            if cached_catalog is None:
                cached_catalog = (
                    ReferenceProductIndex(safe_products),
                    _available_products_map(safe_products),
                    {},
                )
                _PUBLIC_CATALOG_INDEX_CACHE.clear()
                _PUBLIC_CATALOG_INDEX_CACHE[catalog_version] = cached_catalog
            product_index, available_products, match_cache = cached_catalog
        else:
            product_index = ReferenceProductIndex(safe_products)
            available_products = _available_products_map(safe_products)
            match_cache = {}
        rows = []
        for original in meal["meal"]["dishes"]:
            if dish_key_filter and dish_key(original) != dish_key_filter:
                continue
            other_dishes = [d for d in meal["meal"]["dishes"] if dish_key(d) != dish_key(original)]
            candidates = []
            seen = set()
            anchor = original["origin"]
            if anchor["source"]["kind"] == "replacement":
                anchor = anchor["anchor"]
            if anchor["source"]["kind"] == "reference" and not unverified_reference_restrictions(restrictions):
                ranked = await asyncio.to_thread(
                    rank_candidates,
                    original,
                    documents,
                    safe_products,
                    restrictions,
                    policy,
                    product_index=product_index,
                    match_cache=match_cache,
                    food_restrictions=food_restrictions,
                    docs_by_kind=docs_by_kind,
                    available_products=available_products,
                    meal_type=meal["meal_type"],
                    other_dishes=other_dishes,
                    profiles=profiles_by_id,
                )
                for candidate in ranked:
                    keys = dish_keys(candidate["dish"])
                    if keys & seen:
                        continue
                    document_key = (candidate["dish"]["file_id"], candidate["dish"]["chunk_id"])
                    if document_key not in verified_documents:
                        verified_documents[document_key] = await recipe_document(session, *document_key)
                    doc = verified_documents[document_key]
                    if any(doc[k] != candidate["dish"]["source"][k] for k in ("file_hash", "chunks_hash")):
                        continue
                    if reference_restriction_conflict(doc["content"], restrictions):
                        continue
                    try:
                        parsed = require_recipe_quotes(candidate["dish"], doc, meal_type=meal["meal_type"])
                    except HealthVisionError as error:
                        if error.code != "swap_recipe_changed":
                            raise
                        continue
                    if coded_recipe_issue(doc["content"], parsed, food_restrictions):
                        continue
                    if doc.get("recipe_id"):
                        from yuxi.services.reference_catalog_recipe import catalog_cover_display, freeze_catalog_cover

                        candidate["dish"]["recipe_id"] = doc["recipe_id"]
                        candidate["dish"].update(await freeze_catalog_cover(session, doc))
                        candidate["dish"].update(catalog_cover_display(candidate["dish"]))
                    else:
                        from yuxi.services.reference_recipe_presentation import recipe_image_address

                        candidate["dish"].update(reference_recipe_media(doc["content"], candidate["dish"]["steps"], doc))
                        if not candidate["dish"].get("image_url"):
                            candidate["dish"].update(recipe_image_address(candidate["dish"]))
                    candidate["snapshot"] = {
                        **candidate["snapshot"],
                        "dish": candidate["dish"],
                        "context_sources": context["sources"],
                        "restrictions": restrictions,
                        **({"food_restrictions": food_restrictions} if food_restrictions else {}),
                    }
                    candidate["candidate_id"] = input_fingerprint(
                        {
                            "uid": uid,
                            "family": family_id,
                            "date": plan["date"],
                            "version": plan["version"],
                            "meal": meal["meal_type"],
                            "original": dish_key(original),
                            "source": candidate["dish"]["source"],
                            "context": context["sources"],
                            **({"food_restrictions": food_restrictions} if food_restrictions else {}),
                        }
                    )
                    candidates.append(candidate)
                    seen.update(keys)
                    if len(candidates) == 3:
                        break
            rows.append({"dish_key": dish_key(original), "candidates": candidates})
        result.append({"meal_type": meal["meal_type"], "dishes": rows})
    return result


async def _load_swap_documents(session):
    """按配置来源和公共菜谱指纹复用已解析与分组结果，避免每次拉取全量正文。"""
    from yuxi.services.reference_catalog_recipe import (
        catalog_recipe_fingerprint,
        catalog_search_rows_and_profiles,
        new_reference_uses_catalog,
    )
    from yuxi.services.reference_recipe_index import reference_recipe_fingerprint, reference_recipe_rows

    use_catalog = new_reference_uses_catalog()
    if session is not None:
        fp = (
            ("catalog", await catalog_recipe_fingerprint(session))
            if use_catalog
            else ("knowledge", await reference_recipe_fingerprint(session))
        )
        cached = _SWAP_DOCS_BY_FP.get(fp)
        if cached is not None:
            return cached
        if use_catalog:
            rows, profiles = await catalog_search_rows_and_profiles(session)
        else:
            rows, profiles = await reference_recipe_rows(session), {}
        documents = await asyncio.to_thread(prepared_swap_documents, tuple(tuple(row) for row in rows))
        docs_by_kind = await asyncio.to_thread(group_swap_documents, documents, profiles)
        _SWAP_DOCS_BY_FP.clear()
        _SWAP_DOCS_BY_FP[fp] = (documents, docs_by_kind, profiles)
        return documents, docs_by_kind, profiles
    if use_catalog:
        rows, profiles = await catalog_search_rows_and_profiles(session)
    else:
        rows, profiles = await reference_recipe_rows(session), {}
    documents = await asyncio.to_thread(prepared_swap_documents, tuple(tuple(row) for row in rows))
    docs_by_kind = await asyncio.to_thread(group_swap_documents, documents, profiles)
    return documents, docs_by_kind, profiles


@lru_cache(maxsize=2)
def prepared_swap_documents(rows):
    """仅按公共菜谱分片内容复用准备结果，不缓存家庭限制和候选。"""
    from yuxi.services.reference_recipe_index import prepare_reference_documents

    return tuple(prepare_reference_documents(rows, include_recall=False))


def group_swap_documents(documents, profiles=None):
    """预先按菜品类型分组（目录模式同时保留画像角色分组），排序时只遍历同类参考菜谱。"""
    from yuxi.services.reference_meal_composition import is_plain_reference_staple

    grouped = {}
    profiles = profiles or {}
    for document in documents:
        parsed = document["parsed"]
        if not parsed or parsed.review_sections:
            continue
        fid = document["source"]["file_id"]
        prof = profiles.get(fid)
        if prof is not None:
            if not prof.get("is_meal_dish", True) or prof.get("is_herbal_therapy", False):
                continue
            grouped.setdefault("role:" + prof["dish_role"], []).append(document)
        elif is_plain_reference_staple(parsed.name, parsed.ingredients):
            continue
        kind = recipe_kind(parsed.name, parsed.ingredients)
        if kind:
            grouped.setdefault(kind, []).append(document)
    return {key: tuple(items) for key, items in grouped.items()}


def _available_products_map(products):
    """预建在售且有库存的商品索引和最低单价，避免排序内层线性扫描。"""
    available = {}
    for product in products:
        available_skus = [
            sku
            for sku in product.get("skus", [])
            if sku.get("sale_status") == "available" and sku.get("available_quantity", 0) > 0
        ]
        if not available_skus:
            continue
        pid = str(product["product_id"])
        if pid in available:
            continue
        prices = [sku["price_cent"] for sku in available_skus if type(sku.get("price_cent")) is int]
        available[pid] = (product, min(prices) if prices else 0)
    return available


_COMPATIBLE_SWAP_ROLES = {
    "staple_light": ("staple_light",),
    "staple_main": ("staple_main", "staple_light"),
    "protein_light": ("protein_light",),
    "protein_main": ("protein_main", "protein_light"),
    "vegetable": ("vegetable", "cold_side"),
    "cold_side": ("cold_side", "vegetable"),
    "soup": ("soup",),
}


def rank_candidates(
    original,
    documents,
    products,
    restrictions,
    policy,
    *,
    product_index=None,
    match_cache=None,
    food_restrictions=(),
    docs_by_kind=None,
    available_products=None,
    meal_type=None,
    other_dishes=(),
    profiles=None,
):
    """按餐次合理性、菜品角色/类型和建档偏好排序，餐次与偏好优先于商城满覆盖。"""
    from yuxi.services.reference_catalog_recipe import CATALOG_PREFIX, CATALOG_SOURCE
    from yuxi.services.reference_meal_composition import is_plain_reference_staple
    from yuxi.services.reference_meal_plan_service import reference_product_group, reference_restriction_conflict
    from yuxi.services.reference_meal_profile_engine import (
        meal_dishes_collision_reason,
        profile_allows_dish,
        resolve_recipe_profile,
    )
    from yuxi.services.reference_recipe_matching import ReferenceProductIndex, reference_ingredient_matches
    from yuxi.services.reference_recipe_variety import candidate_priority, dish_keys

    profiles = profiles or {}
    orig_fid = str(original.get("file_id") or (original.get("source") or {}).get("file_id") or "")
    orig_profile = profiles.get(orig_fid)
    if orig_profile is None and orig_fid.startswith(CATALOG_PREFIX):
        orig_profile = resolve_recipe_profile(orig_fid.removeprefix(CATALOG_PREFIX))

    kind = recipe_kind(original["name"], original.get("ingredients", []))
    target_roles = None
    if orig_profile is not None and profiles:
        target_roles = _COMPATIBLE_SWAP_ROLES.get(orig_profile["dish_role"], (orig_profile["dish_role"],))
    elif not kind:
        return []

    product_index = product_index or ReferenceProductIndex(products)
    match_cache = {} if match_cache is None else match_cache
    available_products = _available_products_map(products) if available_products is None else available_products

    if target_roles and docs_by_kind is not None:
        candidate_docs = [doc for r in target_roles for doc in docs_by_kind.get("role:" + r, ())]
        if not candidate_docs and kind:
            candidate_docs = docs_by_kind.get(kind, ())
    else:
        candidate_docs = docs_by_kind.get(kind, ()) if (docs_by_kind is not None and kind) else documents

    other_profiles = {}
    for od in other_dishes or ():
        ofid = str(od.get("file_id") or (od.get("source") or {}).get("file_id") or "")
        if not ofid:
            continue
        oprof = profiles.get(ofid) or (
            resolve_recipe_profile(ofid.removeprefix(CATALOG_PREFIX)) if ofid.startswith(CATALOG_PREFIX) else None
        )
        if oprof is not None:
            other_profiles[ofid] = oprof

    member_rules = policy.get("member_rules")
    ranked = []
    for document in candidate_docs:
        parsed = document["parsed"]
        fid = document["source"]["file_id"]
        prof = profiles.get(fid)
        if not parsed or parsed.review_sections:
            continue
        if is_plain_reference_staple(parsed.name, parsed.ingredients, meal_type=meal_type):
            continue
        if prof is not None:
            if not profile_allows_dish(prof, meal_type, member_rules):
                continue
            if target_roles and prof["dish_role"] not in target_roles:
                continue
            if other_dishes and other_profiles:
                check_profiles = {**other_profiles, fid: prof}
                if meal_dishes_collision_reason([*other_dishes, {"file_id": fid}], check_profiles):
                    continue
        elif docs_by_kind is None and kind and recipe_kind(parsed.name, parsed.ingredients) != kind:
            continue

        dish = {
            **document["source"],
            **(
                {"recipe_id": fid.removeprefix(CATALOG_PREFIX)}
                if document["source"].get("kb_id") == CATALOG_SOURCE
                else {}
            ),
            "name": parsed.name,
            "ingredients": list(parsed.ingredients),
            "steps": list(parsed.steps),
            "source": {**document["source"], "chunks_hash": document["chunks_hash"]},
            "recipe_text_source": "original",
            "nutrition_status": "not_calculated",
        }
        if dish_keys(dish) & policy["excluded"] or reference_restriction_conflict(document["content"], restrictions):
            continue
        if coded_recipe_issue(document["content"], parsed, food_restrictions):
            continue
        minutes = explicit_minutes(document["content"])
        if minutes:
            dish["cooking_minutes"] = minutes
        ingredient_key = tuple(parsed.ingredients)
        if ingredient_key not in match_cache:
            match_cache[ingredient_key] = reference_ingredient_matches(
                parsed.ingredients, products, index=product_index
            )
        matches = match_cache[ingredient_key]
        mapped, gaps, cost = {}, [], 0
        for match in matches:
            found = available_products.get(str(match["product_id"])) if match.get("product_id") is not None else None
            if found:
                product, min_price = found
                pid = str(product["product_id"])
                mapped.setdefault(pid, reference_product_group(product))["ingredient_refs"].append(match["ingredient"])
                cost += min_price
            else:
                reason = {
                    "cooking_water": "not_sold",
                    "optional_not_selected": "optional_not_selected",
                    "needs_confirmation": "needs_confirmation",
                }.get(match["status"], "no_match")
                gaps.append({"ingredient": match["ingredient"], "reason": reason})
        coverage = sum(len(p["ingredient_refs"]) for p in mapped.values()) / max(len(matches), 1)
        priority = candidate_priority(dish_keys(dish), document["content"], policy, profile=prof, meal_type=meal_type)
        if prof is not None:
            role_exact = int(bool(orig_profile and prof["dish_role"] == orig_profile["dish_role"]))
            score = (
                -role_exact,
                *(-v for v in priority),
                -coverage,
                minutes is None,
                minutes or 0,
                not bool(mapped),
                cost,
                str(dish["file_id"]),
            )
        else:
            score = (
                -coverage,
                *(-v for v in priority),
                minutes is None,
                minutes or 0,
                not bool(mapped),
                cost,
                str(dish["file_id"]),
            )
        ranked.append(
            (score, {"dish": dish, "snapshot": {"product_matches": list(mapped.values()), "purchase_gaps": gaps}})
        )
    return [candidate for _, candidate in sorted(ranked, key=lambda pair: pair[0])]


async def meal_context(session, uid, family_id, day, meal_type, members, *, lock_family=None):
    """只处理本餐实际成员，复用已有档案字段和配餐用途授权。"""
    from yuxi.repositories.family_repository import FamilyRepository
    from yuxi.services.reference_meal_plan_service import reference_context_in_session
    from yuxi.services.health_memory_context_service import account_plan_restrictions

    anchor = await FamilyRepository(session).linked_health_member(family_id, members[0]["id"])
    current = await reference_context_in_session(
        session,
        uid,
        anchor,
        {
            "mode": "reference",
            "family_id": family_id,
            "plan_date": str(day),
            "participant_ids": [m["id"] for m in members],
            "meal_types": [meal_type],
        },
        lock_family=lock_family,
    )
    memories = await account_plan_restrictions(session, uid, current)
    if memories:
        current["sources"]["memory_restrictions"] = memories
    current["memory_restrictions"] = [fact["restriction"] for fact in memories]
    return current


_STRICT_NON_MEAL_SUFFIX_ZH = re.compile(
    r"(?:酱|汁|料油|葱油|花椒油|辣椒油|辣油|油泼辣子|调味料|调味粉|腌料|蘸料|卤水|面糊|填馅|馅料|"
    r"糖水|奶冻|果冻|布丁|奶昔|冰沙|冰淇淋|雪糕|爆米花|糖渍|冰茶|气泡水|苏打水?|柠檬水|漂浮饮|"
    r"蛋挞|蛋糕|司康|舒芙蕾|甜品|甜点|果茶|奶茶|花茶|凉茶|果饮|茶饮|饮|酒|冻)$"
)
_NON_MEAL_NAME_ZH = re.compile(
    r"(?:鸡尾酒|长岛冰茶|菲士|莫吉托|玛格丽特|血腥玛丽|马天尼|威士忌|伏特加|朗姆酒|龙舌兰|白兰地|"
    r"气泡水|苏打水?|柠檬水|漂浮饮|奶昔|冰沙|果汁|果茶|奶茶|花茶|凉茶|果饮|茶饮|咖啡|拿铁|摩卡|卡布奇诺|"
    r"糖水|奶冻|果冻|布丁|冰淇淋|雪糕|圣代|慕斯|提拉米苏|芝士蛋糕|奶油蛋糕|曲奇|马卡龙|泡芙|蛋挞|"
    r"爆米花|糖渍|蜜饯|果酱|糖浆|调味料|调味粉|蘸料|蘸汁|料汁|糖醋汁|料油|葱油|花椒油|辣椒油|油泼辣子|"
    r"辣椒酱|烧烤酱|番茄酱|沙拉酱|蛋黄酱|蒜蓉酱|豆瓣酱|蘸酱|抹酱|卤水|司康|舒芙蕾|甜品|甜点)"
    r"|(?:茶)$"
)
_NON_MEAL_NAME_EN = re.compile(
    r"\b(?:cocktails?|smoothies?|milkshakes?|lemonades?|sodas?|iced\s+tea|coffees?|lattes?|"
    r"ice\s+creams?|puddings?|jell(?:y|ies)|mousses?|cheesecakes?|cookies?|brownies?|cupcakes?|"
    r"scones?|souffl[eé]s?|desserts?|popcorn|jams?|marmalades?|syrups?|seasonings?|marinades?|dressings?)\b"
    r"|\b(?:sauce|glaze|dip|batter|filling)$",
    re.I | re.ASCII,
)
_MEAT_SCRUB_ZH = re.compile(
    r"蚝油|鱼露|鱼香|鸡精|鸡粉|鸡汁|鸡腿菇|海鲜菇|蟹味菇|素鸡|化猪油|猪油|高汤|浓汤宝|"
    r"肉桂|肉豆蔻|牛油果|牛蒡|牛奶|奶油|黄油|蜗牛|羊奶|羊肚菌|虾片|"
    r"龙眼肉|桂圆肉|果肉|椰肉|瓜肉|桃肉|杏肉|枣肉|"
    r"鸡蛋|鸭蛋|鹅蛋|鹌鹑蛋|咸鸭蛋|松花蛋|鸡蛋白|鸡蛋黄|鸡蛋液"
)
_MEAT_SCRUB_EN = re.compile(
    r"\b(?:oyster\s+sauce|fish\s+sauce|chicken\s+(?:bouillon|powder|seasoning|stock|broth)|"
    r"beef\s+(?:bouillon|stock|broth)|nutmeg|beefsteak\s+tomato(?:es)?|eggplants?|coconut\s+meat)\b",
    re.I | re.ASCII,
)
_SOUP_ZH = re.compile(r"汤|(?<!蛋)羹|湯|煲汤|炖汤")
_SOUP_EN = re.compile(r"\b(?:soups?|broths?|chowders?|bisques?)\b", re.I | re.ASCII)
_SALAD_ZH = re.compile(r"沙拉|沙律|凉拌|涼拌|拍黄瓜|凉菜|拌菜")
_SALAD_EN = re.compile(r"\b(?:salads?|coleslaw|slaw)\b", re.I | re.ASCII)
_STAPLE_ZH = re.compile(
    r"饭|飯|粥|稀饭|泡面|方便面|面条|面线|拉面|拌面|炒面|汤面|焖面|油泼面|热干面|刀削面|担担面|炸酱面|"
    r"阳春面|意面|乌冬面|荞麦面|冷面|凉面|宽面|细面|挂面|麵|米粉|河粉|米线|炒粉|肠粉|吐司|面包|三明治|汉堡|"
    r"贝果|法棍|馒头|花卷|馍|包子|煎包|小笼包|生煎|饺子|水饺|蒸饺|煎饺|锅贴|馄饨|云吞|抄手|烧麦|烧卖|寿司|"
    r"煎饼|手抓饼|葱油饼|馅饼|烙饼|发面饼|薄饼|卷饼|烤饼|(?<!肉)(?<!鱼)(?<!虾)(?<!藕)饼(?!干)|"
    r"发糕|年糕|米糕|紫米糕|糍粑|粽子|汤圆|元宵|燕麦|披萨|红薯|紫薯|窝窝头"
)
_STAPLE_EN = re.compile(
    r"\b(?:rice|risotto|pasta|spaghetti|macaroni|penne|lasagna|noodles?|ramen|udon|bread|toast|"
    r"sandwich(?:es)?|burgers?|bagels?|buns?|dumplings?|wontons?|sushi|pancakes?|waffles?|crepes?|"
    r"oatmeal|porridge|congee|pizza|wraps?|tortillas?|tacos?|burritos?|quinoa|couscous)\b",
    re.I | re.ASCII,
)
_MEAT_ZH = re.compile(
    r"鸡|雞|鸭|鴨|鹅|鵝|牛|羊|猪|豬|排骨|子排|小排|肋排|猪蹄|猪脚|肘子|五花肉|里脊|梅花肉|"
    r"瘦肉|肥肉|肥瘦肉|三层肉|肉末|肉丝|肉片|肉丁|肉丸|肉圆|肉饼|肉串|培根|火腿|腊肉|咸肉|"
    r"香肠|腊肠|午餐肉|兔肉|驴肉|鹿肉|豚|肫|腰花|猪肝|鸡肝|鸭肝|鹅肝|猪肚|肥肠|毛肚|猪血|鸭血|乳鸽|鸽肉|鸭掌|鸡爪|凤爪|鸡翅|鸡腿|鸡胸|叉烧|扣肉|"
    r"红烧肉|回锅肉|腐乳肉|东坡肉|晾干肉|鹅黄肉|肉(?=$|[丝片丁末丸饼排卷块条串馅脯干松锅煲])|"
    r"鱼|魚|三文鱼|鳕鱼|鲈鱼|带鱼|黄鱼|鲫鱼|鲤鱼|草鱼|黑鱼|金枪鱼|鳗鱼|鲳鱼|沙丁鱼|秋刀鱼|巴沙鱼|多宝鱼|"
    r"虾|蝦|蟹|螃蟹|大闸蟹|贝|蛤蜊|蛤蛎|花甲|牡蛎|生蚝|扇贝|青口|贻贝|海参|鱿鱼|墨鱼|章鱼|鲍鱼|"
    r"海鲜|水产|小龙虾|龙虾|田螺|海螺|海蜇|海蛰"
)
_MEAT_EN = re.compile(
    r"\b(?:chicken|duck|goose|turkey|beef|veal|steak|sirloin|brisket|pork|bacon|ham|sausage|ribs?|"
    r"lamb|mutton|goat|rabbit|meatballs?|fish|salmon|cod|tilapia|trout|tuna|halibut|sardines?|"
    r"anchov(?:y|ies)|mackerel|eel|shrimps?|prawns?|crabs?|lobsters?|crawfish|crayfish|"
    r"clams?|mussels?|oysters?|scallops?|squids?|calamari|octopus|abalone|seafood|shellfish)\b",
    re.I | re.ASCII,
)
_EGG_ZH = re.compile(
    r"鸡蛋(?!花)|鸭蛋|鹅蛋|鹌鹑蛋|蒸蛋|炒蛋|煎蛋|煮蛋|水煮蛋|荷包蛋|茶叶蛋|卤蛋|咸蛋|皮蛋|"
    r"蛋羹|蛋卷|蛋饼|班尼迪克蛋|厚蛋烧|玉子烧|滑蛋|烘蛋|摊蛋|卧蛋|雾中蛋"
)
_EGG_EN = re.compile(
    r"\b(?:eggs?|omelets?|omelettes?|frittatas?|shakshuka|scrambled\s+eggs?|poached\s+eggs?|"
    r"boiled\s+eggs?|fried\s+eggs?|eggs?\s+benedict)\b",
    re.I | re.ASCII,
)
_SAVORY_COOKING_ZH = re.compile(r"炒|蒸|煮|煎|炖|卤|烤|拌|烧|焖|扒|溜|焗|滑|卧|摊|烘")
_VEG_ZH = re.compile(
    r"素炒|清炒|炝炒|白灼|干煸|地三鲜|荷塘月色|三丝|素什锦|罗汉斋|蔬菜|时蔬|青菜|小青菜|上海青|"
    r"油菜|生菜|油麦菜|空心菜|通菜|菠菜|苋菜|茼蒿|木耳菜|芹菜|西芹|韭菜|韭黄|蒜苔|蒜薹|蒜苗|"
    r"白菜|大白菜|小白菜|娃娃菜|奶白菜|包菜|圆白菜|卷心菜|紫甘蓝|甘蓝|西兰花|花菜|菜花|茄子|"
    r"番茄|西红柿|黄瓜|青瓜|西葫芦|角瓜|丝瓜|苦瓜|冬瓜|南瓜|佛手瓜|土豆|马铃薯|洋芋|胡萝卜|"
    r"白萝卜|青萝卜|萝卜|莲藕|藕|山药|芋头|莴笋|莴苣|茭白|荸荠|慈菇|豆角|四季豆|豇豆|扁豆|芸豆|"
    r"荷兰豆|甜豆|豌豆|毛豆|蚕豆|黄豆芽|绿豆芽|豆芽|青椒|红椒|彩椒|甜椒|尖椒|辣椒|秋葵|芦笋|"
    r"竹笋|春笋|冬笋|笋|木耳|黑木耳|银耳|香菇|冬菇|平菇|金针菇|杏鲍菇|口蘑|茶树菇|鸡腿菇|"
    r"海鲜菇|蟹味菇|滑子菇|白玉菇|蘑菇|菌菇|豆腐|豆干|香干|豆皮|腐竹|千张|百叶|素鸡|面筋|烤麸|"
    r"豆泡|海带|紫菜|裙带菜|魔芋|洋葱|黄豆|玉米粒"
)
_VEG_EN = re.compile(
    r"\b(?:vegetables?|veggies?|spinach|broccoli|cauliflower|cabbage|bok\s+choy|kale|lettuce|"
    r"celery|chives?|leeks?|eggplants?|aubergines?|tomatoes?|cucumbers?|zucchinis?|courgettes?|"
    r"squash|pumpkins?|potatoes?|carrots?|radish(?:es)?|turnips?|lotus\s+root|yams?|taro|"
    r"green\s+beans?|snow\s+peas?|peas?|edamame|bean\s+sprouts?|bell\s+peppers?|peppers?|"
    r"okra|asparagus|bamboo\s+shoots?|mushrooms?|shiitake|tofu|tempeh|seitan|seaweed|kelp|onions?)\b",
    re.I | re.ASCII,
)
_STAPLE_ING_ZH = re.compile(r"大米|糯米|黑米|糙米|小米|面粉|面条|挂面|意面|米粉|燕麦|红薯|紫薯")


def _scrub_meat_false_positives(text: str) -> str:
    return _MEAT_SCRUB_EN.sub(" ", _MEAT_SCRUB_ZH.sub(" ", text or ""))


def _has_meat(text: str) -> bool:
    cleaned = _scrub_meat_false_positives(text)
    return bool(_MEAT_ZH.search(cleaned) or _MEAT_EN.search(cleaned))


def _has_egg(text: str) -> bool:
    cleaned = _MEAT_SCRUB_EN.sub(" ", text or "")
    return bool(_EGG_ZH.search(cleaned) or _EGG_EN.search(cleaned))


def _has_veg(text: str) -> bool:
    return bool(_VEG_ZH.search(text or "") or _VEG_EN.search(text or ""))


def recipe_kind(name, ingredients):
    """按菜名与食材识别明确的正餐菜品类型（含独立蛋类），排除酱料/饮品/甜品，无依据时返回 None。"""
    raw_name = (name or "").strip()
    if not raw_name:
        return None
    base_name = re.sub(r"（[^）]*）|\([^)]*\)", "", raw_name).strip() or raw_name
    ing_text = " ".join(str(item) for item in (ingredients or ()) if item)

    if _STRICT_NON_MEAL_SUFFIX_ZH.search(base_name) or base_name == "鸡蛋花":
        return None
    has_main_anchor = bool(
        _STAPLE_ZH.search(base_name)
        or _STAPLE_EN.search(base_name)
        or _SOUP_ZH.search(base_name)
        or _SOUP_EN.search(base_name)
        or _SALAD_ZH.search(base_name)
        or _SALAD_EN.search(base_name)
        or _has_meat(base_name)
    )
    if not has_main_anchor and (_NON_MEAL_NAME_ZH.search(base_name) or _NON_MEAL_NAME_EN.search(base_name)):
        return None

    if _SOUP_ZH.search(base_name) or _SOUP_EN.search(base_name):
        return "汤羹"
    if _SALAD_ZH.search(base_name) or _SALAD_EN.search(base_name):
        return "凉菜沙拉"
    if _STAPLE_ZH.search(base_name) or _STAPLE_EN.search(base_name):
        return "主食"
    if _has_meat(base_name):
        return "荤菜"
    if _has_egg(base_name):
        return "荤菜" if _has_meat(ing_text) else "蛋类"
    if _has_veg(base_name):
        if _has_meat(ing_text):
            return "荤菜"
        if _has_egg(ing_text) and _SAVORY_COOKING_ZH.search(base_name):
            return "蛋类"
        return "素菜"

    if ing_text.strip():
        if _has_meat(ing_text):
            return "荤菜"
        if _has_egg(ing_text) and _SAVORY_COOKING_ZH.search(base_name):
            return "蛋类"
        if _has_veg(ing_text):
            return "素菜"
        if _STAPLE_ING_ZH.search(ing_text) or _STAPLE_EN.search(ing_text):
            return "主食"
    return None


def explicit_minutes(content):
    """仅使用原文明确的总时间，不能把单步时间当总时间。"""
    match = re.search(
        r"(?:总(?:制作|用)?时[间長]|制作时间|total\s+time)\s*[:：]\s*(\d{1,3})\s*(?:分钟|minutes?|mins?)", content, re.I
    )
    return int(match[1]) if match and 0 < int(match[1]) <= 1440 else None


def require_recipe_quotes(dish, document, *, meal_type=None):
    """完整原文须与用于排序的分片解析一致，不能凭分片哈希代替原文核对。"""
    from yuxi.services.reference_recipe_matching import parse_reference_recipe
    from yuxi.services.reference_meal_composition import is_plain_reference_staple

    parsed = parse_reference_recipe(document["content"])
    if (
        not parsed
        or parsed.review_sections
        or is_plain_reference_staple(parsed.name, parsed.ingredients, meal_type=meal_type)
        or parsed.name != dish["name"]
        or list(parsed.ingredients) != dish["ingredients"]
        or list(parsed.steps) != dish["steps"]
    ):
        raise HealthVisionError("swap_recipe_changed", "候选食材或做法与完整原文不一致，请刷新候选", 409)
    return parsed


def require_today(day):
    """换菜入口只修改当天当前餐单。"""
    if day != datetime.now(ZoneInfo("Asia/Shanghai")).date():
        raise HealthVisionError("swap_date_invalid", "请打开今日餐单换菜", 422)


def require_version(plan, version):
    """过期卡片不能覆盖刚更新的餐单。"""
    if plan["version"] != version:
        raise HealthVisionError("daily_plan_version_changed", "餐单已更新，请刷新后换菜", 409)


def blocked_meals(plan):
    """归档回退及已执行餐次只展示，不作为换菜来源。"""
    blocked = set(plan.get("needs_regeneration", ()))
    for meal in plan["meals"]:
        kind = meal["meal_type"]
        roster = plan.get("roster", {}).get(kind, {})
        if (
            meal.get("purchase_ready") is False
            or roster.get("execution_locked")
            or roster.get("status") in {"pending", "failed"}
            or any(not dish.get("origin") for dish in meal["meal"]["dishes"])
        ):
            blocked.add(kind)
    return blocked
