"""当前餐单中的单菜选择与范围采购；不创建实际饮食记录。"""

import copy
import re
import time
import logging
from datetime import date, datetime, timedelta, time as day_time
from decimal import Decimal, ROUND_CEILING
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


async def selected_source(session, uid, family_id, ref, meal_type):
    """用户选菜只存原引用；读取时重新装配单餐内容。"""
    if not ref.get("dish_sources") or not ref.get("member_ids"):
        raise HealthVisionError("dish_source_invalid", "本餐菜品来源不完整，请重新读取", 409)
    dishes, member_notes, owners = [], {}, set()
    expected = set(ref["member_ids"])
    for origin in ref["dish_sources"]:
        dish, original, members, source = await read_origin(session, uid, family_id, origin)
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


async def read_origin(session, uid, family_id, origin):
    """每次回读原业务来源的权限、版本和菜谱内容。"""
    from yuxi.services.daily_arrangement_service import authorize_sources, validate_daily_quality
    from yuxi.services.daily_meal_plan_service import read_published_reference_source
    from yuxi.storage.postgres.models_health import HealthDailyArrangement

    ref = origin["source"]
    if ref["kind"] == "replacement":
        from yuxi.services.daily_dish_swap_service import read_replacement

        return await read_replacement(session, uid, family_id, origin)
    if ref["kind"] == "reference":
        run, source = await read_published_reference_source(session, family_id, origin["date"], ref["id"])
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
            await authorize_sources(session, row.actor_uid, receipt, published=True)
            source = {"meals": [frozen["meal"]]}
        else:
            if not row.snapshot or row.snapshot["version"] != ref["version"]:
                raise HealthVisionError("dish_source_changed", "菜谱来源已变化，请重新打开餐单", 409)
            await authorize_sources(session, row.actor_uid, row, published=True)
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
        from yuxi.services.reference_meal_plan_service import (
            reference_meal_media,
            current_reference_products,
            current_reference_items,
            current_reference_display_item,
        )
        from yuxi.services.reference_recipe_presentation import attach_recipe_products

        decorated = await reference_meal_media(session, {"dishes": [dish]})
        if source.get("product_matches"):
            products = await current_reference_products(source["product_matches"], source.get("food_restrictions", []))
        else:
            current = await current_reference_items(source.get("purchase_items", []))
            products = [
                current_reference_display_item(p, current[str(p["sku_id"])]) for p in source.get("purchase_items", [])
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
                quantity = reference_pack_quantity(refs, sku)
                if quantity is None:
                    # 原建议只在其所引用食材均属于本菜时可沿用，不能带入别菜数量。
                    owners = [
                        d for m in source["meals"] for d in m["dishes"] if set(d["ingredients"]).intersection(refs)
                    ]
                    if set(item["ingredient_refs"]) != refs or (len(owners) != 1 and item not in product_choices):
                        raise HealthVisionError(
                            "dish_quantity_missing", "原食谱缺少独立用量，暂不能计算这道菜的采购数量", 409
                        )
                    quantity = item["quantity"]
                entry = reference_items.setdefault(sid, {"sku_id": sid, "quantity": 0, "sku": sku, "mass_refs": []})
                if reference_pack_quantity(refs, sku) is not None:
                    entry["mass_refs"].extend(refs)
                else:
                    entry["quantity"] += quantity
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
    from yuxi.services.commerce_sku_selection import pack_grams

    for sid, entry in reference_items.items():
        refs = entry.pop("mass_refs")
        net = pack_grams(entry["sku"])
        mass = reference_mass(refs) if refs else Decimal(0)
        fractions[sid] = Decimal(entry["quantity"]) + (mass / net if mass and net else 0)
    items = selection_packages(requirements, catalog, fractions)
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
        candidates = []
        for sku in product["skus"]:
            # 无明确质量时建议一包，沿用购买面板的数量调整；不声称这是个人食用份量。
            quantity = reference_pack_quantity(refs, sku)
            if quantity is None:
                if reference_mass(refs) is not None:
                    continue
                quantity = 1
            if (
                sku.get("sale_status") != "available"
                or int(sku.get("available_quantity") or 0) < quantity
                or type(sku.get("price_cent")) is not int
                or sku["price_cent"] < 0
            ):
                continue
            if reference_restriction_conflict(reference_product_composition(sku), restrictions):
                raise HealthVisionError("reference_restriction_conflict", "商品含已明确填写的过敏或忌口成分", 422)
            candidates.append((sku["price_cent"] * quantity, str(sku["sku_id"]), quantity, sku))
        if not candidates:
            raise HealthVisionError("dish_stock_missing", "本菜已匹配商品没有库存充足的可售规格", 409)
        _, _, quantity, sku = min(candidates, key=lambda item: item[:2])
        result.append({**reference_product(sku, quantity), "ingredient_refs": refs})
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


def selection_packages(requirements, catalog, base):
    """对选定范围合并包装；组合包同时提供成分，库存冲突时回溯候选。"""
    from yuxi.services.commerce_sku_selection import pack_grams, direct_sku_matches
    from yuxi.services.daily_commerce_service import sku_matches_plan

    current = {str(s["sku_id"]): s for s in catalog["items"]}
    fractions = dict(base)
    if any(r.get("sku_id") for r in requirements):
        if not all(r.get("sku_id") for r in requirements):
            return None
        for row in requirements:
            sid = str(row["sku_id"])
            sku = current.get(sid)
            if not sku or not direct_sku_matches(sku, requirements):
                return None
            fractions[sid] = fractions.get(sid, Decimal(0)) + Decimal(row["required_value"]) / pack_grams(sku)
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

        def allocate(index):
            """只计算实际由该SKU承接的成分；同成分叠加，不同成分共用包装。"""
            if index == len(groups):
                return True
            for _, sid, code, fraction in groups[index]:
                previous = assigned.get(sid, {}).get(code, Decimal(0))
                own = assigned.setdefault(sid, {})
                own[code] = previous + fraction
                total = base.get(sid, Decimal(0)) + max(own.values())
                if total.to_integral_value(rounding=ROUND_CEILING) <= int(
                    current[sid].get("available_quantity") or 0
                ) and allocate(index + 1):
                    return True
                if previous:
                    own[code] = previous
                else:
                    del own[code]
                if not own:
                    del assigned[sid]
            return False

        if not allocate(0):
            return None
        for sid, own in assigned.items():
            fractions[sid] = fractions.get(sid, Decimal(0)) + max(own.values())
    items = []
    for sid, fraction in fractions.items():
        sku = current[sid]
        quantity = int(fraction.to_integral_value(rounding=ROUND_CEILING))
        if quantity <= 0 or quantity > int(sku.get("available_quantity") or 0) or sku.get("sale_status") != "available":
            return None
        items.append({"sku_id": sid, "quantity": quantity, "sku": sku})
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


def reference_pack_quantity(ingredients, sku):
    """用已知质量与包装计算数量，不把毫升当克。"""
    from yuxi.services.commerce_sku_selection import pack_grams

    grams, net = reference_mass(ingredients), pack_grams(sku)
    return int((grams / net).to_integral_value(rounding=ROUND_CEILING)) if grams and net else None


def reference_mass(ingredients):
    """只读取原文明确质量，杯、勺或件数保持未知。"""
    grams = Decimal(0)
    for text in ingredients:
        match = re.fullmatch(r"[^\d.+\-*/×^=~～至到–—]*?(\d+(?:\.\d+)?)\s*(千克|公斤|kg|克|g)\s*", text.strip(), re.I)
        if not match:
            return None
        amount, unit = match.groups()
        grams += Decimal(amount) * (1000 if unit.lower() in {"千克", "公斤", "kg"} else 1)
    return grams if grams > 0 else None
