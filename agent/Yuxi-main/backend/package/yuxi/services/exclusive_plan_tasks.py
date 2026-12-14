"""逐日检查点与幂等导出，使用既有 Worker lease 保证旧执行者不能写回。"""

import asyncio
from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import select

from yuxi.repositories.exclusive_plan_repository import ExclusivePlanRepository
from yuxi.services.daily_commerce_service import commerce_request, current_catalog
from yuxi.services.daily_arrangement_projection import ingredient_requirements
from yuxi.services.exclusive_llm_planner import (
    collect_tier_dish_keys,
    estimate_tier_week_cost_cent,
    plan_exclusive_tier_week,
)
from yuxi.utils.logging_config import logger
from yuxi.services.exclusive_plan_generation import (
    TIERS,
    content_hash,
    generate_exclusive_day,
)
from yuxi.services.exclusive_reference_plan import (
    TIER_REFERENCE_CENTS,
    TIER_TARGETS,
    optional_exclusive_catalog,
    prepare_reference_day,
    recipe_cost_evidence,
    reference_procurement,
    validate_reference_days,
)
from yuxi.services.exclusive_plan_service import (
    PREVIEW_POLICY,
    exclusive_context,
    export_payload,
    queue_exclusive_in_session,
)
from yuxi.services.health_family_safe_plan_service import check_family_trial
from yuxi.services.health_family_meal_plan_types import FamilyMealPlanSpec
from yuxi.services.health_vision_types import HealthVisionError
from yuxi.services.reference_recipe_matching import ReferenceProductIndex
from yuxi.services.miniapp_profile_coding import prepare_daily_profile_coding
from yuxi.services.service_notice_service import require_service_notice
from yuxi.storage.postgres.manager import pg_manager
from yuxi.storage.postgres.models_health import HealthExclusivePlanGroup
from yuxi.utils.datetime_utils import utc_now_naive


async def run_exclusive_plan(context):
    """恢复已有档位检查点和导出回执；生成期间改档自动刷新重发起（上限 2 次）。"""
    uid, fid, gid = (context.payload[key] for key in ("uid", "family_id", "group_id"))
    async with pg_manager.get_async_session_context() as session:
        row = await owned_group(session, context)
        await require_service_notice(session, uid)
        policy = row.policy
        preview = policy == PREVIEW_POLICY
        catalog = row.progress.get("catalog_snapshot") if preview else None
        retired = policy.get("version") == "exclusive-reference-v2" or (
            policy.get("version") == PREVIEW_POLICY["version"] and policy != PREVIEW_POLICY
        )
    if retired:

        async def retire(session, _record):
            """旧参考任务不再补生成，保留快照供追溯。"""
            row = await owned_group(session, context, lock=True)
            row.status, row.updated_at = "stale", utc_now_naive()

        await context.run_owned_transaction(retire)
        return {"group_id": gid, "status": "stale"}
    try:
        async with pg_manager.get_async_session_context() as session:
            row = await owned_group(session, context)
            initial = await exclusive_context(
                session,
                uid,
                fid,
                policy,
                day=date.fromisoformat(row.selection["plan_date"]),
                start_date=row.selection["plan_date"],
                allow_interpretation=True,
                load_documents=not preview,
            )
            assert_basis(row, initial)
        if not preview:
            await prepare_daily_profile_coding(
                uid, initial["sources"], initial["selection"].model_dump(mode="json"), context
            )
        if preview and catalog is None:
            catalog = await optional_exclusive_catalog()

            async def save_catalog(session, _record):
                """记录可选采购快照或不可用状态，恢复时沿用相同计价依据。"""
                row = await owned_group(session, context, lock=True)
                row.progress = {**row.progress, "catalog_snapshot": catalog}

            await context.run_owned_transaction(save_catalog)

        if preview:
            image_tasks = []

            async def finish_preview(session, _record):
                """菜单完整且来源有效即可发布，不要求采购或价格完整。"""
                row = await owned_group(session, context, lock=True)
                fresh = await exclusive_context(
                    session,
                    uid,
                    fid,
                    policy,
                    day=date.fromisoformat(row.selection["plan_date"]),
                    start_date=row.selection["plan_date"],
                    load_documents=False,
                )
                assert_basis(row, fresh)
                tiers = row.progress["tiers"]
                if set(tiers) != set(TIERS) or any(
                    [entry["day"]["day_no"] for entry in tiers[tier]] != list(range(1, policy.get("day_count", 21) + 1))
                    for tier in TIERS
                ):
                    raise HealthVisionError("exclusive_incomplete", "三档计划尚未完整", 503)
                for entries in tiers.values():
                    await validate_saved_days(session, fresh, entries)
                row.status, row.updated_at = "ready", utc_now_naive()
                from yuxi.services.exclusive_plan_images import queue_plan_images
                from yuxi.services.reference_catalog_recipe import CATALOG_PREFIX

                needs_image_job = any(
                    not (str(d.get("file_id") or "").startswith(CATALOG_PREFIX) and d.get("image_url"))
                    for entries in tiers.values()
                    for entry in entries
                    for meal in entry.get("meals", [])
                    for d in meal.get("dishes", [])
                )
                if needs_image_job:
                    task, created = await queue_plan_images(session, row)
                    if created:
                        image_tasks.append(task)

            await generate_exclusive_tiers(context, uid, fid, gid, policy, catalog)
            await context.run_owned_transaction(finish_preview)
            from yuxi.services.task_service import tasker

            for task in image_tasks:
                await tasker.publish(task)
        else:
            await generate_exclusive_tiers(context, uid, fid, gid, policy, catalog)
            await publish_legacy_plans(context, uid, fid, gid, policy)
        return {"group_id": gid, "status": "ready"}
    except HealthVisionError as error:
        if preview and error.code in {"exclusive_sources_changed", "source_invalidated"}:
            requeued = []

            async def restart_on_basis_change(session, _record):
                """生成期间用户修改档案或限制时，自动刷新上下文并重排队（最多 2 次）。"""
                current_row = await owned_group(session, context, lock=True)
                restarts = int(current_row.progress.get("basis_recovery_count", 0))
                if restarts >= 2:
                    return
                anchor = date.fromisoformat(current_row.selection["plan_date"])
                fresh = await exclusive_context(
                    session,
                    uid,
                    fid,
                    policy,
                    day=anchor,
                    start_date=str(anchor),
                    allow_interpretation=True,
                    load_documents=False,
                )
                current_row.attempt += 1
                current_row.basis_hash = fresh["basis_hash"]
                current_row.selection = fresh["selection"].model_dump(mode="json")
                current_row.sources = fresh["sources"]
                current_row.status = "generating"
                current_row.progress = {
                    "tiers": {},
                    "composition": "reference",
                    "basis_recovery_count": restarts + 1,
                }
                current_row.updated_at = utc_now_naive()
                next_task = await queue_exclusive_in_session(session, current_row)
                requeued.append((next_task, current_row.attempt))

            await context.run_owned_transaction(restart_on_basis_change)
            if requeued:
                from yuxi.services.task_service import tasker

                next_task, next_attempt = requeued[0]
                await tasker.publish(next_task)
                return {"group_id": gid, "status": "requeued", "attempt": next_attempt}

        public_error = {"code": error.code, "message": error.message, "retryable": error.status >= 500}

        async def save_error(session, _record):
            """只保存业务错误投影，完整已生成档位仍用于恢复。"""
            row = await owned_group(session, context, lock=True)
            row.status = "failed"
            row.progress = {**row.progress, "error": public_error}
            row.updated_at = utc_now_naive()

        await context.run_owned_transaction(save_error)
        raise


async def generate_exclusive_tiers(context, uid, fid, seed, policy, catalog):
    """参考计划按档位独立调用模型与写入检查点；旧正式计划保留逐日恢复。"""
    cost_cache = {}
    product_index = (
        await asyncio.to_thread(ReferenceProductIndex, catalog["items"]) if policy == PREVIEW_POLICY else None
    )
    if policy == PREVIEW_POLICY:
        day_count = policy.get("day_count", 7)
        loaded_inputs = None
        tier_names = list(TIERS)
        tier_est_costs: dict[str, Decimal] = {}
        tier_dish_sets: dict[str, set[str]] = {}
        for tier_index, tier in enumerate(tier_names):
            await context.raise_if_cancelled()
            async with pg_manager.get_async_session_context() as session:
                row = await owned_group(session, context)
                all_saved_tiers = row.progress.get("tiers", {})
                previous = deepcopy(all_saved_tiers.get(tier, []))
                cross_tier_used_keys: set[str] = set()
                for other_tier, other_entries in all_saved_tiers.items():
                    if other_tier != tier:
                        cross_tier_used_keys.update(collect_tier_dish_keys(other_entries))
                prev_tier_entries = (
                    all_saved_tiers.get(tier_names[tier_index - 1]) if tier_index > 0 else None
                )
                start_str = row.selection["plan_date"]
                start_day = date.fromisoformat(start_str)
                day_seed = f"{seed}:{row.progress.get('generation', 0)}"
                if row.progress.get("price_retry"):
                    day_seed += ":retry"
                if len(previous) == day_count:
                    check_ctx = await exclusive_context(
                        session, uid, fid, policy, day=start_day, start_date=start_str, load_documents=False
                    )
                    assert_basis(row, check_ctx)
                    await validate_saved_days(session, check_ctx, previous)
                    tier_dish_sets[tier] = collect_tier_dish_keys(previous)
                    continue
                if loaded_inputs is None:
                    loaded_inputs = await exclusive_context(
                        session, uid, fid, policy, day=start_day, start_date=start_str
                    )
                else:
                    check_ctx = await exclusive_context(
                        session, uid, fid, policy, day=start_day, start_date=start_str, load_documents=False
                    )
                    assert_basis(row, check_ctx)
                assert_basis(row, loaded_inputs)
                if previous:
                    await validate_saved_days(session, loaded_inputs, previous)

            profiles_by_id = loaded_inputs.get("profiles") or {}
            min_week_est_cost_cent: Decimal | None = None
            if tier_index > 0:
                prev_tier_name = tier_names[tier_index - 1]
                if prev_tier_name in tier_est_costs:
                    min_week_est_cost_cent = tier_est_costs[prev_tier_name]
                elif prev_tier_entries:
                    min_week_est_cost_cent = await asyncio.to_thread(
                        estimate_tier_week_cost_cent,
                        prev_tier_entries,
                        catalog=catalog,
                        product_index=product_index,
                        profiles_by_id=profiles_by_id,
                    )
                    tier_est_costs[prev_tier_name] = min_week_est_cost_cent

            async def authorize_model():
                async with pg_manager.get_async_session_context() as auth_session:
                    await owned_group(auth_session, context)

            planned_entries = await plan_exclusive_tier_week(
                context,
                loaded_inputs,
                tier,
                TIERS[tier],
                TIER_REFERENCE_CENTS[tier],
                TIER_TARGETS[tier],
                day_seed,
                catalog,
                day_count=day_count,
                existing_entries=previous,
                cost_cache=cost_cache,
                product_index=product_index,
                authorize_fn=authorize_model,
                recipe_cost_fn=recipe_cost_evidence,
                procurement_fn=reference_procurement,
                excluded_dish_keys=cross_tier_used_keys,
                min_week_est_cost_cent=min_week_est_cost_cent,
            )

            async def save_tier(session, _record):
                """按档位原子写入 7 天检查点，写入前重验完整原文与来源版本。"""
                current_row = await owned_group(session, context, lock=True)
                fresh = await exclusive_context(
                    session, uid, fid, policy, day=start_day, start_date=start_str, load_documents=False
                )
                assert_basis(current_row, fresh)
                for entry in planned_entries[len(previous) :]:
                    await prepare_reference_day(session, fresh, entry, catalog, product_index=product_index)
                await validate_reference_days(session, fresh, planned_entries)
                tiers = current_row.progress.get("tiers", {})
                saved = tiers.get(tier, [])
                if len(saved) != len(previous):
                    raise HealthVisionError("exclusive_progress_conflict", "计划进度已变化，请恢复原任务", 409)
                current_row.progress = {**current_row.progress, "tiers": {**tiers, tier: planned_entries}}
                current_row.updated_at = utc_now_naive()

            await context.run_owned_transaction(save_tier)
            tier_dish_sets[tier] = collect_tier_dish_keys(planned_entries)
            tier_est_costs[tier] = await asyncio.to_thread(
                estimate_tier_week_cost_cent,
                planned_entries,
                catalog=catalog,
                product_index=product_index,
                profiles_by_id=profiles_by_id,
            )
            await context.set_progress(
                (tier_index + 1) / len(TIERS) * 90,
                "正在准备三档餐单",
            )
        if len(tier_est_costs) == len(tier_names):
            eco_std_overlap = len(tier_dish_sets.get("economy", set()) & tier_dish_sets.get("standard", set()))
            std_pre_overlap = len(tier_dish_sets.get("standard", set()) & tier_dish_sets.get("premium", set()))
            eco_pre_overlap = len(tier_dish_sets.get("economy", set()) & tier_dish_sets.get("premium", set()))
            logger.info(
                "exclusive_plan_tier_ladder group={} est_week_yuan=(economy={:.1f}, standard={:.1f}, premium={:.1f}) "
                "cross_tier_key_overlaps=(eco_std={}, std_pre={}, eco_pre={})",
                seed,
                float(tier_est_costs["economy"]) / 100.0,
                float(tier_est_costs["standard"]) / 100.0,
                float(tier_est_costs["premium"]) / 100.0,
                eco_std_overlap,
                std_pre_overlap,
                eco_pre_overlap,
            )
        return

    for tier in TIERS:
        for _ in range(policy.get("day_count", 21)):
            await context.raise_if_cancelled()
            async with pg_manager.get_async_session_context() as session:
                row = await owned_group(session, context)
                previous = deepcopy(row.progress.get("tiers", {}).get(tier, []))
                reference_composition = row.progress.get("composition") == "reference"
                day_seed = f"{seed}:{row.progress.get('generation', 0)}" if catalog is not None else seed
                if row.progress.get("price_retry"):
                    day_seed += ":retry"
                if len(previous) == policy.get("day_count", 21):
                    break
                day = date.fromisoformat(row.selection["plan_date"]) + timedelta(days=len(previous))
                inputs = await exclusive_context(
                    session, uid, fid, policy, day=day, start_date=row.selection["plan_date"]
                )
                assert_basis(row, inputs)
                await validate_saved_days(session, inputs, previous)
            stock = catalog if catalog is not None else await current_catalog()
            generated = await asyncio.to_thread(
                generate_exclusive_day,
                inputs["selection"],
                inputs["current"],
                inputs["recipes"],
                inputs["foods"],
                inputs["refs"],
                inputs["mappings"],
                stock,
                policy,
                tier,
                previous,
                day_seed,
                reference_composition=reference_composition,
                preference_members=inputs["preference_members"],
            )

            async def save_day(session, _record):
                """持有任务和推荐组行锁，写入前重验来源。"""
                current_row = await owned_group(session, context, lock=True)
                fresh = await exclusive_context(
                    session, uid, fid, policy, day=day, start_date=row.selection["plan_date"]
                )
                assert_basis(current_row, fresh)
                await validate_saved_days(session, fresh, [generated])
                tiers = current_row.progress.get("tiers", {})
                saved = tiers.get(tier, [])
                if len(saved) != len(previous):
                    raise HealthVisionError("exclusive_progress_conflict", "计划进度已变化，请恢复原任务", 409)
                current_row.progress = {**current_row.progress, "tiers": {**tiers, tier: [*saved, generated]}}
                current_row.updated_at = utc_now_naive()

            await context.run_owned_transaction(save_day)
            await context.set_progress(
                (list(TIERS).index(tier) * policy.get("day_count", 21) + len(previous) + 1)
                / (len(TIERS) * policy.get("day_count", 21))
                * 90,
                "正在准备三档餐单",
            )


async def publish_legacy_plans(context, uid, fid, gid, policy):
    """继续处理升级前已登记的商城计划。"""
    for tier in TIERS:
        await context.raise_if_cancelled()

        async def save_export(session, _record):
            """先落完整请求，商城回源验证和网络重试读取同一份内容。"""
            row = await owned_group(session, context, lock=True)
            fresh = await exclusive_context(
                session,
                uid,
                fid,
                policy,
                day=date.fromisoformat(row.selection["plan_date"]),
                start_date=row.selection["plan_date"],
            )
            assert_basis(row, fresh)
            for entries in row.progress["tiers"].values():
                await validate_saved_days(session, fresh, entries)
            progress = deepcopy(row.progress)
            progress.setdefault("exports", {}).setdefault(tier, export_payload(row, tier))
            row.progress = progress

        await context.run_owned_transaction(save_export)
        async with pg_manager.get_async_session_context() as session:
            row = await owned_group(session, context)
            payload = deepcopy(row.progress["exports"][tier])
        receipt = await commerce_request(
            "POST", "/api/v1/integration/ai/service-plans", payload, request_id=f"exclusive:{gid}:{tier}"
        )
        if receipt.get("status") != "available":
            receipt = await commerce_request(
                "POST",
                f"/api/v1/integration/ai/service-plans/{receipt['plan_sn']}/trade-validate",
                {"plan_version": receipt["plan_version"]},
                request_id=f"xp:{gid}:{tier}:r:{context.payload['attempt']}",
            )
        if receipt.get("status") != "available":
            raise HealthVisionError(
                "exclusive_trade_not_ready", "当前商品或费用尚未核对完成，已保留餐单，可稍后重试", 503
            )

        async def save_receipt(session, _record):
            """只记录商城正式返回的计划号和版本。"""
            row = await owned_group(session, context, lock=True)
            progress = deepcopy(row.progress)
            progress.setdefault("receipts", {})[tier] = {
                key: receipt[key] for key in ("plan_sn", "plan_version", "tier_code")
            }
            row.progress, row.updated_at = progress, utc_now_naive()

        await context.run_owned_transaction(save_receipt)

    async def finish(session, _record):
        """三档全部可用且来源仍有效时才发布推荐组。"""
        row = await owned_group(session, context, lock=True)
        fresh = await exclusive_context(
            session,
            uid,
            fid,
            policy,
            day=date.fromisoformat(row.selection["plan_date"]),
            start_date=row.selection["plan_date"],
        )
        assert_basis(row, fresh)
        for entries in row.progress["tiers"].values():
            await validate_saved_days(session, fresh, entries)
        if set(row.progress["receipts"]) != set(TIERS):
            raise HealthVisionError("exclusive_incomplete", "三档计划尚未完整", 503)
        row.status, row.updated_at = "ready", utc_now_naive()

    await context.run_owned_transaction(finish)


async def validate_exclusive_source(source):
    """签名校验后，回读准确推荐组和全部当前授权、食谱、配料及规则。"""
    async with pg_manager.get_async_session_context() as session:
        repo = ExclusivePlanRepository(session, source["uid"], source["family_id"])
        await repo.context()
        row = await repo.find(group_id=source["group_id"])
        tier = source["tier_code"]
        exported = row.progress.get("exports", {}).get(tier)
        if (
            not exported
            or source.get("plan_version") != 1
            or content_hash(exported) != source.get("content_hash")
            or row.basis_hash != source.get("basis_hash")
            or row.policy["version"] != source.get("policy_version")
        ):
            raise HealthVisionError("source_invalidated", "计划来源与所选版本不一致", 410)
        fresh = await exclusive_context(session, row.actor_uid, row.family_id, row.policy)
        assert_basis(row, fresh)
        entries = row.progress.get("tiers", {}).get(tier, [])
        if len(entries) != 21:
            raise HealthVisionError("source_invalidated", "计划尚未包含完整21天三餐", 410)
        await validate_saved_days(session, fresh, entries)


async def fail_exclusive_plan(session, task_record, error):
    """失联最多自动恢复两次，其余失败保留进度供用户明确重试。"""
    payload = task_record.payload
    row = await session.scalar(
        select(HealthExclusivePlanGroup)
        .where(HealthExclusivePlanGroup.id == payload["group_id"], HealthExclusivePlanGroup.actor_uid == payload["uid"])
        .with_for_update()
    )
    if row is None or row.status != "generating" or row.attempt != payload["attempt"]:
        return
    count = row.progress.get("recovery_count", 0)
    if error.startswith(("worker_lease_expired:", "worker_shutdown:")) and count < 2:
        row.attempt += 1
        row.progress = {**row.progress, "recovery_count": count + 1}
        await queue_exclusive_in_session(session, row)
    else:
        row.status = "failed"
        row.progress = {
            **row.progress,
            "error": {
                "code": "exclusive_task_failed",
                "message": "计划暂未准备完成，已有进度已保留",
                "retryable": True,
            },
        }
    row.updated_at = utc_now_naive()


async def owned_group(session, context, *, lock=False):
    """领域版本与任务 attempt 一起拒绝旧执行者。"""
    payload = context.payload
    repo = ExclusivePlanRepository(session, payload["uid"], payload["family_id"])
    await repo.context(lock=True)
    row = await repo.find(group_id=payload["group_id"], lock=lock)
    if row.attempt != payload["attempt"] or row.status != "generating":
        raise HealthVisionError("exclusive_attempt_changed", "计划任务已更新", 409)
    return row


def assert_basis(row, context):
    """相关档案或规则变化必须重新准备，不能混入旧三档结果。"""
    if row.basis_hash != context["basis_hash"]:
        raise HealthVisionError("exclusive_sources_changed", "档案或规则已变化，请重新准备专属计划", 409)


async def validate_saved_days(session, context, entries):
    """来源变化后不靠旧 passed 字段放行；重新验证保存菜单。"""
    if context.get("mode") == "reference":
        await validate_reference_days(session, context, entries)
        return
    for entry in entries:
        used = entry["candidate_sources"]["recipes"]
        if any(context["refs"].get(rid) != saved for rid, saved in used.items()):
            raise HealthVisionError("source_invalidated", "计划使用的审核食谱已变化", 410)
        spec = FamilyMealPlanSpec.model_validate(entry["spec"])
        check, sources = check_family_trial(
            context["current"], spec, entry["snapshot"], context["foods"], context["refs"]
        )
        if check["status"] != "passed" or sources != entry["candidate_sources"]:
            raise HealthVisionError("source_invalidated", "计划的饮食限制或配料来源已变化", 410)
        for meal in entry["day"]["meals"]:
            rid = meal["recipe_version_ref"]
            mapping = context["mappings"].get(rid)
            if mapping is None or mapping.recipe_hash != context["refs"][rid] or not mapping.steps:
                raise HealthVisionError("source_invalidated", "计划的食谱采购映射已变化", 410)
        # 映射编号不能依靠菜名重建；逐餐重新合并明确编码并比较。
        for meal_type in ("breakfast", "lunch", "dinner"):
            actual = ingredient_requirements(entry["snapshot"], context["mappings"], meal_type)
            expected = {}
            for meal in entry["day"]["meals"]:
                if meal["meal_type"] == meal_type:
                    for ingredient in meal["ingredient_requirements"]:
                        code = ingredient["ingredient_code"]
                        expected[code] = expected.get(code, Decimal(0)) + Decimal(ingredient["required_value"])
            if {item["ingredient_code"]: Decimal(item["required_value"]) for item in actual} != expected:
                raise HealthVisionError("source_invalidated", "计划配料的采购编码已变化", 410)
