"""参考餐单差异检查只投影菜品身份，不读取其他家庭的健康资料。"""

from datetime import date, timedelta

from sqlalchemy import or_, select, text

from yuxi.storage.postgres.models_health import (
    HealthDailyArrangement,
    HealthDailyMealPlan,
    HealthInitialPlanPreview,
)
from yuxi.storage.postgres.models_business import AgentRun


def _extract_plan_extra_meals(meal_sources, archive_meals, formal_snapshots):
    """提取未写入预览表的换菜替换菜和正式餐单，避免与参考预览重复计数。"""
    meals = []
    refs = meal_sources or {}
    archive = archive_meals or {}
    for kind in ("breakfast", "lunch", "dinner"):
        ref = refs.get(kind)
        if not isinstance(ref, dict):
            continue
        if ref.get("kind") == "selection":
            replaced = []
            for origin in ref.get("dish_sources") or []:
                if not isinstance(origin, dict):
                    continue
                if (origin.get("source") or {}).get("kind") == "replacement":
                    dish = (origin.get("snapshot") or {}).get("dish")
                    if isinstance(dish, dict):
                        replaced.append(dish)
            if replaced:
                meals.append({"meal_type": kind, "dishes": replaced})
        elif ref.get("kind") == "formal":
            snapshot = formal_snapshots.get(ref.get("id"))
            formal_meals = snapshot.get("meals", []) if isinstance(snapshot, dict) else []
            matched = next(
                (
                    item
                    for item in formal_meals
                    if isinstance(item, dict) and item.get("meal_type", item.get("type")) == kind
                ),
                None,
            )
            if matched is None:
                matched = archive.get(kind)
            if isinstance(matched, dict) and matched.get("dishes"):
                meals.append({"meal_type": kind, "dishes": list(matched["dishes"])})
    return meals


async def reference_history(session, selection, *, lock=False, run_id=None):
    """保存持有事务锁至提交，使同时生成的餐单、换菜替换菜与正式餐单均参与去重核对。"""
    if lock:
        await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('reference-variety-save', 0))"))
    day = date.fromisoformat(selection["plan_date"])
    start_day, end_day = day - timedelta(days=14), day + timedelta(days=1)
    model = HealthInitialPlanPreview
    rows = (
        await session.execute(
            select(
                model.selection["family_id"].as_string(),
                model.selection["plan_date"].as_string(),
                model.snapshot["meals"],
                model.run_id,
            )
            .outerjoin(AgentRun, AgentRun.id == model.run_id)
            .where(
                or_(AgentRun.id.is_(None), AgentRun.status.notin_(("failed", "cancelled", "interrupted"))),
                model.selection["mode"].as_string() == "reference",
                model.selection["plan_date"].as_string() >= start_day.isoformat(),
                model.selection["plan_date"].as_string() <= end_day.isoformat(),
            )
            .order_by(model.created_at.desc(), model.id.desc())
        )
    ).all()
    history = [
        (family, saved_day, meals or [])
        for family, saved_day, meals, saved_run in rows
        if run_id is None or saved_run != run_id
    ]
    family_id = selection.get("family_id")
    if family_id:
        daily_rows = (
            await session.execute(
                select(
                    HealthDailyMealPlan.family_id,
                    HealthDailyMealPlan.plan_date,
                    HealthDailyMealPlan.meal_sources,
                    HealthDailyMealPlan.archive_meals,
                ).where(
                    HealthDailyMealPlan.family_id == family_id,
                    HealthDailyMealPlan.is_shared.is_(True),
                    HealthDailyMealPlan.plan_date >= start_day,
                    HealthDailyMealPlan.plan_date <= end_day,
                )
            )
        ).all()
        formal_ids = {
            ref["id"]
            for _, _, meal_sources, _ in daily_rows
            for ref in (meal_sources or {}).values()
            if isinstance(ref, dict) and ref.get("kind") == "formal" and ref.get("id")
        }
        formal_snapshots = (
            dict(
                (
                    await session.execute(
                        select(HealthDailyArrangement.id, HealthDailyArrangement.snapshot).where(
                            HealthDailyArrangement.id.in_(formal_ids)
                        )
                    )
                ).all()
            )
            if formal_ids
            else {}
        )
        for row_family_id, row_plan_date, meal_sources, archive_meals in daily_rows:
            extra_meals = _extract_plan_extra_meals(meal_sources, archive_meals, formal_snapshots)
            if extra_meals:
                day_str = row_plan_date.isoformat() if hasattr(row_plan_date, "isoformat") else str(row_plan_date)
                history.append((row_family_id, day_str, extra_meals))
    return history


async def current_reference_menus(session, selection):
    """按每日计划真实引用逐账号还原餐次，其他账号的预览不能遮盖当前结果。"""
    rows = (
        await session.execute(
            select(
                HealthDailyMealPlan.family_id,
                HealthDailyMealPlan.actor_uid,
                HealthDailyMealPlan.meal_sources,
            ).where(
                HealthDailyMealPlan.plan_date == date.fromisoformat(selection["plan_date"]),
                HealthDailyMealPlan.is_shared.is_(True),
            )
        )
    ).all()
    ids = {ref["id"] for _, _, sources in rows for ref in (sources or {}).values() if ref.get("kind") == "reference"}
    previews = (
        dict(
            (
                await session.execute(
                    select(
                        HealthInitialPlanPreview.id,
                        HealthInitialPlanPreview.snapshot["meals"],
                    ).where(HealthInitialPlanPreview.id.in_(ids))
                )
            ).all()
        )
        if ids
        else {}
    )
    result = []
    for family, actor, sources in rows:
        meals = []
        for kind, ref in (sources or {}).items():
            if ref.get("kind") == "reference":
                meals.extend(m for m in previews.get(ref["id"], []) if m["meal_type"] == kind)
        result.append((family, actor, meals))
    return result
