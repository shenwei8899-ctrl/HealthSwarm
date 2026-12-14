"""健康咨询的会话身份及当前执行所有权查询。"""

from sqlalchemy import and_, func, or_, select, text

from yuxi.repositories.health_vision_repository import HealthVisionRepository
from yuxi.services.health_vision_types import HealthVisionError
from yuxi.storage.postgres.models_business import AgentRun, Conversation, Message, Project, TOOL_AUDIT_MESSAGE_TYPE
from yuxi.storage.postgres.models_health import (
    HealthConsultation,
    HealthDailyConversation,
    HealthSafePlannerPreview,
)
from yuxi.utils.datetime_utils import utc_now_naive

CONSULTATION_SLUG = "health-consultation"
CONSULTATION_BACKEND = "HealthConsultationAgent"
PLANNER_SLUG = "health-meal-planner"
PLANNER_BACKEND = "HealthMealPlannerAgent"
ANALYST_SLUG = "health-diet-analyst"
ANALYST_BACKEND = "HealthDietAnalystAgent"
QUALITY_SLUG = "health-quality"
QUALITY_BACKEND = "HealthQualityAgent"
PURCHASE_SLUG = "health-purchase"
PURCHASE_BACKEND = "HealthPurchaseAgent"
GLUCOSE_SLUG = "health-blood-glucose"
GLUCOSE_BACKEND = "HealthBloodGlucoseAgent"
LIPIDS_SLUG = "health-blood-lipids"
LIPIDS_BACKEND = "HealthBloodLipidsAgent"
PRESSURE_SLUG = "health-blood-pressure"
PRESSURE_BACKEND = "HealthBloodPressureAgent"
EDUCATION_HEALTH_AGENTS = frozenset((CONSULTATION_SLUG, GLUCOSE_SLUG, LIPIDS_SLUG, PRESSURE_SLUG))
STRUCTURED_HEALTH_AGENTS = frozenset((PLANNER_SLUG, ANALYST_SLUG, QUALITY_SLUG, PURCHASE_SLUG))
HEALTH_AGENT_BACKENDS = {
    CONSULTATION_SLUG: CONSULTATION_BACKEND,
    PLANNER_SLUG: PLANNER_BACKEND,
    ANALYST_SLUG: ANALYST_BACKEND,
    QUALITY_SLUG: QUALITY_BACKEND,
    PURCHASE_SLUG: PURCHASE_BACKEND,
    GLUCOSE_SLUG: GLUCOSE_BACKEND,
    LIPIDS_SLUG: LIPIDS_BACKEND,
    PRESSURE_SLUG: PRESSURE_BACKEND,
}


class HealthConsultationRepository:
    """身份来自 PG 绑定，管理员与模型均不能旁路成员授权。"""

    def __init__(self, session):
        self.session = session

    async def list_member_consultations(self, uid, member_id, *, limit, offset):
        """只查询当前账号和成员的有效咨询元数据，额外一行判断分页。"""
        result = await self.session.execute(
            select(Conversation.thread_id, HealthDailyConversation.business_date, Conversation.created_at)
            .select_from(HealthConsultation)
            .join(Conversation, Conversation.id == HealthConsultation.conversation_id)
            .join(Project, Project.id == Conversation.project_id)
            .outerjoin(
                HealthDailyConversation,
                and_(
                    HealthDailyConversation.conversation_id == Conversation.id,
                    HealthDailyConversation.actor_uid == uid,
                    HealthDailyConversation.member_id == member_id,
                ),
            )
            .where(
                HealthConsultation.actor_uid == uid,
                HealthConsultation.member_id == member_id,
                Conversation.uid == uid,
                Conversation.agent_id == CONSULTATION_SLUG,
                Conversation.status == "active",
                Project.uid == uid,
                Project.status == "active",
            )
            .order_by(Conversation.created_at.desc(), Conversation.id.desc())
            .limit(limit + 1)
            .offset(offset)
        )
        return result.all()

    async def conversation_threads(self, uid, root_thread_ids, *, extra_thread_ids=()):
        """只返回本人有效主咨询及其已绑定任务，不把本地指针当作归属。"""
        result = await self.session.execute(
            select(Conversation, HealthConsultation)
            .join(HealthConsultation, HealthConsultation.conversation_id == Conversation.id)
            .join(Project, Project.id == Conversation.project_id)
            .where(
                Conversation.uid == uid,
                HealthConsultation.actor_uid == uid,
                Conversation.status == "active",
                Project.uid == uid,
                Project.status == "active",
                or_(
                    and_(Conversation.thread_id.in_(root_thread_ids), Conversation.agent_id == CONSULTATION_SLUG),
                    and_(
                        Conversation.extra_metadata["health_conversation_root"].as_string().in_(root_thread_ids),
                        Conversation.agent_id == PLANNER_SLUG,
                    ),
                    and_(Conversation.thread_id.in_(extra_thread_ids), Conversation.agent_id == PLANNER_SLUG),
                ),
            )
            .order_by(Conversation.created_at, Conversation.id)
        )
        return result.all()

    async def first_questions(self, conversation_ids):
        """每个线程只投影第一条用户输入的短文本，不加载正文、附件或模型审计。"""
        first = (
            select(
                Message.conversation_id,
                func.substr(Message.content, 1, 1024).label("content"),
                Message.image_content.is_not(None).label("has_image"),
                Message.created_at,
                Message.id,
                func.row_number()
                .over(partition_by=Message.conversation_id, order_by=(Message.created_at, Message.id))
                .label("position"),
            )
            .where(
                Message.conversation_id.in_(conversation_ids),
                Message.role == "user",
                or_(func.trim(Message.content) != "", Message.image_content.is_not(None)),
            )
            .subquery()
        )
        return (await self.session.execute(select(first).where(first.c.position == 1))).mappings().all()

    async def lock_request(self, uid, request_id):
        """同账号同幂等键串行创建，跨成员重放也共享锁。"""
        await self.session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"health-consultation:{uid}:{request_id}"},
        )

    async def find_request(self, uid, request_id):
        """按账号查询已有绑定，不泄露其他账号幂等键。"""
        return await self.session.scalar(
            select(HealthConsultation).where(
                HealthConsultation.actor_uid == uid, HealthConsultation.request_id == request_id
            )
        )

    async def require_active_create_replay(self, binding, *, uid, member_id, request_id):
        """重放创建时只复核不可变绑定、会话和项目的当前归属。"""
        conversation = await self.session.scalar(
            select(Conversation)
            .select_from(HealthConsultation)
            .join(Conversation, Conversation.id == HealthConsultation.conversation_id)
            .join(Project, Project.id == Conversation.project_id)
            .where(
                HealthConsultation.conversation_id == binding.conversation_id,
                HealthConsultation.actor_uid == uid,
                HealthConsultation.member_id == member_id,
                HealthConsultation.request_id == request_id,
                Conversation.uid == uid,
                Conversation.status == "active",
                Project.uid == uid,
                Project.status == "active",
            )
        )
        if conversation is None:
            raise HealthVisionError("not_found", "专属咨询不存在或无权访问", 404)
        return conversation

    async def authorize_indicator_member(self, uid, member_id, *, lock=False):
        """指标专属入口只属于具备档案读取权限的本人。"""
        health = HealthVisionRepository(self.session)
        await health.authorize(member_id, uid, "ai_use", lock=lock)
        member = await health.authorize(member_id, uid, "profile_view")
        if (member.owner_uid != uid or member.relationship_label != "本人") and not await health.authorize_family_link(
            member_id, uid, lock=lock
        ):
            raise HealthVisionError("not_found", "指标记录助手仅支持自己的本人记录", 404)
        return member

    async def authorize_history(self, uid, thread_id):
        """仅历史读取允许已改版但仍获授权的来源，执行入口保持严格。"""
        from yuxi.services.reference_meal_plan_service import ReferencePlanSourceChanged

        try:
            return await self.authorize(uid, thread_id, preview_history=True, allow_stale_reference_results=True), False
        except HealthVisionError as error:
            if error.code != "profile_source_changed" and not isinstance(error, ReferencePlanSourceChanged):
                raise
        return await self.authorize(uid, thread_id, preview_history=True, history_view=True), True

    async def authorize(
        self,
        uid,
        thread_id,
        *,
        lock=False,
        preview_history=False,
        allow_stale_reference_results=False,
        history_view=False,
    ):
        """逐次验证会话、项目、账号及成员 grant，成员锁与撤回排序。"""
        binding = await self.session.scalar(
            select(HealthConsultation)
            .join(Conversation, Conversation.id == HealthConsultation.conversation_id)
            .join(Project, Project.id == Conversation.project_id)
            .where(
                Conversation.thread_id == thread_id,
                Conversation.uid == uid,
                Conversation.agent_id.in_(HEALTH_AGENT_BACKENDS),
                Conversation.status == "active",
                Project.uid == uid,
                Project.status == "active",
                HealthConsultation.actor_uid == uid,
            )
        )
        if binding is None:
            raise HealthVisionError("not_found", "专属咨询不存在或无权访问", 404)
        conversation = await self.session.get(Conversation, binding.conversation_id)
        if getattr(binding, "handoff_selection", None) is not None:
            from yuxi.services.health_handoff_service import validate_handoff_selection

            if conversation.agent_id not in {CONSULTATION_SLUG, PLANNER_SLUG}:
                raise HealthVisionError("source_invalidated", "交接不属于支持的目标角色", 410)
            await validate_handoff_selection(
                self.session, uid, binding.member_id, conversation.agent_id, binding.handoff_selection
            )
        elif preview_history:
            had_handoff = await self.session.scalar(
                select(AgentRun.id)
                .where(
                    AgentRun.conversation_id == binding.conversation_id,
                    AgentRun.input_payload["health_processing"]["handoff_selection_hash"].as_string().is_not(None),
                )
                .limit(1)
            )
            if had_handoff is not None:
                raise HealthVisionError("source_invalidated", "历史交接来源已丢失，请重新确认", 410)
        target_selection = getattr(binding, "personal_target_selection", None)
        if target_selection is not None and (
            conversation.agent_id != ANALYST_SLUG
            or any(
                getattr(binding, field, None) is not None
                for field in (
                    "family_planner_selection",
                    "initial_planner_selection",
                    "safe_planner_selection",
                    "purchase_selection",
                )
            )
        ):
            raise HealthVisionError("source_invalidated", "个人目标选择不属于唯一普通分析模式", 410)
        await self.validate_personal_target_runs(binding)
        if conversation.agent_id == PURCHASE_SLUG or getattr(binding, "purchase_selection", None) is not None:
            from yuxi.services.health_purchase_service import authorize_purchase_binding, validate_purchase_history

            if conversation.agent_id != PURCHASE_SLUG:
                raise HealthVisionError("source_invalidated", "采购选择不属于采购线程", 410)
            await authorize_purchase_binding(self.session, binding)
            if preview_history:
                await validate_purchase_history(self.session, binding)
            return binding
        if preview_history and getattr(binding, "safe_planner_selection", None) is None:
            had_safe_history = await self.session.scalar(
                select(
                    or_(
                        select(HealthSafePlannerPreview.id)
                        .where(HealthSafePlannerPreview.conversation_id == binding.conversation_id)
                        .exists(),
                        select(AgentRun.id)
                        .where(
                            AgentRun.conversation_id == binding.conversation_id,
                            AgentRun.input_payload["health_processing"]["safe_selection_hash"].as_string().is_not(None),
                        )
                        .exists(),
                    )
                )
            )
            if had_safe_history:
                raise HealthVisionError("source_invalidated", "单成员安全历史的固定选择已丢失或变更", 410)
        if getattr(binding, "safe_planner_selection", None) is not None:
            from yuxi.services.health_safe_planner_service import (
                authorize_safe_planner_binding,
                validate_safe_planner_history,
            )

            if conversation.agent_id != PLANNER_SLUG:
                raise HealthVisionError("source_invalidated", "单成员安全选择不属于配餐线程", 410)
            await authorize_safe_planner_binding(self.session, binding)
            if preview_history:
                await validate_safe_planner_history(self.session, binding)
            return binding
        if getattr(binding, "initial_planner_selection", None) is not None:
            from yuxi.services.health_initial_planner_service import authorize_initial_planner_binding
            from yuxi.services.reference_meal_plan_service import reference_binding, bound_reference_context

            if conversation.agent_id != PLANNER_SLUG or binding.family_planner_selection is not None:
                raise HealthVisionError("source_invalidated", "初始选择不属于唯一配餐模式", 410)
            if reference_binding(binding):
                await bound_reference_context(self.session, uid, binding, history_view=history_view)
                if preview_history:
                    from yuxi.services.reference_meal_plan_service import validate_reference_history

                    await validate_reference_history(
                        self.session,
                        binding,
                        allow_stale_results=allow_stale_reference_results,
                        history_view=history_view,
                    )
            else:
                await authorize_initial_planner_binding(self.session, binding)
            return binding
        if getattr(binding, "family_planner_selection", None) is not None:
            from yuxi.services.health_family_planner_service import authorize_family_planner_binding

            if conversation.agent_id != PLANNER_SLUG:
                raise HealthVisionError("source_invalidated", "家庭选择不属于配餐线程", 410)
            await authorize_family_planner_binding(self.session, binding)
            return binding
        health_repo = HealthVisionRepository(self.session)
        if conversation.agent_id in EDUCATION_HEALTH_AGENTS - {CONSULTATION_SLUG}:
            await self.authorize_indicator_member(uid, binding.member_id, lock=lock)
            scopes = ()
        else:
            await health_repo.authorize(binding.member_id, uid, "ai_use", lock=lock)
            if conversation.agent_id == CONSULTATION_SLUG:
                scopes = ()
            elif conversation.agent_id == QUALITY_SLUG:
                scopes = ("diet_edit", "profile_view")
            elif conversation.agent_id == ANALYST_SLUG:
                scopes = ("diet_edit",)
            else:
                scopes = ("report_view", "diet_edit")
            if conversation.agent_id == CONSULTATION_SLUG:
                historical_runs = (
                    await self.session.execute(
                        select(AgentRun.manifest, AgentRun.status).where(
                            AgentRun.conversation_id == binding.conversation_id
                        )
                    )
                ).all()
                prepared_tools = set()
                for manifest, status in historical_runs:
                    resources = manifest.get("resources") if isinstance(manifest, dict) else None
                    names = resources.get("tools") if isinstance(resources, dict) else None
                    if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
                        if status in {"completed", "failed", "cancelled", "interrupted"}:
                            scopes += ("report_view", "diet_edit")
                        continue
                    if "query_family_nutrition_knowledge" not in names:
                        scopes += ("report_view", "diet_edit")
                    else:
                        prepared_tools.update(names)
                used_tools = set(
                    (
                        await self.session.scalars(
                            select(Message.extra_metadata["tool_name"].as_string()).where(
                                Message.conversation_id == binding.conversation_id,
                                Message.message_type == TOOL_AUDIT_MESSAGE_TYPE,
                                Message.role == "tool",
                                Message.execution_status == "completed",
                            )
                        )
                    ).all()
                )
                used_tools.update(prepared_tools)
                if "get_confirmed_profile" in used_tools:
                    scopes += ("report_view",)
                if used_tools.intersection({"get_confirmed_diet", "get_meal_feedback"}):
                    scopes += ("diet_edit",)
                if used_tools.intersection(
                    {
                        "get_daily_meal_plan",
                        "get_complete_health_profile",
                        "get_member_weight_records",
                        "get_member_blood_pressure_records",
                        "get_member_blood_glucose_records",
                        "get_member_blood_lipids_records",
                    }
                ):
                    scopes += ("profile_view",)
        for scope in dict.fromkeys(scopes):
            await health_repo.authorize(binding.member_id, uid, scope)
        if conversation.agent_id in EDUCATION_HEALTH_AGENTS:
            from yuxi.repositories.health_family_profile_repository import HealthFamilyProfileRepository
            from yuxi.repositories.health_weight_repository import HealthWeightRepository
            from yuxi.repositories.health_blood_pressure_repository import HealthBloodPressureRepository
            from yuxi.repositories.health_blood_glucose_repository import HealthBloodGlucoseRepository
            from yuxi.repositories.health_blood_lipids_repository import HealthBloodLipidsRepository

            await HealthFamilyProfileRepository(self.session).validate_history(
                uid,
                binding,
                lock=lock,
                family_assistant=conversation.agent_id == CONSULTATION_SLUG,
                history_view=history_view,
            )
            from yuxi.services.conversation_purchase_service import validate_catalog_profile_history

            await validate_catalog_profile_history(self.session, binding, lock=lock)
            await HealthWeightRepository(self.session).validate_history(uid, binding, lock=lock)
            await HealthBloodPressureRepository(self.session).validate_history(uid, binding, lock=lock)
            await HealthBloodGlucoseRepository(self.session).validate_history(uid, binding, lock=lock)
            await HealthBloodLipidsRepository(self.session).validate_history(uid, binding, lock=lock)
            from yuxi.repositories.health_diet_correction_repository import HealthDietCorrectionRepository

            await HealthDietCorrectionRepository(self.session).validate_consultation_history(uid, binding)
        if conversation.agent_id == ANALYST_SLUG:
            from yuxi.repositories.health_diet_analysis_repository import HealthDietAnalysisRepository
            from yuxi.repositories.health_dialog_feedback_repository import HealthDialogFeedbackRepository

            feedback_repo = HealthDialogFeedbackRepository(self.session)
            selection = await feedback_repo.selection(binding)
            if target_selection is not None:
                from yuxi.services.health_agent_personal_target_service import authorize_personal_target_binding

                if selection is not None:
                    raise HealthVisionError("source_invalidated", "反馈模式不能沿用个人目标选择", 410)
                await authorize_personal_target_binding(self.session, binding)
            if selection is not None:
                await feedback_repo.validate_history(uid, binding, selection)
            else:
                await HealthDietAnalysisRepository(self.session).validate_history(uid, binding)
        elif conversation.agent_id == QUALITY_SLUG:
            from yuxi.repositories.health_quality_repository import HealthQualityRepository

            await HealthQualityRepository(self.session).validate_history(uid, binding)
        return binding

    async def validate_personal_target_runs(self, binding):
        """整线程的派生Run始终依赖固定选择，省略目标工具也不能移除依赖。"""
        from yuxi.services.health_nutrition_service import input_fingerprint

        selected = getattr(binding, "personal_target_selection", None)
        target_hash = AgentRun.input_payload["health_processing"]["personal_target_selection_hash"].as_string()
        condition = target_hash.is_not(None)
        if selected is not None:
            condition = or_(
                target_hash.is_(None),
                target_hash != input_fingerprint(selected),
                AgentRun.uid != binding.actor_uid,
                AgentRun.agent_slug != ANALYST_SLUG,
            )
        invalid = await self.session.scalar(
            select(AgentRun.id).where(AgentRun.conversation_id == binding.conversation_id, condition).limit(1)
        )
        if invalid is not None:
            raise HealthVisionError("source_invalidated", "分析运行的固定个人目标选择已丢失或变更", 410)

    async def require_attempt(self, context, *, lock=False):
        """工具与模型调用须属于当前有效 worker attempt，不接受模型身份参数。"""
        stmt = (
            select(AgentRun)
            .where(
                AgentRun.id == context.run_id,
                AgentRun.request_id == context.request_id,
                AgentRun.uid == context.uid,
                AgentRun.agent_slug.in_(HEALTH_AGENT_BACKENDS),
                AgentRun.conversation_thread_id == context.thread_id,
                AgentRun.worker_id == context.worker_id,
                AgentRun.status == "running",
                AgentRun.lease_expires_at > utc_now_naive(),
            )
            .join(Conversation, Conversation.id == AgentRun.conversation_id)
            .where(
                Conversation.agent_id == AgentRun.agent_slug,
                Conversation.thread_id == context.thread_id,
                Conversation.uid == context.uid,
            )
        )
        if lock:
            # 只锁执行Owner，避免与提交请求的Member→Conversation锁序相反。
            stmt = stmt.with_for_update(of=AgentRun)
        run = await self.session.scalar(stmt)
        if run is None:
            raise HealthVisionError("execution_not_owned", "咨询执行已失去所有权", 409)
        return run
