"""健康咨询处理审批、最小投影和实际受限执行图的本地验证。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import ValidationError

from yuxi.agents.buildin.health_consultation.graph import HealthConsultationAgent
from yuxi.agents.context import BaseContext
from yuxi.agents.toolkits.health import get_confirmed_diet, get_confirmed_profile, get_daily_meal_plan
from yuxi.services import health_consultation_service as service
from yuxi.services.health_vision_types import ConsultationInput, HealthVisionError, VisionConfigurationInput
from yuxi.utils.datetime_utils import utc_now_naive


def test_tool_schema_has_no_identity_and_rejects_extra_arguments():
    """模型参数不能指定账号、成员、线程或覆盖 runtime。"""
    for tool in (get_confirmed_profile, get_confirmed_diet):
        schema = tool.tool_call_schema.model_json_schema()
        assert schema["properties"] == {}
        assert tool.args_schema.model_config["extra"] == "forbid"
        for field in ("member_id", "uid", "thread_id", "runtime"):
            with pytest.raises(ValidationError):
                tool.args_schema.model_validate({field: "forged"})


def test_projection_omits_evidence_original_value_and_private_keys():
    """任意 OCR 原文与私有键不进入业务工具输出，缺失数字不补造。"""
    record = SimpleNamespace(
        id="confirmed-record",
        created_at=utc_now_naive(),
        snapshot={
            "name": "合成血糖",
            "value_numeric": None,
            "unit_raw": "mmol/L",
            "source": "manual",
            "value_raw": "synthetic-private-name",
            "evidence": {"raw_text": "synthetic-private-ocr"},
            "object_key": "synthetic-private-object",
            "member_id": "forged-member",
        },
    )
    projected = service.project_confirmed_record(record, "report")
    assert projected["value_numeric"] is None and projected["record_id"] == record.id
    assert set(projected) == {
        "record_id",
        "confirmed_at",
        "name",
        "observation_code",
        "value_numeric",
        "unit_raw",
        "reference_raw",
        "observed_at",
        "fasting",
        "source",
    }
    assert "synthetic-private" not in str(projected)


def test_consultation_configuration_requires_explicit_policy_review():
    """新增用途也不能凭默认值启用云模型。"""
    with pytest.raises(ValidationError):
        VisionConfigurationInput(consultation_model="provider/fixed-model")
    with pytest.raises(ValidationError):
        ConsultationInput(client_request_id="00000000-0000-4000-8000-000000000001", member_id="forged")


@pytest.mark.asyncio
async def test_unavailable_and_wrong_purpose_fail_before_model_configuration(monkeypatch):
    """未审批不能回落默认模型，已审批但未同意咨询用途仍拒绝。"""
    monkeypatch.setattr(
        service.HealthConsultationRepository,
        "authorize",
        AsyncMock(return_value=SimpleNamespace(member_id="member", conversation_id="conversation")),
    )
    config = {"policy_version": "policy", "consultation": {"available": False}}
    monkeypatch.setattr(service.health_vision_service, "configuration", AsyncMock(return_value=config))
    consent = AsyncMock(side_effect=HealthVisionError("consent_required", "合成未同意", 403))
    monkeypatch.setattr(service.HealthVisionRepository, "require_consent", consent)
    with pytest.raises(HealthVisionError, match="consultation_unavailable"):
        await service.require_consultation(
            SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(agent_id="health-consultation"))),
            "actor",
            "thread",
        )
    consent.assert_not_awaited()
    config["consultation"] = {"available": True, "model": "provider/fixed", "processor": "fingerprint"}
    with pytest.raises(HealthVisionError, match="policy_changed"):
        await service.require_consultation(
            SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(agent_id="health-consultation"))),
            "actor",
            "thread",
            "other/model",
        )
    with pytest.raises(HealthVisionError, match="policy_changed"):
        await service.require_consultation(
            SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(agent_id="health-consultation"))),
            "actor",
            "thread",
            expected={"processor": "old"},
        )
    with pytest.raises(HealthVisionError, match="consent_required"):
        await service.require_consultation(
            SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(agent_id="health-consultation"))),
            "actor",
            "thread",
        )
    assert consent.await_args.args[2] == "consultation"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source_type,enabled", [(None, False), ("builtin", False), ("upload", True), ("builtin", True)]
)
async def test_consultation_requires_enabled_builtin_skill(monkeypatch, source_type, enabled):
    """平台停用与缺失内置 Skill 时不能通过个人同名内容回退。"""
    binding = SimpleNamespace(member_id="member", conversation_id="conversation")
    monkeypatch.setattr(service.HealthConsultationRepository, "authorize", AsyncMock(return_value=binding))
    approved = {"available": True, "model": "provider/fixed", "processor": "fingerprint"}
    monkeypatch.setattr(
        service.health_vision_service,
        "configuration",
        AsyncMock(return_value={"policy_version": "policy", "consultation": approved}),
    )
    monkeypatch.setattr(service.HealthVisionRepository, "require_consent", AsyncMock())
    skill = None if source_type is None else SimpleNamespace(source_type=source_type, enabled=enabled)
    lookup = AsyncMock(return_value=skill)
    monkeypatch.setattr(service.SkillRepository, "get_by_slug", lookup)
    if source_type == "builtin" and enabled:
        actual, _ = await service.require_consultation(
            SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(agent_id="health-consultation"))),
            "actor",
            "thread",
        )
        assert actual is binding
    else:
        with pytest.raises(HealthVisionError, match="nutritionist_skill_unavailable"):
            await service.require_consultation(
                SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(agent_id="health-consultation"))),
                "actor",
                "thread",
            )
    lookup.assert_awaited_once_with("family-nutritionist")


@pytest.mark.asyncio
async def test_context_does_not_expand_none_resources_or_user_prompt(monkeypatch):
    """清单上下文排除通用资源和用户工作区提示，审批来自 Run 冻结快照。"""
    snapshot = {"model": "provider/fixed", "processor": "fingerprint", "policy_version": "policy"}
    require = AsyncMock(return_value=(SimpleNamespace(member_id="member", conversation_id="conversation"), snapshot))
    monkeypatch.setattr(service, "require_consultation", require)
    monkeypatch.setattr(
        service.HealthVisionRepository,
        "visible_member_scopes",
        AsyncMock(return_value=(object(), {"ai_use", "report_view", "diet_edit", "profile_view", "profile_edit"})),
    )
    db = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(owner_uid="actor", relationship_label="本人")))
    context = BaseContext(
        uid="actor",
        thread_id="thread",
        system_prompt="untrusted workspace instruction",
        skills=["untrusted"],
        preload_skills=["untrusted"],
    )
    run = SimpleNamespace(agent_slug="health-consultation", input_payload={"health_processing": snapshot})
    prepared = await service.prepare_consultation_context(context, db, run)
    assert prepared.model == "provider/fixed" and prepared.tools == service.HEALTH_TOOL_NAMES
    assert prepared.system_prompt.startswith(service.CONSULTATION_PROMPT)
    assert prepared.knowledges == prepared.mcps == []
    assert prepared.skills == prepared.preload_skills == ["family-nutritionist"]
    assert prepared._skill_runtime_snapshot["skill_metadata"]["family-nutritionist"]["source_scope"] == "builtin"
    assert require.await_args.kwargs["expected"] == snapshot
    with pytest.raises(HealthVisionError, match="policy_changed"):
        await service.prepare_consultation_context(context, db, SimpleNamespace(input_payload={}))


@pytest.mark.asyncio
async def test_ai_only_consultation_does_not_offer_personal_data_tools(monkeypatch):
    """仅 AI 咨询授权可检索科普，不能把报告、饮食或档案工具发给模型。"""
    snapshot = {"model": "provider/fixed", "processor": "fingerprint", "policy_version": "policy"}
    binding = SimpleNamespace(member_id="member", conversation_id="conversation")
    monkeypatch.setattr(service, "require_consultation", AsyncMock(return_value=(binding, snapshot)))
    monkeypatch.setattr(
        service.HealthVisionRepository,
        "visible_member_scopes",
        AsyncMock(return_value=(object(), {"ai_use"})),
    )
    db = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(owner_uid="actor", relationship_label="本人")))
    context = BaseContext(uid="actor", thread_id="thread")
    run = SimpleNamespace(agent_slug="health-consultation", input_payload={"health_processing": snapshot})

    prepared = await service.prepare_consultation_context(context, db, run)

    assert prepared.tools == [
        "query_reviewed_nutrition_knowledge",
        "query_family_nutrition_knowledge",
        "get_member_memories",
    ]
    assert prepared.knowledges == prepared.mcps == []


@pytest.mark.asyncio
async def test_graph_binds_only_prepared_ai_consultation_tools(monkeypatch):
    """构图只暴露已准备的科普工具，不重新装配全部个人工具。"""
    from yuxi.agents.buildin.health_consultation import graph as graph_module

    monkeypatch.setattr(service, "require_consultation_attempt", AsyncMock())
    monkeypatch.setattr(graph_module.model_cache, "get_model_info", Mock(return_value={"model": "fixed"}))
    monkeypatch.setattr(graph_module, "load_chat_model", Mock(return_value="model"))
    monkeypatch.setattr(HealthConsultationAgent, "_get_checkpointer", AsyncMock(return_value="PG"))
    assemble = Mock(return_value="compiled graph")
    monkeypatch.setattr(graph_module, "create_agent", assemble)
    context = BaseContext(
        uid="actor",
        thread_id="thread",
        model="synthetic/fixed",
        tools=["query_family_nutrition_knowledge", "get_member_memories", "forged_tool"],
        system_prompt="untrusted client prompt must not replace the fixed role",
    )
    context._runtime_prepared = True

    assert await HealthConsultationAgent().get_graph(context=context) == "compiled graph"
    assert assemble.call_args.kwargs["system_prompt"] == service.CONSULTATION_PROMPT
    assert [tool.name for tool in assemble.call_args.kwargs["tools"]] == [
        "query_family_nutrition_knowledge",
        "get_member_memories",
        "finalize_health_answer",
    ]


@pytest.mark.asyncio
async def test_actual_graph_only_binds_fixed_read_tools_and_checks_each_model_turn(monkeypatch):
    """真实 LangChain 构图与工具注入联调，不发起供应商请求。"""
    from yuxi.agents.buildin.health_consultation import graph as graph_module
    from yuxi.services import health_evidence_service, health_memory_service, health_meal_feedback_service

    monkeypatch.setattr(health_evidence_service, "validate_nutrition_answer", AsyncMock())

    monkeypatch.setattr(
        health_memory_service, "filter_memory_history", AsyncMock(side_effect=lambda _, messages, **kwargs: messages)
    )

    monkeypatch.setattr(
        health_meal_feedback_service,
        "filter_health_history",
        AsyncMock(side_effect=lambda _, messages, **kwargs: messages),
    )

    tool_lists = []
    system_prompts = []

    class SyntheticModel(GenericFakeChatModel):
        """合成模型仅记录实际可调用工具名单。"""

        def bind_tools(self, tools, **kwargs):
            """保留工具协议，返回固定合成消息。"""
            tool_lists.append([tool.name for tool in tools])
            return self

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            """读取模型实际收到的系统内容，不从角色声明推断 Skill 已生效。"""
            system_prompts.append(messages[0].content)
            return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

    model = SyntheticModel(
        messages=iter(
            [
                AIMessage(
                    content="",
                    tool_calls=[
                        {"id": "call-invalid", "name": "get_confirmed_profile", "args": {"member_id": "forged"}}
                    ],
                ),
                AIMessage(
                    content="", tool_calls=[{"id": "call-synthetic", "name": "get_confirmed_profile", "args": {}}]
                ),
                AIMessage(
                    content="", tool_calls=[{"id": "finalize-call", "name": "finalize_health_answer", "args": {}}]
                ),
                AIMessage(content="合成记录解释，不是医疗建议"),
            ]
        )
    )
    from test.support.health_budget_stub import stub_agent_budget

    budget_calls = stub_agent_budget(monkeypatch, model)
    monkeypatch.setattr(graph_module, "load_chat_model", lambda **kwargs: model)
    monkeypatch.setattr(graph_module.SteerMiddleware, "_jump_if_steer_requested", AsyncMock(return_value=None))
    ownership = AsyncMock()
    monkeypatch.setattr(service, "require_consultation_attempt", ownership)
    executor = AsyncMock(return_value={"records": [], "full_health_profile_available": False})
    monkeypatch.setattr(service, "confirmed_consultation_records", executor)
    backend = HealthConsultationAgent()
    monkeypatch.setattr(backend, "_get_checkpointer", AsyncMock(return_value=InMemorySaver()))
    context = BaseContext(
        uid="actor",
        thread_id="synthetic-thread",
        model="synthetic/fixed",
        run_id="run",
        worker_id="owner",
        tools=service.HEALTH_TOOL_NAMES,
    )
    context._runtime_prepared = True
    graph = await backend.get_graph(context=context)
    result = await graph.ainvoke(
        {"messages": [HumanMessage(content="解释合成记录")]},
        config={"configurable": {"thread_id": context.thread_id}, "recursion_limit": 50},
        context=context,
    )
    assert result["messages"][-1].content == "合成记录解释，不是医疗建议"
    # 普通知识咨询不向模型开放商城目录和选品工具。
    expected_tools = (set(service.HEALTH_TOOL_NAMES) | {"finalize_health_answer"}) - {
        "find_food_packages",
        "select_food_products",
        "get_food_categories",
    }
    assert tool_lists and all(set(names) == expected_tools for names in tool_lists)
    assert system_prompts and all(prompt.startswith(service.CONSULTATION_PROMPT) for prompt in system_prompts)
    assert all("当前服务端北京时间：" in prompt and "Asia/Shanghai" in prompt for prompt in system_prompts)
    assert all("slug: family-nutritionist" in prompt and "## 咨询流程" in prompt for prompt in system_prompts)
    assert ownership.await_count == 9  # 构图一次，四个模型轮次在预留前后各校验一次。
    assert budget_calls.await_count == 4
    assert any(message.type == "tool" and message.status == "error" for message in result["messages"])
    assert executor.await_args.args == (context, "report")


@pytest.fixture(autouse=True)
def isolate_account_memory_context(monkeypatch):
    """本组验证既有图协议；账号记忆在独立真实 PG/HTTP 测试覆盖。"""
    from unittest.mock import AsyncMock
    from yuxi.agents.middlewares import health_memory_context
    monkeypatch.setattr(health_memory_context, "process_memory_for_run", AsyncMock(return_value={}))
    monkeypatch.setattr(health_memory_context, "memory_context_for_run", AsyncMock(return_value={}))


def test_daily_meal_plan_tool_schema_rejects_identity_overrides():
    """已安排家庭餐单工具只允许传日期，拒绝伪造身份、家庭或 runtime。"""
    schema = get_daily_meal_plan.tool_call_schema.model_json_schema()
    assert set(schema["properties"]) == {"plan_date"}
    assert get_daily_meal_plan.args_schema.model_config["extra"] == "forbid"
    for field in ("member_id", "uid", "family_id", "thread_id", "runtime"):
        with pytest.raises(ValidationError):
            get_daily_meal_plan.args_schema.model_validate({field: "forged"})


@pytest.mark.asyncio
async def test_daily_meal_plan_for_run_validates_dates_and_projects_arranged_meals(monkeypatch):
    """按北京时间校验日期范围，并把已安排餐单与已确认实际饮食分开投影。"""
    from contextlib import asynccontextmanager
    from datetime import date

    from yuxi.services import daily_meal_plan_service, health_daily_service, health_memory_context_service

    monkeypatch.setattr(health_daily_service, "business_date", lambda now=None: date(2026, 12, 14))
    context = BaseContext(uid="actor", thread_id="thread", model="synthetic/fixed", run_id="run", worker_id="w")
    with pytest.raises(HealthVisionError, match="invalid_plan_date"):
        await service.daily_meal_plan_for_run(context, "2026-13-40")
    with pytest.raises(HealthVisionError, match="plan_date_out_of_range"):
        await service.daily_meal_plan_for_run(context, "2026-11-01")
    with pytest.raises(HealthVisionError, match="plan_date_out_of_range"):
        await service.daily_meal_plan_for_run(context, "2026-12-25")

    @asynccontextmanager
    async def session_context():
        yield SimpleNamespace()

    snapshot = {"model": "synthetic/fixed", "processor": "fp", "policy_version": "v1"}
    monkeypatch.setattr(service.pg_manager, "get_async_session_context", session_context)
    monkeypatch.setattr(
        service.HealthConsultationRepository,
        "require_attempt",
        AsyncMock(return_value=SimpleNamespace(input_payload={"health_processing": snapshot})),
    )
    monkeypatch.setattr(
        service,
        "require_consultation",
        AsyncMock(return_value=(SimpleNamespace(member_id="member-1", conversation_id="conv-1"), snapshot)),
    )
    monkeypatch.setattr(
        service.HealthVisionRepository,
        "authorize",
        AsyncMock(return_value=SimpleNamespace(owner_uid="actor", relationship_label="本人")),
    )
    monkeypatch.setattr(
        health_memory_context_service,
        "memory_directory",
        AsyncMock(return_value=(SimpleNamespace(id="fam-1"), {})),
    )
    read_plan = AsyncMock(
        return_value={
            "status": "ready",
            "version": 3,
            "needs_regeneration": [],
            "meals": [
                {
                    "meal_type": "lunch",
                    "source": {"kind": "selection"},
                    "members": [{"id": "m1", "name": "我"}],
                    "meal": {
                        "dishes": [
                            {
                                "name": "Scrambled Eggs",
                                "display_zh": {"name": "番茄炒蛋"},
                                "origin": {"source": {"kind": "replacement"}},
                            }
                        ]
                    },
                }
            ],
        }
    )
    monkeypatch.setattr(daily_meal_plan_service, "read_current_plan", read_plan)

    result = await service.daily_meal_plan_for_run(context, "2026-12-13")
    assert result["plan_date"] == "2026-12-13"
    assert result["status"] == "ready"
    assert result["family_id"] == "fam-1"
    assert result["plan_version"] == 3
    assert result["meals"] == [
        {
            "meal_type": "lunch",
            "source_kind": "selection",
            "members": ["我"],
            "dishes": [{"name": "番茄炒蛋", "original_name": "Scrambled Eggs", "swapped": True}],
            "needs_regeneration": False,
        }
    ]
    assert read_plan.await_args.kwargs["include_display"] is False


@pytest.mark.asyncio
async def test_daily_meal_plan_checkpoint_rejects_switched_family(monkeypatch):
    """切换或离开家庭后，历史 checkpoint 中的旧家庭餐单不能继续复用。"""
    from contextlib import asynccontextmanager
    import json
    from langchain_core.messages import ToolMessage

    from yuxi.services import health_memory_context_service, health_reply_quote_service, service_notice_service

    @asynccontextmanager
    async def session_context():
        yield SimpleNamespace()

    snapshot = {"model": "synthetic/fixed", "processor": "fp", "policy_version": "v1"}
    monkeypatch.setattr(service.pg_manager, "get_async_session_context", session_context)
    monkeypatch.setattr(
        service.HealthConsultationRepository,
        "require_attempt",
        AsyncMock(
            return_value=SimpleNamespace(
                agent_slug="health-consultation", input_payload={"health_processing": snapshot}
            )
        ),
    )
    monkeypatch.setattr(service_notice_service, "require_service_notice", AsyncMock())
    monkeypatch.setattr(health_reply_quote_service, "validate_quote_dependencies", AsyncMock())
    monkeypatch.setattr(
        service,
        "require_consultation",
        AsyncMock(return_value=(SimpleNamespace(member_id="member-1", conversation_id="conv-1"), snapshot)),
    )
    monkeypatch.setattr(service.HealthVisionRepository, "authorize", AsyncMock())
    monkeypatch.setattr(
        health_memory_context_service,
        "memory_directory",
        AsyncMock(return_value=(SimpleNamespace(id="fam-new"), {})),
    )
    context = BaseContext(uid="actor", thread_id="thread", model="synthetic/fixed", run_id="run", worker_id="w")
    history = [
        ToolMessage(
            name="get_daily_meal_plan",
            tool_call_id="call-plan",
            content=json.dumps({"family_id": "fam-old", "plan_date": "2026-12-13", "meals": []}),
        )
    ]
    with pytest.raises(HealthVisionError, match="source_invalidated"):
        await service.require_consultation_attempt(context, history)
