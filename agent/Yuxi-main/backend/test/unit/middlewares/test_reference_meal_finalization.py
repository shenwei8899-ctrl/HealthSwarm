"""参考餐单成功保存后由真实模型收尾；合成服务 oracle 不代替 PG 或供应商验收。"""

import json
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, SystemMessage, ToolMessage
from langchain_core.messages.utils import message_chunk_to_message
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.stream.transformers import CustomTransformer
from pydantic import Field

from test.unit.middlewares.test_health_final_answer import ControlledStreamModel, usage
from yuxi.agents.buildin.health_meal_planner.graph import (
    HealthAuthorizationMiddleware,
    MealPlanResultMiddleware,
    ReferenceContextMiddleware,
)
from yuxi.agents.toolkits import meal_planner
from yuxi.models.chat import ChatCompletionsAdapter
from yuxi.services import health_meal_plan_service, reference_meal_plan_service, reference_meal_selection_service
from yuxi.services import model_message_audit_service, tool_message_audit_service
from yuxi.services.health_family_planner_types import FAMILY_PLANNER_TOOLS
from yuxi.services.health_initial_meal_plan_types import INITIAL_PLANNER_TOOLS
from yuxi.services.health_safe_planner_types import SAFE_PLANNER_TOOLS
from yuxi.services.health_vision_types import HealthVisionError
from yuxi.services.reference_meal_plan_types import REFERENCE_TOOLS, ReferencePlanDraft

PREVIEW = "00000000-0000-4000-8000-000000000001"
OTHER_PREVIEW = "00000000-0000-4000-8000-000000000002"
TOOLS = [getattr(meal_planner, name) for name in REFERENCE_TOOLS]
DRAFT = {
    "meals": [
        {
            "meal_type": "dinner",
            "dishes": [
                {
                    "file_id": "synthetic-file",
                    "chunk_id": "synthetic-chunk",
                    "name": "合成食谱",
                    "ingredients": ["合成食材"],
                    "steps": ["合成步骤"],
                }
            ],
        }
    ],
    "product_matches": [],
    "purchase_gaps": [{"ingredient": "合成食材", "reason": "catalog_unavailable", "detail": "合成目录不可用"}],
}
READ_SELECTION = {
    "use_read_recipes": True,
    "auto_purchase_matches": True,
    "meals": [
        {
            "meal_type": "dinner",
            "dishes": [{"file_id": "synthetic-file", "chunk_id": "synthetic-chunk"}],
        }
    ],
    "product_matches": [],
}
SAVE_ARGS = {"read_selection": READ_SELECTION}
TRANSLATION_CORRECTION = [
    {
        "file_id": "synthetic-file",
        "chunk_id": "synthetic-chunk",
        "display_zh": {
            "name": "合成食谱",
            "ingredients": ["合成食材"],
            "steps": ["合成步骤"],
        },
    }
]


@dataclass
class Context:
    """只提供当前图和工具所需的合成身份与固定模式。"""

    request_id: str = "synthetic-request"
    run_id: str = "synthetic-run"
    thread_id: str = "synthetic-thread"
    tools: list[str] = field(default_factory=lambda: list(REFERENCE_TOOLS))


class RepeatingSaveModel(ControlledStreamModel):
    """工具开放时持续保存；只有真实无工具调用才产生最终模型消息。"""

    fail_first_save: bool = False
    identity_prefix: str = ""
    terminal: AIMessageChunk | None = None
    seen_messages: list = Field(default_factory=list)

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        """复用真实流桥；缺少收尾控制会持续循环至图递归限制。"""
        index = len(self.calls)
        self.seen_messages.append(messages)
        if kwargs.get("tools"):
            draft = {"read_selection": {}} if self.fail_first_save and not index else SAVE_ARGS
            chunk = AIMessageChunk(
                id=f"{self.identity_prefix}provider-planning-{index}",
                content="",
                tool_call_chunks=[
                    {
                        "name": "save_reference_meal_plan",
                        "args": json.dumps(draft),
                        "id": f"{self.identity_prefix}save-{index}",
                        "index": 0,
                    }
                ],
                usage_metadata={"input_tokens": 3, "output_tokens": 2, "total_tokens": 5},
            )
        else:
            chunk = self.terminal or AIMessageChunk(
                id=f"{self.identity_prefix}provider-final-real",
                content="模型正文不拥有餐单事实。",
                additional_kwargs={"synthetic_provider_field": "retained"},
                response_metadata={"finish_reason": "stop", "model_name": "synthetic-provider"},
                usage_metadata={"input_tokens": 7, "output_tokens": 4, "total_tokens": 11},
            )
        self.plan.append([chunk])
        async for generation in super()._astream(messages, stop=stop, run_manager=run_manager, **kwargs):
            yield generation


class ObserveRequests(AgentMiddleware):
    """观察经过生产收尾控制和用量链的真实请求。"""

    def __init__(self):
        """每张图保存独立观察结果。"""
        self.requests = []

    async def awrap_model_call(self, request, handler):
        """仅记录输入，继续调用原 handler。"""
        self.requests.append(request)
        return await handler(request)


def human(request_id="synthetic-request"):
    """请求标识与生产授权中间件写入格式一致。"""
    return HumanMessage("合成参考餐单请求", additional_kwargs={"health_request_id": request_id})


def receipt(preview_id=PREVIEW, *, status="success", name="save_reference_meal_plan", content=None):
    """构造协议真实的工具结果，失败内容允许不可解析。"""
    return ToolMessage(
        content=json.dumps({"preview_id": preview_id}) if content is None else content,
        name=name,
        tool_call_id="synthetic-call",
        status=status,
    )


def snapshot(preview_id=PREVIEW):
    """固定服务事实，与模型最终正文独立。"""
    return {
        "preview_id": preview_id,
        "status": "reference_ready",
        "professional_status": "not_reviewed",
        "nutrition_status": "not_calculated",
        "meals": DRAFT["meals"],
    }


@pytest.fixture
def services(monkeypatch):
    """只替换业务服务读取和保存，不替换中间件或图生命周期。"""

    async def final(context, text):
        """业务 oracle 只接受回执选择，返回独立的权威快照。"""
        return snapshot(json.loads(text)["preview_id"])

    saved = AsyncMock(return_value=snapshot())
    assembled = AsyncMock(return_value=ReferencePlanDraft.model_validate(DRAFT))
    final_result = AsyncMock(side_effect=final)
    monkeypatch.setattr(reference_meal_plan_service, "save_reference_plan", saved)
    monkeypatch.setattr(reference_meal_selection_service, "assemble_reference_selection", assembled)
    monkeypatch.setattr(health_meal_plan_service, "planner_final_result", final_result)
    return SimpleNamespace(saved=saved, assembled=assembled, final=final_result)


def request_for(messages, context=None):
    """真实 ModelRequest 保留原工具策略与结构化输出配置。"""
    return ModelRequest(
        model=ControlledStreamModel(plan=[]),
        messages=messages,
        tools=TOOLS,
        tool_choice="any",
        response_format={"synthetic": "existing-format"},
        system_message=SystemMessage("原有授权、来源与专业边界。"),
        state={"messages": messages},
        runtime=SimpleNamespace(context=context or Context()),
    )


@pytest.mark.asyncio
async def test_quote_correction_budget_applies_to_every_model(services):
    """修正参数仍无效时，各模型都在再次外呼前停止，缺少保存工具同样拒绝。"""
    failed_call = {"id": "first-save", "name": "save_reference_meal_plan", "args": SAVE_ARGS, "type": "tool_call"}
    first_failure = [
        human(),
        AIMessage(content="", tool_calls=[failed_call]),
        ToolMessage(
            content=json.dumps({"error_code": "reference_quote_invalid", "request_id": "synthetic-request"}),
            name="save_reference_meal_plan",
            tool_call_id="first-save",
            status="error",
        ),
    ]
    invalid_correction = [
        AIMessage(
            content="",
            tool_calls=[
                {
                    **failed_call,
                    "id": "corrected-save",
                    "args": {"read_selection": {}},
                }
            ],
        ),
        ToolMessage(
            content="合成 schema 错误",
            name="save_reference_meal_plan",
            tool_call_id="corrected-save",
            status="error",
        ),
    ]
    models = [ControlledStreamModel(plan=[]), ChatCompletionsAdapter(model="synthetic", api_key="synthetic-test-key")]
    for model in models:
        for messages, tools, code in (
            (first_failure + invalid_correction, TOOLS, "reference_quote_correction_exhausted"),
            (first_failure, [], "reference_quote_correction_invalid"),
        ):
            request = request_for(messages).override(model=model, tools=tools)
            handler = AsyncMock()
            with pytest.raises(HealthVisionError, match=code):
                await MealPlanResultMiddleware().awrap_model_call(request, handler)
            handler.assert_not_awaited()
    services.saved.assert_not_awaited()


async def run_graph(model, *, context=None, checkpoint=None, messages=None):
    """真实 create_agent、ToolNode、流桥和 checkpoint 驱动全部 hook。"""
    observed = ObserveRequests()
    graph = create_agent(
        model,
        tools=TOOLS,
        system_prompt="原有授权、来源与专业边界。",
        middleware=[MealPlanResultMiddleware(), observed, usage.TokenUsageMiddleware()],
        context_schema=Context,
        checkpointer=checkpoint or InMemorySaver(),
    )
    context = context or Context()
    config = {"configurable": {"thread_id": context.thread_id}}
    native = []
    async for message, metadata in graph.astream(
        {"messages": messages or [human(context.request_id)]}, context=context, config=config, stream_mode="messages"
    ):
        native.append((message, metadata))
    return await graph.aget_state(config), observed, native


@pytest.mark.asyncio
async def test_reference_model_history_preserves_current_receipts_and_original_checkpoint():
    """旧轮大目录不再发送，用户约束、追问及本轮来源保留且审计不被改写。"""
    old_human = human("old-request")
    old_call = AIMessage(content="", tool_calls=[{"id": "old", "name": "get_reference_plan_context", "args": {}}])
    old_result = ToolMessage(content="旧轮大目录" * 1000, name="get_reference_plan_context", tool_call_id="old")
    question = AIMessage(content='{"questions":["合成追问"]}')
    current_result = ToolMessage(content="本轮原文", name="read_reference_recipe", tool_call_id="current")
    messages = [old_human, old_call, old_result, question, human(), current_result]
    request = request_for(messages)
    handler = AsyncMock()
    await MealPlanResultMiddleware().awrap_model_call(request, handler)
    sent = handler.call_args.args[0]
    assert sent.messages == [old_human, question, messages[4], current_result]
    assert sent.state["messages"] == messages
    assert request.messages == messages
    assert old_result.content == "旧轮大目录" * 1000
    unmatched = request_for([old_human, old_call, old_result])
    assert MealPlanResultMiddleware._reference_model_messages(unmatched) == unmatched.messages


@pytest.mark.asyncio
@pytest.mark.parametrize("old_limit", [True, False])
async def test_full_three_meal_graph_has_room_for_fifteen_recipes_and_final_receipt(old_limit, services, monkeypatch):
    """生产构图与准备配置支持完整三餐；80步在原原因上复现失败。"""
    from langgraph.errors import GraphRecursionError

    from yuxi.agents.context import BaseContext
    from yuxi.agents.buildin.health_meal_planner import graph as planner
    from yuxi.services import health_consultation_service, health_family_kb_service, health_meal_feedback_service

    context = BaseContext(
        uid="synthetic", run_id="synthetic-run", request_id="synthetic-request", thread_id="synthetic-thread"
    )
    binding = SimpleNamespace(initial_planner_selection={"selection": {"mode": "reference", "plan_date": "2099-01-01"}})
    info = SimpleNamespace(
        provider_id="synthetic", provider_type="openai", model_id="synthetic", spec="synthetic:model"
    )
    monkeypatch.setattr(
        health_consultation_service, "require_consultation", AsyncMock(return_value=(binding, {"model": info.spec}))
    )
    monkeypatch.setattr(health_consultation_service, "require_consultation_attempt", AsyncMock())
    monkeypatch.setattr(
        "yuxi.services.agent_request_queue_service.should_end_run_for_steer", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(health_family_kb_service, "filter_family_kb_history", lambda messages: messages)
    monkeypatch.setattr(
        health_meal_feedback_service, "filter_health_history", AsyncMock(side_effect=lambda context, messages: messages)
    )
    monkeypatch.setattr(planner.model_cache, "get_model_info", lambda _: info)
    await health_consultation_service.prepare_consultation_context(
        context,
        None,
        SimpleNamespace(agent_slug="health-meal-planner", input_payload={"health_processing": {"synthetic": True}}),
    )
    calls = [("get_reference_plan_context", {})]
    for number in range(15):
        calls.extend(
            [
                ("search_reference_recipes", {"query": f"合成菜{number}"}),
                ("read_reference_recipe", {"file_id": f"file-{number}", "chunk_id": f"chunk-{number}"}),
            ]
        )
    calls.append(("save_reference_meal_plan", SAVE_ARGS))
    chunks = [
        [
            AIMessageChunk(
                content="",
                tool_call_chunks=[{"name": name, "args": json.dumps(args), "id": f"call-{index}", "index": 0}],
            )
        ]
        for index, (name, args) in enumerate(calls)
    ]
    model = ControlledStreamModel(plan=[*chunks, [AIMessageChunk(content="最终回复")]])
    monkeypatch.setattr(planner, "load_chat_model", lambda **_: model)
    monkeypatch.setattr(planner.HealthMealPlannerAgent, "_get_checkpointer", AsyncMock(return_value=InMemorySaver()))
    for name in ["get_reference_context", "search_reference_recipes", "read_reference_recipe"]:
        monkeypatch.setattr(reference_meal_plan_service, name, AsyncMock(return_value={"synthetic": True}))
    graph = await planner.HealthMealPlannerAgent().get_graph(context=context)
    config = {
        "configurable": {"thread_id": context.thread_id},
        "recursion_limit": 80 if old_limit else context.max_execution_steps,
    }

    async def consume():
        """走真实流式执行路径直到最终快照。"""
        async for _ in graph.astream({"messages": [human()]}, context=context, config=config, stream_mode="messages"):
            pass

    if old_limit:
        with pytest.raises(GraphRecursionError):
            await consume()
        services.saved.assert_not_awaited()
    else:
        await consume()
        state = await graph.aget_state(config)
        assert json.loads(state.values["messages"][-1].text) == snapshot()
        assert len(model.calls) == 33
        assert model.calls[-1]["tools"] == []
        assert len([m for m in state.values["messages"] if isinstance(m, ToolMessage)]) == 32


def sdk_response(message, identifier, prompt_tokens, completion_tokens, *, stream=False):
    """内存 HTTP 提供完整工具 JSON，只有无工具最终回复使用真实 SSE 格式。"""
    usage_data = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
    }
    finish_reason = "tool_calls" if message.get("tool_calls") else "stop"
    if not stream:
        return httpx.Response(
            200,
            json={
                "id": identifier,
                "object": "chat.completion",
                "created": 1,
                "model": "gpt-6.1-sol",
                "system_fingerprint": "synthetic-fingerprint",
                "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
                "usage": usage_data,
            },
        )

    frames = [
        {
            "id": identifier,
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "gpt-6.1-sol",
            "system_fingerprint": "synthetic-fingerprint",
            "choices": [{"index": 0, "delta": message, "finish_reason": finish_reason}],
        },
        {
            "id": identifier,
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "gpt-6.1-sol",
            "choices": [],
            "usage": usage_data,
        },
    ]
    content = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames) + "data: [DONE]\n\n"
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=content.encode())


def parameter_failure_messages(names=("save_reference_meal_plan", "save_reference_meal_plan")):
    """保留实际模型批次及逐调用失败，参数由 ToolNode 的必填校验拒绝。"""
    calls = [{"name": name, "args": {}, "id": f"missing-{index}"} for index, name in enumerate(names)]
    return [
        human(),
        AIMessage(content="", tool_calls=calls),
        *[
            ToolMessage(
                content="synthetic required-field error", name=call["name"], tool_call_id=call["id"], status="error"
            )
            for call in calls
        ],
    ]


@pytest.mark.parametrize("name", REFERENCE_TOOLS[1:])
def test_current_failed_empty_batch_selects_only_open_required_tool(name):
    """纠错只选择本请求已开放的服务器必填工具，不填写参数。"""
    request = request_for(parameter_failure_messages((name, name)))
    assert MealPlanResultMiddleware._reference_parameter_recovery(request) == name
    assert all(message.tool_calls[0]["args"] == {} for message in request.messages if isinstance(message, AIMessage))


@pytest.mark.parametrize(
    "boundary",
    [
        "old_request",
        "unmarked_request",
        "older_batch",
        "unknown",
        "context",
        "not_open",
        "pending",
        "success",
        "different_name",
        "nonempty",
        "duplicate_id",
    ],
)
def test_parameter_recovery_does_not_adopt_unrelated_or_unfinished_calls(boundary):
    """旧请求、非必填工具和不完整反馈不能成为命名调用依据。"""
    messages = parameter_failure_messages()
    tools = TOOLS
    if boundary == "old_request":
        messages[0] = human("previous-request")
    elif boundary == "unmarked_request":
        messages[0] = HumanMessage("未绑定的合成请求")
    elif boundary == "older_batch":
        messages.append(human())
    elif boundary in {"unknown", "context"}:
        name = "unknown_tool" if boundary == "unknown" else "get_reference_plan_context"
        messages = parameter_failure_messages((name, name))
    elif boundary == "not_open":
        tools = [meal_planner.search_reference_recipes]
    elif boundary == "pending":
        messages.pop()
    elif boundary == "success":
        messages[-1].status = "success"
    elif boundary == "different_name":
        messages[-1].name = "read_reference_recipe"
    elif boundary == "nonempty":
        messages[1].tool_calls[0]["args"] = SAVE_ARGS
    elif boundary == "duplicate_id":
        messages[1].tool_calls[1]["id"] = messages[1].tool_calls[0]["id"]
    request = request_for(messages).override(tools=tools)
    assert MealPlanResultMiddleware._reference_parameter_recovery(request) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    [
        "recover",
        "permission_revoked",
        "single_empty",
        "retry_still_empty",
        "quote_recover",
        "quote_repeat",
        "quote_invalid_draft",
        "quote_multiple",
        "quote_invalid_extra",
        "quote_other_tool",
        "quote_with_knowledge",
        "quote_revoked",
    ],
)
async def test_empty_parameters_recover_on_next_real_node_with_audit_authorization_and_usage(
    scenario, services, monkeypatch
):
    """真实 SDK/v3/ToolNode 将失败、纠错和收尾分别计量；权限撤回阻止下一外呼。"""
    from yuxi.services import health_consultation_service, health_family_kb_service, health_meal_feedback_service

    permission_checks = []

    async def authorized(context, messages=None):
        """只隔离权限数据库，保留实际授权 middleware 的每节点调用路径。"""
        permission_checks.append(context.request_id)
        if scenario in {"permission_revoked", "quote_revoked"} and len(permission_checks) == 2:
            raise HealthVisionError("permission_denied", "合成授权已撤回", 403)

    info = SimpleNamespace(
        provider_id="openai", provider_type="openai", model_id="gpt-6.1-sol", spec="openai:gpt-6.1-sol"
    )
    monkeypatch.setattr(health_consultation_service, "require_consultation_attempt", authorized)
    monkeypatch.setattr("yuxi.agents.buildin.health_consultation.graph.model_cache.get_model_info", lambda _: info)
    monkeypatch.setattr(health_family_kb_service, "filter_family_kb_history", lambda messages: messages)
    monkeypatch.setattr(
        health_meal_feedback_service, "filter_health_history", AsyncMock(side_effect=lambda context, messages: messages)
    )
    audit_repository = SimpleNamespace(start=AsyncMock(return_value=(None, True)), finish=AsyncMock())

    @asynccontextmanager
    async def audit_session():
        yield object()

    monkeypatch.setattr(model_message_audit_service.pg_manager, "get_async_session_context", audit_session)
    monkeypatch.setattr(model_message_audit_service, "ModelMessageAuditRepository", lambda db: audit_repository)
    tool_repository = SimpleNamespace(
        start=AsyncMock(return_value=(None, True)), fail=AsyncMock(), complete=AsyncMock(), observe_error=AsyncMock()
    )
    monkeypatch.setattr(tool_message_audit_service, "ToolMessageAuditRepository", lambda db: tool_repository)
    context = Context()
    context.model = info.spec
    if scenario == "quote_with_knowledge":
        context.tools = [*REFERENCE_TOOLS, "query_family_nutrition_knowledge"]
    collector = model_message_audit_service.ModelMessageAuditCollector(
        run_id=context.run_id, request_id=context.request_id, thread_id=context.thread_id, worker_id="synthetic-worker"
    )
    tool_collector = tool_message_audit_service.ToolMessageAuditCollector(
        run_id=context.run_id, request_id=context.request_id, thread_id=context.thread_id, worker_id="synthetic-worker"
    )
    quote_case = scenario.startswith("quote_")
    if quote_case:

        async def checked_save(context, payload):
            """保留实际逐字引用 guard，只有来源读取与持久化使用合成边界。"""
            document = {
                "content": "# 合成食谱\n## 食材\n- 合成食材\n## 步骤\n1. 合成步骤",
                "file_id": "synthetic-file",
                "chunk_id": "synthetic-chunk",
                "kb_id": "synthetic-kb",
                "filename": "合成食谱",
                "file_hash": "synthetic-hash",
                "chunks_hash": "synthetic-chunks",
            }
            reference_meal_plan_service.checked_reference_meals(
                ReferencePlanDraft.model_validate(payload), {("synthetic-file", "synthetic-chunk"): document}, []
            )
            return snapshot()

        services.saved.side_effect = checked_save
        invalid = json.loads(json.dumps(DRAFT))
        invalid["meals"][0]["dishes"][0]["portion_quote"] = "每人建议一份合成份量"
        services.assembled.side_effect = [
            ReferencePlanDraft.model_validate(invalid),
            ReferencePlanDraft.model_validate(invalid if scenario == "quote_repeat" else DRAFT),
        ]
    wire_requests = []

    def respond(request):
        wire = json.loads(request.content)
        wire_requests.append(wire)
        index = len(wire_requests)
        if index == 1:
            count = 1 if quote_case or scenario == "single_empty" else 2
            first_args = {}
            if quote_case:
                first_args = SAVE_ARGS
            calls = [
                {
                    "id": f"empty-{number}",
                    "type": "function",
                    "function": {"name": "save_reference_meal_plan", "arguments": json.dumps(first_args)},
                }
                for number in range(count)
            ]
        elif index == 2:
            assert wire["tool_choice"] == {"type": "function", "function": {"name": "save_reference_meal_plan"}}
            corrected = json.loads(json.dumps(SAVE_ARGS))
            if quote_case:
                corrected["read_selection"]["meals"][0]["dishes"][0]["display_zh"] = TRANSLATION_CORRECTION[0][
                    "display_zh"
                ]
            calls = [
                {
                    "id": "corrected-save",
                    "type": "function",
                    "function": {
                        "name": "save_reference_meal_plan",
                        "arguments": "{}" if scenario == "retry_still_empty" else json.dumps(corrected),
                    },
                }
            ]
            if scenario == "quote_multiple":
                calls.append({**calls[0], "id": "forbidden-extra-save"})
            if scenario == "quote_invalid_extra":
                calls.append(
                    {
                        "id": "forbidden-invalid-save",
                        "type": "function",
                        "function": {"name": "save_reference_meal_plan", "arguments": "invalid-json"},
                    }
                )
            if scenario == "quote_invalid_draft":
                calls[0]["function"]["arguments"] = json.dumps({"read_selection": {}})
            if scenario == "quote_other_tool":
                calls[0]["function"] = {
                    "name": "read_reference_recipe",
                    "arguments": '{"file_id":"synthetic-file","chunk_id":"synthetic-chunk"}',
                }
        else:
            assert index == 3 and "tools" not in wire and "tool_choice" not in wire
            calls = []
        message = {"role": "assistant", "content": "合成完成消息" if not calls else ""}
        if calls:
            message["tool_calls"] = calls
        return sdk_response(message, f"parameter-recovery-{index}", 2, 3, stream=wire.get("stream") is True)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        model = ChatCompletionsAdapter(
            model=info.model_id,
            api_key="synthetic-test-key",
            base_url="https://example.invalid/v1",
            http_async_client=client,
            use_responses_api=False,
            max_retries=0,
            metadata={"yuxi_provider_id": info.provider_id, "yuxi_provider_type": info.provider_type},
        )
        graph = create_agent(
            model,
            tools=TOOLS,
            middleware=[HealthAuthorizationMiddleware(info), MealPlanResultMiddleware(), usage.TokenUsageMiddleware()],
            context_schema=Context,
            checkpointer=InMemorySaver(),
        )
        config = {"configurable": {"thread_id": context.thread_id}, "recursion_limit": 80}

        async def consume():
            async with await graph.astream_events(
                {"messages": [human()]}, context=context, config=config, version="v3", transformers=[CustomTransformer]
            ) as events:
                async for event in events:
                    if event["method"] == "messages":
                        params = event["params"]
                        message, metadata = params["data"]
                        await collector.consume(
                            message,
                            {
                                **metadata,
                                "stream_event": {
                                    "namespace": params["namespace"],
                                    "seq": event["seq"],
                                    "timestamp": params["timestamp"],
                                },
                            },
                        )
                    elif event["method"] == "tools":
                        params = event["params"]
                        data = dict(params["data"])
                        if isinstance(data.get("output"), ToolMessage):
                            data["output"] = data["output"].model_dump()
                        await tool_collector.consume(
                            {
                                "method": "tools",
                                "namespace": params["namespace"],
                                "seq": event["seq"],
                                "timestamp": params["timestamp"],
                                "data": data,
                            }
                        )

        if scenario in {"recover", "quote_recover", "quote_with_knowledge"}:
            await consume()
        else:
            code = (
                "permission_denied"
                if scenario in {"permission_revoked", "quote_revoked"}
                else "reference_quote_invalid"
                if scenario == "quote_repeat"
                else "reference_quote_correction_invalid"
                if scenario in {"quote_multiple", "quote_invalid_extra", "quote_other_tool"}
                else "reference_quote_correction_exhausted"
                if scenario == "quote_invalid_draft"
                else "reference_tool_parameters_invalid"
            )
            with pytest.raises(HealthVisionError, match=code):
                await consume()
        state = await graph.aget_state(config)

    expected_calls = (
        3
        if scenario in {"recover", "quote_recover", "quote_with_knowledge"}
        else 2
        if scenario
        in {
            "retry_still_empty",
            "quote_repeat",
            "quote_invalid_draft",
            "quote_multiple",
            "quote_invalid_extra",
            "quote_other_tool",
        }
        else 1
    )
    assert len(wire_requests) == expected_calls
    assert len(permission_checks) == (
        3
        if scenario in {"recover", "retry_still_empty", "quote_recover", "quote_with_knowledge", "quote_invalid_draft"}
        else 2
    )
    assert state.values["token_usage"]["run"]["model_call_count"] == expected_calls
    assert state.values["token_usage"]["run"]["total"] == {
        "input_tokens": 2 * expected_calls,
        "output_tokens": 3 * expected_calls,
        "total_tokens": 5 * expected_calls,
    }
    tools = [message for message in state.values["messages"] if isinstance(message, ToolMessage)]
    first_errors = [message for message in tools if message.tool_call_id.startswith("empty-")]
    assert len(first_errors) == (1 if quote_case or scenario == "single_empty" else 2)
    assert all(message.status == "error" for message in first_errors)
    assert audit_repository.finish.await_count == expected_calls
    first_audit = audit_repository.finish.await_args_list[0].kwargs
    assert len(first_audit["metadata"]["tool_calls"]) == len(first_errors)
    if quote_case:
        assert tool_repository.fail.await_count == (2 if scenario == "quote_invalid_draft" else 1)
        first_failed_tool = tool_repository.fail.await_args_list[0].kwargs
        assert first_failed_tool["tool_call_id"] == "empty-0"
        assert json.loads(first_failed_tool["content"])["error_code"] == "reference_quote_invalid"
        assert tool_repository.observe_error.await_count == (1 if scenario == "quote_repeat" else 0)
        if scenario == "quote_invalid_draft":
            second_failed = tool_repository.fail.await_args_list[1].kwargs
            assert second_failed["tool_call_id"] == "corrected-save"
            assert json.loads(second_failed["content"])["error_code"] == "reference_plan_validation_failed"
    else:
        assert all(call["args"] == {} for call in first_audit["metadata"]["tool_calls"])
    assert all(
        call.kwargs["run_id"] == context.run_id and call.kwargs["request_id"] == context.request_id
        for call in audit_repository.finish.await_args_list
    )
    if scenario in {"recover", "quote_recover", "quote_with_knowledge"}:
        assert services.saved.await_count == (2 if quote_case else 1)
        if quote_case:
            rejected = ReferencePlanDraft.model_validate(services.saved.await_args_list[0].args[1]).model_dump()
            corrected = ReferencePlanDraft.model_validate(services.saved.await_args_list[1].args[1]).model_dump()
            assert rejected["meals"][0]["dishes"][0]["portion_quote"] == "每人建议一份合成份量"
            assert corrected["meals"][0]["dishes"][0]["portion_quote"] is None
            assert ReferencePlanDraft.model_validate(corrected) == ReferencePlanDraft.model_validate(DRAFT)
        assert json.loads(state.values["messages"][-1].text) == snapshot()
        assert [wire.get("stream") is True for wire in wire_requests] == [False, False, True]
        assert all(wire["parallel_tool_calls"] is False for wire in wire_requests[:2])
        assert len([message for message in tools if message.status == "success"]) == 1
    else:
        assert services.saved.await_count == (2 if scenario == "quote_repeat" else 1 if quote_case else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("diners", [1, 2])
@pytest.mark.parametrize("repair", [False, True])
async def test_reference_replacement_schema_reaches_actual_model_wire(diners, repair):
    participant_ids = [PREVIEW, OTHER_PREVIEW][:diners]
    messages = [
        human(),
        receipt(
            name="get_reference_plan_context",
            content=json.dumps({"selection": {"participant_ids": participant_ids}}),
        ),
        receipt(name="find_reference_products", content="{}"),
    ]
    if repair:
        messages.extend([
            AIMessage(content="", tool_calls=[{
                "id": "synthetic-call", "name": "save_reference_meal_plan", "args": SAVE_ARGS,
            }]),
            receipt(status="error", content=json.dumps({
                "request_id": "synthetic-request", "error_code": "reference_replacement_invalid", "retryable": True,
                "issues": [{"meal_index": 0, "dish_index": 0, "field": "replacement"}],
            })),
        ])
    wire_requests = []

    def respond(request):
        wire_requests.append(json.loads(request.content))
        return sdk_response({"role": "assistant", "content": "{}"}, "synthetic-completion", 3, 2)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        model = ChatCompletionsAdapter(
            model="gpt-6.1-sol", api_key="synthetic-key", base_url="https://example.invalid/v1",
            http_async_client=client, use_responses_api=False, max_retries=0,
        )
        request = request_for(messages).override(model=model)

        async def invoke(prepared):
            bound = prepared.model.bind_tools(
                prepared.tools, tool_choice=prepared.tool_choice, **prepared.model_settings
            )
            return ModelResponse(result=[await bound.ainvoke([prepared.system_message, *prepared.messages])])

        async def result_middleware(prepared):
            return await MealPlanResultMiddleware().awrap_model_call(prepared, invoke)

        await ReferenceContextMiddleware().awrap_model_call(request, result_middleware)
    assert len(wire_requests) == 1
    functions = {item["function"]["name"]: item["function"]["parameters"] for item in wire_requests[0]["tools"]}
    schema = functions["save_reference_meal_plan"]["properties"]
    wire = json.dumps(schema)
    if repair:
        assert set(functions) == {"save_reference_meal_plan"}
        assert set(schema) == {"replacement_correction"}
        item = schema["replacement_correction"]["items"]
        assert set(item["required"]) == {"meal_index", "dish_index", "replacement"}
        assert ("target_dish_index" in wire) == (diners == 2)
        if diners == 1:
            assert item["properties"]["replacement"]["type"] == "null"
    else:
        assert "read_selection" in schema and "recipe_option" in wire and "serving_suggestion" in wire
        assert ("replacement" in wire) == (diners == 2)
        assert "alternative_for" not in wire and "replaces_recipe_option" not in wire and "replaces_file_id" not in wire
        if diners == 2:
            read = next(item for item in schema["read_selection"]["anyOf"] if item["type"] == "object")
            dish = read["properties"]["meals"]["items"]["properties"]["dishes"]["items"]
            relationship = next(
                item for item in dish["properties"]["replacement"]["anyOf"] if item["type"] == "object"
            )
            assert set(relationship["required"]) == {"target_dish_index", "member_ids"}
    assert meal_planner.save_reference_meal_plan.args_schema is meal_planner.ReferencePlanToolInput


@pytest.mark.asyncio
@pytest.mark.parametrize("model_type", [ChatCompletionsAdapter, ChatOpenAI])
@pytest.mark.parametrize("phase", ["preparation", "override_parallel", "saved"])
async def test_reference_serial_tool_setting_reaches_real_openai_wire_only_during_preparation(
    model_type, phase, services
):
    """工具准备接收完整 JSON；原模型不变，保存后的无工具回复仍走 SSE。"""
    wire_requests = []

    def respond(request):
        """内存 HTTP 边界只记录实际载荷，不访问网络。"""
        wire = json.loads(request.content)
        wire_requests.append(wire)
        message = {"role": "assistant", "content": "合成模型回复"}
        if phase != "saved":
            message["tool_calls"] = [
                {
                    "id": "synthetic-search",
                    "type": "function",
                    "function": {"name": "search_reference_recipes", "arguments": '{"query":"燕麦 鸡蛋"}'},
                }
            ]
        return sdk_response(
            message,
            "synthetic-completion",
            3,
            2,
            stream=wire.get("stream") is True,
        )

    settings = {"temperature": 0.17, "max_completion_tokens": 64}
    if phase == "override_parallel":
        settings["parallel_tool_calls"] = True
    original_settings = settings.copy()
    messages = [human(), receipt()] if phase == "saved" else [human()]
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        model = model_type(
            model="gpt-6.1-sol",
            api_key="synthetic-test-key",
            base_url="https://example.invalid/v1",
            http_async_client=client,
            use_responses_api=False,
            stream_usage=True,
            max_retries=0,
        )
        original_streaming = model.disable_streaming
        request = request_for(messages).override(model=model, model_settings=settings)

        async def call_model(prepared):
            """沿用 create_agent 的工具绑定与 model_settings 传递方式。"""
            bound = (
                prepared.model.bind_tools(prepared.tools, tool_choice=prepared.tool_choice, **prepared.model_settings)
                if prepared.tools
                else prepared.model.bind(**prepared.model_settings)
            )
            chunks = [chunk async for chunk in bound.astream([prepared.system_message, *prepared.messages])]
            result = chunks[0]
            for chunk in chunks[1:]:
                result += chunk
            return ModelResponse(result=[message_chunk_to_message(result)])

        handler = AsyncMock(side_effect=call_model)
        result = await MealPlanResultMiddleware().awrap_model_call(request, handler)

    handler.assert_awaited_once()
    prepared = handler.await_args.args[0]
    if model_type is ChatOpenAI and phase != "saved":
        assert prepared is request
    else:
        assert prepared is not request
    assert result.result[0].text == "合成模型回复"
    assert len(wire_requests) == 1
    wire = wire_requests[0]
    assert wire["temperature"] == 0.17 and wire["max_completion_tokens"] == 64
    assert request.model is model and request.model_settings is settings
    assert model.disable_streaming is original_streaming is False
    assert "complete_tool_responses" not in wire
    assert "complete_tool_responses" not in model.model_dump()
    assert settings == original_settings
    assert request.tools == TOOLS and request.tool_choice == "any" and request.response_format
    if phase == "saved":
        assert prepared.tools == [] and prepared.tool_choice is None and prepared.response_format is None
        assert prepared.model_settings == original_settings
        assert prepared.model is model and wire["stream"] is True
        assert "tools" not in wire and "parallel_tool_calls" not in wire
        services.final.assert_awaited_once()
    elif model_type is ChatCompletionsAdapter:
        assert prepared.model_settings == {**original_settings, "parallel_tool_calls": False}
        assert prepared.model_settings is not settings
        assert prepared.model is not model and prepared.model.complete_tool_responses is True
        assert prepared.model.disable_streaming is False and model.complete_tool_responses is False
        assert wire.get("stream") is not True
        assert wire["parallel_tool_calls"] is False
        assert "parallel_tool_calls" not in wire.get("extra_body", {})
        functions = {tool["function"]["name"]: tool["function"] for tool in wire["tools"]}
        assert list(functions) == list(REFERENCE_TOOLS)
        assert {"query", "queries"} <= set(functions["search_reference_recipes"]["parameters"]["properties"])
        assert result.result[0].tool_calls == [
            {
                "id": "synthetic-search",
                "name": "search_reference_recipes",
                "args": {"query": "燕麦 鸡蛋"},
                "type": "tool_call",
            }
        ]
        services.final.assert_not_awaited()
    else:
        assert prepared.model is model and prepared.model_settings is settings
        assert wire["stream"] is True
        assert wire.get("parallel_tool_calls") == original_settings.get("parallel_tool_calls")
        services.final.assert_not_awaited()


@pytest.mark.asyncio
async def test_complete_tool_responses_keep_arguments_audit_usage_and_streamed_finalization(services, monkeypatch):
    """真实 SDK 与 v3 图连接三路参数、保存、流式收尾和审计；数据库与来源服务仍为合成边界。"""
    searches = AsyncMock(return_value={"items": [{"file_id": "synthetic-file", "chunk_id": "synthetic-chunk"}]})
    monkeypatch.setattr(reference_meal_plan_service, "search_reference_recipes", searches)
    audit_repository = SimpleNamespace(start=AsyncMock(return_value=(None, True)), finish=AsyncMock())

    @asynccontextmanager
    async def audit_session():
        """只隔离审计数据库，不替换实际生命周期消费者。"""
        yield object()

    monkeypatch.setattr(model_message_audit_service.pg_manager, "get_async_session_context", audit_session)
    monkeypatch.setattr(model_message_audit_service, "ModelMessageAuditRepository", lambda db: audit_repository)
    context = Context()
    collector = model_message_audit_service.ModelMessageAuditCollector(
        run_id=context.run_id,
        request_id=context.request_id,
        thread_id=context.thread_id,
        worker_id="synthetic-worker",
    )
    queries = ["燕麦 鸡蛋", "米饭 鸡胸肉", "西兰花 豆腐"]
    wire_requests = []

    def respond(request):
        """供应商 stub 故意返回三个合法调用，验证参数完整性不依赖其遵守串行请求。"""
        wire = json.loads(request.content)
        wire_requests.append(wire)
        call_index = len(wire_requests)
        if call_index == 1:
            tool_calls = [
                {
                    "id": f"synthetic-search-{index}",
                    "type": "function",
                    "function": {"name": "search_reference_recipes", "arguments": json.dumps({"query": query})},
                }
                for index, query in enumerate(queries)
            ]
        elif call_index == 2:
            tool_calls = [
                {
                    "id": "synthetic-save",
                    "type": "function",
                    "function": {"name": "save_reference_meal_plan", "arguments": json.dumps(SAVE_ARGS)},
                }
            ]
        else:
            assert call_index == 3, "保存后只能出现一次无工具最终模型调用"
            tool_calls = []
        message = {"role": "assistant", "content": "模型正文不拥有餐单事实。" if not tool_calls else ""}
        if tool_calls:
            message["tool_calls"] = tool_calls
        return sdk_response(message, f"synthetic-completion-{call_index}", 3, 2, stream=wire.get("stream") is True)

    observed = ObserveRequests()
    native = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        model = ChatCompletionsAdapter(
            model="gpt-6.1-sol",
            api_key="synthetic-test-key",
            base_url="https://example.invalid/v1",
            http_async_client=client,
            use_responses_api=False,
            stream_usage=True,
            max_retries=0,
        )
        graph = create_agent(
            model,
            tools=TOOLS,
            middleware=[MealPlanResultMiddleware(), observed, usage.TokenUsageMiddleware()],
            context_schema=Context,
            checkpointer=InMemorySaver(),
        )
        config = {"configurable": {"thread_id": context.thread_id}}
        async with await graph.astream_events(
            {"messages": [human()]}, context=context, config=config, version="v3", transformers=[CustomTransformer]
        ) as events:
            async for event in events:
                if event["method"] != "messages":
                    continue
                params = event["params"]
                message, metadata = params["data"]
                native.append((message, metadata))
                await collector.consume(
                    message,
                    {
                        **metadata,
                        "stream_event": {
                            "namespace": params["namespace"],
                            "seq": event["seq"],
                            "timestamp": params["timestamp"],
                        },
                    },
                )
        state = await graph.aget_state(config)

    assert len(wire_requests) == 3
    assert [wire.get("stream") is True for wire in wire_requests] == [False, False, True]
    assert [wire["parallel_tool_calls"] for wire in wire_requests[:2]] == [False, False]
    assert "tools" not in wire_requests[-1] and "parallel_tool_calls" not in wire_requests[-1]
    assert all("complete_tool_responses" not in wire for wire in wire_requests)
    assert model.disable_streaming is False
    assert model.complete_tool_responses is False and "complete_tool_responses" not in model.model_dump()
    assert all(request.model.complete_tool_responses is True for request in observed.requests[:2])
    assert all(request.model.disable_streaming is False for request in observed.requests)
    assert observed.requests[-1].model is model and observed.requests[-1].tools == []
    assert sorted(call.args[1] for call in searches.await_args_list) == sorted(queries)
    assert all(call.args[0] == context for call in searches.await_args_list)
    tools = [message for message in state.values["messages"] if isinstance(message, ToolMessage)]
    assert len(tools) == 4 and all(message.status == "success" for message in tools)
    assert services.saved.await_count == 1
    assert services.saved.await_args.args[0] == context
    assert ReferencePlanDraft.model_validate(services.saved.await_args.args[1]) == ReferencePlanDraft.model_validate(
        DRAFT
    )
    assert [json.loads(call.args[1]) for call in services.final.await_args_list] == [{"preview_id": PREVIEW}] * 2
    final = state.values["messages"][-1]
    assert json.loads(final.text) == snapshot()
    lifecycle_starts = [
        message for message, _ in native if isinstance(message, dict) and message.get("event") == "message-start"
    ]
    assert final.id == lifecycle_starts[-1]["id"]
    assert final.usage_metadata["total_tokens"] == 5
    assert state.values["token_usage"]["run"]["model_call_count"] == 3
    assert state.values["token_usage"]["run"]["usage_reported_call_count"] == 3
    assert state.values["token_usage"]["run"]["total"] == {"input_tokens": 9, "output_tokens": 6, "total_tokens": 15}
    assert audit_repository.start.await_count == audit_repository.finish.await_count == 3
    started = [call.kwargs for call in audit_repository.start.await_args_list]
    finished = [call.kwargs for call in audit_repository.finish.await_args_list]
    assert [item["operation_id"] for item in started] == [item["operation_id"] for item in finished]
    assert finished[-1]["operation_id"] == final.id
    assert all(item["run_id"] == context.run_id and item["request_id"] == context.request_id for item in finished)
    assert [item["usage"]["total_tokens"] for item in finished] == [5, 5, 5]
    assert [item["metadata"]["finish_metadata"]["finish_reason"] for item in finished] == [
        "tool_calls",
        "tool_calls",
        "stop",
    ]
    assert [item["metadata"]["finish_metadata"]["id"] for item in finished[:2]] == [
        "synthetic-completion-1",
        "synthetic-completion-2",
    ]
    assert all(item["metadata"]["finish_metadata"]["model_name"] == "gpt-6.1-sol" for item in finished)
    assert all(item["metadata"]["finish_metadata"]["model_provider"] == "openai" for item in finished)
    assert all(
        item["metadata"]["finish_metadata"]["system_fingerprint"] == "synthetic-fingerprint" for item in finished
    )
    assert [item["metadata"]["finish_metadata"]["token_usage"]["total_tokens"] for item in finished[:2]] == [5, 5]
    assert [call["args"]["query"] for call in finished[0]["metadata"]["tool_calls"]] == queries
    assert finished[1]["metadata"]["tool_calls"][0]["name"] == "save_reference_meal_plan"
    assert not finished[-1]["metadata"]["tool_calls"]


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", ["invalid-json", '{"query":'])
@pytest.mark.parametrize("preserve_reasoning,output_version", [(False, None), (True, "v1")])
async def test_complete_response_keeps_invalid_arguments_without_executing_tools(
    arguments, preserve_reasoning, output_version, monkeypatch
):
    """真实 SDK/ToolNode 参数边界保持非法记录；不以模型桥证明来源授权或最终发布。"""
    search = AsyncMock()
    monkeypatch.setattr(reference_meal_plan_service, "search_reference_recipes", search)
    wire_requests = []

    def respond(request):
        """非法参数为独立输入，禁止补成空对象或有效查询。"""
        wire_requests.append(json.loads(request.content))
        return sdk_response(
            {
                "role": "assistant",
                "content": "",
                "reasoning_content": "合成推理原文",
                "tool_calls": [
                    {
                        "id": "synthetic-invalid-call",
                        "type": "function",
                        "function": {"name": "search_reference_recipes", "arguments": arguments},
                    }
                ],
            },
            "synthetic-invalid-completion",
            3,
            2,
            stream=wire_requests[-1].get("stream") is True,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        original = ChatCompletionsAdapter(
            model="gpt-6.1-sol",
            api_key="synthetic-test-key",
            base_url="https://example.invalid/v1",
            http_async_client=client,
            preserve_reasoning=preserve_reasoning,
            output_version=output_version,
            use_responses_api=False,
            max_retries=0,
        )
        model = original.model_copy(update={"complete_tool_responses": True})
        graph = create_agent(model, tools=TOOLS, context_schema=Context, checkpointer=InMemorySaver())
        context = Context()
        config = {"configurable": {"thread_id": context.thread_id}}
        async with await graph.astream_events(
            {"messages": [human()]}, context=context, config=config, version="v3", transformers=[CustomTransformer]
        ) as events:
            async for _ in events:
                pass
        state = await graph.aget_state(config)

    assert len(wire_requests) == 1 and wire_requests[0].get("stream") is False
    assert "complete_tool_responses" not in wire_requests[0] and "complete_tool_responses" not in model.model_dump()
    assert original.complete_tool_responses is False and original.disable_streaming is False
    search.assert_not_awaited()
    assert not any(isinstance(message, ToolMessage) for message in state.values["messages"])
    final = state.values["messages"][-1]
    assert not final.tool_calls and len(final.invalid_tool_calls) == 1
    invalid = final.invalid_tool_calls[0]
    assert invalid["id"] == "synthetic-invalid-call"
    assert invalid["name"] == "search_reference_recipes" and invalid["args"] == arguments
    assert invalid["error"]
    assert final.usage_metadata["total_tokens"] == 5
    assert final.response_metadata["finish_reason"] == "tool_calls"
    assert final.response_metadata["id"] == "synthetic-invalid-completion"
    assert final.response_metadata["model_name"] == "gpt-6.1-sol"
    if preserve_reasoning:
        assert any(block.get("reasoning") == "合成推理原文" for block in final.content_blocks)


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["non_reference", "non_openai", "no_tools"])
async def test_serial_tool_setting_does_not_change_other_requests(boundary, services):
    """非参考、非 OpenAI 和无工具准备请求不继承供应商参数。"""
    context = Context(tools=list(SAFE_PLANNER_TOOLS)) if boundary == "non_reference" else Context()
    settings = {"temperature": 0.17}
    request = request_for([human()], context).override(model_settings=settings)
    if boundary != "non_openai":
        request = request.override(model=ChatCompletionsAdapter(model="gpt-6.1-sol", api_key="synthetic-test-key"))
    if boundary == "no_tools":
        request = request.override(tools=[])
    handler = AsyncMock(return_value=ModelResponse(result=[AIMessage(content="继续准备")]))

    await MealPlanResultMiddleware().awrap_model_call(request, handler)

    handler.assert_awaited_once_with(request)
    assert request.model_settings is settings and settings == {"temperature": 0.17}
    if isinstance(request.model, ChatCompletionsAdapter):
        assert request.model.complete_tool_responses is False and request.model.disable_streaming is False
    services.final.assert_not_awaited()


@pytest.mark.asyncio
async def test_successful_save_triggers_one_real_tool_free_model_and_preserves_identity_usage(services):
    """缺陷恢复后此模型会继续保存；修复后只有两次真实调用和一次工具执行。"""
    model = RepeatingSaveModel(plan=[])
    state, observed, native = await run_graph(model)
    assert [call["tools"] for call in model.calls] == [list(REFERENCE_TOOLS), []]
    assert len(model.finished) == 2
    services.saved.assert_awaited_once()
    assert services.saved.await_args.args[0] == Context()
    assert ReferencePlanDraft.model_validate(services.saved.await_args.args[1]) == ReferencePlanDraft.model_validate(
        DRAFT
    )
    assert len([item for item in state.values["messages"] if isinstance(item, ToolMessage)]) == 1
    assert len(observed.requests) == 2
    final_request = observed.requests[-1]
    assert final_request.tools == [] and final_request.tool_choice is None and final_request.response_format is None
    assert final_request.system_message.text.startswith("原有授权、来源与专业边界。")
    assert PREVIEW in final_request.system_message.text
    final_message = state.values["messages"][-1]
    assert json.loads(final_message.text) == snapshot()
    final_model_chunks = [
        message
        for message, _ in native
        if isinstance(message, AIMessageChunk) and message.text == "模型正文不拥有餐单事实。"
    ]
    assert len(final_model_chunks) == 1
    assert final_message.id == "provider-final-real" == final_model_chunks[0].id
    assert final_message.additional_kwargs == {"synthetic_provider_field": "retained"}
    assert final_message.response_metadata["finish_reason"] == "stop"
    assert final_message.response_metadata["model_name"] == "synthetic-provider"
    assert final_message.usage_metadata == {"input_tokens": 7, "output_tokens": 4, "total_tokens": 11}
    assert state.values["token_usage"]["run"]["model_call_count"] == 2
    assert state.values["token_usage"]["tool_count"] == 0
    assert [json.loads(call.args[1]) for call in services.final.await_args_list] == [{"preview_id": PREVIEW}] * 2


@pytest.mark.asyncio
async def test_failed_save_can_be_corrected_before_tool_free_finalization(services):
    """真实 ToolNode 将首轮 schema 失败写成 error，修正成功后才进入最终调用。"""
    model = RepeatingSaveModel(plan=[], fail_first_save=True)
    state, _, _ = await run_graph(model)
    assert [bool(call["tools"]) for call in model.calls] == [True, True, False]
    assert [item.status for item in state.values["messages"] if isinstance(item, ToolMessage)] == ["error", "success"]
    assert services.saved.await_count == 1 and services.final.await_count == 2
    assert json.loads(state.values["messages"][-1].text) == snapshot()


@pytest.mark.asyncio
async def test_same_checkpoint_new_request_must_save_again(services):
    """同一线程旧成功回执不能跳过下一请求的准备工具。"""
    checkpoint = InMemorySaver()
    await run_graph(RepeatingSaveModel(plan=[]), checkpoint=checkpoint)
    services.saved.return_value = snapshot(OTHER_PREVIEW)
    second = RepeatingSaveModel(plan=[], identity_prefix="second-")
    state, _, _ = await run_graph(
        second,
        checkpoint=checkpoint,
        context=Context(request_id="second-request", run_id="second-run"),
    )
    assert [bool(call["tools"]) for call in second.calls] == [True, False]
    assert services.saved.await_count == 2
    assert json.loads(state.values["messages"][-1].text) == snapshot(OTHER_PREVIEW)


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["no_human", "untagged", "latest_other_request", "save_before_current_human"])
async def test_old_or_unscoped_receipts_cannot_finalize_current_request(boundary, services):
    """只检查最新 Human 的请求边界，不向前搜寻可利用的旧请求标签。"""
    messages = {
        "no_human": [receipt()],
        "untagged": [HumanMessage("无标签"), receipt()],
        "latest_other_request": [human(), human("other-request"), receipt()],
        "save_before_current_human": [human("old-request"), receipt(), human()],
    }[boundary]
    request = request_for(messages)
    handler = AsyncMock(return_value=ModelResponse(result=[AIMessage(content="继续准备")]))
    await MealPlanResultMiddleware().awrap_model_call(request, handler)
    handler.assert_awaited_once()
    sent = handler.call_args.args[0]
    assert sent.tools == request.tools and sent.tool_choice == request.tool_choice
    assert sent.state == request.state
    if boundary == "save_before_current_human":
        assert sent.messages == [messages[0], messages[2]]
    else:
        assert sent is request
    services.final.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_save_alone_keeps_preparation_and_original_question_contract(services):
    """失败保存不能提前收尾，原有补充问题仍交给业务服务核验。"""
    messages = [human(), receipt(status="error", content="合成保存失败")]
    request = request_for(messages)
    handler = AsyncMock(return_value=ModelResponse(result=[AIMessage(content="继续准备")]))
    middleware = MealPlanResultMiddleware()
    await middleware.awrap_model_call(request, handler)
    handler.assert_awaited_once_with(request)
    services.final.assert_not_awaited()
    original = '{"questions":["还需补充哪项资料？"]}'
    services.final.side_effect = None
    services.final.return_value = {"status": "needs_input"}
    result = await middleware.aafter_model({"messages": [*messages, AIMessage(content=original)]}, request.runtime)
    services.final.assert_awaited_once_with(request.runtime.context, original)
    assert json.loads(result["messages"][0].text) == {"status": "needs_input"}


@pytest.mark.asyncio
async def test_unstructured_final_after_real_reads_gets_one_forced_save_attempt(services, monkeypatch):
    """已读商品与原谱时，遗漏保存的自由正文只触发一次受限补救调用。"""
    authorize = AsyncMock()
    monkeypatch.setattr("yuxi.services.health_consultation_service.require_consultation_attempt", authorize)
    messages = [
        human(),
        receipt(name="get_reference_plan_context", content="{}"),
        receipt(name="find_reference_products", content="{}"),
        receipt(name="search_reference_recipes", content="{}"),
        receipt(name="read_reference_recipe", content="{}"),
    ]
    request = request_for(messages)
    save = AIMessage(
        content="", tool_calls=[{"id": "save-once", "name": "save_reference_meal_plan", "args": SAVE_ARGS}]
    )
    handler = AsyncMock(
        side_effect=[
            ModelResponse(result=[AIMessage(content="早餐午餐晚餐已经计划好，但没有保存回执")]),
            ModelResponse(result=[save]),
        ]
    )
    response = await MealPlanResultMiddleware().awrap_model_call(request, handler)
    assert response.result == [save]
    assert handler.await_count == 2
    forced = handler.await_args_list[1].args[0]
    assert [tool.name for tool in forced.tools] == ["save_reference_meal_plan"]
    assert forced.tool_choice == {"type": "function", "function": {"name": "save_reference_meal_plan"}}
    authorize.assert_awaited_once_with(request.runtime.context, messages)


@pytest.mark.asyncio
@pytest.mark.parametrize("recovered", [True, False])
async def test_invalid_save_tool_json_gets_one_bounded_retry_after_real_reads(services, monkeypatch, recovered):
    """供应商返回非法保存参数时只重试一次，仍不接受未校验的餐单正文。"""
    authorize = AsyncMock()
    monkeypatch.setattr("yuxi.services.health_consultation_service.require_consultation_attempt", authorize)
    messages = [
        human(),
        receipt(name="get_reference_plan_context", content="{}"),
        receipt(name="find_reference_products", content="{}"),
        receipt(name="search_reference_recipes", content="{}"),
        receipt(name="read_reference_recipe", content="{}"),
    ]
    request = request_for(messages)
    invalid = AIMessage(
        content="",
        invalid_tool_calls=[
            {
                "id": "malformed-save",
                "name": "save_reference_meal_plan",
                "args": '{"read_selection":{}}}',
                "error": "Failed to parse tool call arguments as JSON",
            }
        ],
    )
    valid = AIMessage(
        content="", tool_calls=[{"id": "recovered-save", "name": "save_reference_meal_plan", "args": SAVE_ARGS}]
    )
    handler = AsyncMock(
        side_effect=[ModelResponse(result=[invalid]), ModelResponse(result=[valid if recovered else invalid])]
    )
    if recovered:
        response = await MealPlanResultMiddleware().awrap_model_call(request, handler)
        assert response.result == [valid]
    else:
        with pytest.raises(HealthVisionError, match="reference_tool_parameters_invalid"):
            await MealPlanResultMiddleware().awrap_model_call(request, handler)
    assert handler.await_count == 2
    forced = handler.await_args_list[1].args[0]
    assert [tool.name for tool in forced.tools] == ["save_reference_meal_plan"]
    assert forced.tool_choice == {"type": "function", "function": {"name": "save_reference_meal_plan"}}
    assert "顶层只提交read_selection" in forced.system_message.text
    authorize.assert_awaited_once_with(request.runtime.context, messages)
    services.saved.assert_not_awaited()


@pytest.mark.asyncio
async def test_invalid_save_tool_json_rechecks_authorization_before_retry(services, monkeypatch):
    """首次畸形工具调用后撤销授权，不再发起第二次模型调用。"""
    authorize = AsyncMock(side_effect=HealthVisionError("consent_revoked", "授权已撤销", 403))
    monkeypatch.setattr("yuxi.services.health_consultation_service.require_consultation_attempt", authorize)
    messages = [
        human(),
        receipt(name="get_reference_plan_context", content="{}"),
        receipt(name="find_reference_products", content="{}"),
        receipt(name="search_reference_recipes", content="{}"),
        receipt(name="read_reference_recipe", content="{}"),
    ]
    invalid = AIMessage(
        content="",
        invalid_tool_calls=[
            {
                "id": "malformed-save",
                "name": "save_reference_meal_plan",
                "args": '{"read_selection":{}}}',
                "error": "Failed to parse tool call arguments as JSON",
            }
        ],
    )
    handler = AsyncMock(return_value=ModelResponse(result=[invalid]))

    with pytest.raises(HealthVisionError, match="consent_revoked"):
        await MealPlanResultMiddleware().awrap_model_call(request_for(messages), handler)

    handler.assert_awaited_once()
    authorize.assert_awaited_once()
    services.saved.assert_not_awaited()


@pytest.mark.asyncio
async def test_invalid_save_tool_json_retries_through_graph_and_counts_both_model_calls(services, monkeypatch):
    """畸形保存参数经真实工具节点重试保存，首次和重试用量都进入本 Run。"""
    authorize = AsyncMock()
    monkeypatch.setattr("yuxi.services.health_consultation_service.require_consultation_attempt", authorize)
    messages = [human()]
    for number, name in enumerate(
        ("get_reference_plan_context", "find_reference_products", "search_reference_recipes", "read_reference_recipe")
    ):
        identity = f"source-{number}"
        messages.extend(
            [
                AIMessage(content="", tool_calls=[{"id": identity, "name": name, "args": {}}]),
                ToolMessage(content="{}", name=name, tool_call_id=identity, status="success"),
            ]
        )
    model = ControlledStreamModel(
        plan=[
            [
                AIMessageChunk(
                    content="",
                    invalid_tool_calls=[
                        {
                            "id": "malformed-save",
                            "name": "save_reference_meal_plan",
                            "args": '{"read_selection":{}}}',
                            "error": "Failed to parse tool call arguments as JSON",
                        }
                    ],
                    usage_metadata={"input_tokens": 3, "output_tokens": 2, "total_tokens": 5},
                )
            ],
            [
                AIMessageChunk(
                    content="",
                    tool_call_chunks=[
                        {
                            "name": "save_reference_meal_plan",
                            "args": json.dumps(SAVE_ARGS),
                            "id": "recovered-save",
                            "index": 0,
                        }
                    ],
                    usage_metadata={"input_tokens": 4, "output_tokens": 3, "total_tokens": 7},
                )
            ],
            [
                AIMessageChunk(
                    content='{"preview_id":"00000000-0000-4000-8000-000000000001"}',
                    usage_metadata={"input_tokens": 6, "output_tokens": 5, "total_tokens": 11},
                )
            ],
        ]
    )
    state, observed, _ = await run_graph(model, messages=messages)
    assert len(model.calls) == len(observed.requests) == 3
    assert [tool.name for tool in observed.requests[1].tools] == ["save_reference_meal_plan"]
    assert observed.requests[1].state["token_usage"]["run"]["model_call_count"] == 1, (
        observed.requests[1].state["token_usage"]["run"],
        state.values["token_usage"]["run"],
    )
    assert state.values["token_usage"]["run"]["model_call_count"] == 3
    assert state.values["token_usage"]["run"]["total"] == {
        "input_tokens": 13,
        "output_tokens": 10,
        "total_tokens": 23,
    }
    assert json.loads(state.values["messages"][-1].text) == snapshot()
    services.assembled.assert_awaited_once()
    services.saved.assert_awaited_once()
    authorize.assert_awaited_once()


@pytest.mark.asyncio
async def test_valid_questions_and_unread_recipes_do_not_force_save(services):
    """真实补充问题和缺少原谱回执的自由正文都不能被强迫保存。"""
    receipt_messages = [
        human(),
        receipt(name="get_reference_plan_context", content="{}"),
        receipt(name="find_reference_products", content="{}"),
        receipt(name="search_reference_recipes", content="{}"),
    ]
    for messages, answer in (
        (receipt_messages, "还没有打开食谱"),
        ([*receipt_messages, receipt(name="read_reference_recipe", content="{}")], '{"questions":["请确认食材限制"]}'),
    ):
        handler = AsyncMock(return_value=ModelResponse(result=[AIMessage(content=answer)]))
        await MealPlanResultMiddleware().awrap_model_call(request_for(messages), handler)
        handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_duplicate_receipts_ignore_failed_or_other_tools_and_use_current_candidate(services):
    """同 ID 幂等去重；失败与其他工具不得制造候选，也不能由最终模型换 ID。"""
    messages = [
        human(),
        receipt(content="失败正文", status="error"),
        receipt(OTHER_PREVIEW, name="read_reference_recipe"),
        receipt(),
        receipt(),
    ]
    request = request_for(messages, Context(tools=[*REFERENCE_TOOLS, "query_family_nutrition_knowledge"]))
    handler = AsyncMock(return_value=ModelResponse(result=[AIMessage(content="最终模型")]))
    await MealPlanResultMiddleware().awrap_model_call(request, handler)
    prepared = handler.await_args.args[0]
    assert prepared.tools == [] and prepared.tool_choice is None and prepared.response_format is None
    assert request.tools == TOOLS and request.tool_choice == "any" and request.response_format
    final = AIMessage(content=json.dumps({"preview_id": OTHER_PREVIEW}), id="real-final-id")
    result = await MealPlanResultMiddleware().aafter_model({"messages": [*messages, final]}, request.runtime)
    assert json.loads(result["messages"][0].text) == snapshot()
    assert result["messages"][0].id == "real-final-id"
    assert final.text == json.dumps({"preview_id": OTHER_PREVIEW})
    assert [json.loads(call.args[1]) for call in services.final.await_args_list] == [{"preview_id": PREVIEW}] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["ambiguous", "malformed", "missing", "wrong_type"])
async def test_ambiguous_or_malformed_success_receipt_fails_closed(bad, services):
    """成功保存审计格式错误或出现不同 ID 时，两个 hook 都必须拒绝。"""
    extra = {
        "ambiguous": receipt(OTHER_PREVIEW),
        "malformed": receipt(content="{broken"),
        "missing": receipt(content="{}"),
        "wrong_type": receipt(content='{"preview_id":12}'),
    }[bad]
    request = request_for([human(), receipt(), extra])
    handler = AsyncMock()
    with pytest.raises(HealthVisionError, match="reference_receipt_invalid"):
        await MealPlanResultMiddleware().awrap_model_call(request, handler)
    with pytest.raises(HealthVisionError, match="reference_receipt_invalid"):
        await MealPlanResultMiddleware().aafter_model(
            {"messages": [*request.messages, AIMessage(content="最终正文")]}, request.runtime
        )
    handler.assert_not_awaited()
    services.final.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [
        SAFE_PLANNER_TOOLS,
        INITIAL_PLANNER_TOOLS,
        FAMILY_PLANNER_TOOLS,
        ("search_meal_plan_recipes", "preview_meal_plan"),
    ],
)
async def test_other_planner_modes_keep_original_final_answer_contract(mode, services):
    """正式单人、初始、家庭和普通草稿模式不继承参考餐单强制收尾。"""
    request = request_for([human(), receipt()], Context(tools=list(mode)))
    handler = AsyncMock(return_value=ModelResponse(result=[AIMessage(content="继续原流程")]))
    await MealPlanResultMiddleware().awrap_model_call(request, handler)
    handler.assert_awaited_once_with(request)
    services.final.assert_not_awaited()
    original = '{"questions":["合成补充问题"]}'
    services.final.return_value = {"status": "needs_input"}
    services.final.side_effect = None
    await MealPlanResultMiddleware().aafter_model(
        {"messages": [*request.messages, AIMessage(content=original)]}, request.runtime
    )
    services.final.assert_awaited_once_with(request.runtime.context, original)


@pytest.mark.asyncio
async def test_real_final_service_rejects_missing_current_run_audit_before_model(monkeypatch):
    """真实 planner/reference 服务要求同 Run 完成审计，checkpoint 中的成功字样不够。"""
    session, run = object(), SimpleNamespace(id="current-run", uid="synthetic-user")
    binding = SimpleNamespace(initial_planner_selection={"selection": {"mode": "reference"}})

    @asynccontextmanager
    async def session_context():
        """只替换数据库连接边界。"""
        yield session

    monkeypatch.setattr(health_meal_plan_service.pg_manager, "get_async_session_context", session_context)
    monkeypatch.setattr(health_meal_plan_service, "require_planner_run", AsyncMock(return_value=(run, binding)))
    monkeypatch.setattr(reference_meal_plan_service, "bound_reference_context", AsyncMock())
    monkeypatch.setattr(reference_meal_plan_service, "reference_result_in_session", AsyncMock(return_value=snapshot()))
    audits = AsyncMock(return_value=[])
    monkeypatch.setattr(reference_meal_plan_service, "tool_payloads", audits)
    handler = AsyncMock()
    with pytest.raises(HealthVisionError, match="reference_receipt_invalid"):
        await MealPlanResultMiddleware().awrap_model_call(request_for([human(), receipt()]), handler)
    audits.assert_awaited_once_with(session, run, "save_reference_meal_plan")
    handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_source_invalidated_after_final_model_is_rechecked_and_rejected(services):
    """准备时有效不能替代最终重验；失败时 checkpoint 不含可发布最终快照。"""
    services.final.side_effect = [snapshot(), HealthVisionError("source_invalidated", "合成来源已失效", 410)]
    model, checkpoint = RepeatingSaveModel(plan=[]), InMemorySaver()
    with pytest.raises(HealthVisionError, match="source_invalidated"):
        await run_graph(model, checkpoint=checkpoint)
    assert [bool(call["tools"]) for call in model.calls] == [True, False]
    assert services.saved.await_count == 1 and services.final.await_count == 2
    stored = await checkpoint.aget_tuple({"configurable": {"thread_id": "synthetic-thread"}})
    assert not any(
        isinstance(message, AIMessage) and message.content == json.dumps(snapshot(), ensure_ascii=False)
        for message in stored.checkpoint["channel_values"]["messages"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", ["{}", "invalid-json"])
async def test_provider_tool_calls_in_tool_free_final_turn_never_execute(arguments, services):
    """供应商忽略无工具请求时，合法或非法工具调用都不能继续执行。"""
    terminal = AIMessageChunk(
        id="provider-violated-final",
        content="",
        tool_call_chunks=[{"name": "save_reference_meal_plan", "args": arguments, "id": "extra-save", "index": 0}],
    )
    model = RepeatingSaveModel(plan=[], terminal=terminal)
    with pytest.raises(HealthVisionError, match="planner_finalization_invalid"):
        await run_graph(model)
    assert [bool(call["tools"]) for call in model.calls] == [True, False]
    assert services.saved.await_count == 1 and services.final.await_count == 1


@pytest.mark.asyncio
async def test_reference_reads_candidates_before_repeated_searches():
    from yuxi.agents.buildin.health_meal_planner.graph import ReferenceContextMiddleware

    middleware = ReferenceContextMiddleware()
    context = receipt(name="get_reference_plan_context", content='{"restriction_verification":{"status":"verified"}}')
    messages = [human(), context]
    handler = AsyncMock(return_value="observed")
    await middleware.awrap_model_call(request_for(messages), handler)
    assert [t.name for t in handler.call_args.args[0].tools] == ["find_reference_products"]
    messages.extend(
        [
            receipt(name="find_reference_products"),
            receipt(name="search_reference_recipes", content='{"items":[{"file_id":"source"}]}'),
        ]
    )
    await middleware.awrap_model_call(request_for(messages), handler)
    assert [t.name for t in handler.call_args.args[0].tools] == ["read_reference_recipe"]
    context.content = '{"restriction_verification":{"status":"needs_verification"}}'
    await middleware.awrap_model_call(request_for(messages), handler)
    assert len(handler.call_args.args[0].tools) == len(TOOLS)


@pytest.mark.asyncio
@pytest.mark.parametrize("first_valid", [True, False])
async def test_reference_menu_opens_missing_searched_recipes_without_model_guess(monkeypatch, first_valid):
    """已审计菜单缺少原谱时，真实模型只收到来源绑定的读取编号。"""
    from yuxi.agents.buildin.health_meal_planner.graph import ReferenceContextMiddleware

    menu = [
        {
            "meal_type": "lunch",
            "dishes": [
                {"file_id": "target", "chunk_id": "target-chunk"},
                {"file_id": "side", "chunk_id": "side-chunk"},
            ],
        }
    ]
    messages = [
        human(),
        receipt(
            name="get_reference_plan_context",
            content='{"restriction_verification":{"status":"verified"},"meal_targets":{"lunch":{}}}',
        ),
        receipt(name="find_reference_products", content="{}"),
        receipt(
            name="search_reference_recipes",
            content=json.dumps(
                {
                    "items": [
                        {"file_id": "target", "chunk_id": "target-chunk"},
                        {"file_id": "side", "chunk_id": "side-chunk"},
                    ],
                    "menus": [menu],
                }
            ),
        ),
        receipt(name="read_reference_recipe", content='{"items":[{"file_id":"target","chunk_id":"target-chunk"}]}'),
    ]
    read_call = AIMessage(
        content="",
        tool_calls=[
            {
                "id": "model-read",
                "name": "read_reference_recipe",
                "args": {"recipes": [{"file_id": "side", "chunk_id": "side-chunk"}]},
            }
        ],
    )
    authorize = AsyncMock()
    monkeypatch.setattr("yuxi.services.health_consultation_service.require_consultation_attempt", authorize)
    wrong_call = AIMessage(
        content="",
        tool_calls=[
            {
                "id": "wrong-save",
                "name": "save_reference_meal_plan",
                "args": SAVE_ARGS,
            }
        ],
    )
    handler = AsyncMock(
        side_effect=[
            ModelResponse(result=[read_call if first_valid else wrong_call]),
            ModelResponse(result=[read_call]),
        ]
    )

    response = await ReferenceContextMiddleware().awrap_model_call(request_for(messages), handler)

    assert handler.await_count == (1 if first_valid else 2)
    sent = handler.await_args.args[0]
    assert [tool.name for tool in sent.tools] == ["read_reference_recipe"]
    assert '"file_id": "side"' in sent.system_message.text
    assert response.result == [read_call]
    if first_valid:
        authorize.assert_not_awaited()
    else:
        authorize.assert_awaited_once()
        assert "上次未按编号调用" in sent.system_message.text


@pytest.mark.asyncio
async def test_reference_menu_read_stops_after_two_wrong_model_calls(monkeypatch):
    """供应商连续忽略来源绑定读取时，由第三次真实模型调用提出补充问题。"""
    from yuxi.agents.buildin.health_meal_planner.graph import ReferenceContextMiddleware

    monkeypatch.setattr("yuxi.services.health_consultation_service.require_consultation_attempt", AsyncMock())
    messages = [
        human(),
        receipt(
            name="get_reference_plan_context",
            content='{"restriction_verification":{"status":"verified"},"meal_targets":{"lunch":{}}}',
        ),
        receipt(name="find_reference_products", content="{}"),
        receipt(
            name="search_reference_recipes",
            content=json.dumps(
                {
                    "items": [{"file_id": "side", "chunk_id": "side-chunk"}],
                    "menus": [[{"meal_type": "lunch", "dishes": [{"file_id": "side", "chunk_id": "side-chunk"}]}]],
                }
            ),
        ),
    ]
    wrong_call = AIMessage(
        content="",
        tool_calls=[
            {
                "id": "wrong-save",
                "name": "save_reference_meal_plan",
                "args": SAVE_ARGS,
            }
        ],
    )
    question = AIMessage(content='{"questions":["请重新提交调整"]}')
    handler = AsyncMock(
        side_effect=[
            ModelResponse(result=[wrong_call]),
            ModelResponse(result=[wrong_call]),
            ModelResponse(result=[question]),
        ]
    )

    response = await ReferenceContextMiddleware().awrap_model_call(request_for(messages), handler)

    assert handler.await_count == 3
    assert handler.await_args.args[0].tools == []
    assert response.result == [question]
    assert not response.result[0].tool_calls
    assert json.loads(response.result[0].text)["questions"]


@pytest.mark.parametrize(
    "call",
    [
        {"id": "", "name": "read_reference_recipe", "args": {"file_id": "side", "chunk_id": "side-chunk"}},
        {
            "id": "read",
            "name": "read_reference_recipe",
            "args": {
                "recipes": [{"file_id": "side", "chunk_id": "side-chunk"}],
                "file_id": "extra",
            },
        },
        {
            "id": "read",
            "name": "read_reference_recipe",
            "args": {
                "recipes": [{"file_id": "side", "chunk_id": "side-chunk", "other": "extra"}],
            },
        },
    ],
)
def test_reference_menu_read_rejects_unauditable_or_extra_arguments(call):
    """缺少工具调用身份或混入多余参数，均不得进入 ToolNode。"""
    from yuxi.agents.buildin.health_meal_planner.graph import ReferenceContextMiddleware

    response = ModelResponse(result=[AIMessage(content="", tool_calls=[call])])
    assert not ReferenceContextMiddleware._reference_menu_read_matches(
        response, [{"file_id": "side", "chunk_id": "side-chunk"}]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("ignore_first", [False, True])
async def test_reference_menu_missing_read_passes_real_tool_node(services, monkeypatch, ignore_first):
    """服务端选用检索回执补读原谱，真实工具节点注入当前运行身份。"""
    from yuxi.agents.buildin.health_meal_planner.graph import ReferenceContextMiddleware
    from yuxi.agents.middlewares.token_usage import TokenUsageMiddleware

    read = AsyncMock(return_value={"file_id": "side", "chunk_id": "side-chunk"})
    monkeypatch.setattr(reference_meal_plan_service, "read_reference_recipe", read)
    authorize = AsyncMock()
    monkeypatch.setattr("yuxi.services.health_consultation_service.require_consultation_attempt", authorize)
    services.final.side_effect = None
    services.final.return_value = {"status": "needs_input", "questions": ["请确认餐单"]}
    menu = [
        {
            "meal_type": "lunch",
            "dishes": [
                {"file_id": "target", "chunk_id": "target-chunk"},
                {"file_id": "side", "chunk_id": "side-chunk"},
            ],
        }
    ]
    messages = [
        human(),
        receipt(
            name="get_reference_plan_context",
            content='{"restriction_verification":{"status":"verified"},"meal_targets":{"lunch":{}}}',
        ),
        receipt(name="find_reference_products", content="{}"),
        receipt(
            name="search_reference_recipes",
            content=json.dumps(
                {
                    "items": [
                        {"file_id": "target", "chunk_id": "target-chunk"},
                        {"file_id": "side", "chunk_id": "side-chunk"},
                    ],
                    "menus": [menu],
                }
            ),
        ),
        receipt(name="read_reference_recipe", content='{"items":[{"file_id":"target","chunk_id":"target-chunk"}]}'),
    ]
    planned = [
        [
            AIMessageChunk(
                content="",
                tool_call_chunks=[
                    {
                        "name": "read_reference_recipe",
                        "args": '{"recipes":[{"file_id":"side","chunk_id":"side-chunk"}]}',
                        "id": "model-read",
                        "index": 0,
                    }
                ],
            )
        ],
        [AIMessageChunk(content='{"questions":["请确认餐单"]}')],
    ]
    if ignore_first:
        planned.insert(
            0,
            [
                AIMessageChunk(
                    content="",
                    tool_call_chunks=[
                        {
                            "name": "save_reference_meal_plan",
                            "args": json.dumps(SAVE_ARGS),
                            "id": "ignored-choice",
                            "index": 0,
                        }
                    ],
                )
            ],
        )
    model = ControlledStreamModel(plan=planned)
    graph = create_agent(
        model,
        tools=TOOLS,
        system_prompt="合成来源边界",
        middleware=[ReferenceContextMiddleware(), MealPlanResultMiddleware(), TokenUsageMiddleware()],
        context_schema=Context,
        checkpointer=InMemorySaver(),
    )
    config = {"configurable": {"thread_id": "menu-read-test"}}

    async for _ in graph.astream(
        {"messages": messages}, context=Context(thread_id="menu-read-test"), config=config, stream_mode="messages"
    ):
        pass

    state = await graph.aget_state(config)
    read.assert_awaited_once_with(Context(thread_id="menu-read-test"), "side", "side-chunk")
    assert len(model.calls) == (3 if ignore_first else 2)
    assert authorize.await_count == int(ignore_first)
    assert any(
        isinstance(message, ToolMessage) and message.name == "read_reference_recipe" and message.status == "success"
        for message in state.values["messages"]
    )
    assert not any(
        isinstance(message, ToolMessage) and message.name == "save_reference_meal_plan"
        for message in state.values["messages"]
    )
    assert json.loads(state.values["messages"][-1].text)["status"] == "needs_input"


@pytest.mark.asyncio
async def test_reference_read_two_wrong_model_calls_keep_usage_and_audited_question(services, monkeypatch):
    """两次读取参数错误后，由第三次真实模型调用追问并累计全部用量。"""
    from yuxi.agents.buildin.health_meal_planner.graph import ReferenceContextMiddleware
    from yuxi.agents.middlewares.token_usage import TokenUsageMiddleware

    authorize = AsyncMock()
    monkeypatch.setattr("yuxi.services.health_consultation_service.require_consultation_attempt", authorize)
    services.final.side_effect = None
    services.final.return_value = {"status": "needs_input", "questions": ["请重新提交调整"]}
    messages = [
        human(),
        receipt(
            name="get_reference_plan_context",
            content='{"restriction_verification":{"status":"verified"},"meal_targets":{"lunch":{}}}',
        ),
        receipt(name="find_reference_products", content="{}"),
        receipt(
            name="search_reference_recipes",
            content=json.dumps(
                {
                    "items": [{"file_id": "side", "chunk_id": "side-chunk"}],
                    "menus": [[{"meal_type": "lunch", "dishes": [{"file_id": "side", "chunk_id": "side-chunk"}]}]],
                }
            ),
        ),
    ]

    def wrong(identity, usage):
        return AIMessageChunk(
            content="",
            tool_call_chunks=[
                {
                    "name": "save_reference_meal_plan",
                    "args": json.dumps(SAVE_ARGS),
                    "id": identity,
                    "index": 0,
                }
            ],
            usage_metadata=usage,
        )

    model = ControlledStreamModel(
        plan=[
            [wrong("wrong-1", {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5})],
            [wrong("wrong-2", {"input_tokens": 4, "output_tokens": 3, "total_tokens": 7})],
            [
                AIMessageChunk(
                    content='{"questions":["请重新提交调整"]}',
                    usage_metadata={"input_tokens": 6, "output_tokens": 5, "total_tokens": 11},
                )
            ],
        ]
    )
    graph = create_agent(
        model,
        tools=TOOLS,
        system_prompt="合成来源边界",
        middleware=[ReferenceContextMiddleware(), MealPlanResultMiddleware(), TokenUsageMiddleware()],
        context_schema=Context,
        checkpointer=InMemorySaver(),
    )
    config = {"configurable": {"thread_id": "wrong-read-test"}}

    async for _ in graph.astream(
        {"messages": messages}, context=Context(thread_id="wrong-read-test"), config=config, stream_mode="messages"
    ):
        pass

    state = await graph.aget_state(config)
    assert len(model.calls) == 3
    assert authorize.await_count == 2
    assert state.values["token_usage"]["run"]["model_call_count"] == 3
    assert state.values["token_usage"]["run"]["total"] == {
        "input_tokens": 13,
        "output_tokens": 10,
        "total_tokens": 23,
    }
    assert not any(
        isinstance(message, ToolMessage) and message.name == "save_reference_meal_plan"
        for message in state.values["messages"]
    )
    assert json.loads(state.values["messages"][-1].text)["status"] == "needs_input"


@pytest.mark.asyncio
async def test_reference_read_incomplete_receipts_stop_at_budget(services, monkeypatch):
    """读取回执未包含目标编号时有界追问，避免重复读取直到图递归失败。"""
    from yuxi.agents.buildin.health_meal_planner.graph import ReferenceContextMiddleware
    from yuxi.agents.middlewares.token_usage import TokenUsageMiddleware

    read = AsyncMock(return_value={"file_id": "other", "chunk_id": "other-chunk"})
    monkeypatch.setattr(reference_meal_plan_service, "read_reference_recipe", read)
    monkeypatch.setattr("yuxi.services.health_consultation_service.require_consultation_attempt", AsyncMock())
    services.final.side_effect = None
    services.final.return_value = {"status": "needs_input", "questions": ["请重新提交调整"]}
    messages = [
        human(),
        receipt(
            name="get_reference_plan_context",
            content='{"restriction_verification":{"status":"verified"},"meal_targets":{"lunch":{}}}',
        ),
        receipt(name="find_reference_products", content="{}"),
        receipt(
            name="search_reference_recipes",
            content=json.dumps(
                {
                    "items": [{"file_id": "side", "chunk_id": "side-chunk"}],
                    "menus": [[{"meal_type": "lunch", "dishes": [{"file_id": "side", "chunk_id": "side-chunk"}]}]],
                }
            ),
        ),
    ]
    model = ControlledStreamModel(
        plan=[
            [
                AIMessageChunk(
                    content="",
                    tool_call_chunks=[
                        {
                            "name": "read_reference_recipe",
                            "args": '{"file_id":"side","chunk_id":"side-chunk"}',
                            "id": "read-1",
                            "index": 0,
                        }
                    ],
                )
            ],
            [
                AIMessageChunk(
                    content="",
                    tool_call_chunks=[
                        {
                            "name": "read_reference_recipe",
                            "args": '{"file_id":"side","chunk_id":"side-chunk"}',
                            "id": "read-2",
                            "index": 0,
                        }
                    ],
                )
            ],
            [AIMessageChunk(content='{"questions":["请重新提交调整"]}')],
        ]
    )
    graph = create_agent(
        model,
        tools=TOOLS,
        system_prompt="合成来源边界",
        middleware=[ReferenceContextMiddleware(), MealPlanResultMiddleware(), TokenUsageMiddleware()],
        context_schema=Context,
        checkpointer=InMemorySaver(),
    )
    config = {"configurable": {"thread_id": "read-budget-test"}}

    async for _ in graph.astream(
        {"messages": messages}, context=Context(thread_id="read-budget-test"), config=config, stream_mode="messages"
    ):
        pass

    state = await graph.aget_state(config)
    assert len(model.calls) == 3
    assert read.await_count == 2
    assert json.loads(state.values["messages"][-1].text)["status"] == "needs_input"


@pytest.mark.asyncio
async def test_unsearched_recipe_after_failed_save_returns_question(services):
    """来源不在本轮检索时保留拒绝回执，并以补充问题结束本轮。"""
    messages = [
        human(),
        AIMessage(
            content="", tool_calls=[{"id": "synthetic-call", "name": "save_reference_meal_plan", "args": SAVE_ARGS}]
        ),
        receipt(
            name="save_reference_meal_plan",
            status="error",
            content='{"error_code":"reference_meal_incomplete","request_id":"synthetic-request"}',
        ),
        AIMessage(
            content="",
            tool_calls=[
                {
                    "id": "missing-source",
                    "name": "read_reference_recipe",
                    "args": {"file_id": "unknown", "chunk_id": "chunk"},
                }
            ],
        ),
        ToolMessage(
            content='{"error_code":"reference_recipe_not_searched"}',
            name="read_reference_recipe",
            tool_call_id="missing-source",
            status="error",
        ),
    ]
    question = AIMessage(content='{"questions":["请重新提交调整"]}')
    handler = AsyncMock(return_value=ModelResponse(result=[question]))
    middleware = MealPlanResultMiddleware()

    response = await middleware.awrap_model_call(request_for(messages), handler)

    handler.assert_awaited_once()
    assert handler.await_args.args[0].tools == []
    answer = response.result[0]
    assert json.loads(answer.text)["questions"]
    services.final.side_effect = None
    services.final.return_value = {"status": "needs_input", "questions": json.loads(answer.text)["questions"]}
    result = await middleware.aafter_model({"messages": [*messages, answer]}, SimpleNamespace(context=Context()))
    assert json.loads(result["messages"][0].text)["status"] == "needs_input"
    services.saved.assert_not_awaited()

@pytest.fixture(autouse=True)
def isolate_account_memory_context(monkeypatch):
    """本组验证既有图协议；账号记忆在独立真实 PG/HTTP 测试覆盖。"""
    from unittest.mock import AsyncMock
    from yuxi.agents.middlewares import health_memory_context
    monkeypatch.setattr(health_memory_context, "process_memory_for_run", AsyncMock(return_value={}))
    monkeypatch.setattr(health_memory_context, "memory_context_for_run", AsyncMock(return_value={}))

@pytest.mark.asyncio
@pytest.mark.parametrize("calls", [1, 2])
async def test_database_reference_search_uses_one_batch_before_receipts(calls):
    """数据库菜谱一步查库存；模型绕开并行设置也不能发出两次检索。"""
    from yuxi.agents.buildin.health_meal_planner.graph import ReferenceContextMiddleware

    context = receipt(
        name="get_reference_plan_context",
        content=json.dumps({
            "sources": {"recipe_source": "recipe_catalog"},
            "restriction_verification": {"status": "supported_terms"},
        }),
    )
    model_result = ModelResponse(result=[AIMessage(content="", tool_calls=[
        {"name": "search_reference_recipes", "args": {"queries": ["花菜", "地瓜汤"]}, "id": f"search-{i}"}
        for i in range(calls)
    ])])
    handler = AsyncMock(return_value=model_result)
    middleware = ReferenceContextMiddleware()
    if calls == 1:
        assert await middleware.awrap_model_call(request_for([human(), context]), handler) is model_result
    else:
        with pytest.raises(HealthVisionError, match="reference_tool_parameters_invalid"):
            await middleware.awrap_model_call(request_for([human(), context]), handler)
    request = handler.call_args.args[0]
    assert [tool.name for tool in request.tools] == ["search_reference_recipes"]
    assert request.model_settings["parallel_tool_calls"] is False
    assert "queries" in request.system_message.text


@pytest.mark.asyncio
async def test_database_reference_empty_batch_cannot_trigger_second_search():
    """缺口明确返回用户；同一运行不重试或降级为自备。"""
    from yuxi.agents.buildin.health_meal_planner.graph import ReferenceContextMiddleware

    context = receipt(name="get_reference_plan_context", content='{"sources":{"recipe_source":"recipe_catalog"}}')
    empty = receipt(
        name="search_reference_recipes", content='{"items":[],"coverage_gaps":[{"reason":"market_supply"}]}'
    )
    handler = AsyncMock(return_value="observed")
    await ReferenceContextMiddleware().awrap_model_call(request_for([human(), context, empty]), handler)
    request = handler.call_args.args[0]
    assert not request.tools and request.tool_choice is None
    assert "coverage_gaps" in request.system_message.text


def test_catalog_model_projection_keeps_ingredients_and_audit_intact():
    """保留用量位置、异议及可选商品，原审计消息不被改写。"""
    context = receipt(name="get_reference_plan_context", content=json.dumps({
        "sources": {"recipe_source": "recipe_catalog", "member_hashes": "raw-private"},
        "diner_count": 3, "current_daily_plan": {"meals": []},
    }))
    search = receipt(name="search_reference_recipes", content=json.dumps({
        "items": [{
            "file_id": "f1", "name": "菜", "purchase_status": "has_gaps",
            "excerpt": "raw-excerpt", "ingredient_matches": [{"ingredient": "味噌"}],
        }],
        "menus": [[{"meal_type": "dinner", "dishes": [{"file_id": "f1", "chunk_id": "c1"}]}]],
        "coverage_gaps": [], "market_only": False,
    }))
    matches = [
        {"status": "matched", "candidate_key": "k0", "candidate_products": [{"product_id": "a"}]},
        {"status": "needs_confirmation", "candidate_key": "k1"},
        {"status": "matched", "candidate_key": "k2", "candidate_products": [
            {"product_id": "c", "product_name": "黄油", "skus": ["hidden"]},
            {"product_id": "d", "product_name": "黄油乙", "skus": ["hidden"]},
        ]},
    ]
    read = receipt(name="read_reference_recipe", content=json.dumps({"items": [{
        "recipe_option": "r0000000000000001", "file_id": "f1", "chunk_id": "c1", "content": "raw-original",
        "chunks_hash": "raw-hash", "recipe_check": {
            "status": "has_gaps", "name": "菜", "ingredients": ["花菜", "味噌", "黄油"],
            "steps": ["拌匀"], "ingredient_matches": matches,
        },
    }]}))
    prior = [m.content for m in (context, search, read)]
    _, *view = MealPlanResultMiddleware._reference_model_messages(request_for([human(), context, search, read]))
    assert [m.content for m in (context, search, read)] == prior
    ctx, found, detail = [json.loads(m.content) for m in view]
    assert ctx == {"sources": {"recipe_source": "recipe_catalog"}, "diner_count": 3}
    assert found["items"] == [{"file_id": "f1", "name": "菜", "purchase_status": "has_gaps"}]
    assert found["menus"][0][0]["dishes"][0]["chunk_id"] == "c1"
    dish = detail["items"][0]
    assert "content" not in dish and "chunks_hash" not in dish
    assert dish["recipe_option"] == "r0000000000000001"
    check = dish["recipe_check"]
    assert check["ingredients"] == ["花菜", "味噌", "黄油"] and check["steps"] == ["拌匀"]
    assert check["ingredient_matches"] == [
        {"position": 1, "status": "needs_confirmation"},
        {"position": 2, "status": "matched", "candidate_key": "k2", "candidate_products": [
            {"product_id": "c", "product_name": "黄油"}, {"product_id": "d", "product_name": "黄油乙"},
        ]},
    ]


@pytest.mark.asyncio
async def test_reference_menu_allows_save_after_full_menu_plus_extra_reads():
    """读完一套完整备选菜单后再多读其他套备选菜谱时，不强制拦截为 read_reference_recipe，放行保存。"""
    from yuxi.agents.buildin.health_meal_planner.graph import ReferenceContextMiddleware

    messages = [
        human(),
        receipt(
            name="get_reference_plan_context",
            content=json.dumps({
                "sources": {"recipe_source": "recipe_catalog"},
                "restriction_verification": {"status": "verified"},
                "meal_targets": {"lunch": {}},
            }),
        ),
        receipt(
            name="search_reference_recipes",
            content=json.dumps({
                "items": [
                    {"file_id": "pg:d1", "chunk_id": "recipe_catalog"},
                    {"file_id": "pg:d2", "chunk_id": "recipe_catalog"},
                    {"file_id": "pg:d3", "chunk_id": "recipe_catalog"},
                    {"file_id": "pg:d4", "chunk_id": "recipe_catalog"},
                ],
                "menus": [
                    [{"meal_type": "lunch", "dishes": [
                        {"file_id": "pg:d1", "chunk_id": "recipe_catalog"},
                        {"file_id": "pg:d2", "chunk_id": "recipe_catalog"},
                    ]}],
                    [{"meal_type": "lunch", "dishes": [
                        {"file_id": "pg:d1", "chunk_id": "recipe_catalog"},
                        {"file_id": "pg:d3", "chunk_id": "recipe_catalog"},
                        {"file_id": "pg:d4", "chunk_id": "recipe_catalog"},
                    ]}],
                ],
            }),
        ),
        receipt(
            name="read_reference_recipe",
            content=json.dumps({"items": [
                {"file_id": "pg:d1", "chunk_id": "recipe_catalog"},
                {"file_id": "pg:d2", "chunk_id": "recipe_catalog"},
            ]}),
        ),
        receipt(
            name="read_reference_recipe",
            content=json.dumps({"items": [{"file_id": "pg:d3", "chunk_id": "recipe_catalog"}]}),
        ),
    ]
    save_call = AIMessage(
        content="",
        tool_calls=[{"id": "save-1", "name": "save_reference_meal_plan", "args": SAVE_ARGS}],
    )
    handler = AsyncMock(return_value=ModelResponse(result=[save_call]))

    response = await ReferenceContextMiddleware().awrap_model_call(request_for(messages), handler)

    assert handler.await_count == 1
    sent = handler.await_args.args[0]
    assert {tool.name for tool in sent.tools} == {"read_reference_recipe", "save_reference_meal_plan"}
    assert sent.tool_choice == "any"
    assert "不得改用保存工具" not in sent.system_message.text
    assert response.result == [save_call]
