"""真实适配器与图：引用首段经过公开边界时后半段仍在等待。"""

import ast
import asyncio
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage
from langchain_core.outputs import ChatGenerationChunk
from langchain_core.tools import tool
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.stream.transformers import CustomTransformer
from pydantic import Field

from test.unit.middlewares.test_health_final_answer import Context, production
from test.unit.services.test_health_answer_stream import production_projection, run_identity
from yuxi.services.health_answer_stream import TrustedHealthFinalAnswerStream
from yuxi.services.health_vision_types import HealthVisionError

FIRST_ID = "11111111-1111-4111-8111-111111111111"
SECOND_ID = "22222222-2222-4222-8222-222222222222"


def production_adapter_class():
    """原样执行生产适配器及其wire函数，独立于Windows无关初始化。"""
    path = Path(__file__).resolve().parents[3] / "package/yuxi/models/chat.py"
    wanted = {
        "ChatCompletionsAdapter",
        "normalize_tool_call_chunks",
        "_reasoning_content",
        "_attach_user_uid_headers",
        "_sanitize_wire_abandoned_tool_calls",
        "_sanitize_wire_invalid_tool_calls",
    }
    nodes = [
        node
        for node in ast.parse(path.read_text(encoding="utf-8")).body
        if isinstance(node, (ast.ClassDef, ast.FunctionDef)) and node.name in wanted
    ]
    assert {node.name for node in nodes} == wanted
    module = ModuleType("consultation_segment_adapter_test")
    module.__dict__.update(
        ChatOpenAI=ChatOpenAI,
        AIMessage=AIMessage,
        AIMessageChunk=AIMessageChunk,
        ChatGenerationChunk=ChatGenerationChunk,
        Field=Field,
    )
    sys.modules[module.__name__] = module
    future = ast.parse("from __future__ import annotations").body[0]
    exec(compile(ast.Module(body=[future, *nodes], type_ignores=[]), str(path), "exec"), module.__dict__)
    return module.ChatCompletionsAdapter


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter", [False, True])
@pytest.mark.parametrize("revoke", [False, True])
async def test_cited_first_segment_is_public_before_provider_finishes(adapter, revoke):
    @tool
    async def query_family_nutrition_knowledge(query: str, ready_to_answer: bool = False) -> dict:
        """只返回合成的本轮科普来源。"""
        return {
            "status": "ok",
            "scope": "general_education",
            "sources": [{"source_id": FIRST_ID}, {"source_id": SECOND_ID}],
        }

    released = asyncio.Event()
    finished = False
    first = {"text": '首段🥦包含转义"及括号}，可独立阅读。', "citations": [{"kind": "family", "id": FIRST_ID}]}
    second = {"text": "第二段使用另一条本轮资料。", "citations": [{"kind": "family", "id": SECOND_ID}]}

    class WireStream:
        """仅替换供应商传输，协议解析、图与发布Owner全部保留。"""

        def __init__(self, step):
            self.step = step

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        def __aiter__(self):
            return self.iterate()

        async def iterate(self):
            nonlocal finished
            if self.step == 1:
                arguments = json.dumps({"query": "燕麦", "ready_to_answer": True})
                pieces = [(query_family_nutrition_knowledge.name, arguments)]
            else:
                pieces = [
                    (
                        production.submit_consultation_segments.name,
                        '{"segments":[' + json.dumps(first, ensure_ascii=True) + ",",
                    ),
                    (None, json.dumps(second, ensure_ascii=False) + "]}"),
                ]
            for index, (name, arguments) in enumerate(pieces):
                if self.step == 2 and index == 1:
                    await asyncio.wait_for(released.wait(), timeout=4)
                function = {"arguments": arguments}
                call = {"index": 0, "function": function}
                if name:
                    function["name"] = name
                    call.update(id=f"call-{self.step}", type="function")
                delta = {"tool_calls": [call]}
                if index == 0:
                    delta["role"] = "assistant"
                yield {
                    "id": f"message-{self.step}",
                    "object": "chat.completion.chunk",
                    "model": "synthetic",
                    "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
                }
            if self.step == 2:
                finished = True

    class Completions:
        """记录实际供应商请求次数及最终绑定工具。"""

        def __init__(self):
            self.calls = []

        async def create(self, **payload):
            self.calls.append(payload)
            return WireStream(len(self.calls))

    completions = Completions()
    model_class = production_adapter_class() if adapter else ChatOpenAI
    model = model_class(model="synthetic", api_key="synthetic", async_client=completions, max_retries=0)
    graph = create_agent(
        model,
        tools=[query_family_nutrition_knowledge, production.finalize_health_answer],
        middleware=[production.HealthFinalAnswerMiddleware(fast_family_knowledge=True, stream_cited_segments=True)],
        context_schema=Context,
        checkpointer=InMemorySaver(),
    )
    context = Context()
    public, refs = [], []
    source_revoked = False

    async def validate(prefix, *, refs):
        if source_revoked:
            raise HealthVisionError("source_invalidated", "synthetic withdrawal", 410)
        assert {ref["id"] for ref in refs} <= {FIRST_ID, SECOND_ID}

    trusted = TrustedHealthFinalAnswerStream(
        validate, request_id=context.request_id, run_id=context.run_id, thread_id=context.thread_id
    )
    project = production_projection()

    async def collect():
        nonlocal source_revoked
        async with await graph.astream_events(
            {
                "messages": [
                    HumanMessage(
                        "燕麦有哪些成分，怎样搭配合适？", additional_kwargs={"health_request_id": context.request_id}
                    )
                ]
            },
            context=context,
            config={"configurable": {"thread_id": context.thread_id}},
            version="v3",
            transformers=[CustomTransformer],
        ) as stream:
            async for event in stream:
                if event["method"] != "custom":
                    continue
                delta = await trusted.consume(event["params"]["data"])
                if delta is None:
                    continue
                envelope = {
                    "payload": {
                        "name": "yuxi.health_answer_delta",
                        "chunk": {
                            "delta": delta,
                            "validated_prefix": trusted.prefix,
                            "citation_refs": trusted.citations,
                        },
                    }
                }
                projected = project(run_identity(context), "custom", envelope)
                assert projected is not None
                public.append(projected["payload"]["chunk"]["content"])
                refs.append(list(trusted.citations))
                if len(public) == 1:
                    assert not finished and not released.is_set()
                    assert len(completions.calls) == 2
                    source_revoked = revoke
                    released.set()

    if revoke:
        with pytest.raises(HealthVisionError, match="source_invalidated"):
            await collect()
        assert public == [first["text"]]
        assert trusted.prefix == first["text"]
    else:
        await collect()
        assert public == [first["text"], "\n\n" + second["text"]]
        assert refs[-1] == first["citations"] + second["citations"]
        saved = await graph.aget_state({"configurable": {"thread_id": context.thread_id}})
        final = saved.values["messages"][-1]
        assert final.text == "".join(public) and not final.tool_calls
        assert final.additional_kwargs["health_citations_v1"] == refs[-1]
        assert finished
    assert len(completions.calls) == 2


def test_general_ready_question_is_not_limited_to_specific_keywords_or_eighty_characters():
    check = production.HealthFinalAnswerMiddleware._standalone_education_question
    assert check("燕麦有哪些成分，怎样搭配合适？")
    assert check("燕麦有哪些成分，" + "希望解释一般食物搭配原则，" * 8 + "怎样理解？")
    assert not check("结合我的档案和过敏记录，燕麦怎么吃？")


@pytest.mark.parametrize("snapshot", [False, True])
def test_segment_callback_accepts_native_fragments_and_core16_monotonic_snapshots(snapshot):
    """两种实际依赖协议均逐段发布，累计快照重送不能重复公开。"""
    events = []
    callback = production.HealthFinalAnswerCallback(events.append, {}, segment_sources={"family": [FIRST_ID]})
    name = production.submit_consultation_segments.name
    callback._segment_event(
        {"event": "content-block-start", "index": 0, "content": {"type": "tool_call_chunk", "name": name}}
    )
    first = {"text": "首段🙂", "citations": [{"kind": "family", "id": FIRST_ID}]}
    second = {"text": "后段", "citations": first["citations"]}
    wire = json.dumps({"segments": [first, second]})
    for position, fragment in enumerate(wire, 1):
        delta = {"type": "tool-call-delta", "args": fragment}
        if snapshot:
            delta = {
                "type": "block-delta",
                "fields": {"type": "tool_call_chunk", "name": name, "args": wire[:position]},
            }
        callback._segment_event({"event": "content-block-delta", "index": 0, "delta": delta})
        if snapshot:
            callback._segment_event({"event": "content-block-delta", "index": 0, "delta": delta})
    callback.segments.finish(production.ConsultationSegmentedAnswer.model_validate_json(wire))
    assert [item["content"] for item in events] == ["首段🙂", "\n\n后段"]


@pytest.mark.parametrize("change", ["rewrite", "name", "index", "mix", "nonstring"])
def test_snapshot_callback_rejects_protocol_changes_before_appending(change):
    """旧桥接累计参数不得重写、换工具、换块或混用增量协议。"""
    callback = production.HealthFinalAnswerCallback(lambda event: None, {}, segment_sources={"family": [FIRST_ID]})
    name = production.submit_consultation_segments.name
    callback._segment_event(
        {"event": "content-block-start", "index": 0, "content": {"type": "tool_call_chunk", "name": name}}
    )
    event = {
        "event": "content-block-delta",
        "index": 0,
        "delta": {"type": "block-delta", "fields": {"type": "tool_call_chunk", "name": name, "args": '{"segments":['}},
    }
    callback._segment_event(event)
    raw = callback.segments.raw
    if change == "rewrite":
        event["delta"]["fields"]["args"] = '{"changed":['
    elif change == "name":
        event["delta"]["fields"]["name"] = "other_tool"
    elif change == "index":
        event["index"] = 1
    elif change == "nonstring":
        event["delta"]["fields"]["args"] = None
    else:
        event["delta"] = {"type": "tool-call-delta", "args": "{"}
    with pytest.raises(HealthVisionError, match="answer_stream_invalid"):
        callback._segment_event(event)
    assert callback.segments.raw == raw
