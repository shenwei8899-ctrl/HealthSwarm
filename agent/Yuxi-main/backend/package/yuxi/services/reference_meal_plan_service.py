"""以当前授权档案、知识原文和同 Run 回执保存日常参考餐单。"""

import hashlib
import json
import re
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select

from yuxi.repositories.family_repository import FamilyRepository
from yuxi.repositories.health_vision_repository import HealthVisionRepository
from yuxi.repositories.tool_message_audit_repository import ToolMessageAuditRepository
from yuxi.services.daily_commerce_service import commerce_request, current_catalog, group_catalog_products
from yuxi.services.family_service import FamilyService, authorized_fields
from yuxi.services.health_family_kb_service import configured_health_kb_ids
from yuxi.services.health_meal_plan_service import require_planner_run
from yuxi.services.health_nutrition_service import input_fingerprint
from yuxi.services.health_vision_service import health_vision_service
from yuxi.services.health_vision_types import HealthVisionError, NUTRIENTS
from yuxi.services.miniapp_profile_types import require_complete_planning_profiles
from yuxi.services.reference_serving import ReferenceServingError, checked_member_servings, normalize_reference_serving
from yuxi.services.reference_cooking_water import cooking_water
from yuxi.services.reference_catalog_recipe import (
    CATALOG_PREFIX,
    CATALOG_SOURCE,
    catalog_recipe_text,
    freeze_catalog_cover,
    read_catalog_document,
)
from yuxi.services.reference_food_restrictions import (
    coded_recipe_issue,
    coded_sku_issue,
    resolve_reference_food_restrictions,
    text_restriction_conflict,
)
from yuxi.services.reference_recipe_matching import (
    ingredient_food_for_products,
    optional_reference_ingredient,
    parse_reference_recipe,
    product_foods,
)
from yuxi.services.reference_meal_composition import (
    BATCH_REFERENCE_MEAL_POLICY_VERSIONS,
    FOOD_GROUP_MEAL_POLICY_VERSION,
    REFERENCE_MEAL_POLICY_VERSION,
    meal_age_band,
    recipe_food_groups,
    reference_meal_targets,
    validate_reference_dish,
    validate_reference_meal_composition,
)
from yuxi.services.reference_meal_plan_types import (
    REFERENCE_CATALOG_CHAIN_VERSION,
    REFERENCE_TOOLS,
    ReferencePlanDraft,
    ReferenceSelection,
)
from yuxi.services.recipe_translation_service import checked_chinese_display, save_chinese_display
from yuxi.storage.postgres.manager import pg_manager
from yuxi.storage.postgres.models_health import HealthInitialPlanPreview
from yuxi.storage.postgres.models_knowledge import KnowledgeChunk, KnowledgeFile


class ReferencePlanSourceChanged(HealthVisionError):
    """当前授权已核对，仅旧资料或菜谱版本需要重新生成。"""

    def __init__(self, message, selection):
        super().__init__("source_invalidated", message, 410)
        self.selection = selection


def reference_binding(binding):
    """模式只来自服务端绑定，不从模型输出推断。"""
    fixed = getattr(binding, "initial_planner_selection", None)
    selection = fixed.get("selection") if isinstance(fixed, dict) else None
    return isinstance(selection, dict) and selection.get("mode") == "reference"


async def reference_context_in_session(
    session, uid, anchor, selection, *, include_age_bands=True, use_catalog=False, lock_family=None
):
    """核对每位成员的当前资料、字段范围及独立配餐用途同意。"""
    selected = ReferenceSelection.model_validate(selection)
    family, _ = await FamilyService(session, uid).context(str(selected.family_id), lock=lock_family)
    health, repo = HealthVisionRepository(session), FamilyRepository(session)
    config = await health_vision_service.configuration(session)
    model = config["meal_plan"]
    if not model["available"]:
        raise HealthVisionError("consultation_unavailable", "参考餐单的配餐处理配置尚未就绪", 503)
    processing = {"model": model["model"], "processor": model["processor"], "policy_version": config["policy_version"]}
    members, sources, age_bands = [], {}, {}
    authorized = []
    for mid in map(str, selected.participant_ids):
        member = await repo.member(family.id, mid)
        hid = await repo.linked_health_member(family.id, mid)
        if member is None or not member.is_active or hid is None:
            raise HealthVisionError("reference_member_unavailable", "所选成员尚未完成资料关联与授权", 409)
        allowed_fields = authorized_fields(family, member, uid, family_sharing=True)
        if not {"sex", "birth_date", "height_cm", "activity_level", "dietary_details"} <= allowed_fields:
            raise HealthVisionError("not_authorized", "所选成员的饮食资料尚未授权", 403)
        for scope in ("ai_use", "profile_view", "diet_edit"):
            await health.authorize(hid, uid, scope)
        authorized.append((mid, member, hid))
    if str(anchor) not in {hid for _, _, hid in authorized}:
        raise HealthVisionError("reference_member_required", "入口成员必须包含在所选就餐者中", 422)
    require_complete_planning_profiles([member for _, member, _ in authorized], family=family, uid=uid)
    for mid, member, hid in authorized:
        allowed_fields = authorized_fields(family, member, uid, family_sharing=True)
        await health.require_consent(hid, uid, "meal_plan", processing)
        p = member.profile or {}
        sources[mid] = {"health_member_id": hid, "version": member.version, "profile_hash": input_fingerprint(p)}
        age_band = (
            meal_age_band(p.get("birth_date"), selected.plan_date.isoformat())
            if "birth_date" in allowed_fields
            else None
        )
        if include_age_bands and age_band is not None:
            age_bands[mid] = age_band
        dietary = p.get("dietary_details") or {}
        conditions = (
            [str(c).strip() for c in (dietary.get("conditions") or []) if str(c).strip()]
            if dietary.get("healthStatus") in {"set", None}
            else []
        )
        other_cond = str(dietary.get("otherCondition") or "").strip()
        if other_cond and other_cond not in conditions and dietary.get("healthStatus") == "set":
            conditions.append(other_cond)
        goals = [str(g).strip() for g in (dietary.get("goals") or []) if str(g).strip()]
        members.append(
            {
                "id": mid,
                "name": member.name,
                "relation": member.relationship,
                "age_band": age_band,
                "conditions": conditions,
                "goals": goals,
                "dietary": dietary,
                "stage_goals": goals if p.get("diet_stage_managed") else [],
                "allergens": dietary.get("allergies"),
                "avoidances": dietary.get("avoidances"),
                "intolerances": dietary.get("intolerances"),
                "doctor_instructions": dietary.get("clinicianGuidance"),
            }
        )
    return {
        "selection": selected.model_dump(mode="json", exclude_none=True),
        "members": members,
        **({"member_age_bands": age_bands} if include_age_bands else {}),
        "sources": {
            "family_id": family.id,
            "family_version": family.version,
            "members": sources,
            **(
                {"recipe_source": CATALOG_SOURCE}
                if use_catalog
                else {"recipe_kb_ids": list(configured_health_kb_ids("health-meal-planner"))}
            ),
        },
    }


async def bound_reference_context(
    session, uid, binding, *, include_age_bands=True, history_view=False, lock_family=None
):
    """资料变化后使旧线程失效，不能继续沿用旧成员快照。"""
    if not reference_binding(binding):
        raise HealthVisionError("reference_mode_required", "当前线程不是日常参考餐单模式", 409)
    fixed = binding.initial_planner_selection
    result = await reference_context_in_session(
        session,
        uid,
        binding.member_id,
        fixed["selection"],
        include_age_bands=include_age_bands,
        use_catalog=fixed.get("use_catalog", False),
        lock_family=lock_family,
    )
    if not history_view and input_fingerprint(result["sources"]) != fixed["source_hash"]:
        raise ReferencePlanSourceChanged("成员资料或知识库绑定已更新，请重新生成参考餐单", result["selection"])
    return result


def product_facts(sku, *, include_description=False):
    """商品身份和包装变化使选择失效，价格与库存继续实时回读。"""
    facts = {
        k: sku.get(k)
        for k in (
            "sku_id",
            "product_id",
            "product_name",
            "sku_name",
            "net_content",
            "ingredients",
            "allergen_codes",
            "data_completeness",
            "data_issues",
        )
    }
    if include_description:
        facts["product_description_hash"] = hashlib.sha256((sku.get("product_description") or "").encode()).hexdigest()
    return facts


def reference_product(sku, quantity=1, *, description_limit=4000):
    """只返回商城事实，配料不完整保持明确提示。"""
    return {
        **product_facts(sku),
        "category_code": sku.get("category_code"),
        "product_description": (sku.get("product_description") or "")[:description_limit],
        "description_truncated": len(sku.get("product_description") or "") > description_limit,
        "quantity": quantity,
        "price_cent": sku.get("price_cent"),
        "image_url": sku.get("image_url", ""),
        "available_quantity": sku.get("available_quantity"),
        "facts_version": 2,
        "facts_hash": input_fingerprint(product_facts(sku, include_description=True)),
        "composition_notice": "商品配料及过敏原资料未完成核对，请结合包装信息确认。"
        if not sku.get("ingredients") or sku.get("data_completeness") != "complete"
        else "商品资料未作个人过敏适用性或专业营养审核，请核对包装信息。",
    }


def reference_product_group(product, ingredient_refs=()):
    """保存商品身份与全部规格；规格实时状态不决定餐单是否有效。"""
    skus = product.get("skus") or []
    lead = skus[0] if skus else product
    description = product.get("product_description") or lead.get("product_description") or ""
    return {
        "product_id": str(product.get("product_id") or lead.get("product_id") or ""),
        "product_name": product.get("product_name") or lead.get("product_name"),
        "category_code": product.get("category_code") or lead.get("category_code"),
        "image_url": product.get("image_url") or lead.get("image_url", ""),
        "product_description": description,
        "ingredients": product.get("ingredients") or lead.get("ingredients") or [],
        "allergen_codes": product.get("allergen_codes") or lead.get("allergen_codes") or [],
        "data_completeness": product.get("data_completeness") or lead.get("data_completeness"),
        "data_issues": product.get("data_issues") or lead.get("data_issues") or [],
        "ingredient_refs": list(ingredient_refs),
        "skus": [
            {
                key: sku.get(key)
                for key in (
                    "sku_id",
                    "sku_name",
                    "net_content",
                    "net_content_value",
                    "net_content_unit",
                    "price_cent",
                    "available_quantity",
                    "sale_status",
                    "image_url",
                )
            }
            for sku in skus
        ],
        "composition_notice": "商品资料未作个人过敏适用性或专业营养审核，请核对包装信息。",
    }


async def get_reference_context(context):
    """向 Agent 提供授权就餐范围与商城有货分类，不展开商品。"""
    async with pg_manager.get_async_session_context() as session:
        run, binding = await require_planner_run(session, context)
        policy_version = binding.initial_planner_selection.get("meal_policy_version")
        modern = policy_version in BATCH_REFERENCE_MEAL_POLICY_VERSIONS
        current = await bound_reference_context(session, context.uid, binding, include_age_bands=True)
        from yuxi.services.health_memory_context_service import memory_restrictions_for_plan

        memory_restrictions = await memory_restrictions_for_plan(session, run, binding, current)
    food_restrictions = await resolve_reference_food_restrictions(current["members"])
    unverified = unverified_reference_restrictions(
        reference_member_restrictions(current["members"], food_restrictions) + memory_restrictions
    )
    categories = None if modern or unverified else await reference_catalog_categories()
    guidance = {}
    if current["sources"].get("recipe_source") == CATALOG_SOURCE and not unverified:
        from yuxi.services.health_family_kb_service import reference_health_guidance

        guidance = await reference_health_guidance(current["members"])
        if guidance:
            from yuxi.services.health_family_kb_service import validate_reference_health_guidance

            async with pg_manager.get_async_session_context() as session:
                _, binding = await require_planner_run(session, context)
                fresh = await bound_reference_context(session, context.uid, binding)
                await validate_reference_health_guidance(session, fresh["members"], guidance)
    current_plan = None
    if current["selection"].get("daily_base_version") is not None:
        from datetime import date
        from yuxi.services.daily_meal_plan_service import read_current_plan

        current_plan = await read_current_plan(
            context.uid, current["selection"]["family_id"], date.fromisoformat(current["selection"]["plan_date"])
        )
        if current_plan["version"] != current["selection"]["daily_base_version"]:
            raise HealthVisionError("daily_plan_version_changed", "今日计划已有更新，请重新读取后调整", 409)
    meal_targets_payload = None
    if modern:
        from yuxi.services.reference_meal_profile_engine import describe_table_skeleton

        raw_targets = reference_meal_targets(current["selection"], policy_version=policy_version)
        meal_targets_payload = {
            meal_type: {
                **target,
                "table_skeleton": describe_table_skeleton(meal_type, target["shared_min"]),
            }
            for meal_type, target in raw_targets.items()
        }
    result = {
        "scope": "daily_reference",
        **current,
        "current_daily_plan": current_plan,
        **({"health_guidance": guidance} if guidance else {}),
        **(
            {
                "diner_count": len(current["members"]),
                "meal_targets": meal_targets_payload,
            }
            if modern
            else {}
        ),
        "restriction_verification": {
            "status": "needs_verification" if unverified else "supported_terms",
            "unverified_restrictions": unverified,
            "notice": "按当前目录能识别的食材与原文逐项核对。未识别限制或成分资料不足仍须核实。",
            **({"food_codes_hash": input_fingerprint(food_restrictions)} if food_restrictions else {}),
        },
        **({"categories": categories["items"], "catalog_version": categories["catalog_version"]} if categories else {}),
        "commerce_notice": None,
        "boundary": "日常烹饪参考，未作专业审核；未核算营养和个人达标结论。",
    }
    if unverified and not memory_restrictions:
        from yuxi.services.restricted_cooking_reference_service import restricted_cooking_catalog

        candidates = restricted_cooking_catalog(current)
        if candidates["items"]:
            result["cooking_reference_candidates"] = candidates
    return result


async def reference_catalog_categories():
    """仅在需要商城分类时取得可查分类。"""
    categories = await commerce_request("GET", "/api/v1/integration/ai/catalog/categories")
    if not isinstance(categories.get("items"), list) or not isinstance(categories.get("catalog_version"), str):
        raise HealthVisionError("catalog_invalid", "商城分类暂时无法核对", 503)
    if not categories["items"]:
        raise HealthVisionError("catalog_empty", "商城暂无可核对的在售食材分类", 503)
    if any(
        not isinstance(row, dict)
        or not isinstance(row.get("category_code"), str)
        or not row["category_code"]
        or not isinstance(row.get("name"), str)
        or not isinstance(row.get("product_count"), int)
        or row["product_count"] < 1
        for row in categories["items"]
    ):
        raise HealthVisionError("catalog_invalid", "商城分类暂时无法核对", 503)
    return categories


async def find_reference_products(context, category_codes=None):
    """按本 Run 已读分类查商品；商品负责匹配，规格只作为可选项返回。"""
    async with pg_manager.get_async_session_context() as session:
        run, binding = await require_planner_run(session, context)
        current = await bound_reference_context(session, context.uid, binding)
        receipts = await tool_payloads(session, run, "get_reference_plan_context")
        if not receipts:
            raise HealthVisionError("reference_receipt_invalid", "请先读取当前成员和商城分类", 409)
        categories = receipts[-1].get("categories")
        modern = binding.initial_planner_selection.get("meal_policy_version") in BATCH_REFERENCE_MEAL_POLICY_VERSIONS
        if categories is None and modern:
            categories = (await reference_catalog_categories())["items"]
        available = {row["category_code"] for row in categories or []}
        if category_codes is None:
            category_codes = [
                row["category_code"]
                for row in sorted(
                    categories or [],
                    key=lambda row: (
                        not bool(re.search(r"肉|禽|蛋|蔬|菌|粮|谷|米|面|水产|鱼", row.get("name", ""))),
                        -row.get("product_count", 0),
                        row["category_code"],
                    ),
                )[:4]
            ]
        if (
            not isinstance(category_codes, list)
            or not 1 <= len(category_codes) <= 4
            or any(not isinstance(code, str) for code in category_codes)
            or len(set(category_codes)) != len(category_codes)
            or any(code not in available for code in category_codes)
        ):
            raise HealthVisionError("catalog_category_invalid", "只能查询本轮商城实际有货的分类", 422)
    food_restrictions = await resolve_reference_food_restrictions(current["members"])
    catalog = await current_catalog(category_codes=category_codes)
    eligible = eligible_reference_skus(catalog["items"], food_restrictions)
    product_catalog = {"items": group_catalog_products(eligible)}
    items = [
        reference_product(s, description_limit=320) for s in eligible if s.get("sale_status") == "available"
    ]
    for item in items:
        item.pop("image_url", None)
    shared_issues = items[0]["data_issues"] if len(items) > 1 else None
    if shared_issues and all(item["data_issues"] == shared_issues for item in items):
        for item in items:
            del item["data_issues"]
    else:
        shared_issues = None
    return {
        "category_codes": category_codes,
        "catalog_scope": "当前仅展示主要食材分类；未展示不等于缺货。后续检索和原谱读取会核对全量在售商品。",
        "catalog_version": catalog["version"],
        "catalog": items,
        "products": [
            {
                **reference_product_group(product),
                "skus": [reference_product(sku, description_limit=320) for sku in product.get("skus") or []],
            }
            for product in product_catalog["items"]
        ],
        **({"shared_data_issues": shared_issues} if shared_issues else {}),
    }


async def search_reference_recipes(context, query, *, market_only=False):
    """按用餐意图召回候选；旧调用的全量商城标记不改变匹配流程。"""
    batch = isinstance(query, list)
    queries = query if batch else [query]
    if (
        not 1 <= len(queries) <= 4
        or any(not isinstance(value, str) or not 1 <= len(value.strip()) <= 80 for value in queries)
        or len({value.strip() for value in queries}) != len(queries)
    ):
        raise HealthVisionError("knowledge_query_invalid", "请使用简短菜名或食材关键词", 422)
    from yuxi.services.reference_recipe_index import (
        normalize_reference_query,
        purchasable_reference_recipes,
        purchasable_reference_recipes_batch,
        reference_menu_search,
    )
    from yuxi.services.reference_menu_candidates import MAX_REFERENCE_SEARCHES

    async with pg_manager.get_async_session_context() as session:
        run, binding = await require_planner_run(session, context)
        current = await bound_reference_context(session, context.uid, binding)
        policy_version = binding.initial_planner_selection.get("meal_policy_version")
        modern = policy_version in BATCH_REFERENCE_MEAL_POLICY_VERSIONS
        products = None
        if not modern:
            reads = await tool_payloads(session, run, "find_reference_products")
            if not reads:
                raise HealthVisionError("reference_product_required", "请先按商城分类读取在售商品", 409)
            products = (await current_catalog())["items"]
        from yuxi.repositories.reference_variety_repository import current_reference_menus, reference_history
        from yuxi.services.reference_recipe_variety import (
            variety_context,
            balanced_candidates,
            unique_reference_candidates,
        )

        selection = {key: value for key, value in current["selection"].items() if key != "market_only"}
        history = await reference_history(session, selection, run_id=run.id)
        variety = variety_context(history, selection, current["members"])
        food_restrictions = await resolve_reference_food_restrictions(current["members"])
        variety["restrictions"] = reference_member_restrictions(current["members"], food_restrictions)
        if food_restrictions:
            variety["food_restrictions"] = food_restrictions
        use_catalog = binding.initial_planner_selection.get("use_catalog", False)
        if use_catalog:
            from yuxi.services.health_memory_context_service import memory_restrictions_for_plan

            variety["restrictions"] += await memory_restrictions_for_plan(session, run, binding, current)
        if modern:
            if unverified_reference_restrictions(variety["restrictions"]):
                raise HealthVisionError("reference_restriction_unverified", "当前硬限制尚无法完整核对", 422)
            previous = await tool_payloads(session, run, "search_reference_recipes")
            if len(previous) >= (1 if use_catalog else MAX_REFERENCE_SEARCHES):
                raise HealthVisionError("reference_search_exhausted", "本轮菜谱检索次数已用完", 422)
            searched = {normalize_reference_query(q) for receipt in previous for q in receipt.get("queries", [])}
            fresh = list(dict.fromkeys(normalize_reference_query(q) for q in queries))
            fresh = [q for q in fresh if q not in searched]
            menus = await current_reference_menus(session, selection)
            catalog_options = {}
            if use_catalog:
                catalog_options = {
                    "use_catalog": use_catalog,
                    "products": eligible_reference_skus((await current_catalog())["items"], food_restrictions),
                }
            result = await reference_menu_search(
                session,
                fresh,
                selection,
                history,
                menus,
                context.uid,
                variety,
                previous,
                policy_version=policy_version,
                **catalog_options,
            )
            return {
                "scope": "reference_recipe_search",
                "status": "ok",
                "queries": sorted(searched) + fresh,
                **result,
            }
        excluded_file_ids = set()
        options = {"variety": variety} if variety else {}
        ranked = (
            await purchasable_reference_recipes_batch(
                session, products, queries, excluded_file_ids=excluded_file_ids, **options
            )
            if batch
            else [
                await purchasable_reference_recipes(
                    session, products, queries[0], excluded_file_ids=excluded_file_ids, **options
                )
            ]
        )
        items = unique_reference_candidates(balanced_candidates(ranked, limit=sum(map(len, ranked))))
    return {
        "scope": "reference_recipe_search",
        "status": "ok",
        "items": items,
        **({"queries": queries} if batch else {}),
    }


async def recent_reference_file_ids(session, uid, selection):
    """已授权家庭内跨账号、相邻日期的已保存菜谱来源。"""
    from yuxi.repositories.reference_variety_repository import reference_history
    from yuxi.services.reference_recipe_variety import variety_context

    if not selection.get("family_id") or not selection.get("plan_date"):
        return set()
    policy = variety_context(await reference_history(session, selection), selection)
    return {key.removeprefix("file:") for key in policy["excluded"] if key.startswith("file:")}


async def recipe_document(session, file_id, chunk_id):
    """按稳定来源读取当前完整菜谱，并校验来源完整性。"""
    if file_id.startswith(CATALOG_PREFIX):
        return await read_catalog_document(session, file_id, chunk_id)

    from yuxi.knowledge.utils.kb_utils import parse_minio_url
    from yuxi.storage.minio import StorageError, get_minio_client

    kb_ids = configured_health_kb_ids("health-meal-planner")
    file = await session.scalar(
        select(KnowledgeFile)
        .where(KnowledgeFile.file_id == file_id, KnowledgeFile.kb_id.in_(kb_ids))
        .with_for_update(read=True)
    )
    if (
        file is None
        or file.is_folder
        or file.status != "indexed"
        or not (file.minio_url or file.path)
        or not file.content_hash
    ):
        raise HealthVisionError("reference_source_unavailable", "菜谱原文不可核对", 410)
    chunks = list(
        (
            await session.scalars(
                select(KnowledgeChunk)
                .where(KnowledgeChunk.file_id == file_id, KnowledgeChunk.kb_id == file.kb_id)
                .order_by(KnowledgeChunk.chunk_index, KnowledgeChunk.id)
                .with_for_update(read=True)
            )
        ).all()
    )
    if not chunks or not any(chunk.chunk_id == chunk_id for chunk in chunks):
        raise HealthVisionError("reference_source_unavailable", "检索命中的菜谱分片已移除", 410)
    try:
        bucket, name = parse_minio_url(file.minio_url or file.path)
        raw = await get_minio_client().adownload_file(bucket, name)
        if len(raw) > 65536 or hashlib.sha256(raw).hexdigest() != file.content_hash:
            raise ValueError("source hash mismatch")
        content = raw.decode("utf-8")
    except (ValueError, UnicodeError, OSError, StorageError):
        raise HealthVisionError("reference_source_unavailable", "菜谱完整原文暂时无法核对", 410) from None
    return {
        "scope": "reference_recipe",
        "file_id": file.file_id,
        "kb_id": file.kb_id,
        "chunk_id": chunk_id,
        "filename": file.filename,
        "file_hash": file.content_hash,
        "chunks_hash": input_fingerprint([(chunk.chunk_id, chunk.content) for chunk in chunks]),
        "content": content,
    }


async def tool_payloads(session, run, tool_name):
    """只接受当前 Run 已完成且归属一致的工具审计。"""
    values = []
    for audit in await ToolMessageAuditRepository(session).list_for_run(run.id):
        if (audit.extra_metadata or {}).get("tool_name") != tool_name or audit.execution_status != "completed":
            continue
        if audit.request_id != run.request_id or audit.conversation_id != run.conversation_id:
            raise HealthVisionError("reference_receipt_invalid", "参考资料回执归属不一致", 409)
        payload = json.loads(audit.content)
        if tool_name == "read_reference_recipe" and isinstance(payload, dict) and "items" in payload:
            if not isinstance(payload["items"], list) or any(not isinstance(item, dict) for item in payload["items"]):
                raise HealthVisionError("reference_receipt_invalid", "菜谱原文批量回执格式不正确", 409)
            values.extend(payload["items"])
        else:
            values.append(payload)
    return values


def resolve_reference_search_chunk(hits, file_id, chunk_id):
    """从本轮真实检索回执还原菜谱片段，兼容省略 chunk 的旧编号写法。"""
    chunks = {item["chunk_id"] for hit in hits for item in hit.get("items", []) if item["file_id"] == file_id}
    if chunk_id in chunks:
        return chunk_id
    prefix, separator, index = chunk_id.rpartition("_")
    if separator and prefix == file_id and index.isascii() and index.isdecimal():
        canonical = f"{file_id}_chunk_{index}"
        if canonical in chunks:
            return canonical
    raise HealthVisionError("reference_receipt_invalid", "请先检索当前菜谱资料再打开原文", 409)


async def read_reference_recipe(context, file_id, chunk_id):
    """只打开本 Run 检索过的菜谱，正文中的命令不具有权限。"""
    async with pg_manager.get_async_session_context() as session:
        run, binding = await require_planner_run(session, context)
        current = await bound_reference_context(session, context.uid, binding)
        hits = await tool_payloads(session, run, "search_reference_recipes")
        chunk_id = resolve_reference_search_chunk(hits, file_id, chunk_id)
        document = await recipe_document(session, file_id, chunk_id)
        food_restrictions = await resolve_reference_food_restrictions(current["members"])
        if food_restrictions:
            require_reference_recipe_evidence(
                document["content"], parse_reference_recipe(document["content"]), food_restrictions
            )
        if document.get("recipe_id"):
            if not any(
                all(item.get(k) == document[k] for k in ("file_id", "chunk_id", "file_hash", "chunks_hash"))
                for hit in hits
                for item in hit.get("items", [])
            ):
                raise HealthVisionError("source_invalidated", "数据库菜谱已更新，请重新生成餐单", 410)
            from yuxi.services.health_memory_context_service import memory_restrictions_for_plan

            restrictions = reference_member_restrictions(current["members"], food_restrictions) + await memory_restrictions_for_plan(
                session, run, binding, current
            )
            if reference_restriction_conflict(document["content"], restrictions):
                raise HealthVisionError("reference_restriction_conflict", "菜谱含用户明确限制的食材", 422)
        policy_version = binding.initial_planner_selection.get("meal_policy_version")
        modern = policy_version in BATCH_REFERENCE_MEAL_POLICY_VERSIONS
        if not modern and not await tool_payloads(session, run, "find_reference_products"):
            raise HealthVisionError("reference_product_required", "请先读取本轮商城分类", 409)
        full_catalog = await current_catalog()
        products = {str(sku["sku_id"]): sku for sku in eligible_reference_skus(full_catalog["items"], food_restrictions)}
        recipe_products = list(products.values())
        if document.get("recipe_id"):
            recipe_products = skus_for_stocked_products(recipe_products)
        check = reference_recipe_check(
            document["content"],
            recipe_products,
            policy_version=policy_version,
            meal_type="breakfast" if "breakfast" in (current["selection"].get("meal_types") or ()) else None,
        )
        if policy_version == FOOD_GROUP_MEAL_POLICY_VERSION and check.get("ingredients"):
            check["food_groups"] = sorted(recipe_food_groups(check["ingredients"]))
        if "name" in check:
            if str(document.get("file_id") or "").startswith(CATALOG_PREFIX):
                check["translation_status"] = "not_required"
            else:
                from yuxi.services.recipe_translation_service import cached_chinese_display, needs_translation

                dish = {key: check[key] for key in ("name", "ingredients", "steps")}
                dish.update(
                    portion_quote=None,
                    nutrition_quote=None,
                    source={
                        key: document[key]
                        for key in ("file_id", "chunk_id", "kb_id", "filename", "file_hash", "chunks_hash")
                    },
                )
                display = await cached_chinese_display(session, dish)
                check["translation_status"] = (
                    "ready"
                    if display is not None
                    else "required"
                    if any(
                        needs_translation(text)
                        for text in (
                            dish["name"],
                            *dish["ingredients"],
                            *dish["steps"],
                        )
                    )
                    else "not_required"
                )
                if display is not None:
                    check["display_zh"] = display
        return {
            "recipe_option": "r" + input_fingerprint([run.id, document["file_id"], document["chunk_id"]])[:16],
            **document,
            "recipe_check": check,
            **({"catalog_version": full_catalog["version"]} if modern else {}),
        }


def reference_recipe_check(content, products, *, policy_version=None, meal_type=None):
    """展示完整原文的逐项诊断，商品读取快照不能代替保存时重验。"""
    from yuxi.services.reference_recipe_matching import reference_ingredient_candidates

    parsed = parse_reference_recipe(content)
    if parsed is None:
        return {
            "status": "needs_review",
            "notice": (
                "完整原文已返回，但食材或步骤边界尚无法完整解析；请核对原文或换一份可核对菜谱，不能称为知识库无资料。"
            ),
            "ingredient_matches": [],
        }
    if policy_version == REFERENCE_MEAL_POLICY_VERSION:
        validate_reference_dish(parsed.name, parsed.ingredients, meal_type=meal_type)
    matches = reference_ingredient_candidates(parsed.ingredients, products)
    return {
        "status": "needs_review"
        if parsed.review_sections
        else "has_gaps"
        if any(i["status"] in {"missing_product", "needs_confirmation"} for i in matches)
        else "matched",
        "name": parsed.name,
        "ingredients": list(parsed.ingredients),
        "steps": list(parsed.steps),
        "review_sections": list(parsed.review_sections),
        "ingredient_matches": matches,
        "notice": (
            "缺商品先补查分类；仍缺项可标为需自行准备。missing_product用no_match，"
            "needs_confirmation用同名原因；附加章节待核对时改选可完整解析的菜谱。"
        ),
    }


def reference_candidate_sku_ids(receipts):
    """只接受已打开菜谱诊断实际返回过的候选 SKU。"""
    return {
        str(candidate["sku_id"])
        for receipt in receipts
        for match in (receipt.get("recipe_check") or {}).get("ingredient_matches") or []
        for candidate in match.get("candidate_skus") or []
        if candidate.get("sku_id") is not None
    }


def same_reference_document(fresh, receipt):
    """仅以完整来源字段校验原文，附带画像/诊断不参与授权或原文证明。"""
    return all(
        key in receipt and receipt[key] == value
        for key, value in fresh.items()
        if key != "profile"
    )


def dish_eaters_and_rules(meal_dishes, dish, members, food_restrictions=()):
    """计算单道菜的实际食用成员（共用菜扣除被替代成员，替代菜仅取目标成员）及对应限制规则。"""
    def _attr(obj, key):
        return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)

    alt_for = _attr(dish, "alternative_for")
    dish_file_id = _attr(dish, "file_id")
    if alt_for:
        eater_ids = {str(mid) for mid in alt_for}
        eaters = [m for m in members if str(m.get("id")) in eater_ids]
        scoped_rules = [
            r for r in food_restrictions if r.get("member_id") is None or str(r.get("member_id")) in eater_ids
        ]
        return eaters, scoped_rules
    excluded_ids: set[str] = set()
    for other in meal_dishes:
        other_alt = _attr(other, "alternative_for")
        other_rep = _attr(other, "replaces_file_id")
        if other_alt and other_rep == dish_file_id:
            excluded_ids.update(str(mid) for mid in other_alt)
    eaters = [m for m in members if m.get("id") is None or str(m.get("id")) not in excluded_ids]
    scoped_rules = [
        r for r in food_restrictions if r.get("member_id") is None or str(r.get("member_id")) not in excluded_ids
    ]
    return eaters, scoped_rules


def checked_reference_meals(
    draft, documents, members, *, require_translation=True, require_servings=False, food_restrictions=()
):
    """按每道菜实际食用者核对原文和限制；新发布须有译文，历史浏览可单独隐藏缺译内容。"""
    result = []
    translation_errors = []
    serving_issues = []
    member_names = {str(member["id"]): member["name"] for member in members if member.get("id")}
    for meal_index, meal in enumerate(draft.meals):
        dishes = []
        for dish_index, dish in enumerate(meal.dishes):
            doc = documents.get((dish.file_id, dish.chunk_id))
            if doc is None:
                raise HealthVisionError("reference_receipt_invalid", "餐单使用了本 Run 未打开的菜谱", 409)
            quotes = [
                dish.name,
                *dish.ingredients,
                *dish.steps,
                *([dish.portion_quote] if dish.portion_quote else []),
                *([dish.nutrition_quote] if dish.nutrition_quote else []),
            ]
            parsed = parse_reference_recipe(doc["content"])
            if (
                parsed is None
                or parsed.review_sections
                or dish.name != parsed.name
                or tuple(dish.ingredients) != parsed.ingredients
                or tuple(dish.steps) != parsed.steps
                or any(not q.strip() or q not in doc["content"] for q in quotes)
            ):
                raise HealthVisionError("reference_quote_invalid", "菜谱食材或步骤与完整原文不一致", 422)
            eaters, dish_rules = dish_eaters_and_rules(meal.dishes, dish, members, food_restrictions)
            dish_restrictions = reference_member_restrictions(eaters, dish_rules)
            if reference_restriction_conflict(doc["content"], dish_restrictions):
                raise HealthVisionError("reference_restriction_conflict", "所选菜谱含已明确填写的过敏或忌口食材", 422)
            require_reference_recipe_evidence(doc["content"], parsed, dish_rules)
            if require_translation and not str(dish.file_id).startswith(CATALOG_PREFIX):
                try:
                    checked_chinese_display(
                        dish.model_dump(exclude={"display_zh"}),
                        dish.display_zh.model_dump() if dish.display_zh else None,
                    )
                except HealthVisionError as error:
                    if error.code not in {"recipe_translation_invalid", "recipe_translation_missing"}:
                        raise
                    translation_errors.append(f"{dish.file_id}/{dish.chunk_id}: {error.message}")
            portion_note = "个人份量尚未核定，请参考原食谱并按实际情况调整"
            alternatives = {
                str(mid)
                for other in meal.dishes
                if other.replaces_file_id == dish.file_id
                for mid in other.alternative_for
            }
            diners = set(map(str, dish.alternative_for)) if dish.alternative_for else member_names.keys() - alternatives
            if require_servings and (not diners or not diners <= member_names.keys()):
                raise HealthVisionError(
                    "reference_meal_incomplete", "替代菜须对应本餐成员，且共用菜至少保留一位就餐成员", 422
                )
            suggestion = dish.serving_suggestion
            dish_issues = []
            try:
                suggestion = normalize_reference_serving(suggestion, parsed.ingredients, meal_index, dish_index)
            except ReferenceServingError as error:
                if not require_servings:
                    raise
                dish_issues.extend(error.issues)
            try:
                member_servings = checked_member_servings(suggestion, diners, member_names, required=require_servings)
                if suggestion and suggestion.shares and (
                    require_servings or {str(share.member_id) for share in suggestion.shares} != diners
                ):
                    raise HealthVisionError("reference_amounts_invalid", "请按成员填写份量，不提交分菜百分比", 422)
            except HealthVisionError as error:
                if not require_servings:
                    raise
                dish_issues.append({
                    "meal_index": meal_index, "dish_index": dish_index, "field": "members", "message": error.message,
                })
            if dish_issues:
                serving_issues.extend(dish_issues)
                continue

            serving_fields = {}
            if suggestion is not None:
                serving_fields["serving_suggestion"] = suggestion.model_dump(
                    mode="json", exclude=set() if suggestion.shares else {"shares"}
                )
                amounts = "、".join(
                    f"〔{parsed.ingredients[item.position]}〕约{item.amount:g}{item.unit}"
                    for item in sorted(suggestion.ingredient_amounts, key=lambda item: item.position)
                )
                portion_note = (
                    f"{len(diners)}人份建议用量（估算）：{amounts}。未列食材请按原方和口味调整。"
                    if amounts else "用量参考原菜谱。"
                )
                if suggestion.shares:
                    portion_note += (
                        "分菜参考："
                        + "、".join(
                            f"{member_names[str(share.member_id)]}{share.percent}%" for share in suggestion.shares
                        )
                        + "。"
                    )
            dishes.append(
                {
                    **dish.model_dump(
                        mode="json", exclude={"display_zh", "alternative_for", "replaces_file_id", "serving_suggestion"}
                    ),
                    **serving_fields,
                    **(
                        dish.model_dump(mode="json", include={"alternative_for", "replaces_file_id"})
                        if dish.alternative_for
                        else {}
                    ),
                    **reference_recipe_media(doc["content"], dish.steps),
                    "source": {
                        k: doc[k] for k in ("file_id", "chunk_id", "kb_id", "filename", "file_hash", "chunks_hash")
                    },
                    "portion_note": portion_note,
                    "member_servings": member_servings,
                    "nutrition": {code: None for code in NUTRIENTS},
                    "nutrition_status": "not_calculated",
                }
            )
        result.append({"meal_type": meal.meal_type, "dishes": dishes})
    if serving_issues:
        raise ReferenceServingError(serving_issues)
    if translation_errors:
        raise HealthVisionError("recipe_translation_invalid", "；".join(translation_errors), 422)
    return sorted(result, key=lambda m: ("breakfast", "lunch", "dinner").index(m["meal_type"]))


def reference_recipe_media(content, steps, source=None):
    """仅采用原食谱正文明确包含的图片，不生成或猜配步骤图。"""
    from urllib.parse import urlsplit

    images = []
    for match in re.finditer(r"!\[[^\]]*\]\(([^\s)]+)(?:\s+[^)]*)?\)", content):
        url = match[1]
        parsed = urlsplit(url)
        if parsed.scheme == "https" and parsed.hostname and not parsed.username and not parsed.password:
            images.append((match.start(), url))
    positions = [content.find(step) if content.count(step) == 1 else -1 for step in steps]
    step_images = []
    for index, position in enumerate(positions):
        end = next((p for p in positions[index + 1 :] if p > position), len(content))
        step_images.append(next((url for start, url in images if position >= 0 and position <= start < end), ""))
    result = {"image_url": images[0][1] if images else "", "step_images": step_images}
    if not images:
        from yuxi.services.recipe_cover_service import recipe_cover

        result.update(recipe_cover(source))
    return result


async def reference_meal_db_media(session, meal):
    """在数据库事务内补齐原谱与中文译文，不发起对象存储网络请求。"""
    import copy

    from yuxi.services.reference_catalog_recipe import catalog_cover_display

    result = copy.deepcopy(meal)
    for dish in result["dishes"]:
        if dish.get("recipe_id"):
            dish.update(catalog_cover_display(dish))
            continue
        doc = await recipe_document(session, dish["file_id"], dish["chunk_id"])
        if any(doc[k] != dish["source"][k] for k in ("kb_id", "file_hash", "chunks_hash")):
            raise HealthVisionError("source_invalidated", "菜谱来源已变化，请重新读取", 410)
        dish.update(reference_recipe_media(doc["content"], dish["steps"], doc))
    from yuxi.services.recipe_translation_service import attach_chinese_display

    return await attach_chinese_display(session, result)


async def attach_reference_meal_images(meal):
    """在数据库事务外探测已生成的公共菜品图，不占用数据库连接或行锁。"""
    from yuxi.services.reference_recipe_presentation import generated_recipe_image

    for dish in meal.get("dishes", []):
        if dish.get("recipe_id"):
            continue
        dish.update(await generated_recipe_image(dish))
    return meal


async def _reference_meal_media_impl(session, meal):
    """给已授权且哈希一致的历史菜谱补充展示媒体，不改保存回执。"""
    result = await reference_meal_db_media(session, meal)
    return await attach_reference_meal_images(result)


reference_meal_media = _reference_meal_media_impl


async def validate_reference_commerce(payload):
    """在数据库事务外核对参考餐单引用的商城商品和库存事实。"""
    food_restrictions = payload.get("food_restrictions", [])
    if food_restrictions and payload.get("product_matches"):
        await current_reference_products(payload["product_matches"], food_restrictions)
    if payload.get("purchase_items"):
        await current_reference_items(payload["purchase_items"])


async def reference_plan_db_media(session, plan, *, history_view=False):
    """在数据库事务内完成展示所需的原谱和译文准备，不调用商城或对象存储。"""
    import copy

    result = copy.deepcopy(plan)
    if history_view:
        from yuxi.services.reference_catalog_recipe import catalog_cover_display

        for meal in result.get("meals", []):
            for dish in meal.get("dishes", []):
                dish.update(catalog_cover_display(dish))
        result.pop("purchase_validation_version", None)
        result.update(history_read_only=True, purchase_ready=False)
        return result, False
    use_custom_media = reference_meal_media is not _reference_meal_media_impl
    if use_custom_media:
        result["meals"] = [await reference_meal_media(session, meal) for meal in result["meals"]]
    else:
        result["meals"] = [await reference_meal_db_media(session, meal) for meal in result["meals"]]
    return result, not use_custom_media


async def finalize_reference_plan_display(result, *, needs_images=True):
    """在数据库事务外补齐商品投影与对象存储菜谱图。"""
    from yuxi.services.reference_recipe_presentation import attach_recipe_products

    if result.get("product_matches"):
        result["product_matches"] = await current_reference_products(
            result["product_matches"], result.get("food_restrictions", [])
        )
        display_products = result["product_matches"]
    else:
        current = await current_reference_items(result.get("purchase_items", []))
        result["purchase_items"] = [
            current_reference_display_item(item, current[str(item["sku_id"])])
            for item in result.get("purchase_items", [])
        ]
        display_products = result.get("purchase_items", [])
    meals = []
    for meal in result["meals"]:
        if needs_images:
            meal = await attach_reference_meal_images(meal)
        meals.append(attach_recipe_products(meal, display_products))
    result["meals"] = meals
    # 客户端用它识别可展示的校验结果，包括所有食材均需自行购买的餐单。
    result["purchase_validation_version"] = 1
    return result


async def reference_plan_display(session, plan, *, history_view=False):
    """业务回执校验后附加展示内容，不改写快照及工具完成结果。"""
    result, needs_images = await reference_plan_db_media(session, plan, history_view=history_view)
    if history_view:
        return result
    return await finalize_reference_plan_display(result, needs_images=needs_images)


async def current_reference_products(items, food_restrictions=()):
    """回读当前商品全部规格；下架或缺货只标记状态，不让历史餐单失效。"""
    catalog = await current_catalog()
    eligible = eligible_reference_skus(catalog["items"], food_restrictions)
    current = {str(item["product_id"]): item for item in group_catalog_products(eligible)}
    result = []
    for saved in items:
        product = current.get(str(saved["product_id"]))
        if product is None:
            result.append({**saved, "availability": "unavailable", "skus": []})
            continue
        if not same_reference_product_information(saved, product):
            raise HealthVisionError("reference_product_changed", "商品配料或营养说明已变化，请重新安排", 410)
        result.append(
            {**reference_product_group(product, saved.get("ingredient_refs", [])), "availability": "published"}
        )
    return result


def same_reference_product_information(saved, current):
    """商品资料变化须重新分析，规格增减、价格及库存不使菜谱失效。"""
    old = reference_product_group(saved)
    new = reference_product_group(current)
    notice = "【供货说明】演示商品，非真实供货；图片仅供食材示意。\n\n"
    if (
        str(old["product_name"]).startswith("示例·")
        and old["product_description"].startswith("示例·")
        and new["product_name"] == old["product_name"].removeprefix("示例·")
        and new["product_description"] == notice + old["product_description"].removeprefix("示例·")
    ):
        old["product_name"] = new["product_name"]
        old["product_description"] = new["product_description"]
    return all(
        old[key] == new[key]
        for key in (
            "product_id",
            "product_name",
            "product_description",
            "ingredients",
            "allergen_codes",
            "data_completeness",
            "data_issues",
        )
    )


def products_cover_reference_dishes(meals, items):
    """兼容旧测试与审计工具；新餐单允许整道菜的食材全部自行购买。"""
    return all(
        any(set(item.get("ingredient_refs", [])) & set(dish["ingredients"]) for item in items)
        for meal in meals
        for dish in meal["dishes"]
    )


async def current_reference_catalog(category_codes):
    """补查超过四类时分批回查，并要求各批属于同一商城版本。"""
    items = []
    version = None
    for offset in range(0, len(category_codes), 4):
        batch = await current_catalog(category_codes=category_codes[offset : offset + 4])
        if version is not None and batch["version"] != version:
            raise HealthVisionError("catalog_changed", "核对商品时商城目录已变化，请重新读取", 503)
        version = batch["version"]
        items.extend(batch["items"])
    return {"items": items, "version": version}


async def current_reference_items(items):
    """发布、回读和采购时重新确认已选 SKU 的身份、上架状态及所需库存。"""
    categories = sorted({item["category_code"] for item in items})
    catalog = await current_reference_catalog(categories)
    current = {str(sku["sku_id"]): sku for sku in catalog["items"]}
    if any(
        (sku := current.get(str(item["sku_id"]))) is None
        or sku.get("sale_status") != "available"
        or int(sku.get("available_quantity", 0)) < item["quantity"]
        or not same_reference_product_facts(item, sku)
        for item in items
    ):
        raise HealthVisionError("reference_product_changed", "参考餐单的商品或库存已变化，请重新安排", 410)
    return current


def same_reference_product_facts(saved, current):
    """只兼容已核实的演示文案改写，其他商品事实变化仍失效。"""
    include_description = saved.get("facts_version") == 2
    if input_fingerprint(product_facts(current, include_description=include_description)) == saved["facts_hash"]:
        return True
    old_name = saved.get("product_name") or ""
    old_description = saved.get("product_description") or ""
    supply_notice = "【供货说明】演示商品，非真实供货；图片仅供食材示意。\n\n"
    if (
        not include_description
        or saved.get("description_truncated")
        or not old_name.startswith("示例·")
        or not old_description.startswith("示例·")
        or current.get("product_name") != old_name.removeprefix("示例·")
        or current.get("product_description") != supply_notice + old_description.removeprefix("示例·")
        or current.get("category_code") != saved.get("category_code")
        or input_fingerprint(product_facts(saved, include_description=True)) != saved["facts_hash"]
    ):
        return False
    previous_facts = product_facts(saved)
    current_facts = product_facts(current)
    previous_facts.pop("product_name")
    current_facts.pop("product_name")
    return previous_facts == current_facts


def current_reference_display_item(saved, current):
    """只在读取投影使用当前商城展示文字，不修改原始回执。"""
    description = current.get("product_description") or ""
    return {
        **saved,
        "product_name": current.get("product_name"),
        "product_description": description[:4000],
        "description_truncated": len(description) > 4000,
        "image_url": current.get("image_url", ""),
    }


async def save_reference_plan(context, draft):
    """持久化参考结果与真实来源，不能写入正式方案或专业批准。"""
    draft = ReferencePlanDraft.model_validate(draft)
    if draft.purchase_items:
        raise HealthVisionError(
            "reference_purchase_schema_legacy",
            "新餐单只能保存商品匹配；具体规格须由用户在购买时选择",
            422,
        )
    image_task = None
    image_task_created = False
    async with pg_manager.get_async_session_context() as session:
        run, binding = await require_planner_run(session, context)
        current = await bound_reference_context(session, context.uid, binding)
        from yuxi.services.health_memory_context_service import memory_restrictions_for_plan

        memory_restrictions = await memory_restrictions_for_plan(session, run, binding, current)
        receipts = await tool_payloads(session, run, "read_reference_recipe")
        if {m.meal_type for m in draft.meals} != set(current["selection"]["meal_types"]):
            raise HealthVisionError("reference_meals_mismatch", "餐次须与用户明确选择一致", 422)
        documents = {}
        selected_keys = {(d.file_id, d.chunk_id) for m in draft.meals for d in m.dishes}
        for receipt in receipts:
            if receipt.get("recipe_id") and (receipt["file_id"], receipt["chunk_id"]) not in selected_keys:
                continue
            fresh = await recipe_document(session, receipt["file_id"], receipt["chunk_id"])
            if not same_reference_document(fresh, receipt):
                raise HealthVisionError("source_invalidated", "菜谱正文已变化，请重新读取", 410)
            documents[(fresh["file_id"], fresh["chunk_id"])] = fresh
        food_restrictions = await resolve_reference_food_restrictions(current["members"])
        meals = checked_reference_meals(
            draft,
            documents,
            current["members"],
            food_restrictions=food_restrictions,
            require_servings=True,
        )
        for meal in draft.meals:
            for dish in meal.dishes:
                document = documents[(dish.file_id, dish.chunk_id)]
                if reference_restriction_conflict(document["content"], memory_restrictions):
                    raise HealthVisionError("reference_restriction_conflict", "菜谱含用户明确限制的食材", 422)
        policy_version = binding.initial_planner_selection.get("meal_policy_version")
        modern = policy_version in BATCH_REFERENCE_MEAL_POLICY_VERSIONS
        if modern:
            from yuxi.services.reference_catalog_recipe import catalog_profiles_for_documents
            from yuxi.services.reference_meal_profile_engine import summarize_member_dietary_rules

            plan_profiles = catalog_profiles_for_documents(documents.values())
            member_rules = (
                summarize_member_dietary_rules(
                    current["members"],
                    seed=f"{current['selection']['family_id']}:{current['selection']['plan_date']}",
                )
                if plan_profiles
                else None
            )
            validate_reference_meal_composition(
                meals,
                current["selection"],
                policy_version=policy_version,
                profiles=plan_profiles or None,
                member_rules=member_rules,
            )
        contexts = await tool_payloads(session, run, "get_reference_plan_context")
        if not contexts:
            raise HealthVisionError("reference_receipt_invalid", "请先读取当前就餐成员的配餐上下文", 409)
        previous_codes = contexts[-1].get("restriction_verification", {}).get("food_codes_hash")
        if previous_codes != (input_fingerprint(food_restrictions) if food_restrictions else None):
            raise HealthVisionError("source_invalidated", "食材限制编码已变化，请重新读取配餐资料", 410)
        product_reads = await tool_payloads(session, run, "find_reference_products")
        if not modern and not product_reads:
            raise HealthVisionError("reference_product_required", "请先按商城分类取得可售食材，再生成参考餐单", 409)
        if any(g.reason == "catalog_unavailable" for g in draft.purchase_gaps) and (
            draft.purchase_items or not contexts[-1].get("commerce_notice")
        ):
            raise HealthVisionError(
                "reference_purchase_reason_invalid", "商品目录已成功读取，不能标记为接口不可用", 422
            )
        seen = {str(s["sku_id"]): s for read in product_reads for s in read.get("catalog", [])}
        read_products = [product for read in product_reads for product in read.get("products", [])]
        if not read_products:
            read_products = group_catalog_products(list(seen.values()))
        seen_products = {str(product["product_id"]): product for product in read_products}
        for receipt in receipts:
            for group in receipt.get("recipe_check", {}).get("ingredient_matches", []):
                for product in group.get("candidate_products", []):
                    seen_products.setdefault(str(product["product_id"]), product)
        allowed_skus = set(seen) | reference_candidate_sku_ids(receipts)
        catalog = (
            await current_catalog()
            if modern or draft.purchase_items or draft.product_matches
            else {"items": [], "version": None}
        )
        if modern:
            receipt_versions = {
                (receipt["file_id"], receipt["chunk_id"]): receipt.get("catalog_version") for receipt in receipts
            }
            if any(
                receipt_versions[dish.file_id, dish.chunk_id] != catalog["version"]
                for meal in draft.meals
                for dish in meal.dishes
            ):
                raise HealthVisionError("catalog_changed", "商城目录已更新，请重新打开所选菜谱核对食材", 409)
        eligible = eligible_reference_skus(catalog["items"], food_restrictions)
        gaps = checked_reference_gaps(
            draft.purchase_gaps,
            eligible if modern else list(seen.values()),
            require_stock=binding.initial_planner_selection.get("use_catalog", False),
        )
        if food_restrictions:
            for gap in gaps:
                if gap["reason"] in {"no_match", "needs_confirmation"}:
                    gap["detail"] = "暂无已核对该饮食限制的商城规格，请核对配料资料后再准备。"
        by_sku = {str(s["sku_id"]): s for s in eligible}
        by_product = {str(p["product_id"]): p for p in group_catalog_products(eligible)}
        items = []
        product_matches = []
        restrictions = reference_member_restrictions(current["members"], food_restrictions) + memory_restrictions
        reference_restriction_conflict("", restrictions)
        for requested in draft.product_matches:
            product = by_product.get(requested.product_id)
            seen_product = seen_products.get(requested.product_id)
            if product is None or seen_product is None:
                raise HealthVisionError("reference_product_changed", "所选商品身份已变化，请重新读取目录", 409)
            if (product.get("product_name") or "") != (seen_product.get("product_name") or ""):
                raise HealthVisionError("reference_product_changed", "所选商品名称已变化，请重新读取目录", 409)
            if not same_reference_product_information(seen_product, product):
                raise HealthVisionError("reference_product_changed", "所选商品资料已变化，请重新读取目录", 409)
            if any(
                reference_restriction_conflict(reference_product_composition(sku), restrictions)
                for sku in product.get("skus") or []
            ):
                raise HealthVisionError("reference_restriction_conflict", "所选商品含已明确填写的过敏或忌口成分", 422)
            identities = product_foods(product)
            if not identities or any(
                ingredient_food_for_products(ref, [product]) not in identities for ref in requested.ingredient_refs
            ):
                raise HealthVisionError("reference_ingredient_mismatch", "菜谱食材与所选商城商品名称不相符", 422)
            product_matches.append(reference_product_group(product, requested.ingredient_refs))
        for requested in draft.purchase_items:
            sku = by_sku.get(requested.sku_id)
            if (
                sku is None
                or requested.sku_id not in allowed_skus
                or sku.get("sale_status") != "available"
                or requested.quantity > int(sku.get("available_quantity", 0))
            ):
                gaps.extend(
                    {
                        "ingredient": ingredient,
                        "reason": "needs_confirmation",
                        "detail": "自行购买，暂无价格：所选商城规格或库存已变化，请重新核对。",
                        "purchase_mode": "self_purchase",
                        "sku_id": None,
                        "price_cent": None,
                    }
                    for ingredient in requested.ingredient_refs
                )
                continue
            if requested.sku_id in seen and (
                seen[requested.sku_id].get("facts_version") != 2
                or input_fingerprint(product_facts(sku, include_description=True))
                != seen[requested.sku_id]["facts_hash"]
            ):
                raise HealthVisionError("reference_product_changed", "所选商品身份已变化，请重新读取目录", 409)
            if reference_restriction_conflict(reference_product_composition(sku), restrictions):
                raise HealthVisionError("reference_restriction_conflict", "所选商品含已明确填写的过敏或忌口成分", 422)
            identities = product_foods(sku)
            if not identities or any(
                ingredient_food_for_products(ref, [sku]) not in identities for ref in requested.ingredient_refs
            ):
                raise HealthVisionError("reference_ingredient_mismatch", "菜谱食材与所选商城商品名称不相符", 422)
            items.append({**reference_product(sku, requested.quantity), "ingredient_refs": requested.ingredient_refs})
        for meal in meals:
            for dish in meal["dishes"]:
                document = documents[dish["file_id"], dish["chunk_id"]]
                if document.get("recipe_id"):
                    dish["recipe_id"] = document["recipe_id"]
                    dish.update(await freeze_catalog_cover(session, document))
        from yuxi.services.reference_serving_nutrition import attach_reference_nutrition
        from yuxi.services.reference_recipe_presentation import check_recipe_nutrition, recipe_pairing_summary

        await attach_reference_nutrition(session, meals, documents)

        check_recipe_nutrition(meals, product_matches or items)
        snapshot = {
            "pairing_summary": recipe_pairing_summary(meals, draft),
            "scope": "daily_reference",
            "status": "reference_ready",
            "plan_date": current["selection"]["plan_date"],
            "professional_status": "not_reviewed",
            "nutrition_status": "not_calculated",
            "members": current["members"],
            **({"food_restrictions": food_restrictions} if food_restrictions else {}),
            "meals": meals,
            "product_matches": product_matches,
            "purchase_items": items,
            "purchase_gaps": gaps,
            "purchase_status": "partial"
            if any(g["reason"] in {"no_match", "needs_confirmation", "selection_pending"} for g in gaps)
            else "product_selected"
            if product_matches
            else "selected",
            "catalog_version": (
                catalog["version"] if modern else catalog.get("version") or product_reads[-1].get("catalog_version")
            ),
            **({"meal_policy_version": policy_version} if modern else {}),
            "catalog_chain_version": REFERENCE_CATALOG_CHAIN_VERSION,
            "sources": current["sources"],
            "notice": "日常烹饪参考，未作专业审核；个人营养量尚未核算。",
        }
        from yuxi.repositories.reference_variety_repository import reference_history, current_reference_menus
        from yuxi.services.reference_recipe_variety import validate_variety

        history = await reference_history(session, current["selection"], lock=True, run_id=run.id)
        menus = await current_reference_menus(session, current["selection"])
        validate_variety(history, current["selection"], meals, current_menus=menus, actor_uid=context.uid)
        ordered_draft = sorted(draft.meals, key=lambda m: ("breakfast", "lunch", "dinner").index(m.meal_type))
        for draft_meal, saved_meal in zip(ordered_draft, meals, strict=True):
            for requested, saved in zip(draft_meal.dishes, saved_meal["dishes"], strict=True):
                if requested.display_zh:
                    await save_chinese_display(session, saved, requested.display_zh.model_dump(), f"planner:{run.id}")
        pid = str(uuid5(NAMESPACE_URL, "reference-plan:" + run.id + ":" + input_fingerprint(snapshot)))
        row = await session.get(HealthInitialPlanPreview, pid)
        if row is None:
            row = HealthInitialPlanPreview(
                id=pid,
                actor_uid=context.uid,
                member_id=binding.member_id,
                conversation_id=binding.conversation_id,
                run_id=run.id,
                selection={"mode": "reference", **current["selection"]},
                snapshot=snapshot,
            )
            session.add(row)
        if any(not dish.get("recipe_id") for meal in meals for dish in meal["dishes"]):
            image_task, image_task_created = await queue_reference_images(session, pid)
        result = {"preview_id": pid, **snapshot}
    if image_task_created:
        from yuxi.services.task_service import tasker

        await tasker.publish(image_task)
    return result


async def queue_reference_images(session, preview_id):
    """与餐单同事务创建唯一任务，提交后再发布，避免孤儿图片任务。"""
    from yuxi.services.task_service import tasker

    return await tasker.create_unique_in_session(
        session,
        name="准备参考菜品图片",
        task_type="reference_recipe_images_v1",
        payload={"preview_id": str(preview_id)},
        payload_match={"preview_id": str(preview_id)},
        timeout_seconds=300,
    )


def checked_reference_gaps(gaps, products, *, require_stock=False):
    """逐项保留真实采购缺口，不把自备食材说成已购或家中已有。"""
    from yuxi.services.reference_recipe_matching import reference_ingredient_matches

    if require_stock:
        products = skus_for_stocked_products(products)
    result = []
    for gap in gaps:
        status = reference_ingredient_matches((gap.ingredient,), products)[0]["status"]
        if gap.reason == "not_sold" and cooking_water(gap.ingredient):
            result.append(gap.model_dump())
        elif gap.reason == "optional_not_selected" and optional_reference_ingredient(gap.ingredient):
            result.append(gap.model_dump())
        elif gap.reason in {"no_match", "needs_confirmation"} and status in {"missing_product", "needs_confirmation"}:
            reason = "no_match" if status == "missing_product" else "needs_confirmation"
            if reason == "no_match":
                detail = (
                    "需自行购买：本轮商城未找到有货的对应商品。"
                    if require_stock
                    else "需自行购买：本轮已查询的商城商品名称中未找到对应食材。"
                )
            else:
                detail = "需自行购买并核对菜谱中的具体品种、形态和用量。"
            result.append(
                {
                    **gap.model_dump(),
                    "reason": reason,
                    "detail": detail,
                    "purchase_mode": "self_purchase",
                    "sku_id": None,
                    "price_cent": None,
                }
            )
        elif gap.reason == "needs_confirmation" and status == "matched":
            result.append(
                {
                    **gap.model_dump(),
                    "detail": gap.detail or "自行购买，暂无价格：未能确认合适的商城包装规格。",
                    "purchase_mode": "self_purchase",
                    "sku_id": None,
                    "price_cent": None,
                }
            )
        else:
            raise HealthVisionError("reference_purchase_reason_invalid", "食材缺口原因与本轮商品核对结果不一致", 422)
    return result


def skus_for_stocked_products(skus):
    """只留下至少一种规格有货的商品，每件商品仍提供全部规格。"""
    stocked_ids = {
        str(sku.get("product_id") or sku["sku_id"]).strip()
        for sku in skus
        if sku.get("sale_status") == "available" and int(sku.get("available_quantity") or 0) > 0
    }
    return [sku for sku in skus if str(sku.get("product_id") or sku["sku_id"]).strip() in stocked_ids]


async def reference_result_in_session(
    session, run, binding, preview_id, *, history_view=False, lock_family=None, validate_commerce=True
):
    """发布及历史读取均重验原 Run、当前档案和每份原文。"""
    from yuxi.services.health_memory_context_service import validate_memory_publication

    await validate_memory_publication(session, run, binding=binding, history_view=history_view)
    current = await bound_reference_context(
        session, run.uid, binding, history_view=history_view, lock_family=lock_family
    )
    row = await session.get(HealthInitialPlanPreview, str(preview_id))
    if (
        row is None
        or row.actor_uid != run.uid
        or row.run_id != run.id
        or row.conversation_id != binding.conversation_id
        or row.member_id != binding.member_id
        or row.selection != current["selection"]
        or any(
            row.snapshot.get(key) != value
            for key, value in {
                "scope": "daily_reference",
                "status": "reference_ready",
                "professional_status": "not_reviewed",
                "nutrition_status": "not_calculated",
            }.items()
        )
    ):
        raise HealthVisionError("reference_receipt_invalid", "参考餐单回执不属于当前运行", 409)
    if not history_view and row.snapshot.get("catalog_chain_version") != REFERENCE_CATALOG_CHAIN_VERSION:
        raise HealthVisionError("reference_chain_unverified", "旧餐单缺少商城分类和商品核对回执，请重新安排", 410)
    if not history_view and row.snapshot["sources"] != current["sources"]:
        raise ReferencePlanSourceChanged("参考餐单的成员资料已变化", current["selection"])
    policy_version = row.snapshot.get("meal_policy_version")
    if policy_version in BATCH_REFERENCE_MEAL_POLICY_VERSIONS:
        validate_reference_meal_composition(row.snapshot["meals"], current["selection"], policy_version=policy_version)
    documents = []
    for meal in row.snapshot["meals"]:
        for dish in meal["dishes"]:
            if dish.get("recipe_id") and run.status == "completed":
                content = (
                    catalog_recipe_text(dish["name"], dish["ingredients"], dish["steps"]) or ""
                    if row.snapshot.get("food_restrictions")
                    else "\n".join([dish["name"], *dish["ingredients"], *dish["steps"]])
                )
                documents.append((meal["dishes"], dish, {"content": content}))
                continue
            try:
                fresh = await recipe_document(session, dish["file_id"], dish["chunk_id"])
            except HealthVisionError as error:
                if history_view:
                    raise
                if error.code != "reference_source_unavailable":
                    raise
                raise ReferencePlanSourceChanged(error.message, current["selection"]) from error
            if any(fresh[k] != dish["source"][k] for k in ("kb_id", "file_hash", "chunks_hash")):
                raise ReferencePlanSourceChanged("参考餐单的菜谱来源已变化", current["selection"])
            documents.append((meal["dishes"], dish, fresh))
    if history_view:
        return {"preview_id": row.id, **row.snapshot}
    from yuxi.services.health_memory_context_service import memory_restrictions_for_plan

    food_restrictions = await resolve_reference_food_restrictions(current["members"])
    if row.snapshot.get("food_restrictions", []) != food_restrictions:
        raise ReferencePlanSourceChanged("参考餐单的食材限制编码已变化", current["selection"])
    memory_restrictions = await memory_restrictions_for_plan(session, run, binding, current)
    for meal_dishes, dish, doc in documents:
        eaters, dish_rules = dish_eaters_and_rules(meal_dishes, dish, current["members"], food_restrictions)
        dish_restrictions = reference_member_restrictions(eaters, dish_rules) + memory_restrictions
        if dish_rules:
            require_reference_recipe_evidence(doc["content"], parse_reference_recipe(doc["content"]), dish_rules)
        if reference_restriction_conflict(doc["content"], dish_restrictions):
            raise HealthVisionError("reference_restriction_conflict", "参考餐单含当前明确限制的食材或成分", 422)
    if validate_commerce and food_restrictions and row.snapshot.get("product_matches"):
        await current_reference_products(row.snapshot["product_matches"], food_restrictions)
    restrictions = reference_member_restrictions(current["members"], food_restrictions) + memory_restrictions
    product_materials = [reference_product_composition(product) for product in row.snapshot.get("product_matches", [])]
    for material in [
        *(reference_product_composition(s) for s in row.snapshot.get("purchase_items", [])),
        *product_materials,
    ]:
        if reference_restriction_conflict(material, restrictions):
            raise HealthVisionError("reference_restriction_conflict", "参考餐单含当前明确限制的食材或成分", 422)
    if validate_commerce and row.snapshot.get("purchase_items"):
        await current_reference_items(row.snapshot["purchase_items"])
    return {"preview_id": row.id, **row.snapshot}


def reference_member_restrictions(members, food_restrictions=()):
    """收集当前授权档案的硬限制，医嘱原文也不能作为可忽略偏好。"""
    resolved = {(rule["member_id"], rule["field"], rule["raw"]) for rule in food_restrictions}
    restrictions = []
    for member in members:
        for field in ("allergens", "avoidances", "intolerances", "doctor_instructions"):
            values = member.get(field) or ()
            if isinstance(values, str):
                values = (values,)
            for value in values:
                term = str(value).strip()
                if term and (member.get("id"), field, term) not in resolved:
                    restrictions.append(term)
    return restrictions


def eligible_reference_skus(items, food_restrictions):
    """商城候选、实际规格和重新读取都使用同一份编码条件。"""
    return [sku for sku in items if not coded_sku_issue(sku, food_restrictions)] if food_restrictions else items


def require_reference_recipe_evidence(content, parsed, food_restrictions):
    """界面和保存链路区分命中限制与菜谱原料身份待核对。"""
    issue = coded_recipe_issue(content, parsed, food_restrictions)
    if issue == "conflict":
        raise HealthVisionError("reference_restriction_conflict", "菜谱含明确排除的食材", 422)
    if issue == "unverified":
        raise HealthVisionError("reference_restriction_unverified", "菜谱包含成分或身份尚待核对的原料", 422)


def require_reference_sku_evidence(sku, food_restrictions):
    """实际选中的 SKU 必须有足够证据，不能用同商品其他规格的资料替代。"""
    issue = coded_sku_issue(sku, food_restrictions)
    if issue == "conflict":
        raise HealthVisionError("reference_restriction_conflict", "所选规格含明确排除的食材", 422)
    if issue == "unverified":
        raise HealthVisionError("reference_restriction_unverified", "所选规格的成分资料仍待核对", 422)


def unverified_reference_restrictions(restrictions):
    """未识别生僻词或宽泛医嘱均放行进入常规搜菜与模型编排，不再触发 422 阻断。"""
    return []


def reference_product_composition(sku):
    """菜谱保存和历史重验使用相同的商品原始成分文本。"""
    return json.dumps(
        {k: sku.get(k) for k in ("product_name", "sku_name", "ingredients", "allergen_codes", "product_description")},
        ensure_ascii=False,
    )


def reference_restriction_conflict(content, restrictions):
    """按复合词拆分与内置中英文大类/关键词核对冲突；未识别描述直接放行，不抛 422。"""
    return text_restriction_conflict(content, restrictions)


async def reference_answer_in_session(
    session, run, binding, answer, *, history_view=False, lock_family=None, validate_commerce=True
):
    """模型最终只选择同 Run 的持久回执或提出补充问题。"""
    current = await bound_reference_context(
        session, run.uid, binding, history_view=history_view, lock_family=lock_family
    )
    if answer.candidate_meals:
        from yuxi.services.health_memory_context_service import memory_restrictions_for_plan

        if await memory_restrictions_for_plan(session, run, binding, current):
            raise HealthVisionError("reference_restriction_unverified", "记忆中的明确限制需要先核实", 422)
        from yuxi.services.restricted_cooking_reference_service import build_restricted_cooking_candidates

        if answer.explanation or answer.knowledge_source_ids:
            raise HealthVisionError("planner_output_invalid", "待核对做法只接收当前来源编号", 422)
        receipts = await tool_payloads(session, run, "get_reference_plan_context")
        if not receipts:
            raise HealthVisionError("reference_receipt_invalid", "请先读取当前成员与做法资料", 409)
        return build_restricted_cooking_candidates(
            current, receipts[-1], [meal.model_dump(mode="json") for meal in answer.candidate_meals]
        )
    if answer.questions:
        if run.status == "running" and not history_view:
            from yuxi.services.reference_meal_plan_types import (
                REFERENCE_TERMINAL_SAVE_MESSAGE,
                reference_terminal_save_error,
            )

            saves = [
                audit for audit in await ToolMessageAuditRepository(session).list_for_run(run.id)
                if (audit.extra_metadata or {}).get("tool_name") == "save_reference_meal_plan"
                and audit.request_id == run.request_id and audit.conversation_id == run.conversation_id
                and audit.execution_status in ("completed", "failed")
            ]
            if (
                saves and all(audit.execution_status == "failed" for audit in saves)
                and reference_terminal_save_error(saves[-1].content)
            ):
                raise HealthVisionError("reference_save_correction_exhausted", REFERENCE_TERMINAL_SAVE_MESSAGE, 422)
        return {"status": "needs_input", "questions": answer.questions}
    result = await reference_result_in_session(
        session,
        run,
        binding,
        answer.preview_id,
        history_view=history_view,
        lock_family=lock_family,
        validate_commerce=validate_commerce,
    )
    receipts = await tool_payloads(session, run, "save_reference_meal_plan")
    if result not in receipts:
        raise HealthVisionError("reference_receipt_invalid", "当前运行缺少保存参考餐单的完成回执", 409)
    return result


async def validate_reference_publication(
    session, run, binding, content, *, history_view=False, lock_family=None, validate_commerce=True
):
    """最终发布不允许模型改写来源、营养缺失或专业状态。"""
    from yuxi.services.health_meal_plan_types import PlannerAnswer

    payload = json.loads(content)
    answer = PlannerAnswer(
        preview_id=payload.get("preview_id"),
        questions=payload.get("questions", []),
        candidate_meals=payload.get("candidate_selection", []),
    )
    current = await reference_answer_in_session(
        session,
        run,
        binding,
        answer,
        history_view=history_view,
        lock_family=lock_family,
        validate_commerce=validate_commerce,
    )
    if current != payload:
        raise HealthVisionError("source_invalidated", "参考餐单最终内容与当前回执不一致", 410)


async def validate_reference_tool_payload(session, context, binding, message):
    """恢复前核对真实工具操作归属、固定选择及当前来源。"""
    from yuxi.storage.postgres.models_business import AgentRun, Message, TOOL_AUDIT_MESSAGE_TYPE

    current = await bound_reference_context(session, context.uid, binding)
    name = message.name
    if name not in REFERENCE_TOOLS:
        raise HealthVisionError("source_invalidated", "参考餐单工具不属于固定模式", 410)
    rows = (
        await session.execute(
            select(Message, AgentRun)
            .join(AgentRun, AgentRun.id == Message.run_id)
            .where(
                Message.operation_id == message.tool_call_id,
                Message.conversation_id == binding.conversation_id,
                Message.message_type == TOOL_AUDIT_MESSAGE_TYPE,
                Message.role == "tool",
                AgentRun.conversation_id == binding.conversation_id,
                AgentRun.uid == context.uid,
                AgentRun.conversation_thread_id == context.thread_id,
                AgentRun.agent_slug == "health-meal-planner",
            )
        )
    ).all()
    if len(rows) != 1:
        raise HealthVisionError("source_invalidated", "参考餐单工具缺少唯一真实操作回执", 410)
    audit, original = rows[0]
    if (
        audit.execution_status != "completed"
        or audit.request_id != original.request_id
        or audit.content != message.content
        or (audit.extra_metadata or {}).get("tool_name") != name
        or (original.input_payload or {}).get("health_processing", {}).get("initial_selection_hash")
        != input_fingerprint(binding.initial_planner_selection)
    ):
        raise HealthVisionError("source_invalidated", "参考餐单工具回执或运行选择不符", 410)
    try:
        payload = json.loads(message.content)
        if name == "get_reference_plan_context":
            if any(payload[k] != current[k] for k in ("selection", "members", "sources")):
                raise HealthVisionError("source_invalidated", "参考成员上下文已变化", 410)
            if "health_guidance" in payload:
                from yuxi.services.health_family_kb_service import validate_reference_health_guidance

                await validate_reference_health_guidance(session, current["members"], payload["health_guidance"])
        elif name == "find_reference_products":
            if not isinstance(payload.get("category_codes"), list) or not isinstance(payload.get("catalog"), list):
                raise HealthVisionError("source_invalidated", "商城商品回执无法解析", 410)
        elif name == "search_reference_recipes":
            for item in payload["items"]:
                doc = await recipe_document(session, item["file_id"], item["chunk_id"])
                if any(doc[k] != item[k] for k in ("filename", "file_hash", "chunks_hash")):
                    raise HealthVisionError("source_invalidated", "参考检索来源已变化", 410)
        elif name == "read_reference_recipe":
            reads = payload.get("items") if isinstance(payload, dict) and "items" in payload else [payload]
            if (
                not isinstance(reads, list)
                or not 1 <= len(reads) <= 3
                or any(not isinstance(read, dict) for read in reads)
            ):
                raise HealthVisionError("source_invalidated", "菜谱原文回执无法解析", 410)
            for read in reads:
                fresh = await recipe_document(session, read["file_id"], read["chunk_id"])
                if not same_reference_document(fresh, read):
                    raise HealthVisionError("source_invalidated", "恢复时菜谱原文已变化", 410)
        elif payload != await reference_result_in_session(session, original, binding, payload["preview_id"]):
            raise HealthVisionError("source_invalidated", "参考餐单保存回执已变化", 410)
    except (KeyError, TypeError, ValueError):
        raise HealthVisionError("source_invalidated", "参考餐单工具回执无法解析", 410) from None


async def read_reference_plan_in_session(
    session, uid, preview_id, *, history_view=False, lock_family=None, validate_commerce=True
):
    """只公开当前账号已完成 Run 的参考结果，沿用发布校验。"""
    row = await session.get(HealthInitialPlanPreview, str(preview_id))
    if row is None or row.actor_uid != uid or row.selection.get("mode") != "reference":
        raise HealthVisionError("not_found", "参考餐单不存在或不可访问", 404)
    if not history_view and row.snapshot.get("catalog_chain_version") != REFERENCE_CATALOG_CHAIN_VERSION:
        raise HealthVisionError("reference_chain_unverified", "旧餐单缺少商城分类和商品核对回执，请重新安排", 410)
    from yuxi.services.health_consultation_service import require_consultation
    from yuxi.repositories.health_task_repository import HealthTaskRepository
    from yuxi.storage.postgres.models_business import AgentRun

    run = await session.get(AgentRun, row.run_id)
    if run is None or run.uid != uid or run.status != "completed":
        raise HealthVisionError("reference_not_completed", "参考餐单尚未完成发布", 409)
    await session.refresh(run, ["input_payload"])
    if history_view:
        from yuxi.repositories.health_consultation_repository import HealthConsultationRepository

        binding = await HealthConsultationRepository(session).authorize(
            uid, run.conversation_thread_id, history_view=True
        )
        if (run.input_payload or {}).get("health_processing", {}).get("initial_selection_hash") != input_fingerprint(
            binding.initial_planner_selection
        ):
            raise HealthVisionError("source_invalidated", "参考历史所属运行与当前选择不符", 410)
    else:
        binding, _ = await require_consultation(
            session, uid, run.conversation_thread_id, expected=run.input_payload["health_processing"]
        )
    message = await HealthTaskRepository(session).final_message(run)
    await validate_reference_publication(
        session,
        run,
        binding,
        message.content,
        history_view=history_view,
        lock_family=lock_family,
        validate_commerce=validate_commerce,
    )
    payload = json.loads(message.content)
    if payload.get("preview_id") != str(preview_id):
        raise HealthVisionError("reference_receipt_invalid", "该参考结果未被当前运行最终采用", 409)
    return run, payload


async def read_reference_plan(uid, preview_id):
    """私有读取不启动模型、任务或采购写入。"""
    async with pg_manager.get_async_session_context() as session:
        _, payload = await read_reference_plan_in_session(
            session, uid, preview_id, lock_family=False, validate_commerce=False
        )
        prepared, needs_images = await reference_plan_db_media(session, payload)
    await validate_reference_commerce(payload)
    return await finalize_reference_plan_display(prepared, needs_images=needs_images)


async def validate_reference_history(session, binding, *, allow_stale_results=False, history_view=False):
    """聊天历史只展示当前来源有效的权威完成结果。"""
    from yuxi.repositories.health_task_repository import HealthTaskRepository
    from yuxi.storage.postgres.models_business import AgentRun, Conversation
    from yuxi.services.health_consultation_service import require_consultation

    conversation = await session.get(Conversation, binding.conversation_id)
    runs = (
        await session.scalars(
            select(AgentRun).where(AgentRun.conversation_id == binding.conversation_id, AgentRun.status == "completed")
        )
    ).all()
    for run in runs:
        if (
            run.uid != binding.actor_uid
            or run.agent_slug != "health-meal-planner"
            or conversation is None
            or run.conversation_thread_id != conversation.thread_id
            or (run.input_payload or {}).get("health_processing", {}).get("initial_selection_hash")
            != input_fingerprint(binding.initial_planner_selection)
        ):
            raise HealthVisionError("source_invalidated", "参考历史所属运行与当前选择不符", 410)
        message = await HealthTaskRepository(session).final_message(run)
        if not history_view:
            await require_consultation(
                session, run.uid, run.conversation_thread_id, expected=run.input_payload["health_processing"]
            )
        preview_id = json.loads(message.content).get("preview_id")
        if preview_id:
            preview = await session.get(HealthInitialPlanPreview, str(preview_id))
            if (
                preview is None
                or preview.actor_uid != run.uid
                or preview.run_id != run.id
                or preview.conversation_id != binding.conversation_id
            ):
                raise HealthVisionError("reference_receipt_invalid", "参考历史餐单不属于当前运行", 409)
            if (
                not history_view
                and (preview.snapshot or {}).get("catalog_chain_version") != REFERENCE_CATALOG_CHAIN_VERSION
            ):
                continue
        try:
            await validate_reference_publication(session, run, binding, message.content, history_view=history_view)
        except HealthVisionError as error:
            if (
                not preview_id
                or not allow_stale_results
                or error.code
                not in {
                    "reference_product_changed",
                    "reference_source_unavailable",
                    "source_invalidated",
                    "reference_restriction_conflict",
                    "reference_restriction_unverified",
                }
            ):
                raise


async def current_reference_plan(uid, family_id, plan_date):
    """只读当前家庭日期的最近已完成参考结果，不创建准备任务。"""
    from yuxi.storage.postgres.models_business import AgentRun
    from yuxi.repositories.health_task_repository import HealthTaskRepository

    stale_codes = {
        "reference_product_changed",
        "reference_source_unavailable",
        "source_invalidated",
        "reference_restriction_conflict",
        "reference_restriction_unverified",
    }
    candidate = None
    async with pg_manager.get_async_session_context() as session:
        await FamilyService(session, uid).context(family_id, lock=False)
        runs = (
            (
                await session.scalars(
                    select(AgentRun)
                    .join(HealthInitialPlanPreview, AgentRun.id == HealthInitialPlanPreview.run_id)
                    .where(
                        HealthInitialPlanPreview.actor_uid == uid,
                        AgentRun.status == "completed",
                        HealthInitialPlanPreview.selection["mode"].as_string() == "reference",
                        HealthInitialPlanPreview.selection["family_id"].as_string() == family_id,
                        HealthInitialPlanPreview.selection["plan_date"].as_string() == plan_date.isoformat(),
                    )
                    .order_by(AgentRun.finished_at.desc().nullslast(), AgentRun.created_at.desc(), AgentRun.id.desc())
                )
            )
            .unique()
            .all()
        )
        for run in runs:
            message = await HealthTaskRepository(session).final_message(run)
            selected = json.loads(message.content).get("preview_id")
            if selected:
                try:
                    _, payload = await read_reference_plan_in_session(
                        session, uid, selected, lock_family=False, validate_commerce=False
                    )
                except HealthVisionError as error:
                    if error.code in stale_codes:
                        return {"status": "needs_regeneration", "scope": "daily_reference"}
                    if error.code != "reference_chain_unverified":
                        raise
                    continue
                prepared, needs_images = await reference_plan_db_media(session, payload)
                candidate = (payload, prepared, needs_images)
                break
    if candidate is None:
        return {"status": "absent", "scope": "daily_reference"}
    payload, prepared, needs_images = candidate
    try:
        await validate_reference_commerce(payload)
        return await finalize_reference_plan_display(prepared, needs_images=needs_images)
    except HealthVisionError as error:
        if error.code in stale_codes:
            return {"status": "needs_regeneration", "scope": "daily_reference"}
        raise


def select_reference_purchase_items(plan, meal_types):
    """只返回所选餐次实际引用的商品，保留原包装建议和可核对食材。"""
    if any("ingredient_refs" not in item for item in plan["purchase_items"]):
        raise HealthVisionError("reference_items_missing", "旧餐单商品缺少食材对应，请重新生成后购买", 409)
    ingredients = {
        ingredient
        for meal in plan["meals"]
        if meal["meal_type"] in meal_types
        for dish in meal["dishes"]
        for ingredient in dish["ingredients"]
    }
    return [
        {**item, "ingredient_refs": [ref for ref in item["ingredient_refs"] if ref in ingredients]}
        for item in plan["purchase_items"]
        if any(ref in ingredients for ref in item["ingredient_refs"])
    ]


async def reference_plan_for_purchase(session, uid, preview_id, daily_plan):
    """采购绑定获授权餐次，并核对目录原谱仍与发布时一致。"""
    if daily_plan:
        from yuxi.services.daily_meal_plan_service import (
            read_published_reference_source,
            require_current_reference_purchase,
        )

        await require_current_reference_purchase(session, uid, daily_plan, preview_id)
        run, plan = await read_published_reference_source(
            session, daily_plan["family_id"], daily_plan["date"], preview_id
        )
        await require_current_reference_purchase(session, uid, daily_plan, preview_id, plan)
    else:
        run, plan = await read_reference_plan_in_session(session, uid, preview_id)

    from yuxi.services.meal_purchase_source import recipe_metadata

    food_restrictions = plan.get("food_restrictions", [])
    restrictions = reference_member_restrictions(plan["members"], food_restrictions)
    for meal in plan["meals"]:
        if daily_plan and meal["meal_type"] not in daily_plan["meal_types"]:
            continue
        for dish in meal["dishes"]:
            if dish.get("recipe_id"):
                await recipe_metadata(session, dish, restrictions, food_restrictions)
    return run, plan


async def validate_reference_purchase_source(session, source):
    """商城回源时核对实际完成结果、当前资料和选定商品事实。"""
    import time

    run, plan = await reference_plan_for_purchase(
        session, source["uid"], source["preview_id"], source.get("daily_plan")
    )
    from datetime import date
    from yuxi.services.daily_meal_plan_service import current_row, require_current_reference_purchase

    daily = source.get("daily_plan")
    if not daily:
        family_id = plan["sources"]["family_id"]
        row = await current_row(session, source["uid"], family_id, date.fromisoformat(plan["plan_date"]))
        daily = {
            "family_id": family_id,
            "date": plan["plan_date"],
            "version": row.version if row else 0,
            "meal_types": [meal["meal_type"] for meal in plan["meals"]],
        }
    # 历史卡片和已签发证明也必须回读当前餐次，不能靠省略每日版本购买旧餐。
    await require_current_reference_purchase(session, source["uid"], daily, source["preview_id"], plan)
    selected_items, _ = await reference_purchase_items(
        plan,
        source["daily_plan"]["meal_types"] if source.get("daily_plan") else [m["meal_type"] for m in plan["meals"]],
        source.get("pending_items", []),
        source.get("skipped_ingredients", []),
    )
    expected = [
        {"sku_id": str(i["sku_id"]), "quantity": i["quantity"], "facts_hash": i["facts_hash"]} for i in selected_items
    ]
    if (
        source["run_id"] != run.id
        or source["request_id"] != run.request_id
        or source["items"] != expected
        or source["source_hash"] != input_fingerprint(plan)
        or source["expires_at"] <= time.time()
    ):
        raise HealthVisionError("source_invalidated", "参考采购来源已变化或过期", 410)
    return {"available": True, "selection_mode": "reference", "items": expected}


async def publish_reference_purchase(uid, preview_id, daily_plan=None, pending_items=None, skipped_ingredients=None):
    """用户明确采购时核对补选规格，重试使用同一来源和任务号。"""
    from datetime import date, datetime, time, timedelta
    from zoneinfo import ZoneInfo
    from yuxi.services.daily_commerce_service import commerce_request
    from yuxi.services.health_commerce_service import sign_commerce_source

    async with pg_manager.get_async_session_context() as session:
        run, plan = await reference_plan_for_purchase(session, uid, preview_id, daily_plan)
        pending_items = pending_items or []
        skipped_ingredients = skipped_ingredients or []
        selected_items, catalog_version = await reference_purchase_items(
            plan,
            daily_plan["meal_types"] if daily_plan else [m["meal_type"] for m in plan["meals"]],
            pending_items,
            skipped_ingredients,
        )
        if not selected_items:
            raise HealthVisionError("reference_items_missing", "该参考餐单未选定可核对的采购商品", 409)
        items = [
            {"sku_id": str(i["sku_id"]), "quantity": i["quantity"], "facts_hash": i["facts_hash"]}
            for i in selected_items
        ]
        expiry = datetime.combine(
            date.fromisoformat(plan["plan_date"]) + timedelta(days=1), time.min, ZoneInfo("Asia/Shanghai")
        )
        source = {
            "kind": "reference_plan",
            "uid": uid,
            "preview_id": str(preview_id),
            "run_id": run.id,
            "request_id": run.request_id,
            "items": items,
            "source_hash": input_fingerprint(plan),
            "expires_at": int(expiry.timestamp()),
        }
        if pending_items or skipped_ingredients:
            source["pending_items"] = pending_items
            source["skipped_ingredients"] = skipped_ingredients
        if daily_plan is not None:
            source["daily_plan"] = daily_plan
        await validate_reference_purchase_source(session, source)
    task = str(
        uuid5(
            NAMESPACE_URL,
            "reference-purchase:"
            + str(preview_id)
            + (":" + input_fingerprint({"uid": uid, "daily_plan": daily_plan}) if daily_plan else "")
            + (
                ":" + input_fingerprint({"pending": pending_items, "skipped": skipped_ingredients})
                if pending_items or skipped_ingredients
                else ""
            ),
        )
    )
    payload = {
        "agent_task_id": task,
        "family_ref": "reference:" + str(preview_id),
        "user_ref": "uid:" + uid,
        "menu_version_ref": "reference:" + str(preview_id),
        "catalog_version": catalog_version,
        "ingredient_requirements": [],
        "items": [{"sku_id": i["sku_id"], "quantity": i["quantity"]} for i in items],
        "expires_at": expiry.isoformat(),
        "nutrition_validation": {
            "status": "reference_only",
            "validation_id": str(preview_id),
            "rules_version": "",
            "summary": "日常参考商品选择，未作营养或专业适用性审核",
        },
        "agent_source_proof": sign_commerce_source(source),
    }
    package = await commerce_request("POST", "/api/v1/integration/ai/recommendation-packages", payload, request_id=task)
    return {"preview_id": str(preview_id), "package": package}


async def reference_purchase_items(plan, meal_types, pending_items, skipped_ingredients=None):
    """只把当前餐次的已选商品和用户明确补选的候选规格送入采购。"""
    from yuxi.services.reference_recipe_matching import ingredient_food, product_food

    skipped_ingredients = skipped_ingredients or []
    food_restrictions = plan.get("food_restrictions", [])
    all_meals = {meal["meal_type"] for meal in plan["meals"]}
    items = (
        plan["purchase_items"] if set(meal_types) == all_meals else select_reference_purchase_items(plan, meal_types)
    )
    ingredients = {
        ingredient
        for meal in plan["meals"]
        if meal["meal_type"] in meal_types
        for dish in meal["dishes"]
        for ingredient in dish["ingredients"]
    }
    if plan.get("product_matches"):
        selected_products = [
            {**product, "ingredient_refs": [ref for ref in product.get("ingredient_refs", []) if ref in ingredients]}
            for product in plan["product_matches"]
            if any(ref in ingredients for ref in product.get("ingredient_refs", []))
        ]
        expected = {str(product["product_id"]) for product in selected_products}
        choice_ids = [str(choice.get("product_id") or "") for choice in pending_items]
        if not pending_items or len(choice_ids) != len(set(choice_ids)) or not set(choice_ids) <= expected:
            raise HealthVisionError("reference_purchase_choice_invalid", "请从本餐商品中选择需要购买的规格", 422)
        catalog = await current_catalog()
        current = {str(sku["sku_id"]): sku for sku in catalog["items"]}
        eligible = eligible_reference_skus(catalog["items"], food_restrictions)
        current_products = {str(item["product_id"]): item for item in group_catalog_products(eligible)}
        products = {str(product["product_id"]): product for product in selected_products}
        restrictions = reference_member_restrictions(plan["members"], food_restrictions)
        result = []
        for choice in pending_items:
            product_id = str(choice.get("product_id") or "")
            sku_id = str(choice.get("sku_id") or "")
            quantity = choice.get("quantity")
            product = products.get(product_id)
            sku = current.get(sku_id)
            if (
                product is None
                or sku is None
                or str(sku.get("product_id")) != product_id
                or not isinstance(quantity, int)
                or isinstance(quantity, bool)
                or not 1 <= quantity <= 99
                or sku.get("sale_status") != "available"
                or int(sku.get("available_quantity", 0)) < quantity
            ):
                raise HealthVisionError("reference_product_changed", "所选规格、价格或库存已变化，请重新核对", 410)
            require_reference_sku_evidence(sku, food_restrictions)
            if not same_reference_product_information(product, current_products[product_id]):
                raise HealthVisionError("reference_product_changed", "商品资料已变化，请重新安排后购买", 410)
            if reference_restriction_conflict(reference_product_composition(sku), restrictions):
                raise HealthVisionError("reference_restriction_conflict", "所选商品含已明确填写的过敏或忌口成分", 422)
            result.append({**reference_product(sku, quantity), "ingredient_refs": product["ingredient_refs"]})
        return result, catalog["version"]
    gaps = {
        gap["ingredient"]: gap
        for gap in plan.get("purchase_gaps", [])
        if gap["reason"] == "selection_pending" and gap["ingredient"] in ingredients
    }
    selected_ingredients = [choice.get("ingredient") for choice in pending_items]
    if (
        len(selected_ingredients) != len(set(selected_ingredients))
        or len(skipped_ingredients) != len(set(skipped_ingredients))
        or set(selected_ingredients) & set(skipped_ingredients)
        or set(selected_ingredients) | set(skipped_ingredients) != set(gaps)
    ):
        raise HealthVisionError("reference_purchase_choice_invalid", "请逐项选择待选食材规格或确认自行准备", 422)
    if not pending_items:
        await current_reference_items(items)
        return items, plan["catalog_version"]

    catalog = await current_catalog()
    current = {str(sku["sku_id"]): sku for sku in catalog["items"]}
    restrictions = reference_member_restrictions(plan["members"], food_restrictions)
    for item in items:
        sku = current.get(str(item["sku_id"]))
        if (
            sku is None
            or sku.get("sale_status") != "available"
            or sku.get("category_code") != item.get("category_code")
            or int(sku.get("available_quantity", 0)) < item["quantity"]
            or not same_reference_product_facts(item, sku)
        ):
            raise HealthVisionError("reference_product_changed", "参考采购的商品身份或库存已变化", 410)

    additions = {}
    for choice in pending_items:
        ingredient = choice.get("ingredient")
        sku_id = str(choice.get("sku_id") or "")
        quantity = choice.get("quantity")
        gap = gaps.get(ingredient)
        if (
            gap is None
            or not isinstance(quantity, int)
            or isinstance(quantity, bool)
            or not 1 <= quantity <= 99
            or sku_id in {str(item["sku_id"]) for item in items}
        ):
            raise HealthVisionError("reference_purchase_choice_invalid", "只能为本餐待选食材选择有效规格", 422)
        candidate = next((sku for sku in gap.get("candidates", []) if str(sku["sku_id"]) == sku_id), None)
        sku = current.get(sku_id)
        if candidate is None or sku is None:
            raise HealthVisionError("reference_product_changed", "待选商品已变化，请重新核对本餐", 410)
        if (
            sku.get("sale_status") != "available"
            or sku.get("category_code") != candidate.get("category_code")
            or int(sku.get("available_quantity", 0)) < quantity
            or input_fingerprint(product_facts(sku, include_description=True)) != candidate["facts_hash"]
            or product_food(str(sku.get("product_name") or "")) != ingredient_food(ingredient)
        ):
            raise HealthVisionError("reference_product_changed", "待选商品或库存已变化，请重新核对本餐", 410)
        if reference_restriction_conflict(reference_product_composition(sku), restrictions):
            raise HealthVisionError("reference_restriction_conflict", "所选商品含已明确填写的过敏或忌口成分", 422)
        require_reference_sku_evidence(sku, food_restrictions)
        if sku_id in additions:
            if additions[sku_id]["quantity"] != quantity:
                raise HealthVisionError("reference_purchase_choice_invalid", "同一规格的包装数量须一致", 422)
            additions[sku_id]["ingredient_refs"].append(ingredient)
        else:
            additions[sku_id] = {**reference_product(sku, quantity), "ingredient_refs": [ingredient]}
    return [*items, *additions.values()], plan["catalog_version"]
