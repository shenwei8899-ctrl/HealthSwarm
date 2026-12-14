"""每日计划的当前餐次引用；来源内容和授权仍由原业务服务拥有。"""

from uuid import uuid4

from yuxi.services.meal_archive_projection import archive_meal, merge_archive

from sqlalchemy import select, text

from yuxi.services.family_service import FamilyService
from yuxi.services.health_vision_types import HealthVisionError
from yuxi.services.reference_meal_plan_types import REFERENCE_CATALOG_CHAIN_VERSION
from yuxi.storage.postgres.manager import pg_manager
from yuxi.storage.postgres.models_health import HealthDailyArrangement, HealthDailyMealPlan, HealthInitialPlanPreview
from yuxi.utils.datetime_utils import utc_now_naive

MEALS = ("breakfast", "lunch", "dinner")


async def current_row(session, uid, family_id, day, *, lock=False, lock_family=None):
    """核对当前家庭归属，并按家庭和日期串行化写入。"""
    effective_lock_family = True if lock else lock_family
    await FamilyService(session, uid).context(family_id, lock=effective_lock_family)
    if lock:
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"daily-meal-plan:{family_id}:{day}"},
        )
    return await session.scalar(
        select(HealthDailyMealPlan).where(
            HealthDailyMealPlan.family_id == family_id,
            HealthDailyMealPlan.plan_date == day,
            HealthDailyMealPlan.is_shared.is_(True),
        )
    )


async def read_published_reference_source(
    session, family_id, day, preview_id, *, lock_family=None, validate_commerce=True
):
    """回读已纳入共享餐单的参考来源，并沿用发布者的来源校验。"""
    from yuxi.services.reference_meal_plan_service import read_reference_plan_in_session

    preview = await session.get(HealthInitialPlanPreview, preview_id)
    selection = preview.selection if preview else {}
    if selection.get("family_id") != family_id or selection.get("plan_date") != str(day):
        raise HealthVisionError("daily_plan_source_invalid", "餐单日期或家庭不一致", 409)
    return await read_reference_plan_in_session(
        session,
        preview.actor_uid,
        preview_id,
        lock_family=lock_family,
        validate_commerce=validate_commerce,
    )


async def read_published_formal_source(session, family_id, day, ref, *, lock_family=None):
    """核对共享索引指向的正式餐单来源。"""
    from yuxi.services.daily_arrangement_service import authorize_sources

    arrangement = await session.get(HealthDailyArrangement, ref["id"])
    if (
        not arrangement
        or arrangement.family_id != family_id
        or arrangement.plan_date != day
        or not arrangement.snapshot
        or arrangement.snapshot.get("version") != ref.get("version")
    ):
        raise HealthVisionError("daily_plan_source_changed", "今日计划来源已变化，请重新核对", 409)
    await authorize_sources(session, arrangement.actor_uid, arrangement, published=True, lock_family=lock_family)
    return arrangement


async def _collect_occupied_dishes(session, row, refs, sources, target_meals):
    """单餐读取时轻量收集其他餐次的菜品身份用于去重，不重验授权、媒体或商品。"""
    from yuxi.services.meal_dish_service import dish_key

    previews, arrangements, collected = {}, {}, []

    def append_dish(dish):
        if not isinstance(dish, dict):
            return
        entry = {}
        if dish.get("name"):
            entry["name"] = dish["name"]
        fid = (dish.get("source") or {}).get("file_id") or dish.get("file_id")
        if fid:
            entry["file_id"] = fid
        if entry:
            collected.append(entry)

    async def reference_dishes(ref_id, meal_kind):
        key = ("reference", ref_id, None)
        if key in sources:
            meals_list = sources[key].get("meals", [])
        else:
            if ref_id not in previews:
                previews[ref_id] = await session.get(HealthInitialPlanPreview, ref_id)
            preview = previews[ref_id]
            meals_list = (preview.snapshot or {}).get("meals", []) if preview else []
        meal = next((item for item in meals_list if item.get("meal_type", item.get("type")) == meal_kind), None)
        return (meal or {}).get("dishes", [])

    async def formal_dishes(ref_id, version, meal_kind):
        key = ("formal", ref_id, version)
        if key in sources:
            meals_list = sources[key].get("meals", [])
        else:
            if ref_id not in arrangements:
                arrangements[ref_id] = await session.get(HealthDailyArrangement, ref_id)
            arrangement = arrangements[ref_id]
            meals_list = (arrangement.snapshot or {}).get("meals", []) if arrangement else []
        meal = next((item for item in meals_list if item.get("meal_type", item.get("type")) == meal_kind), None)
        return (meal or {}).get("dishes", [])

    for kind in MEALS:
        if kind in target_meals:
            continue
        ref = refs.get(kind)
        if not ref:
            continue
        found = []
        if ref.get("kind") == "reference":
            found = list(await reference_dishes(ref["id"], kind))
        elif ref.get("kind") == "formal":
            found = list(await formal_dishes(ref["id"], ref.get("version"), kind))
        elif ref.get("kind") == "selection":
            for origin in ref.get("dish_sources") or []:
                source_info = origin.get("source") or {}
                origin_kind = source_info.get("kind")
                if origin_kind == "replacement":
                    dish = (origin.get("snapshot") or {}).get("dish")
                    if dish:
                        found.append(dish)
                elif origin.get("frozen"):
                    found.extend((origin["frozen"].get("meal") or {}).get("dishes", []))
                elif origin_kind == "reference":
                    dishes = await reference_dishes(source_info["id"], origin.get("meal_type", kind))
                    found.extend(d for d in dishes if dish_key(d) == origin.get("dish_key"))
                elif origin_kind == "formal":
                    dishes = await formal_dishes(
                        source_info["id"], source_info.get("version"), origin.get("meal_type", kind)
                    )
                    found.extend(d for d in dishes if dish_key(d) == origin.get("dish_key"))
        if not found and row:
            saved = (row.archive_meals or {}).get(kind)
            if saved:
                found = list(saved.get("dishes", []))
        for dish in found:
            append_dish(dish)
    return collected


async def read_current_plan(
    uid, family_id, day, session=None, *, meal_type=None, include_display=True, lock_family=None
):
    """回读每个来源并重验权限，结果不会触发模型或写入。"""
    import copy
    from yuxi.services import reference_meal_plan_service as reference
    from yuxi.services.meal_dish_service import attach_origins, selected_source
    from yuxi.services.reference_meal_plan_service import (
        ReferencePlanSourceChanged,
        current_reference_display_item,
    )
    from yuxi.services.reference_recipe_presentation import attach_recipe_products

    stale_codes = {
        "memory_changed",
        "profile_source_changed",
        "policy_changed",
        "reference_product_changed",
        "reference_source_unavailable",
        "reference_restriction_conflict",
        "reference_restriction_unverified",
    }
    selection_stale_codes = stale_codes | {
        "dish_members_changed",
        "dish_source_changed",
        "swap_recipe_changed",
    }

    def _build_plan_result(
        *,
        row_id,
        row_version,
        roster,
        sources,
        source_owners,
        display_reference_items,
        meals,
        needs_regeneration,
        regeneration_participants,
        pending,
        occupied_dishes,
    ):
        meals.sort(key=lambda item: MEALS.index(item["meal_type"]))
        purchase_options = []
        formal = None
        if include_display:
            for key, source in sources.items():
                selected = {
                    item["meal_type"]
                    for item in meals
                    if item["source"]["kind"] == key[0]
                    and item["source"]["id"] == key[1]
                    and item.get("purchase_ready") is not False
                }
                if not selected:
                    continue
                original = {item.get("meal_type", item.get("type")) for item in source["meals"]}
                if key[0] == "reference" and (
                    source.get("product_matches") or source.get("purchase_items") or source.get("purchase_gaps")
                ):
                    from yuxi.services.reference_meal_plan_service import select_reference_purchase_items

                    ingredients = {
                        ingredient
                        for meal in source["meals"]
                        if meal["meal_type"] in selected
                        for dish in meal["dishes"]
                        for ingredient in dish["ingredients"]
                    }
                    if source.get("product_matches"):
                        items = [
                            {
                                **product,
                                "ingredient_refs": [
                                    ref for ref in product.get("ingredient_refs", []) if ref in ingredients
                                ],
                            }
                            for product in display_reference_items[key]
                            if any(ref in ingredients for ref in product.get("ingredient_refs", []))
                        ]
                    else:
                        items = select_reference_purchase_items(
                            {**source, "purchase_items": display_reference_items[key]},
                            sorted(selected),
                        )
                    gaps = [gap for gap in source.get("purchase_gaps", []) if gap["ingredient"] in ingredients]
                    if not items and not gaps:
                        continue
                    purchase_options.append(
                        {
                            "kind": "reference",
                            "id": key[1],
                            "meal_types": sorted(selected),
                            "items": items,
                            "ingredient_labels": {
                                original: translated
                                for item in meals
                                if item["source"]["kind"] == key[0] and item["source"]["id"] == key[1]
                                for dish in item["meal"]["dishes"]
                                if dish.get("display_zh")
                                for original, translated in zip(
                                    dish["ingredients"], dish["display_zh"]["ingredients"], strict=True
                                )
                            },
                            "gaps": gaps,
                            "quantity_notice": "请选择每个商品的购买规格，结算时实时核价和校验库存。"
                            if source.get("product_matches")
                            else "数量沿用原餐单的采购建议，可能包含其他餐次份量，请核对包装数量。"
                            if selected != original
                            else "请核对商品与包装数量。",
                        }
                    )
                if key[0] == "formal" and source_owners.get(key) == uid and len(selected) == 3 and selected == original:
                    purchase_options.append(
                        {"kind": "formal", "id": key[1], "version": key[2], "meal_types": sorted(selected)}
                    )
            if len(sources) == 1 and len(meals) == 3 and not needs_regeneration:
                key, source = next(iter(sources.items()))
                if key[0] == "formal" and source_owners.get(key) == uid:
                    formal = source
            if pending and pending["status"] == "expired":
                selection = pending["selection"]
                if selection["family_id"] != family_id or selection["plan_date"] != day.isoformat():
                    raise HealthVisionError("daily_plan_request_invalid", "过期任务的家庭或日期不符", 409)
                available = {meal["meal_type"] for meal in meals}
                for kind in selection["meal_types"]:
                    if kind not in available and kind not in needs_regeneration:
                        needs_regeneration.append(kind)
                        regeneration_participants[kind] = selection["participant_ids"]
                pending = None
        result = {
            "roster": roster,
            "status": "ready" if meals else "needs_regeneration" if needs_regeneration else "absent",
            "id": row_id,
            "version": row_version,
            "date": day.isoformat(),
            "meals": meals,
            "formal_arrangement": formal,
            "purchase_options": purchase_options,
            "pending": pending,
            "needs_regeneration": needs_regeneration,
            "regeneration_participants": regeneration_participants,
        }
        if meal_type is not None:
            result["occupied_dishes"] = occupied_dishes
        return result

    if session is None:
        from yuxi.services.meal_archive_service import prepare_archive_images, resolve_archive_images
        from yuxi.services.meal_roster_service import current_roster

        effective_lock = False if lock_family is None else lock_family
        sources, staged_meals, needs_regeneration, regeneration_participants = {}, [], [], {}
        source_owners = {}
        target_meals = (meal_type,) if meal_type in MEALS else (() if meal_type is not None else MEALS)
        use_custom_media = reference.reference_meal_media is not reference._reference_meal_media_impl

        def mark_reference_regeneration_snapshot(kind, snapshot):
            """来源失效时仅提示重排，并保留已存餐单供审计。"""
            needs_regeneration.append(kind)
            old_meal = next((item for item in (snapshot or {}).get("meals", []) if item.get("meal_type") == kind), {})
            participants = old_meal.get("members", (snapshot or {}).get("members", []))
            ids = sorted(
                {str(member["id"]) for member in participants if isinstance(member, dict) and member.get("id")}
            )
            if ids:
                regeneration_participants[kind] = ids

        archive_plans, archive_pending = None, {}
        pending = None
        occupied_dishes = None
        async with pg_manager.get_async_session_context() as owned:
            row = await current_row(owned, uid, family_id, day, lock_family=effective_lock)
            row_id = row.id if row else None
            row_version = row.version if row else 0
            refs = copy.deepcopy(row.meal_sources) if row else {}
            archive_meals = copy.deepcopy(row.archive_meals or {}) if row else {}
            roster = await current_roster(owned, row)
            for kind in target_meals:
                ref = refs.get(kind)
                if not ref:
                    continue
                policy = roster.get(kind, {})
                saved = archive_meals.get(kind)
                if saved and (policy.get("execution_locked") or policy.get("status") in {"pending", "failed"}):
                    staged_meals.append(("archived", kind, ref, None, saved, None, False))
                    continue
                preview_snapshot = None
                if ref["kind"] == "reference":
                    preview = await owned.get(HealthInitialPlanPreview, ref["id"])
                    if preview is not None:
                        preview_snapshot = copy.deepcopy(preview.snapshot or {})
                    if (
                        preview is not None
                        and preview.selection.get("family_id") == family_id
                        and preview.selection.get("plan_date") == day.isoformat()
                        and (preview.snapshot or {}).get("catalog_chain_version") != REFERENCE_CATALOG_CHAIN_VERSION
                    ):
                        mark_reference_regeneration_snapshot(kind, preview_snapshot)
                        continue
                key = (ref["kind"], ref["id"], ref.get("version"))
                selection_tasks = []
                if key not in sources:
                    if ref["kind"] == "reference":
                        try:
                            run, source = await read_published_reference_source(
                                owned,
                                family_id,
                                day,
                                ref["id"],
                                lock_family=effective_lock,
                                validate_commerce=False,
                            )
                            source_owners[key] = run.uid
                        except HealthVisionError as error:
                            if preview_snapshot is None or (
                                not isinstance(error, ReferencePlanSourceChanged) and error.code not in stale_codes
                            ):
                                raise
                            mark_reference_regeneration_snapshot(kind, preview_snapshot)
                            continue
                        if (
                            source.get("plan_date") != day.isoformat()
                            or source.get("sources", {}).get("family_id") != family_id
                        ):
                            raise HealthVisionError("daily_plan_source_invalid", "餐单日期或家庭不一致", 409)
                    elif ref["kind"] == "formal":
                        try:
                            arrangement = await read_published_formal_source(
                                owned, family_id, day, ref, lock_family=effective_lock
                            )
                        except HealthVisionError as error:
                            if error.status == 403:
                                raise
                            saved = archive_meals.get(kind)
                            if not saved:
                                raise
                            needs_regeneration.append(kind)
                            regeneration_participants[kind] = [member["id"] for member in saved.get("members", [])]
                            continue
                        source = copy.deepcopy(arrangement.snapshot)
                        source_owners[key] = arrangement.actor_uid
                    elif ref["kind"] == "selection":
                        try:
                            source = await selected_source(
                                owned,
                                uid,
                                family_id,
                                ref,
                                kind,
                                lock_family=effective_lock,
                                defer_external=selection_tasks,
                            )
                        except HealthVisionError as error:
                            if (
                                not isinstance(error, ReferencePlanSourceChanged)
                                and error.code not in selection_stale_codes
                            ):
                                raise
                            needs_regeneration.append(kind)
                            regeneration_participants[kind] = ref["member_ids"]
                            continue
                        source_owners[key] = source.get("source_owner")
                    else:
                        raise HealthVisionError("daily_plan_source_invalid", "今日计划来源无法核对", 409)
                    sources[key] = source
                source = sources[key]
                meal = next((item for item in source["meals"] if item.get("meal_type", item.get("type")) == kind), None)
                if meal is None:
                    raise HealthVisionError("daily_plan_source_invalid", "今日计划餐次无法核对", 409)
                if ref["kind"] == "reference" and include_display:
                    try:
                        meal = (
                            await reference.reference_meal_media(owned, meal)
                            if use_custom_media
                            else await reference.reference_meal_db_media(owned, meal)
                        )
                    except HealthVisionError as error:
                        if preview_snapshot is None or (
                            not isinstance(error, ReferencePlanSourceChanged) and error.code not in stale_codes
                        ):
                            raise
                        mark_reference_regeneration_snapshot(kind, preview_snapshot)
                        continue
                    staged_meals.append(
                        ("reference", kind, ref, key, meal, preview_snapshot, not use_custom_media)
                    )
                elif ref["kind"] == "reference":
                    staged_meals.append(("reference", kind, ref, key, copy.deepcopy(meal), preview_snapshot, False))
                elif ref["kind"] == "selection":
                    staged_meals.append(("selection", kind, ref, key, meal, selection_tasks, False))
                else:
                    staged_meals.append(("formal", kind, ref, key, copy.deepcopy(meal), None, False))
            if include_display and row and archive_meals:
                archive_plans, archive_pending = await prepare_archive_images(owned, [row])
            if include_display and row:
                pending = await pending_request(owned, row, viewer_uid=uid)
            if meal_type is not None:
                occupied_dishes = await _collect_occupied_dishes(owned, row, refs, sources, target_meals)

        # 数据库连接和事务已释放；商城 HTTP 与对象存储图片探测均在事务外执行。
        meals, display_reference_items, validated_reference_keys = [], {}, set()
        archived_entries = []
        for entry_kind, kind, ref, key, meal, extra, needs_images in staged_meals:
            if entry_kind == "archived":
                item = {
                    "meal_type": kind,
                    "source": ref,
                    "meal": meal,
                    "members": meal.get("members", []),
                    "purchase_ready": False,
                }
                meals.append(item)
                archived_entries.append(item)
                continue
            source = sources[key]
            if entry_kind == "reference":
                preview_snapshot = extra
                try:
                    if include_display:
                        if needs_images:
                            meal = await reference.attach_reference_meal_images(meal)
                        if key not in display_reference_items:
                            if source.get("product_matches"):
                                display_reference_items[key] = await reference.current_reference_products(
                                    source["product_matches"], source.get("food_restrictions", [])
                                )
                            else:
                                current_products = await reference.current_reference_items(
                                    source.get("purchase_items", [])
                                )
                                display_reference_items[key] = [
                                    current_reference_display_item(p, current_products[str(p["sku_id"])])
                                    for p in source.get("purchase_items", [])
                                ]
                        meal = attach_recipe_products(meal, display_reference_items[key])
                    elif key not in validated_reference_keys:
                        await reference.validate_reference_commerce(source)
                        validated_reference_keys.add(key)
                except HealthVisionError as error:
                    if preview_snapshot is None or (
                        not isinstance(error, ReferencePlanSourceChanged) and error.code not in stale_codes
                    ):
                        raise
                    mark_reference_regeneration_snapshot(kind, preview_snapshot)
                    continue
                meal = attach_origins(meal, ref, day, kind)
            elif entry_kind == "selection":
                selection_tasks = extra
                try:
                    for task in selection_tasks:
                        await task()
                except HealthVisionError as error:
                    if not isinstance(error, ReferencePlanSourceChanged) and error.code not in selection_stale_codes:
                        raise
                    needs_regeneration.append(kind)
                    regeneration_participants[kind] = ref["member_ids"]
                    continue
            else:
                meal = attach_origins(meal, ref, day, kind)
            members = meal.get("members", source.get("members", []))
            if source_owners.get(key) != uid:
                members = [{"id": member["id"], "name": member["name"]} for member in members]
                meal = shared_meal_view(meal, members)
            meals.append(
                {
                    "meal_type": kind,
                    "source": ref,
                    "meal": meal,
                    "members": members,
                }
            )
        for kind in needs_regeneration:
            saved = archive_meals.get(kind)
            if saved and not any(item["meal_type"] == kind for item in meals):
                item = {
                    "meal_type": kind,
                    "source": refs[kind],
                    "meal": saved,
                    "members": saved.get("members", []),
                    "purchase_ready": False,
                }
                meals.append(item)
                archived_entries.append(item)
        if archived_entries and include_display and archive_plans is not None:
            displayed = (await resolve_archive_images(archive_plans, archive_pending))[0]
            by_kind = {meal["meal_type"]: meal for meal in displayed["meals"]}
            for item in archived_entries:
                item["meal"] = by_kind[item["meal_type"]]
        return _build_plan_result(
            row_id=row_id,
            row_version=row_version,
            roster=roster,
            sources=sources,
            source_owners=source_owners,
            display_reference_items=display_reference_items,
            meals=meals,
            needs_regeneration=needs_regeneration,
            regeneration_participants=regeneration_participants,
            pending=pending,
            occupied_dishes=occupied_dishes,
        )

    effective_lock = None if lock_family is None else lock_family
    row = await current_row(session, uid, family_id, day, lock_family=effective_lock)
    refs = dict(row.meal_sources) if row else {}
    sources, meals, needs_regeneration, regeneration_participants = {}, [], [], {}
    display_reference_items, source_owners = {}, {}
    target_meals = (meal_type,) if meal_type in MEALS else (() if meal_type is not None else MEALS)

    def mark_reference_regeneration(kind, preview):
        """来源失效时仅提示重排，并保留已存餐单供审计。"""
        needs_regeneration.append(kind)
        old_meal = next((item for item in preview.snapshot.get("meals", []) if item.get("meal_type") == kind), {})
        participants = old_meal.get("members", preview.snapshot.get("members", []))
        ids = sorted({str(member["id"]) for member in participants if isinstance(member, dict) and member.get("id")})
        if ids:
            regeneration_participants[kind] = ids

    from yuxi.services.meal_roster_service import current_roster

    roster = await current_roster(session, row)
    for kind in target_meals:
        ref = refs.get(kind)
        if not ref:
            continue
        policy = roster.get(kind, {})
        saved = (row.archive_meals or {}).get(kind) if row else None
        if saved and (policy.get("execution_locked") or policy.get("status") in {"pending", "failed"}):
            meals.append(
                {
                    "meal_type": kind,
                    "source": ref,
                    "meal": saved,
                    "members": saved.get("members", []),
                    "purchase_ready": False,
                }
            )
            continue
        if ref["kind"] == "reference":
            preview = await session.get(HealthInitialPlanPreview, ref["id"])
            if (
                preview is not None
                and preview.selection.get("family_id") == family_id
                and preview.selection.get("plan_date") == day.isoformat()
                and (preview.snapshot or {}).get("catalog_chain_version") != REFERENCE_CATALOG_CHAIN_VERSION
            ):
                mark_reference_regeneration(kind, preview)
                continue
        key = (ref["kind"], ref["id"], ref.get("version"))
        if key not in sources:
            if ref["kind"] == "reference":
                try:
                    run, source = await read_published_reference_source(
                        session, family_id, day, ref["id"], lock_family=effective_lock
                    )
                    source_owners[key] = run.uid
                except HealthVisionError as error:
                    if preview is None or (
                        not isinstance(error, ReferencePlanSourceChanged) and error.code not in stale_codes
                    ):
                        raise
                    mark_reference_regeneration(kind, preview)
                    continue
                if (
                    source.get("plan_date") != day.isoformat()
                    or source.get("sources", {}).get("family_id") != family_id
                ):
                    raise HealthVisionError("daily_plan_source_invalid", "餐单日期或家庭不一致", 409)
            elif ref["kind"] == "formal":
                try:
                    arrangement = await read_published_formal_source(
                        session, family_id, day, ref, lock_family=effective_lock
                    )
                except HealthVisionError as error:
                    if error.status == 403:
                        raise
                    saved = (row.archive_meals or {}).get(kind)
                    if not saved:
                        raise
                    needs_regeneration.append(kind)
                    regeneration_participants[kind] = [member["id"] for member in saved.get("members", [])]
                    continue
                source = arrangement.snapshot
                source_owners[key] = arrangement.actor_uid
            elif ref["kind"] == "selection":
                try:
                    source = await selected_source(
                        session, uid, family_id, ref, kind, lock_family=effective_lock
                    )
                except HealthVisionError as error:
                    if not isinstance(error, ReferencePlanSourceChanged) and error.code not in selection_stale_codes:
                        raise
                    needs_regeneration.append(kind)
                    regeneration_participants[kind] = ref["member_ids"]
                    continue
                source_owners[key] = source.get("source_owner")
            else:
                raise HealthVisionError("daily_plan_source_invalid", "今日计划来源无法核对", 409)
            sources[key] = source
        source = sources[key]
        meal = next((item for item in source["meals"] if item.get("meal_type", item.get("type")) == kind), None)
        if meal is None:
            raise HealthVisionError("daily_plan_source_invalid", "今日计划餐次无法核对", 409)
        if ref["kind"] == "reference" and include_display:
            try:
                meal = await reference.reference_meal_media(session, meal)
                if key not in display_reference_items:
                    if source.get("product_matches"):
                        display_reference_items[key] = await reference.current_reference_products(
                            source["product_matches"], source.get("food_restrictions", [])
                        )
                    else:
                        current_products = await reference.current_reference_items(source.get("purchase_items", []))
                        display_reference_items[key] = [
                            current_reference_display_item(p, current_products[str(p["sku_id"])])
                            for p in source.get("purchase_items", [])
                        ]
                meal = attach_recipe_products(meal, display_reference_items[key])
            except HealthVisionError as error:
                if preview is None or (
                    not isinstance(error, ReferencePlanSourceChanged) and error.code not in stale_codes
                ):
                    raise
                mark_reference_regeneration(kind, preview)
                continue
        if ref["kind"] != "selection":
            meal = attach_origins(meal, ref, day, kind)
        members = meal.get("members", source.get("members", []))
        if source_owners.get(key) != uid:
            members = [{"id": member["id"], "name": member["name"]} for member in members]
            meal = shared_meal_view(meal, members)
        meals.append(
            {
                "meal_type": kind,
                "source": ref,
                "meal": meal,
                "members": members,
            }
        )
    # 来源变化阻止采购，但最后成功的菜谱仍可在首页和归档中查看。
    for kind in needs_regeneration:
        saved = (row.archive_meals or {}).get(kind) if row else None
        if saved and not any(item["meal_type"] == kind for item in meals):
            meals.append(
                {
                    "meal_type": kind,
                    "source": refs[kind],
                    "meal": saved,
                    "members": saved.get("members", []),
                    "purchase_ready": False,
                }
            )
    saved_items = [item for item in meals if row and item["meal"] is (row.archive_meals or {}).get(item["meal_type"])]
    if saved_items and include_display:
        from yuxi.services.meal_archive_service import archive_with_images

        displayed = (await archive_with_images(session, [row]))[0]
        by_kind = {meal["meal_type"]: meal for meal in displayed["meals"]}
        for item in saved_items:
            item["meal"] = by_kind[item["meal_type"]]
    pending = await pending_request(session, row, viewer_uid=uid) if (include_display and row) else None
    occupied_dishes = (
        await _collect_occupied_dishes(session, row, refs, sources, target_meals) if meal_type is not None else None
    )
    return _build_plan_result(
        row_id=row.id if row else None,
        row_version=row.version if row else 0,
        roster=roster,
        sources=sources,
        source_owners=source_owners,
        display_reference_items=display_reference_items,
        meals=meals,
        needs_regeneration=needs_regeneration,
        regeneration_participants=regeneration_participants,
        pending=pending,
        occupied_dishes=occupied_dishes,
    )


def dish_swappable(dish, meal_type, plan, meal_item=None):
    """公开单菜可换菜标记，不泄露服务端内部来源回执。"""
    if meal_type in (plan.get("needs_regeneration") or []):
        return False
    if meal_item and meal_item.get("purchase_ready") is False:
        return False
    policy = (plan.get("roster") or {}).get(meal_type) or {}
    if policy.get("execution_locked") or policy.get("status") in {"pending", "failed"}:
        return False
    origin = dish.get("origin") or {}
    anchor = origin.get("anchor") if (origin.get("source") or {}).get("kind") == "replacement" else origin
    return (anchor.get("source") or {}).get("kind") == "reference"


def daily_plan_response(plan):
    """只返回页面所需的来源标识，保留服务端内部的原始回执。"""
    from yuxi.services.reference_catalog_recipe import catalog_cover_display

    meals = []
    for item in plan["meals"]:
        ref = {key: value for key, value in item["source"].items() if key in {"kind", "id", "version"}}
        meal = {key: value for key, value in item["meal"].items() if key != "dishes"}
        meal["dishes"] = [
            {
                **catalog_cover_display(
                    {key: value for key, value in dish.items() if key not in {"origin", "recipe_image_key"}}
                ),
                "swappable": dish_swappable(dish, item["meal_type"], plan, item),
            }
            for dish in item["meal"]["dishes"]
        ]
        meals.append({**item, "source": ref, "meal": meal})
    return {**plan, "meals": meals}


async def read_shared_formal_meal(uid, family_id, day, arrangement_id, version, daily_version, meal_type):
    """只返回共享餐单当前版本中对应的正式餐次。"""
    ref = {"kind": "formal", "id": arrangement_id, "version": version}
    async with pg_manager.get_async_session_context() as session:
        await require_formal_current_in_session(
            session, uid, family_id, day, arrangement_id, version, daily_version, [meal_type]
        )
        arrangement = await read_published_formal_source(session, family_id, day, ref)
        meal = next((item for item in arrangement.snapshot["meals"] if item["type"] == meal_type), None)
    if meal is None:
        raise HealthVisionError("daily_plan_source_changed", "所选餐次已调整，请重新读取", 409)
    if arrangement.actor_uid != uid:
        members = [{"id": member["id"], "name": member["name"]} for member in meal.get("members", [])]
        meal = shared_meal_view(meal, members)
    return {
        "arrangement_id": arrangement_id,
        "version": version,
        "meal": meal,
        "analysis": arrangement.snapshot.get("analysis") if arrangement.actor_uid == uid else None,
    }


def shared_meal_view(meal, members):
    """保留家庭餐单内容，隐藏生成来源中的个人资料和发起人的采购回执。"""
    public = {key: value for key, value in meal.items() if key not in {"nutritionSource", "purchase"}}
    from yuxi.services.reference_serving import public_serving_suggestion

    public["dishes"] = [
        {**dish, "serving_suggestion": public_serving_suggestion(dish.get("serving_suggestion"))}
        if dish.get("serving_suggestion")
        else dish
        for dish in meal.get("dishes", [])
    ]
    return {**public, "members": members, "memberNotes": []}


async def pending_request(session, row, *, viewer_uid=None):
    """请求与运行表持有终态；索引只保存可恢复的请求身份。"""
    from yuxi.storage.postgres.models_business import AgentRun, AgentRunRequest

    saved = row.pending or {}
    if not saved.get("request_id"):
        return None
    request = await session.scalar(select(AgentRunRequest).where(AgentRunRequest.request_id == saved["request_id"]))
    actor_uid = saved.get("actor_uid", row.actor_uid)
    if request is None or request.uid != actor_uid or request.conversation_thread_id != saved.get("thread_id"):
        raise HealthVisionError("daily_plan_request_invalid", "饮食计划请求无法核对", 409)
    run = await session.get(AgentRun, request.dispatched_run_id) if request.dispatched_run_id else None
    status = run.status if run is not None else request.status
    if viewer_uid is not None and viewer_uid != actor_uid:
        if status in {"queued", "dispatched", "pending", "running", "cancel_requested"}:
            return {"status": status}
        return None
    result = {"request_id": request.request_id, "thread_id": request.conversation_thread_id, "status": status}
    if (
        status == "failed"
        and run
        and run.error_type in {"reference_coverage_unavailable", "reference_search_exhausted"}
    ):
        from yuxi.services.health_task_service import read_health_task_in_session

        task = await read_health_task_in_session(session, actor_uid, request.request_id)
        result["failure_message"] = task.result.message
    if status == "completed":
        from yuxi.services.health_task_service import read_health_task_in_session

        from yuxi.services.reference_meal_plan_service import ReferencePlanSourceChanged

        try:
            task = await read_health_task_in_session(session, actor_uid, request.request_id)
        except ReferencePlanSourceChanged as error:
            return {**result, "status": "expired", "selection": error.selection}
        if task.result and task.result.result_type == "needs_input":
            result.update(
                status="needs_input",
                questions=task.result.questions,
                member_id=task.member_id,
                selection=saved.get("selection"),
            )
        elif task.result and task.result.result_type == "meal_plan_candidates":
            result.update(
                status="reference_candidates",
                member_id=task.member_id,
                selection=saved.get("selection"),
            )
    return result


async def reserve_reference_request(session, uid, binding, request):
    """同一账号、家庭、日期只登记一个未结束的计划任务。"""
    from datetime import date
    from yuxi.services.reference_meal_plan_service import reference_binding

    if not reference_binding(binding):
        return
    selection = binding.initial_planner_selection["selection"]
    base = selection.get("daily_base_version")
    day, family_id = date.fromisoformat(selection["plan_date"]), selection["family_id"]
    row = await current_row(session, uid, family_id, day, lock=True)
    if base is None:
        base = row.version if row else 0
    if (row.version if row else 0) != base:
        raise HealthVisionError("daily_plan_version_changed", "饮食计划已更新，请重新读取后操作", 409)
    if row:
        pending = await pending_request(session, row, viewer_uid=uid)
        if (
            pending
            and pending.get("request_id") != request.request_id
            and pending["status"] in {"queued", "dispatched", "pending", "running", "cancel_requested"}
        ):
            raise HealthVisionError("daily_plan_busy", "该日饮食计划正在生成，请读取已有任务", 423)
    else:
        row = HealthDailyMealPlan(
            id=str(uuid4()), actor_uid=uid, family_id=family_id, plan_date=day, version=0, meal_sources={}, pending={}
        )
        session.add(row)
    row.pending = {
        "actor_uid": uid,
        "request_id": request.request_id,
        "thread_id": request.conversation_thread_id,
        "selection": {**selection, "daily_base_version": base},
    }


async def require_current_reference_purchase(session, uid, daily, preview_id, plan=None):
    """采购餐次必须仍属于当前每日版本的同一参考来源。"""
    from datetime import date

    day = date.fromisoformat(daily["date"])
    if plan is not None and (plan["plan_date"] != daily["date"] or plan["sources"]["family_id"] != daily["family_id"]):
        raise HealthVisionError("daily_plan_source_invalid", "采购餐单日期或家庭不符", 409)
    row = await current_row(session, uid, daily["family_id"], day)
    if (row.version if row else 0) != daily["version"]:
        raise HealthVisionError("daily_plan_version_changed", "饮食计划已更新，请重新核对采购", 409)
    refs = dict(row.meal_sources) if row else {}
    if any(
        refs.get("_roster", {}).get(m, {}).get("status") in {"pending", "failed"} for m in daily.get("meal_types", [])
    ):
        raise HealthVisionError("roster_not_ready", "成员更新尚未完成，请核对后再采购", 409)
    selected = {meal for meal, ref in refs.items() if ref.get("kind") == "reference" and ref.get("id") == preview_id}
    requested = daily.get("meal_types", [])
    if (
        not requested
        or len(requested) != len(set(requested))
        or not set(requested).issubset(selected)
        or (plan is not None and not selected.issubset({meal["meal_type"] for meal in plan["meals"]}))
    ):
        raise HealthVisionError("daily_plan_source_changed", "采购来源中的餐次已变化，请重新核对", 409)


async def require_formal_current_in_session(
    session, uid, family_id, day, arrangement_id, version, daily_version, meals
):
    """正式餐次详情、成员调整和采购都绑定同一每日版本。"""
    row = await current_row(session, uid, family_id, day)
    if (row.version if row else 0) != daily_version:
        raise HealthVisionError("daily_plan_version_changed", "饮食计划已更新，请重新读取", 409)
    refs = dict(row.meal_sources) if row else {}
    if any(refs.get("_roster", {}).get(m, {}).get("status") in {"pending", "failed"} for m in meals):
        raise HealthVisionError("roster_not_ready", "成员更新尚未完成，请核对后再操作", 409)
    expected = {"kind": "formal", "id": arrangement_id, "version": version}
    if any(refs.get(meal) != expected for meal in meals):
        raise HealthVisionError("daily_plan_source_changed", "所选餐次已调整，请重新读取", 409)


async def require_formal_current(uid, family_id, day, arrangement_id, version, daily_version, meals):
    """HTTP调用方复用当前计划校验。"""
    async with pg_manager.get_async_session_context() as session:
        await require_formal_current_in_session(
            session, uid, family_id, day, arrangement_id, version, daily_version, meals
        )


async def publish_reference_in_session(session, run, content):
    """完成事务中按初始版本替换选定餐次，不写入其他餐次。"""
    import json
    from yuxi.services.health_consultation_service import require_consultation
    from yuxi.services.reference_meal_plan_service import reference_binding

    processing = (run.input_payload or {}).get("health_processing")
    if not isinstance(processing, dict) or not processing.get("initial_selection_hash"):
        return
    binding, _ = await require_consultation(
        session, run.uid, run.conversation_thread_id, expected=processing, lock=True
    )
    if not reference_binding(binding):
        return
    selection = binding.initial_planner_selection["selection"]
    base = selection.get("daily_base_version")
    preview_id = json.loads(content).get("preview_id")
    if not preview_id:
        return
    preview = await session.get(HealthInitialPlanPreview, preview_id)
    if preview is None or preview.run_id != run.id:
        raise HealthVisionError("daily_plan_source_invalid", "餐单结果不属于当前任务", 409)
    from datetime import date

    day = date.fromisoformat(selection["plan_date"])
    family_id = selection["family_id"]
    row = await current_row(session, run.uid, family_id, day, lock=True)
    if base is None:
        pending = row.pending if row else {}
        if pending.get("request_id") != run.request_id:
            return
        base = pending["selection"]["daily_base_version"]
    current_version = row.version if row else 0
    if current_version != base:
        raise HealthVisionError("daily_plan_version_changed", "今日计划已有更新，请重新读取后调整", 409)
    from yuxi.repositories.reference_variety_repository import reference_history, current_reference_menus
    from yuxi.services.reference_recipe_variety import validate_variety

    history = await reference_history(session, selection, lock=True, run_id=run.id)
    menus = await current_reference_menus(session, selection)
    validate_variety(history, selection, preview.snapshot["meals"], current_menus=menus, actor_uid=run.uid)
    refs = dict(row.meal_sources) if row else {}
    if row is None:
        row = HealthDailyMealPlan(
            id=str(uuid4()), actor_uid=run.uid, family_id=family_id, plan_date=day, version=0, meal_sources={}
        )
        session.add(row)
    from yuxi.services.recipe_translation_service import attach_chinese_display

    published_types = {meal["meal_type"] for meal in preview.snapshot["meals"]}
    if published_types != set(selection["meal_types"]):
        raise HealthVisionError("daily_plan_scope_invalid", "生成结果餐次与请求不一致", 409)
    from yuxi.services.meal_roster_service import verify_roster_publish

    await verify_roster_publish(session, row, published_types, selection["participant_ids"])
    refs = dict(row.meal_sources)
    for meal in preview.snapshot["meals"]:
        merge_archive(row, [await attach_chinese_display(session, meal)], preview.snapshot.get("members", []))
        refs[meal["meal_type"]] = {"kind": "reference", "id": preview_id}
    row.meal_sources, row.version, row.updated_at = refs, current_version + 1, utc_now_naive()
    if (row.pending or {}).get("request_id") == run.request_id:
        row.pending = {}


async def publish_formal_in_session(session, uid, family_id, day, arrangement, base, changed_meal):
    """正式安排完成时更新同一索引，并保留其他独立来源的餐次。"""
    if base is None:
        return
    row = await current_row(session, uid, family_id, day, lock=True)
    version = row.version if row else 0
    if version != base:
        raise HealthVisionError("daily_plan_version_changed", "饮食计划已有更新，请重新读取后调整", 409)
    refs = dict(row.meal_sources) if row else {}
    if row is None:
        row = HealthDailyMealPlan(
            id=str(uuid4()), actor_uid=uid, family_id=family_id, plan_date=day, version=0, meal_sources={}
        )
        session.add(row)
    from yuxi.services.meal_roster_service import verify_roster_publish

    for saved_meal in arrangement.snapshot["meals"]:
        kind = saved_meal.get("meal_type", saved_meal.get("type"))
        if not changed_meal or kind == changed_meal:
            await verify_roster_publish(session, row, [kind], [m["id"] for m in saved_meal.get("members", [])])
    refs = dict(row.meal_sources)
    source = {"kind": "formal", "id": arrangement.id, "version": arrangement.snapshot["version"]}
    for meal in MEALS:
        previous = refs.get(meal, {})
        saved_meal = next(
            item for item in arrangement.snapshot["meals"] if item.get("meal_type", item.get("type")) == meal
        )
        if not changed_meal or meal == changed_meal:
            refs[meal] = source
            merge_archive(row, [saved_meal], arrangement.snapshot.get("members", []))
        elif (
            previous.get("kind") == "formal"
            and previous.get("id") == arrangement.id
            and (row.archive_meals or {}).get(meal) == archive_meal(saved_meal, arrangement.snapshot.get("members", []))
        ):
            # 未改餐次只有展示内容及成员一致时才沿用新版本。
            refs[meal] = source
    row.meal_sources, row.version, row.updated_at = refs, version + 1, utc_now_naive()
