"""以今日餐单原谱规划连续菜单，采购与计价只附加事实和缺口。"""

import asyncio
import re
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_HALF_UP

from sqlalchemy import select

from yuxi.repositories.family_repository import FamilyRepository
from yuxi.services.daily_commerce_service import current_catalog, sku_matches_plan
from yuxi.services.family_service import FamilyService
from yuxi.services.health_nutrition_service import input_fingerprint
from yuxi.services.health_vision_service import health_vision_service
from yuxi.services.health_vision_types import HealthVisionError
from yuxi.services.recipe_translation_service import (
    cached_chinese_display,
    checked_chinese_display,
    needs_translation,
    translation_key,
)
from yuxi.services.reference_food_restrictions import (
    coded_sku_issue,
    extract_descriptive_guidance,
    resolve_reference_food_restrictions,
)
from yuxi.services.reference_meal_composition import (
    is_plain_reference_staple,
    reference_meal_targets,
    validate_reference_meal_composition,
)
from yuxi.services.reference_meal_plan_service import (
    checked_reference_meals,
    dish_eaters_and_rules,
    recipe_document,
    reference_context_in_session,
    reference_member_restrictions,
    reference_product_composition,
    reference_restriction_conflict,
)
from yuxi.services.reference_meal_plan_types import ReferenceMeal, ReferenceSelection
from yuxi.services.reference_menu_candidates import reference_coverage_message, reference_menu_options
from yuxi.services.reference_recipe_index import (
    prepare_reference_documents,
    rank_prepared_reference_recipes,
    reference_recipe_rows,
)
from yuxi.services.reference_recipe_matching import (
    ReferenceProductIndex,
    ingredient_food_for_products,
    optional_reference_ingredient,
    parse_reference_recipe,
    product_foods,
)
from yuxi.services.reference_recipe_variety import validate_variety, variety_context

from yuxi.services.exclusive_plan_types import EXCLUSIVE_PLAN_DAYS
from yuxi.storage.postgres.models_health import HealthRecipeTranslation

REFERENCE_POLICY = {"version": "exclusive-week-v1", "hash": "exclusive-week-v5", "day_count": EXCLUSIVE_PLAN_DAYS}
TIER_TARGETS = {
    "economy": "以较低食材费用为目标",
    "standard": "以适中食材费用为目标",
    "premium": "以较高食材费用为目标",
}
TIER_REFERENCE_CENTS = {"economy": (1000, 2000), "standard": (3000, 5000), "premium": (5000, 10000)}
CAPABILITY_NOTICE = "当前沿用今日餐单口径生成7天参考菜单，未作专业审核，个人营养量和家庭份量尚未核定。"
PRICE_NOTICE = (
    "按整期合并采购包装计算，参考人均费用为总价除以天数及本计划就餐人数；家庭份量尚未核定，未匹配食材不计入完整总价。"
)


async def exclusive_reference_context(
    session, uid, fid, *, day=None, start_date=None, load_documents=True, lock_family=True
):
    """复用今日餐单授权边界，展开年龄段、慢病、目标及双层食材限制。"""
    family, _ = await FamilyService(session, uid).context(fid, lock=lock_family)
    diners = sorted((family.settings or {}).get("default_diners", []))
    if not diners:
        raise HealthVisionError("reference_member_required", "请先选择家庭默认就餐成员", 422)
    anchor = await FamilyRepository(session).linked_health_member(fid, diners[0])
    selection = ReferenceSelection(family_id=fid, plan_date=day or date.today(), participant_ids=diners)
    current = await reference_context_in_session(
        session, uid, anchor, selection.model_dump(mode="json"), include_age_bands=True, lock_family=lock_family
    )
    from yuxi.services.health_memory_context_service import account_plan_restrictions

    memories = await account_plan_restrictions(session, uid, current)
    if memories:
        current["sources"]["memory_restrictions"] = memories
    current["memory_restrictions"] = [fact["restriction"] for fact in memories]
    current["food_restrictions"] = await resolve_reference_food_restrictions(current["members"], memories)
    current["descriptive_guidance"] = extract_descriptive_guidance(current["members"], memories)
    vision_cfg = await health_vision_service.configuration(session)
    meal_plan_model = (vision_cfg.get("meal_plan") or {}).get("model")
    sources = {
        "members": {
            source["health_member_id"]: {
                "id": mid,
                "name": next(m["name"] for m in current["members"] if m["id"] == mid),
                **source,
            }
            for mid, source in current["sources"]["members"].items()
        },
        "reference": current["sources"],
    }
    use_catalog = False
    profiles = {}
    documents = []
    if load_documents:
        from yuxi.services.reference_catalog_recipe import (
            catalog_search_rows_and_profiles,
            new_reference_uses_catalog,
        )

        use_catalog = new_reference_uses_catalog()
        if use_catalog:
            rows, profiles = await catalog_search_rows_and_profiles(session)
        else:
            rows = await reference_recipe_rows(session)
        documents = await asyncio.to_thread(prepare_reference_documents, rows)
    translations_by_key = {}
    if load_documents and documents and not use_catalog:
        en_dishes = {}
        for doc in documents:
            parsed = doc.get("parsed")
            if parsed is None or parsed.review_sections:
                continue
            if any(needs_translation(t) for t in (parsed.name, *parsed.ingredients, *parsed.steps)):
                dish_obj = {
                    "name": parsed.name,
                    "ingredients": list(parsed.ingredients),
                    "steps": list(parsed.steps),
                    "portion_quote": None,
                    "nutrition_quote": None,
                    "source": {**doc["source"], "chunks_hash": doc["chunks_hash"]},
                }
                en_dishes[translation_key(dish_obj)] = dish_obj
        if en_dishes:
            records = (
                await session.scalars(
                    select(HealthRecipeTranslation).where(HealthRecipeTranslation.id.in_(list(en_dishes)))
                )
            ).all()
            for rec in records:
                dish_obj = en_dishes.get(rec.id)
                if dish_obj is not None and rec.source == dish_obj["source"]:
                    try:
                        translations_by_key[rec.id] = checked_chinese_display(dish_obj, rec.display)
                    except (HealthVisionError, ValueError):
                        continue
    return {
        "mode": "reference",
        "selection": selection,
        "sources": sources,
        "current": current,
        "meal_plan_model": meal_plan_model,
        "translations_by_key": translations_by_key,
        "basis_hash": input_fingerprint(
            {
                "sources": current["sources"],
                "policy": REFERENCE_POLICY,
                "start_date": str(start_date or selection.plan_date),
            }
        ),
        "documents": documents,
        "profiles": profiles,
        "use_catalog": use_catalog,
        "verified_documents": {},
    }


async def optional_exclusive_catalog():
    """采购服务不可用只形成可观察缺口，不能撤销菜单。"""
    try:
        from yuxi.services.exclusive_delivery_suggestions import catalog_storage_rules

        catalog = await current_catalog()
        return {**catalog, "status": "available", "storage_rules": catalog_storage_rules(catalog.get("items", []))}
    except HealthVisionError as error:
        if not error.code.startswith(("commerce_", "catalog_")):
            raise
        return {"items": [], "version": None, "status": "unavailable", "error_code": error.code}


def generate_reference_day(context, tier, previous, seed, catalog, *, cost_cache=None, product_index=None):
    """共用今日选菜和跨日去重；只有可靠费用资料参与三档排序。"""
    if product_index is None:
        product_index = ReferenceProductIndex(catalog["items"])
    selection = context["selection"].model_dump(mode="json")
    history = [(selection["family_id"], entry["day"]["plan_date"], entry["meals"]) for entry in previous[-14:]]
    variety = variety_context(history, selection, context["current"]["members"])
    variety["seed"] += f":{seed}:{tier}"
    food_restrictions = context["current"].get("food_restrictions") or []
    restrictions = reference_member_restrictions(context["current"]["members"], food_restrictions) + context[
        "current"
    ].get("memory_restrictions", [])
    variety["restrictions"] = restrictions
    if food_restrictions:
        variety["food_restrictions"] = food_restrictions
    translations_by_key = context.get("translations_by_key")
    eligible_docs = context["documents"]
    if translations_by_key is not None:
        from yuxi.services.reference_catalog_recipe import CATALOG_PREFIX

        filtered_docs = []
        for doc in eligible_docs:
            parsed = doc.get("parsed")
            if parsed is None or parsed.review_sections:
                continue
            is_catalog = str((doc.get("source") or {}).get("file_id") or "").startswith(CATALOG_PREFIX)
            if not is_catalog and any(needs_translation(t) for t in (parsed.name, *parsed.ingredients, *parsed.steps)):
                tkey = translation_key(
                    {
                        "name": parsed.name,
                        "ingredients": list(parsed.ingredients),
                        "steps": list(parsed.steps),
                        "portion_quote": None,
                        "nutrition_quote": None,
                        "source": {**doc["source"], "chunks_hash": doc["chunks_hash"]},
                    }
                )
                if tkey not in translations_by_key:
                    continue
            filtered_docs.append(doc)
        eligible_docs = filtered_docs
    ranked = rank_prepared_reference_recipes(
        eligible_docs,
        None,
        set(),
        "",
        len(eligible_docs),
        {},
        variety=variety,
    )
    documents = {document["source"]["file_id"]: document for document in context["documents"]}
    ranked = [
        item
        for item in ranked
        if not is_plain_reference_staple(
            item["name"],
            documents[item["file_id"]]["parsed"].ingredients,
        )
    ]
    # 缓存仅属于单次任务及其固定商品快照；原谱分片变化后重新计价。
    cost_cache = {} if cost_cache is None else cost_cache
    costs = {}
    for item in ranked:
        document = documents[item["file_id"]]
        key = item["file_id"], document["chunks_hash"]
        if key not in cost_cache:
            cost_cache[key] = recipe_cost_evidence(document["parsed"].ingredients, catalog, product_index=product_index)
        costs[item["file_id"]] = cost_cache[key]
    if any(value is not None for value in costs.values()):
        lower, upper = TIER_REFERENCE_CENTS[tier]
        dish_count = sum(target["shared_min"] for target in reference_meal_targets(selection).values())
        target = Decimal(lower + upper) * len(selection["participant_ids"]) / (2 * dish_count)
        # 缺失资料不冒充便宜或昂贵；保留偏好/去重排序作为同级依据。
        ranked.sort(
            key=lambda item: (
                costs[item["file_id"]] is None,
                abs(costs[item["file_id"]] - target) if costs[item["file_id"]] is not None else 0,
            )
        )
    options = reference_menu_options([ranked], selection, history, (), None)
    if not options["menus"]:
        raise HealthVisionError(
            "exclusive_menu_insufficient", reference_coverage_message(options["coverage_gaps"]), 422
        )
    candidates = []
    for menu in options["menus"]:
        meals = []
        for meal in menu:
            dishes = []
            for item in meal["dishes"]:
                document = documents[item["file_id"]]
                parsed, source = document["parsed"], document["source"]
                dishes.append(
                    {
                        "file_id": source["file_id"],
                        "chunk_id": source["chunk_id"],
                        "name": parsed.name,
                        "ingredients": list(parsed.ingredients),
                        "steps": list(parsed.steps),
                        "source": {**source, "chunks_hash": document["chunks_hash"]},
                    }
                )
            meals.append({"meal_type": meal["meal_type"], "dishes": dishes})
        all_meals = [meal for entry in previous for meal in entry["meals"]] + meals
        procurement = reference_procurement(all_meals, catalog, restrictions, product_index=product_index)
        # 只比较现有有限备选；区间外仍可采用，不按预算重排或放宽饮食限制。
        total = procurement["pricing"]["matched_subtotal_cent"]
        known = total is not None and not procurement["purchase_gaps"]
        average = Decimal(total) / ((len(previous) + 1) * len(selection["participant_ids"])) if known else None
        lower, upper = TIER_REFERENCE_CENTS[tier]
        distance = max(lower - average, average - upper, Decimal(0)) if known else Decimal(0)
        candidates.append(((not known, distance), meals))
    meals = min(candidates, key=lambda candidate: candidate[0])[1]
    validate_reference_meal_composition(meals, selection)
    return {
        "mode": "reference",
        "meals": meals,
        "day": {"day_no": len(previous) + 1, "plan_date": selection["plan_date"]},
        "tier_target": TIER_TARGETS[tier],
        "tier_cost_status": "evidence_available"
        if any(value is not None for value in costs.values())
        else "unverified",
        "procurement": reference_procurement(meals, catalog, restrictions, product_index=product_index),
    }


async def prepare_reference_day(session, context, entry, catalog, *, product_index=None):
    """新菜单从摘要一致的完整原谱取内容，冻结目录封面并严格核验、重算采购。"""
    from yuxi.services.reference_catalog_recipe import catalog_cover_display, freeze_catalog_cover

    for meal in entry["meals"]:
        for dish in meal["dishes"]:
            document = await verified_reference_document(session, context, dish)
            parsed = parse_reference_recipe(document["content"])
            if parsed is None or parsed.review_sections:
                raise HealthVisionError("reference_quote_invalid", "菜谱完整原文暂时无法完整解析", 422)
            dish.update(name=parsed.name, ingredients=list(parsed.ingredients), steps=list(parsed.steps))
            if document.get("recipe_id"):
                dish["recipe_id"] = document["recipe_id"]
                if not dish.get("image_url"):
                    dish.update(await freeze_catalog_cover(session, document))
                dish.update(catalog_cover_display(dish))
    await validate_reference_days(session, context, [entry])
    food_restrictions = context["current"].get("food_restrictions") or []
    entry["procurement"] = reference_procurement(
        entry["meals"],
        catalog,
        reference_member_restrictions(context["current"]["members"], food_restrictions)
        + context["current"].get("memory_restrictions", []),
        product_index=product_index,
        members=context["current"]["members"],
        food_restrictions=food_restrictions,
    )


async def validate_reference_days(session, context, entries):
    """发布整期菜单时保留连续日期和跨日重复检查。"""
    from yuxi.services.reference_catalog_recipe import catalog_profiles_for_documents
    from yuxi.services.reference_meal_profile_engine import summarize_member_dietary_rules

    history = []
    for entry in entries:
        checked = await validate_reference_day(session, context, entry)
        selection = context["selection"].model_dump(mode="json") | {"plan_date": entry["day"]["plan_date"]}
        if history and (
            entry["day"]["day_no"] != entries[len(history) - 1]["day"]["day_no"] + 1
            or date.fromisoformat(selection["plan_date"]) != date.fromisoformat(history[-1][1]) + timedelta(days=1)
        ):
            raise HealthVisionError("source_invalidated", "计划日期不连续，请重新准备", 410)
        if not entry.get("roster_preserved_meals"):
            all_dishes = [d for m in checked for d in m["dishes"]]
            day_profiles = {
                **(context.get("profiles") or {}),
                **catalog_profiles_for_documents(all_dishes),
            }
            member_rules = summarize_member_dietary_rules(
                context["current"]["members"], seed=f"{selection['family_id']}:{selection['plan_date']}"
            )
            validate_reference_meal_composition(
                checked,
                selection,
                profiles=day_profiles or None,
                member_rules=member_rules if day_profiles else None,
            )
            validate_variety(history[-14:], selection, checked)
        history.append((selection["family_id"], selection["plan_date"], checked))
        entry["meals"] = checked


async def validate_reference_day(session, context, entry, *, require_translation=True):
    """浏览只验证当天原谱及三餐组成，保留个人替代菜、目录封面与缓存中文译文。"""
    from yuxi.services.reference_catalog_recipe import CATALOG_PREFIX, catalog_profiles_for_documents
    from yuxi.services.reference_meal_profile_engine import summarize_member_dietary_rules

    if entry.get("mode") != "reference":
        raise HealthVisionError("source_invalidated", "旧版计划需重新准备", 410)
    if sorted(meal["meal_type"] for meal in entry["meals"]) != ["breakfast", "dinner", "lunch"]:
        raise HealthVisionError("source_invalidated", "计划三餐不完整，请重新准备", 410)
    documents = context["verified_documents"]
    meals = []
    preserved_media = {}
    for meal in entry["meals"]:
        if meal["meal_type"] in entry.get("roster_preserved_meals", []):
            continue
        dishes = []
        for dish in meal["dishes"]:
            doc = await verified_reference_document(session, context, dish)
            payload_dish = {key: dish[key] for key in ("file_id", "chunk_id", "name", "ingredients", "steps")}
            preserved_media[(meal["meal_type"], dish["file_id"])] = {
                key: dish[key]
                for key in ("recipe_id", "image_url", "image_source", "cooking_minutes")
                if dish.get(key) is not None
            }
            if doc.get("recipe_id"):
                preserved_media[(meal["meal_type"], dish["file_id"])].setdefault("recipe_id", doc["recipe_id"])
            if dish.get("alternative_for"):
                payload_dish["alternative_for"] = list(dish["alternative_for"])
                payload_dish["replaces_file_id"] = dish.get("replaces_file_id")
            if dish.get("display_zh"):
                payload_dish["display_zh"] = dish["display_zh"]
            elif (
                require_translation
                and not str(dish["file_id"]).startswith(CATALOG_PREFIX)
                and any(
                    needs_translation(t)
                    for t in (payload_dish["name"], *payload_dish["ingredients"], *payload_dish["steps"])
                )
            ):
                source_meta = {
                    k: doc[k] for k in ("file_id", "chunk_id", "kb_id", "filename", "file_hash", "chunks_hash")
                }
                cached_zh = await cached_chinese_display(
                    session,
                    {**payload_dish, "portion_quote": None, "nutrition_quote": None, "source": source_meta},
                )
                if cached_zh is not None:
                    payload_dish["display_zh"] = cached_zh
            dishes.append(payload_dish)
        meals.append(ReferenceMeal.model_validate({"meal_type": meal["meal_type"], "dishes": dishes}))
    from types import SimpleNamespace

    food_restrictions = context["current"].get("food_restrictions") or ()
    checked = (
        checked_reference_meals(
            SimpleNamespace(meals=meals),
            documents,
            context["current"]["members"],
            require_translation=require_translation,
            food_restrictions=food_restrictions,
        )
        if meals
        else []
    )
    for meal in checked:
        for dish in meal["dishes"]:
            extra = preserved_media.get((meal["meal_type"], dish["file_id"]))
            if extra:
                dish.update(extra)
    selection = context["selection"].model_dump(mode="json") | {"plan_date": entry["day"]["plan_date"]}
    if entry.get("roster_preserved_meals"):
        preserved = [m for m in entry["meals"] if m["meal_type"] in entry["roster_preserved_meals"]]
        return sorted([*checked, *preserved], key=lambda m: ("breakfast", "lunch", "dinner").index(m["meal_type"]))
    all_dishes = [d for m in checked for d in m["dishes"]]
    day_profiles = {
        **(context.get("profiles") or {}),
        **catalog_profiles_for_documents(all_dishes),
    }
    member_rules = summarize_member_dietary_rules(
        context["current"]["members"], seed=f"{selection['family_id']}:{selection['plan_date']}"
    )
    validate_reference_meal_composition(
        checked,
        selection,
        profiles=day_profiles or None,
        member_rules=member_rules if day_profiles else None,
    )
    return checked


async def verified_reference_document(session, context, dish):
    """回读原谱并比对选菜时的完整来源，缓存仅用于本次验证。"""
    key = dish["file_id"], dish["chunk_id"]
    documents = context["verified_documents"]
    if key not in documents:
        documents[key] = await recipe_document(session, *key)
    document = documents[key]
    if reference_restriction_conflict(document["content"], context["current"].get("memory_restrictions", [])):
        raise HealthVisionError("reference_restriction_conflict", "计划菜谱不符合当前记忆限制", 422)
    if any(
        document.get(field) != dish["source"].get(field)
        for field in ("file_id", "chunk_id", "kb_id", "filename", "file_hash", "chunks_hash")
    ):
        raise HealthVisionError("source_invalidated", "计划菜谱来源已变化，请重新准备", 410)
    return document


def reference_procurement(meals, catalog, restrictions=(), *, product_index=None, members=None, food_restrictions=()):
    """保留每道菜的原谱食材；以明确克重和单食材包装计算部分小计，并按实际食用者核对限制。"""
    index = product_index if product_index is not None else ReferenceProductIndex(catalog["items"])
    rows, groups = [], {}
    global_restrictions = [r for r in (food_restrictions or ()) if r.get("member_id") is None]
    for meal in meals:
        meal_dishes = meal["dishes"]
        for dish in meal_dishes:
            dish_eaters, dish_rules = (
                dish_eaters_and_rules(meal_dishes, dish, members, food_restrictions)
                if members is not None
                else (None, list(food_restrictions or ()))
            )
            for line in dish["ingredients"]:
                food = ingredient_food_for_products(line, catalog["items"], index=index)
                row = {
                    "ingredient": line,
                    "recipe_name": dish["name"],
                    "meal_type": meal["meal_type"],
                    "file_id": dish["file_id"],
                    "food": food,
                    **({"day_no": meal["day_no"]} if "day_no" in meal else {}),
                }
                rows.append(row)
                if food == "水" or optional_reference_ingredient(line):
                    row.update(
                        status="self_prepare", detail="烹饪用水，自行准备" if food == "水" else "原谱可选食材，自行决定"
                    )
                    continue
                group = groups.setdefault(
                    food or line,
                    {
                        "food": food,
                        "rows": [],
                        "grams": Decimal(0),
                        "known": True,
                        "eaters": [],
                        "rules": list(global_restrictions),
                    },
                )
                group["rows"].append(row)
                if dish_eaters is not None:
                    seen_eater_ids = {m.get("id") for m in group["eaters"]}
                    for m in dish_eaters:
                        if m.get("id") not in seen_eater_ids:
                            group["eaters"].append(m)
                            seen_eater_ids.add(m.get("id"))
                for r in dish_rules:
                    if r not in group["rules"]:
                        group["rules"].append(r)
                grams = explicit_grams(line)
                group["known"] &= grams is not None
                group["grams"] += grams or Decimal(0)
    matched, gaps = [], []
    for group in groups.values():
        group_restrictions = (
            reference_member_restrictions(group["eaters"], group["rules"]) if members is not None else restrictions
        )
        item, reason, detail = price_ingredient_group(
            group, index, catalog, group_restrictions, food_restrictions=group["rules"]
        )
        if item:
            matched.append(item)
        for row in group["rows"]:
            row.update(
                status="matched" if item else "unpriced",
                detail=detail,
                reason=reason,
                sku_id=item["sku_id"] if item else None,
            )
            if not item:
                gaps.append({**row, "purchase_mode": "self_prepare_or_confirm", "price_cent": None})
    return {
        "status": "partial" if gaps else "matched" if matched else "self_prepare",
        "catalog_status": catalog.get("status", "available"),
        "catalog_version": catalog.get("version"),
        "catalog_error_code": catalog.get("error_code"),
        "ingredients": rows,
        "matched_items": matched,
        "purchase_gaps": gaps,
        "pricing": {
            "matched_subtotal_cent": sum(item["subtotal_cent"] for item in matched) if matched else None,
            "unpriced_ingredients": gaps,
            "status": "partial" if matched and gaps else "matched_only" if matched else "unavailable",
            "complete_estimate": False,
            "notice": PRICE_NOTICE,
        },
    }


def summarize_reference_prices(entries, *, catalog=None, member_count=0, restrictions=(), include_gaps=True):
    """有商品快照时合并整期包装；旧小计保持部分金额，不冒充完整报价。"""
    if catalog is not None:
        meals = [{**meal, "day_no": entry["day"]["day_no"]} for entry in entries for meal in entry["meals"]]
        procurement = reference_procurement(meals, catalog, restrictions)
        return reference_price_summary(procurement, len(entries), member_count, include_gaps=include_gaps)
    values = [entry["procurement"]["pricing"]["matched_subtotal_cent"] for entry in entries]
    gaps = [
        dict(gap, day_no=entry["day"]["day_no"]) for entry in entries for gap in entry["procurement"]["purchase_gaps"]
    ]
    known = [value for value in values if value is not None]
    return {
        "matched_subtotal_cent": sum(known) if known else None,
        "total_cent": None,
        "per_person_day_cent": None,
        "day_count": len(entries),
        "member_count": member_count,
        **({"unpriced_ingredients": gaps} if include_gaps else {"unpriced_ingredient_count": len(gaps)}),
        "status": "partial" if known and gaps else "matched_only" if known else "unavailable",
        "complete_estimate": False,
        "notice": PRICE_NOTICE,
    }


def reference_price_summary(procurement, day_count, member_count, *, include_gaps=True):
    """先取合并采购总额，再按天数及绑定人数折算，展示时才舍入到分。"""
    gaps = procurement["purchase_gaps"]
    subtotal = procurement["pricing"]["matched_subtotal_cent"]
    total = subtotal if not gaps else None
    average = (
        int((Decimal(total) / (day_count * member_count)).quantize(Decimal(1), rounding=ROUND_HALF_UP))
        if total is not None and day_count > 0 and member_count > 0
        else None
    )
    result = {
        **procurement["pricing"],
        "total_cent": total,
        "per_person_day_cent": average,
        "day_count": day_count,
        "member_count": member_count,
    }
    if not include_gaps:
        result.pop("unpriced_ingredients", None)
        result["unpriced_ingredient_count"] = len(gaps)
    return result


def recipe_cost_evidence(ingredients, catalog, *, product_index=None):
    """只有必需食材均有原谱克重及可靠单价时才提供费用排序依据。"""
    procurement = reference_procurement(
        [
            {
                "meal_type": "lunch",
                "dishes": [
                    {"name": "候选", "file_id": "candidate", "ingredients": ingredients},
                ],
            }
        ],
        catalog,
        product_index=product_index,
    )
    if procurement["purchase_gaps"]:
        return None
    # 按食材净用量成本排序，避免用更贵包装制造品质档。
    items = procurement["matched_items"]
    return sum(Decimal(item["ingredient_cost_cent"]) for item in items) if items else None


_RANKING_PANTRY_FOODS = frozenset(
    {
        "水",
        "盐",
        "橄榄油",
        "糖",
        "姜",
        "大蒜",
        "黑胡椒",
    }
)
_RANKING_SEASONING_RE = re.compile(
    r"(?:^|[\s、,，/（(])(?:"
    r"清水|温水|开水|热水|冷水|凉白开|饮用水|高汤|骨汤|鸡汤|冰块|"
    r"食?盐|海盐|食用油|植物油|花生油|菜籽油|玉米油|调和油|色拉油|橄榄油|香油|芝麻油|麻油|花椒油|辣椒油|猪油|黄油|"
    r"小?葱|大葱|葱花|葱段|葱白|葱姜|老?姜|生姜|姜片|姜丝|姜末|大?蒜|蒜末|蒜片|蒜瓣|蒜蓉|"
    r"料酒|黄酒|米酒|生抽|老抽|酱油|味极鲜|蒸鱼豉油|蚝油|陈醋|香醋|米醋|白醋|黑醋|醋|"
    r"白砂?糖|绵白糖|冰糖|红糖|砂糖|代糖|蜂蜜|"
    r"黑?胡椒|白胡椒|胡椒粉|花椒|麻椒|八角|大料|桂皮|香叶|草果|小茴香|干辣椒|小米辣|朝天椒|辣椒粉|辣椒面|"
    r"五香粉|十三香|孜然|咖喱粉|淀粉|生粉|玉米淀粉|土豆淀粉|红薯淀粉|水淀粉|"
    r"酵母|干酵母|泡打粉|小苏打|碱面|食用碱|味精|鸡精|鸡粉|松鲜鲜|"
    r"豆瓣酱|郫县豆瓣|甜面酱|黄豆酱|豆豉|芝麻酱|花生酱|番茄酱|沙拉酱|腐乳|南乳|沙茶酱|柱侯酱|海鲜酱|"
    r"白芝麻|黑芝麻|熟芝麻|枸杞|香菜|芫荽|薄荷|迷迭香|百里香|罗勒|柠檬汁"
    r")(?=$|[\s、,，/）)0-9一二两三四五六七八九十半少适])",
    re.I,
)
_RANKING_RANGE_GRAMS_RE = re.compile(
    r"(?P<lo>\d+(?:\.\d+)?)\s*[-–~至到]\s*(?P<hi>\d+(?:\.\d+)?)\s*(?P<unit>公斤|千克|公克|克|kg\b|g\b)",
    re.I,
)
_RANKING_ML_RE = re.compile(
    r"(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>升|毫升|ml\b|l\b)",
    re.I,
)
_RANKING_COUNT_RE = re.compile(
    r"(?P<value>\d+(?:\.\d+)?|[半一二两三四五六七八九十])\s*(?P<unit>个|枚|只|根|条|块|盒|把|棵|颗|朵|片|碗|杯|勺|汤匙|茶匙|斤)",
)
_CN_NUM = {"半": Decimal("0.5"), "一": Decimal(1), "二": Decimal(2), "两": Decimal(2), "三": Decimal(3), "四": Decimal(4), "五": Decimal(5), "六": Decimal(6), "七": Decimal(7), "八": Decimal(8), "九": Decimal(9), "十": Decimal(10)}
_SKU_WEIGHT_RE = re.compile(r"(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>公斤|千克|公克|克|kg\b|g\b|斤|毫升|升|ml\b|l\b)", re.I)


def _is_ranking_seasoning(line: str, food: str | None) -> bool:
    """排菜成本估算阶段跳过水与基础调味辅料，不让缺盐/缺酵母把整道菜归零。"""
    if optional_reference_ingredient(line):
        return True
    if food in _RANKING_PANTRY_FOODS:
        return True
    stripped = line.strip()
    if not stripped:
        return True
    return bool(_RANKING_SEASONING_RE.search(stripped))


def _estimated_grams_for_ranking(line: str, food: str | None) -> Decimal | None:
    """仅用于内部三档排序的宽松克重换算，绝不用于真实结账报价。"""
    exact = explicit_grams(line)
    if exact is not None:
        return exact
    rng = _RANKING_RANGE_GRAMS_RE.search(line)
    if rng:
        lo, hi = Decimal(rng.group("lo")), Decimal(rng.group("hi"))
        scale = Decimal(1000) if rng.group("unit").lower() in {"kg", "公斤", "千克"} else Decimal(1)
        mid = (lo + hi) / Decimal(2) * scale
        return mid if mid > 0 else None
    ml_match = _RANKING_ML_RE.search(line)
    if ml_match:
        val = Decimal(ml_match.group("value"))
        scale = Decimal(1000) if ml_match.group("unit").lower() in {"l", "升"} else Decimal(1)
        return val * scale if val > 0 else None
    cnt_match = _RANKING_COUNT_RE.search(line)
    if cnt_match:
        raw_val = cnt_match.group("value")
        val = _CN_NUM[raw_val] if raw_val in _CN_NUM else Decimal(raw_val)
        unit = cnt_match.group("unit")
        if val <= 0:
            return None
        if unit == "斤":
            return val * Decimal(500)
        joined = f"{food or ''} {line}"
        if unit in {"个", "枚", "只"}:
            if re.search(r"蛋", joined):
                return val * Decimal(50)
            if re.search(r"虾", joined):
                return val * Decimal(20)
            if re.search(r"鸡腿|鸭腿", joined):
                return val * Decimal(150)
            if re.search(r"鸡翅|翅中|翅根", joined):
                return val * Decimal(45)
            if re.search(r"番茄|西红柿|土豆|红薯|洋葱|青椒|彩椒|苹果|香蕉|梨|桃", joined):
                return val * Decimal(150)
            return val * Decimal(100)
        if unit in {"根", "条"}:
            if re.search(r"鱼", joined):
                return val * Decimal(450)
            if re.search(r"排骨|肋排", joined):
                return val * Decimal(120)
            return val * Decimal(200)
        if unit in {"块", "盒"}:
            if re.search(r"豆腐", joined):
                return val * Decimal(250)
            return val * Decimal(100)
        if unit in {"把", "棵", "颗", "朵"}:
            return val * Decimal(150)
        if unit == "片":
            return val * Decimal(30)
        if unit == "碗":
            return val * Decimal(150)
        if unit == "杯":
            return val * Decimal(200)
        if unit in {"勺", "汤匙"}:
            return val * Decimal(15)
        if unit == "茶匙":
            return val * Decimal(5)
    if re.search(r"适量|少许|若干", line):
        return Decimal(100)
    return None


def _sku_net_grams_for_ranking(sku: dict) -> Decimal | None:
    """提取在售 SKU 净重用于估算单位克价（优先结构化映射，其次规格文本）。"""
    mappings = sku.get("ingredients") or []
    if len(mappings) == 1:
        mapping = mappings[0]
        try:
            net_val = mapping.get("net_value")
            if net_val is not None:
                net = (
                    Decimal(str(net_val))
                    * Decimal(str(mapping.get("convert_ratio", 1)))
                    * (Decimal(1) - Decimal(str(mapping.get("loss_rate", 0))))
                )
                unit = str(mapping.get("net_unit") or "g").lower()
                if unit in {"kg", "公斤", "千克", "l", "升"}:
                    net *= Decimal(1000)
                if net > 0:
                    return net
        except (InvalidOperation, ValueError, TypeError):
            pass
    for field in ("net_content_value",):
        if sku.get(field) is not None:
            try:
                val = Decimal(str(sku[field]))
                unit = str(sku.get("net_content_unit") or "g").lower()
                if unit in {"kg", "公斤", "千克", "l", "升"}:
                    val *= Decimal(1000)
                if val > 0:
                    return val
            except (InvalidOperation, ValueError, TypeError):
                pass
    spec_text = " ".join(
        str(sku.get(k) or "") for k in ("net_content", "sku_name", "product_name")
    )
    match = _SKU_WEIGHT_RE.search(spec_text)
    if match:
        val = Decimal(match.group("value"))
        unit = match.group("unit").lower()
        if unit in {"kg", "公斤", "千克", "l", "升"}:
            val *= Decimal(1000)
        elif unit == "斤":
            val *= Decimal(500)
        if val > 0:
            return val
    return None


def recipe_ranking_cost_estimate(ingredients, catalog, *, product_index=None) -> dict:
    """仅用于内部三档排菜排序的主食材估算成本（跳过水与基础调味料，按已匹配主料单位克价求和）。

    严格与面向用户的 reference_procurement() 结账报价分离，绝不作为真实商品报价展示。
    """
    items = (catalog or {}).get("items") or []
    index = product_index if product_index is not None else ReferenceProductIndex(items)
    total_main = 0
    matched_main = 0
    matched_cost = Decimal(0)
    matched_foods: list[str] = []

    for line in ingredients or ():
        food = ingredient_food_for_products(line, items, index=index)
        if food is None:
            cleaned_line = re.sub(r"[（(][^）)]{0,24}[）)]", "", line).strip()
            if cleaned_line and cleaned_line != line:
                food = ingredient_food_for_products(cleaned_line, items, index=index)
        if _is_ranking_seasoning(line, food):
            continue
        total_main += 1
        if not food or not items:
            continue
        est_grams = _estimated_grams_for_ranking(line, food)
        if est_grams is None or est_grams <= 0:
            continue
        products = index.by_food.get(food, [])
        if not products:
            continue
        best_cost: Decimal | None = None
        for product in products:
            for sku in product.get("skus") or [product]:
                if (
                    sku.get("sale_status", "available") != "available"
                    or type(sku.get("available_quantity")) is not int
                    or sku["available_quantity"] <= 0
                ):
                    continue
                price_cent = sku.get("price_cent")
                if type(price_cent) is not int or price_cent < 0:
                    continue
                net_grams = _sku_net_grams_for_ranking(sku)
                if net_grams is None or net_grams <= 0:
                    continue
                cost = (est_grams / net_grams) * Decimal(price_cent)
                if best_cost is None or cost < best_cost:
                    best_cost = cost
        if best_cost is not None:
            matched_main += 1
            matched_cost += best_cost
            matched_foods.append(food)

    return {
        "matched_cost_cent": matched_cost if matched_main > 0 else None,
        "matched_main_count": matched_main,
        "total_main_count": total_main,
        "matched_foods": tuple(matched_foods),
    }


def explicit_grams(line):
    """仅接受原谱明确的单个克/千克用量，不猜测杯、个、适量或范围。"""
    amounts = re.findall(
        r"(?<![\d./\-–~至])(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>公斤|千克|公克|克|kg\b|g\b)", line, re.I
    )
    if len(amounts) != 1 or re.search(r"\d\s*[-–~至/,，]\s*\d|[½¼¾⅓⅔]", line):
        return None
    value, unit = amounts[0]
    grams = Decimal(value) * (1000 if unit.lower() in {"kg", "公斤", "千克"} else 1)
    return grams if grams > 0 else None


def price_ingredient_group(group, index, catalog, restrictions, *, food_restrictions=()):
    """采购事实不足时返回缺口，不让附加匹配影响菜单。"""

    def gap(reason, detail):
        """统一待确认文案。"""
        return None, reason, detail + "；可自行准备或待确认"

    if catalog.get("status") == "unavailable":
        return gap("catalog_unavailable", "商品目录暂不可用")
    food = group["food"]
    if not food:
        return gap("mapping_missing", "食材身份或采购映射尚未核对")
    products = index.by_food.get(food, [])
    if not products:
        return gap("no_match", "尚未匹配商品")
    if not group["known"]:
        return gap("quantity_unconfirmed", "原谱缺少可换算的明确克重，尚不能核算家庭采购量")
    skus = [sku for product in products for sku in (product.get("skus") or [product])]
    eligible, reasons = [], set()
    for sku in skus:
        if (
            sku.get("sale_status") != "available"
            or type(sku.get("available_quantity")) is not int
            or sku["available_quantity"] <= 0
        ):
            reasons.add("stock_unconfirmed")
            continue
        if type(sku.get("price_cent")) is not int or sku["price_cent"] < 0:
            reasons.add("price_missing")
            continue
        mappings = sku.get("ingredients") or []
        codes = {mapping.get("ingredient_code") for mapping in mappings}
        # 复合包装不按单一食材重复计价，继续保留待确认。
        if len(mappings) != 1 or len(codes) != 1 or None in codes or product_foods(sku) != {food}:
            reasons.add("mapping_missing")
            continue
        requirements = [{"ingredient_code": next(iter(codes)), "required_value": str(group["grams"])}]
        if not sku_matches_plan(sku, requirements):
            reasons.add("specification_unconfirmed")
            continue
        if coded_sku_issue(sku, food_restrictions) or reference_restriction_conflict(
            reference_product_composition(sku), restrictions
        ):
            reasons.add("product_restriction_conflict")
            continue
        mapping = mappings[0]
        try:
            net = (
                Decimal(str(mapping["net_value"]))
                * Decimal(str(mapping.get("convert_ratio", 1)))
                * (1 - Decimal(str(mapping.get("loss_rate", 0))))
            )
            quantity = int((group["grams"] / net).to_integral_value(rounding=ROUND_CEILING))
        except (InvalidOperation, ValueError, ZeroDivisionError):
            reasons.add("specification_unconfirmed")
            continue
        if quantity > sku["available_quantity"]:
            reasons.add("stock_unconfirmed")
            continue
        eligible.append(
            {
                "food": food,
                "sku_id": str(sku["sku_id"]),
                "product_name": sku.get("product_name"),
                "specification": sku.get("sku_name"),
                "quantity": quantity,
                "price_cent": sku["price_cent"],
                "subtotal_cent": quantity * sku["price_cent"],
                "required_grams": str(group["grams"]),
                "ingredient_cost_cent": str(group["grams"] / net * sku["price_cent"]),
                "ingredient_refs": [row["ingredient"] for row in group["rows"]],
            }
        )
    if eligible:
        return (
            min(eligible, key=lambda item: (item["subtotal_cent"], item["sku_id"])),
            None,
            "按原谱明确克重核算包装，家庭份量待确认",
        )
    reason = next(
        (
            reason
            for reason in (
                "price_missing",
                "specification_unconfirmed",
                "mapping_missing",
                "stock_unconfirmed",
                "product_restriction_conflict",
            )
            if reason in reasons
        ),
        "needs_confirmation",
    )
    return gap(
        reason,
        {
            "price_missing": "缺少商品价格",
            "specification_unconfirmed": "包装净重或食材换算资料待确认",
            "mapping_missing": "采购映射不足或为复合包装",
            "stock_unconfirmed": "库存不足或尚未确认",
            "product_restriction_conflict": "候选商品含明确限制成分",
        }.get(reason, "采购资料待确认"),
    )
