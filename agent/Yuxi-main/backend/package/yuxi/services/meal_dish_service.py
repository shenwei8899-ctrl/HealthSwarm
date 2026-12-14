"""当前餐单中的单菜选择与范围采购；不创建实际饮食记录。"""

import copy
import re
import time
import logging
from datetime import date, datetime, timedelta, time as day_time
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from uuid import uuid4, uuid5, NAMESPACE_URL
from zoneinfo import ZoneInfo

from yuxi.services.health_nutrition_service import input_fingerprint
from yuxi.services.health_vision_types import HealthVisionError
from yuxi.utils.datetime_utils import utc_now_naive


async def add_saved_dish(uid, family_id, day, data):
    """在同一当前计划事务中追加所选菜，重复确认不重复加入。"""
    from yuxi.storage.postgres.manager import pg_manager
    from yuxi.services.daily_meal_plan_service import current_row, read_current_plan
    from yuxi.storage.postgres.models_health import HealthDailyMealPlan

    if day != datetime.now(ZoneInfo("Asia/Shanghai")).date():
        raise HealthVisionError("dish_date_invalid", "请从今日餐单选择要烹饪的菜", 422)
    async with pg_manager.get_async_session_context() as session:
        row = await current_row(session, uid, family_id, day, lock=True)
        plan = await read_current_plan(uid, family_id, day, session=session)
        from yuxi.services.meal_roster_service import current_roster

        policy = (await current_roster(session, row, lock=True)).get(data.meal_type, {})
        if policy.get("execution_locked") or policy.get("status") in {"pending", "failed"}:
            raise HealthVisionError("roster_not_ready", "本餐已有记餐或成员正在更新，保留原安排", 409)
        target = next((m for m in plan["meals"] if m["meal_type"] == data.meal_type), None)
        if target and any(dish_key(d) == data.dish_key for d in target["meal"]["dishes"]):
            return plan
        if plan["version"] != data.version:
            raise HealthVisionError("daily_plan_version_changed", "餐单已更新，请重新打开后添加", 409)
        source = next((m for m in plan["meals"] if m["meal_type"] == data.source_meal), None)
        dish = next((d for d in (source or {}).get("meal", {}).get("dishes", []) if dish_key(d) == data.dish_key), None)
        if dish is None:
            raise HealthVisionError("dish_source_changed", "餐单已没有这道菜，请重新读取", 409)
        if target and {m["id"] for m in target["members"]} != {m["id"] for m in source["members"]}:
            raise HealthVisionError("dish_members_changed", "两餐就餐成员不同，请先统一本餐成员", 409)
        dishes = (target or {}).get("meal", {}).get("dishes", [])
        from yuxi.services.reference_recipe_variety import dish_keys

        if any(dish_keys(dish) & dish_keys(existing) for existing in dishes):
            raise HealthVisionError("meal_dish_repeated", "本餐已有这道菜，请选择其他菜品", 409)
        if len(dishes) >= 10:
            raise HealthVisionError("meal_dishes_limit", "本餐菜品已满，请先调整餐单", 422)
        refs = dict(row.meal_sources) if row else {}
        refs[data.meal_type] = {
            "kind": "selection",
            "id": str(uuid4()),
            "version": plan["version"] + 1,
            "dish_sources": [await freeze_origin(session, d["origin"]) for d in [*dishes, dish]],
            "member_ids": [m["id"] for m in source["members"]],
            "request_id": str(data.client_request_id),
        }
        if row is None:
            row = HealthDailyMealPlan(id=str(uuid4()), actor_uid=uid, family_id=family_id, plan_date=day, pending={})
            session.add(row)
        row.meal_sources, row.version, row.updated_at = refs, plan["version"] + 1, utc_now_naive()
        await session.flush()
        result = await read_current_plan(uid, family_id, day, session=session)
        from yuxi.services.meal_archive_projection import merge_archive

        for item in result["meals"]:
            if item["meal_type"] == data.meal_type:
                merge_archive(row, [item["meal"]], item["members"])
        await session.commit()
        return result


async def scoped_purchase(uid, family_id, day, meal_type, version, keys, *, publish=False):
    """服务端限定菜品范围后装配采购，读取不会发布商品包。"""
    from yuxi.storage.postgres.manager import pg_manager
    from yuxi.services.meal_purchase_source import selected_purchase_origins
    from yuxi.services.daily_commerce_service import current_catalog, commerce_request
    from yuxi.services.health_commerce_service import sign_commerce_source

    started = time.perf_counter()
    async with pg_manager.get_async_session_context() as session:
        resolved = await selected_purchase_origins(session, uid, family_id, day, meal_type, version, keys)
        source_ms = round((time.perf_counter() - started) * 1000)
        dishes = [r[0] for r in resolved]
        catalog_started = time.perf_counter()
        catalog = await current_catalog()
        catalog_ms = round((time.perf_counter() - catalog_started) * 1000)
        items, requirements, gaps = await purchase_items(session, uid, family_id, dishes, catalog, resolved=resolved)
        source = {
            "kind": "meal_selection",
            "uid": uid,
            "family_id": family_id,
            "date": day.isoformat(),
            "meal_type": meal_type,
            "version": version,
            "dish_keys": sorted(keys),
            "scope_hash": procurement_hash(resolved),
            "scope_hash_version": 2,
            "items": [
                {"sku_id": i["sku_id"], "quantity": i["quantity"], "identity": merchant_facts(i["sku"])} for i in items
            ],
        }
        purchase = {"available": bool(items), "items": items, "ingredient_requirements": requirements, "gaps": gaps}
        result = {"version": version, "purchase": purchase}
    logging.getLogger(__name__).info(
        "meal_purchase_prepared source_ms=%s catalog_ms=%s total_ms=%s dishes=%s publish=%s",
        source_ms,
        catalog_ms,
        round((time.perf_counter() - started) * 1000),
        len(dishes),
        publish,
    )
    if not publish:
        return result
    if not items:
        raise HealthVisionError("dish_stock_missing", "暂无符合当前限制的已核对商品", 409)
    expiry = datetime.combine(day + timedelta(days=1), day_time.min, ZoneInfo("Asia/Shanghai"))
    if expiry.timestamp() <= time.time():
        raise HealthVisionError("purchase_expired", "该餐单已过期，请打开今日餐单", 410)
    source["expires_at"] = int(expiry.timestamp())
    source["catalog_version"] = catalog["version"]
    source["menu_version_ref"] = "meal-selection:" + input_fingerprint(source)
    task = str(uuid5(NAMESPACE_URL, source["menu_version_ref"]))
    payload = {
        "agent_task_id": task,
        "family_ref": "meal-selection:" + family_id,
        "user_ref": "uid:" + uid,
        "menu_version_ref": source["menu_version_ref"],
        "catalog_version": catalog["version"],
        "ingredient_requirements": [],
        "items": [{"sku_id": i["sku_id"], "quantity": i["quantity"]} for i in items],
        "expires_at": expiry.isoformat(),
        "nutrition_validation": {
            "status": "reference_only",
            "validation_id": task,
            "rules_version": "",
            "summary": "用户选择的菜品食材",
        },
        "agent_source_proof": sign_commerce_source(source),
    }
    publish_started = time.perf_counter()
    package = await commerce_request("POST", "/api/v1/integration/ai/recommendation-packages", payload, request_id=task)
    logging.getLogger(__name__).info(
        "meal_purchase_published publish_ms=%s total_ms=%s dishes=%s",
        round((time.perf_counter() - publish_started) * 1000),
        round((time.perf_counter() - started) * 1000),
        len(dishes),
    )
    result["purchase"] = {
        **purchase,
        **package,
        "items": items,
        "available": bool(items)
        and package.get("status") == "available"
        and package.get("trade_validation_status") == "passed",
    }
    return result


def procurement_hash(resolved):
    """仅绑定菜品来源、食材和保存的采购映射，嵌套展示字段不参与。"""
    presentation = {
        "display_zh",
        "translation_status",
        "image_url",
        "image_source",
        "step_images",
        "image",
        "imageUrl",
        "stepImages",
        "pairing_summary",
    }

    def strip(value):
        if isinstance(value, dict):
            return {k: strip(v) for k, v in value.items() if k not in presentation}
        return [strip(v) for v in value] if isinstance(value, list) else value

    procurement = []
    for dish, _, _, source in resolved:
        ingredients = set(dish.get("ingredients", []))
        mapping = {
            k: [v for v in source.get(k, []) if ingredients.intersection(v.get("ingredient_refs", []))]
            for k in ("purchase_items", "product_matches")
        }
        mapping["purchase_gaps"] = [v for v in source.get("purchase_gaps", []) if v.get("ingredient") in ingredients]
        if source.get("procurement_mapping"):
            mapping["formal"] = source["procurement_mapping"]
        procurement.append(strip({"dish": dish, "mapping": mapping}))
    return input_fingerprint(procurement)


def purchase_scope_hash(dishes):
    """展示助译和媒体不参与采购身份，原文、来源及份量仍需一致。"""
    presentation = {"display_zh", "translation_status", "image_url", "image_source", "step_images"}
    return input_fingerprint(
        [{key: value for key, value in dish.items() if key not in presentation} for dish in dishes]
    )


async def validate_selection_purchase(source):
    """商城回源核对当前餐单、所选菜品和商品包装。"""
    if source["expires_at"] <= time.time():
        raise HealthVisionError("source_invalidated", "餐单采购已过期", 410)
    if source.get("scope_hash_version") == 2:
        from yuxi.storage.postgres.manager import pg_manager
        from yuxi.services.meal_purchase_source import selected_purchase_origins
        from yuxi.services.daily_commerce_service import current_catalog

        async with pg_manager.get_async_session_context() as session:
            resolved = await selected_purchase_origins(
                session,
                source["uid"],
                source["family_id"],
                date.fromisoformat(source["date"]),
                source["meal_type"],
                source["version"],
                source["dish_keys"],
            )
            if procurement_hash(resolved) != source["scope_hash"]:
                raise HealthVisionError("source_invalidated", "菜品食材对应已变化，请重新采购", 410)
        # 已签名的选包保持固定，不因价格、库存变化重新选择最便宜包装。
        catalog = {str(s["sku_id"]): s for s in (await current_catalog())["items"]}
        if any(
            str(i["sku_id"]) not in catalog or merchant_facts(catalog[str(i["sku_id"])]) != i["identity"]
            for i in source["items"]
        ):
            raise HealthVisionError("source_invalidated", "食材商品或包装已变化，请重新采购", 410)
        validate_purchase_restrictions(resolved, [catalog[str(i["sku_id"])] for i in source["items"]])
        return {
            "available": True,
            "selection_mode": "reference",
            "items": [{"sku_id": i["sku_id"], "quantity": i["quantity"]} for i in source["items"]],
        }
    result = await scoped_purchase(
        source["uid"],
        source["family_id"],
        date.fromisoformat(source["date"]),
        source["meal_type"],
        source["version"],
        source["dish_keys"],
    )
    expected = [
        {"sku_id": i["sku_id"], "quantity": i["quantity"], "identity": merchant_facts(i["sku"])}
        for i in result["purchase"]["items"]
    ]
    if expected != source["items"]:
        raise HealthVisionError("source_invalidated", "菜品食材或商品已变化，请重新采购", 410)
    return {
        "available": True,
        "selection_mode": "reference",
        "items": [{"sku_id": i["sku_id"], "quantity": i["quantity"]} for i in expected],
    }


async def selected_source(session, uid, family_id, ref, meal_type, *, lock_family=None, defer_external=None):
    """用户选菜只存原引用；读取时重新装配单餐内容。"""
    if not ref.get("dish_sources") or not ref.get("member_ids"):
        raise HealthVisionError("dish_source_invalid", "本餐菜品来源不完整，请重新读取", 409)
    dishes, member_notes, owners = [], {}, set()
    expected = set(ref["member_ids"])
    for origin in ref["dish_sources"]:
        dish, original, members, source = await read_origin(
            session, uid, family_id, origin, lock_family=lock_family, defer_external=defer_external
        )
        owners.add(source.get("source_owner"))
        if {m["id"] for m in members} != expected:
            raise HealthVisionError("dish_members_changed", "就餐成员已有变化，请重新读取餐单", 409)
        dish.update(dish_key=dish_key(dish), origin=origin)
        dishes.append(dish)
        for note in original.get("memberNotes", []):
            target = member_notes.setdefault(
                note["memberId"], {"memberId": note["memberId"], "name": note["name"], "dishes": []}
            )
            target["dishes"].extend(
                copy.deepcopy(p) for p in note.get("dishes", []) if str(p.get("dishId")) == dish_key(dish)
            )
    meal = {
        "type": meal_type,
        "meal_type": meal_type,
        "dishes": dishes,
        "members": members,
        "memberNotes": list(member_notes.values()),
    }
    meal["nutrition"] = selection_nutrition(meal)
    return {"meals": [meal], "members": members, "source_owner": next(iter(owners)) if len(owners) == 1 else None}


async def read_origin(session, uid, family_id, origin, *, lock_family=None, defer_external=None):
    """每次回读原业务来源的权限、版本和菜谱内容。"""
    from yuxi.services.daily_arrangement_service import authorize_sources, validate_daily_quality
    from yuxi.services.daily_meal_plan_service import read_published_reference_source
    from yuxi.storage.postgres.models_health import HealthDailyArrangement

    ref = origin["source"]
    if ref["kind"] == "replacement":
        from yuxi.services.daily_dish_swap_service import read_replacement

        return await read_replacement(
            session, uid, family_id, origin, lock_family=lock_family, defer_external=defer_external
        )
    if ref["kind"] == "reference":
        run, source = await read_published_reference_source(
            session,
            family_id,
            origin["date"],
            ref["id"],
            lock_family=lock_family,
            validate_commerce=defer_external is None,
        )
        owner = run.uid
    elif ref["kind"] == "formal":
        from types import SimpleNamespace

        row = await session.get(HealthDailyArrangement, ref["id"])
        if row is None or row.family_id != family_id or row.plan_date.isoformat() != origin["date"]:
            raise HealthVisionError("dish_source_changed", "菜谱来源已变化，请重新打开餐单", 409)
        owner = row.actor_uid
        frozen = origin.get("frozen")
        if frozen:
            receipt = SimpleNamespace(
                family_id=family_id, status="ready", selection={}, sources=frozen["sources"], snapshot=frozen["quality"]
            )
            await authorize_sources(session, row.actor_uid, receipt, published=True, lock_family=lock_family)
            source = {"meals": [frozen["meal"]]}
        else:
            if not row.snapshot or row.snapshot["version"] != ref["version"]:
                raise HealthVisionError("dish_source_changed", "菜谱来源已变化，请重新打开餐单", 409)
            await authorize_sources(session, row.actor_uid, row, published=True, lock_family=lock_family)
            await validate_daily_quality(session, row.actor_uid, row.snapshot)
            source = row.snapshot
    else:
        raise HealthVisionError("dish_source_invalid", "菜谱来源无法读取", 409)
    meal = next((m for m in source["meals"] if m.get("meal_type", m.get("type")) == origin["meal_type"]), None)
    dish = next((d for d in (meal or {}).get("dishes", []) if dish_key(d) == origin["dish_key"]), None)
    if dish is None:
        raise HealthVisionError("dish_source_changed", "原餐单已没有这道菜，请重新读取", 409)
    members = meal.get("members", source.get("members", []))
    if ref["kind"] == "reference":
        from yuxi.services import reference_meal_plan_service as reference
        from yuxi.services.reference_recipe_presentation import attach_recipe_products

        if defer_external is not None:
            use_custom_media = reference.reference_meal_media is not reference._reference_meal_media_impl
            decorated = (
                await reference.reference_meal_media(session, {"dishes": [dish]})
                if use_custom_media
                else await reference.reference_meal_db_media(session, {"dishes": [dish]})
            )
            dish = copy.deepcopy(decorated["dishes"][0])
            source_copy = copy.deepcopy(source)

            async def _finish_reference_origin(
                target=dish,
                saved_source=source_copy,
                needs_images=not use_custom_media,
            ):
                await reference.validate_reference_commerce(saved_source)
                if needs_images:
                    await reference.attach_reference_meal_images({"dishes": [target]})
                if saved_source.get("product_matches"):
                    products = await reference.current_reference_products(
                        saved_source["product_matches"], saved_source.get("food_restrictions", [])
                    )
                else:
                    current = await reference.current_reference_items(saved_source.get("purchase_items", []))
                    products = [
                        reference.current_reference_display_item(p, current[str(p["sku_id"])])
                        for p in saved_source.get("purchase_items", [])
                    ]
                updated = attach_recipe_products({"dishes": [target]}, products)["dishes"][0]
                target.clear()
                target.update(updated)

            defer_external.append(_finish_reference_origin)
            return dish, meal, members, {**source, "source_owner": owner}

        decorated = await reference.reference_meal_media(session, {"dishes": [dish]})
        if source.get("product_matches"):
            products = await reference.current_reference_products(
                source["product_matches"], source.get("food_restrictions", [])
            )
        else:
            current = await reference.current_reference_items(source.get("purchase_items", []))
            products = [
                reference.current_reference_display_item(p, current[str(p["sku_id"])])
                for p in source.get("purchase_items", [])
            ]
        decorated = attach_recipe_products(decorated, products)
        dish = decorated["dishes"][0]
    return copy.deepcopy(dish), meal, members, {**source, "source_owner": owner}


async def freeze_origin(session, origin):
    """用户采用正式菜时保留原授权和份量，其他餐次更新不改写已选菜。"""
    from yuxi.storage.postgres.models_health import HealthDailyArrangement

    result = copy.deepcopy(origin)
    if origin["source"]["kind"] != "formal" or origin.get("frozen"):
        return result
    row = await session.get(HealthDailyArrangement, origin["source"]["id"])
    if not row or not row.snapshot or row.snapshot.get("version") != origin["source"]["version"]:
        raise HealthVisionError("dish_source_changed", "菜谱来源已变化，请重新读取", 409)
    meal = next(m for m in row.snapshot["meals"] if m.get("meal_type", m.get("type")) == origin["meal_type"])
    selected = copy.deepcopy(meal)
    selected["dishes"] = [d for d in selected["dishes"] if dish_key(d) == origin["dish_key"]]
    for note in selected.get("memberNotes", []):
        note["dishes"] = [p for p in note.get("dishes", []) if str(p.get("dishId")) == origin["dish_key"]]
    result["frozen"] = {
        "meal": selected,
        "sources": copy.deepcopy(
            row.selection.get("published_sources", row.sources) if row.status != "ready" else row.sources
        ),
        "quality": {key: row.snapshot.get(key) for key in ("quality_check_id", "plan_id", "plan_version")},
    }
    return result


async def purchase_items(session, uid, family_id, dishes, catalog, *, resolved=None):
    """正式菜谱按已发布映射凑包，参考菜谱只采用原文对应的商品。"""
    from yuxi.services.daily_arrangement_projection import ingredient_requirements
    from yuxi.services.reference_meal_plan_service import product_facts
    from yuxi.storage.postgres.models_health import HealthRecipeCommerceSource

    requirements, reference_items, gaps = [], {}, []
    current = {str(s["sku_id"]): s for s in catalog["items"]}
    for index, dish in enumerate(dishes):
        original, original_meal, _, source = (
            resolved[index] if resolved is not None else await read_origin(session, uid, family_id, dish["origin"])
        )
        if dish["origin"]["source"]["kind"] == "formal":
            rid = original["recipeVersion"]
            mapping = await session.get(HealthRecipeCommerceSource, rid)
            if mapping is None:
                raise HealthVisionError("dish_mapping_missing", "该菜品的食材采购映射尚未发布", 409)
            snapshot = {
                "meals": [
                    {
                        "meal_type": "selected",
                        "dishes": [{"recipe_version_id": rid, "ingredients": original["ingredients"]}],
                    }
                ]
            }
            required = ingredient_requirements(snapshot, {rid: mapping})
            if not required:
                raise HealthVisionError("dish_mapping_missing", "该菜品的食材用量或采购映射不完整", 409)
            requirements.extend(required)
        else:
            ingredients = set(original["ingredients"])
            chosen = [i for i in source.get("purchase_items", []) if ingredients.intersection(i["ingredient_refs"])]
            product_choices = (
                reference_product_packages(original, source, catalog) if source.get("product_matches") else []
            )
            chosen.extend(product_choices)
            covered = {r for i in chosen for r in i["ingredient_refs"] if r in ingredients}
            if len(covered) != sum(len(ingredients.intersection(i["ingredient_refs"])) for i in chosen):
                raise HealthVisionError("dish_ingredients_missing", "食材采购对应重复，请重新核对餐单", 409)
            dish_gaps = _scoped_reference_gaps(original, source)
            exempt = {gap["ingredient"] for gap in dish_gaps}
            if covered & exempt or covered | exempt != ingredients:
                raise HealthVisionError("dish_ingredients_missing", "这道菜有食材尚未匹配商品，请先完善食材清单", 409)
            gaps.extend(gap for gap in dish_gaps if gap not in gaps)
            for item in chosen:
                sid = str(item["sku_id"])
                sku = current.get(sid)
                if (
                    not sku
                    or input_fingerprint(product_facts(sku, include_description=item.get("facts_version") == 2))
                    != item["facts_hash"]
                ):
                    raise HealthVisionError("dish_product_changed", "食材商品或包装已变化，请重新匹配", 409)
                refs = ingredients.intersection(item["ingredient_refs"])
                if sku.get("sale_status") != "available" or int(sku.get("available_quantity") or 0) < 1:
                    raise HealthVisionError("dish_stock_missing", f"{sku['product_name']}暂不可售或已售罄", 409)
                if type(sku.get("price_cent")) is not int or sku["price_cent"] < 0:
                    raise HealthVisionError("dish_price_missing", f"{sku['product_name']}价格暂无法核对", 409)
                entry = reference_items.setdefault(sid, {"sku": sku, "fraction": Decimal(0), "unconfirmed": False})
                fraction, unconfirmed = reference_pack_demand(refs, sku)
                entry["fraction"] += fraction
                entry["unconfirmed"] |= unconfirmed
    grouped = {}
    for requirement in requirements:
        identity = (requirement.get("sku_id"), requirement.get("food_id"), requirement.get("ingredient_code"))
        if identity in grouped:
            grouped[identity]["required_value"] = str(
                Decimal(grouped[identity]["required_value"]) + Decimal(requirement["required_value"])
            )
        else:
            grouped[identity] = copy.deepcopy(requirement)
    requirements = list(grouped.values())
    fractions = {}
    for sid, entry in reference_items.items():
        # 未知部分只建议一件；同一规格跨菜共享已知用量，避免逐菜凑整。
        fraction = max(entry["fraction"], Decimal(1) if entry["unconfirmed"] else Decimal(0))
        fractions[sid] = fraction
    items = selection_packages(
        requirements,
        catalog,
        fractions,
        unconfirmed={sid for sid, entry in reference_items.items() if entry["unconfirmed"]},
    )
    if not items:
        if items == [] and gaps and resolved and any(source.get("food_restrictions") for _, _, _, source in resolved):
            return items, requirements, gaps
        raise HealthVisionError("dish_stock_missing", "所选菜品的食材暂时无法配齐，请稍后再试", 409)
    if resolved is not None:
        validate_purchase_restrictions(resolved, [item["sku"] for item in items])
    return items, requirements, gaps


def validate_purchase_restrictions(resolved, skus):
    """首次选包与商城回源均核对当前成员和记忆限制。"""
    from yuxi.services.reference_meal_plan_service import (
        reference_member_restrictions,
        reference_product_composition,
        reference_restriction_conflict,
        require_reference_sku_evidence,
    )

    food_restrictions = [
        rule for _, _, _, source in resolved for rule in source.get("food_restrictions", [])
    ]
    restrictions = [
        restriction
        for _, _, members, source in resolved
        for restriction in reference_member_restrictions(members, source.get("food_restrictions", []))
        + source.get("purchase_restrictions", [])
    ]
    for sku in skus:
        if reference_restriction_conflict(reference_product_composition(sku), restrictions):
            raise HealthVisionError("reference_restriction_conflict", "采购商品含当前明确限制的成分", 422)
        require_reference_sku_evidence(sku, food_restrictions)


def reference_product_packages(original, source, catalog):
    """仅将已保存的商品匹配转成当前可售包装建议，不补造食材匹配。"""
    from yuxi.services.daily_commerce_service import group_catalog_products
    from yuxi.services.reference_meal_plan_service import (
        reference_member_restrictions,
        reference_product,
        reference_product_composition,
        reference_restriction_conflict,
        same_reference_product_information,
        eligible_reference_skus,
    )

    ingredients = set(original["ingredients"])
    food_restrictions = source.get("food_restrictions", [])
    eligible = eligible_reference_skus(catalog["items"], food_restrictions)
    current = {str(p["product_id"]): p for p in group_catalog_products(eligible)}
    restrictions = reference_member_restrictions(source.get("members", []), food_restrictions) + source.get(
        "purchase_restrictions", []
    )
    result = []
    for saved in source.get("product_matches", []):
        refs = [ref for ref in saved["ingredient_refs"] if ref in ingredients]
        if not refs:
            continue
        product = current.get(str(saved["product_id"]))
        if product is None:
            raise HealthVisionError("dish_stock_missing", "本菜已匹配商品暂不可售，请稍后再试", 409)
        if not same_reference_product_information(saved, product):
            raise HealthVisionError("dish_product_changed", "食材商品资料已变化，请重新安排", 409)
        candidates, invalid_price = [], False
        for sku in product["skus"]:
            if sku.get("sale_status") != "available" or int(sku.get("available_quantity") or 0) < 1:
                continue
            if type(sku.get("price_cent")) is not int or sku["price_cent"] < 0:
                invalid_price = True
                continue
            if reference_restriction_conflict(reference_product_composition(sku), restrictions):
                raise HealthVisionError("reference_restriction_conflict", "商品含已明确填写的过敏或忌口成分", 422)
            fraction, unconfirmed = reference_pack_demand(refs, sku)
            suggestion = reference_quantity_suggestion(fraction, sku, unconfirmed)
            # 可核算且库存足够的规格优先；未知用量的一件价格不冒充覆盖原谱的成本。
            priority = 2 if unconfirmed else int(suggestion["suggested_quantity"] > sku["available_quantity"])
            candidates.append(
                (priority, sku["price_cent"] * suggestion["suggested_quantity"], str(sku["sku_id"]), sku, suggestion)
            )
        if not candidates:
            if invalid_price:
                raise HealthVisionError("dish_price_missing", f"{product['product_name']}价格暂无法核对", 409)
            raise HealthVisionError("dish_stock_missing", f"{product['product_name']}暂不可售或已售罄", 409)
        _, _, _, sku, suggestion = min(candidates, key=lambda item: item[:3])
        result.append({**reference_product(sku, suggestion["quantity"]), **suggestion, "ingredient_refs": refs})
    return result


def _scoped_reference_gaps(original, source):
    """只投影本菜已保存且合法的自备或可选决定，不生成商品映射。"""
    from yuxi.services.reference_cooking_water import cooking_water
    from yuxi.services.reference_food_restrictions import UNVERIFIED_REFERENCE_SKU_DETAIL
    from yuxi.services.reference_recipe_matching import optional_reference_ingredient

    ingredients = original["ingredients"]
    labels = dict(zip(ingredients, original.get("display_zh", {}).get("ingredients", [])))
    result, seen = [], set()
    for gap in source.get("purchase_gaps", []):
        ingredient, reason = gap.get("ingredient"), gap.get("reason")
        if ingredient not in ingredients:
            continue
        if ingredient in seen or gap.get("sku_id") is not None:
            raise HealthVisionError("dish_ingredients_missing", "食材采购对应重复或不完整，请重新核对餐单", 409)
        seen.add(ingredient)
        if reason == "not_sold" and cooking_water(ingredient):
            detail = "烹饪用水，需自行准备。"
        elif reason == "optional_not_selected" and optional_reference_ingredient(ingredient):
            detail = "原谱可选，本次未采用。"
        elif (
            reason in {"no_match", "needs_confirmation"}
            and not cooking_water(ingredient)
            and not optional_reference_ingredient(ingredient)
        ):
            detail = (
                "自行购买，暂无价格：商城商品名中暂未找到对应食材。"
                if reason == "no_match"
                else "自行购买，暂无价格：请核对菜谱中的具体品种、形态和用量。"
            )
            if source.get("food_restrictions"):
                detail = UNVERIFIED_REFERENCE_SKU_DETAIL
        else:
            raise HealthVisionError("dish_ingredients_missing", "食材缺口说明与原谱不一致，请重新核对餐单", 409)
        result.append(
            {
                "ingredient": ingredient,
                "ingredient_label": labels.get(ingredient, ingredient),
                "reason": reason,
                "detail": detail,
                **(
                    {"purchase_mode": "self_purchase", "sku_id": None, "price_cent": None}
                    if reason in {"no_match", "needs_confirmation"}
                    else {}
                ),
            }
        )
    return result


def selection_packages(requirements, catalog, base, *, unconfirmed=()):
    """对选定范围合并包装；组合包同时提供成分，库存冲突时回溯候选。"""
    from yuxi.services.commerce_sku_selection import pack_grams, direct_sku_matches
    from yuxi.services.daily_commerce_service import sku_matches_plan

    current = {str(s["sku_id"]): s for s in catalog["items"]}
    fractions = dict(base)
    formal_fractions = {}
    if any(r.get("sku_id") for r in requirements):
        if not all(r.get("sku_id") for r in requirements):
            return None
        for row in requirements:
            sid = str(row["sku_id"])
            sku = current.get(sid)
            if not sku or not direct_sku_matches(sku, requirements):
                return None
            fraction = Decimal(row["required_value"]) / pack_grams(sku)
            fractions[sid] = fractions.get(sid, Decimal(0)) + fraction
            formal_fractions[sid] = formal_fractions.get(sid, Decimal(0)) + fraction
    else:
        groups = []
        for row in requirements:
            code = row["ingredient_code"]
            candidates = []
            for sid, sku in current.items():
                if not sku_matches_plan(sku, requirements):
                    continue
                for mapping in sku["ingredients"]:
                    if mapping["ingredient_code"] != code:
                        continue
                    net = (
                        Decimal(str(mapping["net_value"]))
                        * Decimal(str(mapping.get("convert_ratio", 1)))
                        * (1 - Decimal(str(mapping.get("loss_rate", 0))))
                    )
                    fraction = Decimal(row["required_value"]) / net
                    cost = int(fraction.to_integral_value(rounding=ROUND_CEILING)) * sku["price_cent"]
                    candidates.append((cost, sid, code, fraction))
            if not candidates:
                return None
            groups.append(sorted(candidates))
        groups.sort(key=len)
        assigned = {}

        def allocate(index, include_reference=True):
            """只计算实际由该SKU承接的成分；同成分叠加，不同成分共用包装。"""
            if index == len(groups):
                return True
            for _, sid, code, fraction in groups[index]:
                previous = assigned.get(sid, {}).get(code, Decimal(0))
                own = assigned.setdefault(sid, {})
                own[code] = previous + fraction
                total = max(own.values()) + (base.get(sid, Decimal(0)) if include_reference else 0)
                if total.to_integral_value(rounding=ROUND_CEILING) <= int(
                    current[sid].get("available_quantity") or 0
                ) and allocate(index + 1, include_reference):
                    return True
                if previous:
                    own[code] = previous
                else:
                    del own[code]
                if not own:
                    del assigned[sid]
            return False

        # 完整配齐优先；只有不存在完整分配时，参考部分才收缩到可购库存。
        if not allocate(0) and not allocate(0, include_reference=False):
            return None
        for sid, own in assigned.items():
            fractions[sid] = fractions.get(sid, Decimal(0)) + max(own.values())
            formal_fractions[sid] = max(own.values())
    items = []
    for sid, fraction in fractions.items():
        sku = current[sid]
        quantity = int(fraction.to_integral_value(rounding=ROUND_CEILING))
        stock = int(sku.get("available_quantity") or 0)
        formal_quantity = int(formal_fractions.get(sid, Decimal(0)).to_integral_value(rounding=ROUND_CEILING))
        if quantity <= 0 or formal_quantity > stock or stock < 1 or sku.get("sale_status") != "available":
            return None
        suggestion = reference_quantity_suggestion(fraction, sku, sid in unconfirmed) if sid in base else {}
        items.append({"sku_id": sid, "quantity": quantity, "sku": sku, **suggestion})
    return items


def selection_nutrition(meal):
    """只按已保存的成品份量换算；任一道缺失时不输出部分合计。"""
    fields = {
        "kcal": "energyKcal",
        "protein": "proteinG",
        "fat": "fatG",
        "carbs": "carbohydrateG",
        "fiber": "fiberG",
        "sodium": "sodiumMg",
    }
    result = {}
    for label, field in fields.items():
        values = []
        for dish in meal["dishes"]:
            nutrition = dish.get("nutrition") or {}
            portions = [
                p
                for n in meal.get("memberNotes", [])
                for p in n.get("dishes", [])
                if str(p.get("dishId")) == dish_key(dish)
            ]
            amount = nutrition.get(field)
            valid = nutrition.get("basis") == "per_100g" and nutrition.get("foodState") in {
                "recipe_edible",
                "cooked_edible",
            }
            if (
                not valid
                or not portions
                or type(amount) not in (int, float)
                or any(type(p.get("grams")) not in (int, float) for p in portions)
            ):
                values = []
                break
            values.append(Decimal(str(amount)) * sum(Decimal(str(p["grams"])) for p in portions) / 100)
        result[label] = round(float(sum(values)), 2) if values else None
    return result


def attach_origins(meal, ref, day, meal_type):
    """只附加来源位置，不改写原始菜谱。"""
    result = copy.deepcopy(meal)
    for dish in result["dishes"]:
        dish["dish_key"] = dish_key(dish)
        dish["origin"] = {"source": ref, "date": str(day), "meal_type": meal_type, "dish_key": dish["dish_key"]}
    return result


def dish_key(dish):
    """身份使用已保存菜谱字段，展示名称不参与客户端写入。"""
    return str(
        dish.get("dish_key")
        or dish.get("id")
        or dish.get("recipe_ref")
        or ":".join(str(dish[k]) for k in ("file_id", "chunk_id", "name") if dish.get(k))
    )


def merchant_facts(sku):
    """价格可刷新；配料及包装身份改变使旧采购失效。"""
    from yuxi.services.reference_meal_plan_service import product_facts

    return product_facts(sku, include_description=True)


def reference_quantity_suggestion(fraction, sku, unconfirmed=False):
    """建议数量独立于可售资格，库存截断和未知用量均明确提示。"""
    suggested = max(1, int(fraction.to_integral_value(rounding=ROUND_CEILING))) if fraction else 1
    quantity = min(suggested, int(sku["available_quantity"]))
    notices = []
    if unconfirmed:
        notices.append("部分用量无法按商城规格换算，建议数量请按实际需要调整。")
    else:
        notices.append(f"按原谱用量建议{suggested}件，可按实际需要调整。")
    if quantity < suggested:
        notices.append(f"建议{suggested}件，当前最多可购{quantity}件，尚未覆盖建议数量。")
    return {
        "quantity": quantity,
        "suggested_quantity": suggested,
        "quantity_basis": "needs_confirmation" if unconfirmed else "recipe_quantity",
        "quantity_notice": "".join(notices),
    }


def reference_pack_demand(ingredients, sku):
    """只将明确且同量纲的原谱用量换成商城件数，克和毫升保持独立。"""
    units = {
        "g": ("mass", 1),
        "克": ("mass", 1),
        "kg": ("mass", 1000),
        "千克": ("mass", 1000),
        "公斤": ("mass", 1000),
        "ml": ("volume", 1),
        "毫升": ("volume", 1),
        "l": ("volume", 1000),
        "升": ("volume", 1000),
        "piece": ("count", 1),
        "个": ("count", 1),
        "枚": ("count", 1),
    }
    net = sku.get("net_content") or {}
    dimension, multiplier = units.get(str(net.get("unit", "")).lower(), (None, 1))
    try:
        pack = Decimal(str(net.get("value", 0))) * multiplier
    except (InvalidOperation, ValueError, TypeError):
        return Decimal(0), True
    if not dimension or not pack.is_finite() or pack <= 0:
        return Decimal(0), True
    total, unconfirmed = Decimal(0), False
    for text in ingredients:
        match = re.fullmatch(
            r"[^\d.+\-*/×^=~～至到–—½¼¾⅓⅔]*?(\d+(?:\.\d+)?)\s*(千克|公斤|kg|克|g|毫升|ml|升|l|个|枚)\s*",
            text.strip(),
            re.I,
        )
        if not match:
            unconfirmed = True
            continue
        amount, unit = match.groups()
        own_dimension, multiplier = units[unit.lower()]
        if own_dimension != dimension or Decimal(amount) <= 0:
            unconfirmed = True
            continue
        total += Decimal(amount) * multiplier
    return total / pack, unconfirmed or total <= 0
