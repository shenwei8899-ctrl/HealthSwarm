"""工具决策结束后，在受控最终调用中输出可信正文增量。"""

import json
import re
from typing import NotRequired
from uuid import uuid4

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import AgentState
from langchain_core.callbacks import AsyncCallbackHandler, AsyncCallbackManager
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.config import get_stream_writer
from langgraph.prebuilt.tool_node import ToolRuntime
from langgraph.types import Command

from yuxi.services.health_evidence_types import (
    ConsultationAnswer,
    ConsultationSegmentedAnswer,
    CONSULTATION_CITATIONS_KEY,
)
from yuxi.services.health_catalog_policy import food_product_intent
from yuxi.services.health_vision_types import HealthVisionError
from yuxi.agents.middlewares.health_catalog_context import catalog_selection_ready
from yuxi.services.health_answer_segments import ConsultationSegmentStream


class HealthFinalAnswerState(AgentState):
    """最终阶段只属于当前请求，不能沿用上一轮 checkpoint 的标记。"""

    health_final_request_id: NotRequired[str]
    health_answer_phase: NotRequired[str]


@tool
def finalize_health_answer(runtime: ToolRuntime) -> Command:
    """本轮所需资料和业务工具已准备完成时单独调用；不传答案，随后生成最终正文。"""
    return Command(
        update={
            "health_final_request_id": runtime.context.request_id,
            "health_answer_phase": "final",
            "messages": [ToolMessage(content="资料准备完成，进入最终正文阶段。", tool_call_id=runtime.tool_call_id)],
        }
    )


@tool(args_schema=ConsultationAnswer)
def submit_consultation_answer(answer: str, citations: list[dict]) -> str:
    """提交带引用的最终答复，由中间件截取校验而不执行。"""
    raise RuntimeError("Final answer submissions are consumed by HealthFinalAnswerMiddleware")


@tool(args_schema=ConsultationSegmentedAnswer)
def submit_consultation_segments(segments: list[dict]) -> str:
    """按顺序提交独立完整的正文段落及其引用，由中间件逐段核对。"""
    raise RuntimeError("Segment submissions are consumed by HealthFinalAnswerMiddleware")


class HealthFinalAnswerMiddleware(AgentMiddleware[HealthFinalAnswerState]):
    """规划轮保留业务工具，最终轮只允许结构化引用结果工具。"""

    state_schema = HealthFinalAnswerState

    def __init__(self, *, fast_family_knowledge=False, stream_cited_segments=False):
        """仅普通咨询启用单次科普检索后的正文切换。"""
        self.fast_family_knowledge = fast_family_knowledge
        self.stream_cited_segments = stream_cited_segments

    async def abefore_agent(self, state, runtime):
        """新请求清除旧阶段，同请求恢复保留已完成的资料准备。"""
        if state.get("health_final_request_id") != runtime.context.request_id:
            return {"health_final_request_id": runtime.context.request_id, "health_answer_phase": "tools"}

    async def awrap_tool_call(self, request, handler):
        """所需资料齐备时由原工具节点原子保存回执和正文阶段。"""
        result = await handler(request)
        if not isinstance(result, ToolMessage) or result.status == "error":
            return result
        request_id = request.runtime.context.request_id
        if request.state.get("health_final_request_id") != request_id:
            return result
        messages = request.state.get("messages", [])
        tool_name = request.tool_call["name"]
        catalog_ready = tool_name == "select_food_products" and catalog_selection_ready([*messages, result], request_id)
        if catalog_ready or self._family_knowledge_ready(request, result, messages, request_id):
            return Command(
                update={
                    "messages": [result],
                    "health_final_request_id": request_id,
                    "health_answer_phase": "final",
                }
            )
        return result

    async def awrap_model_call(self, request, handler):
        """只在受控最终调用中发 custom；普通 ReAct 文本始终保持私有。"""
        final = (
            request.state.get("health_final_request_id") == request.runtime.context.request_id
            and request.state.get("health_answer_phase") == "final"
        )
        if not final:
            prompt = (
                "当前是资料准备阶段。保留并使用本轮所需的原业务工具，不撰写给用户的最终正文。"
                "准备完成后必须单独调用 finalize_health_answer，不要先生成完整答案，也不要把答案放入工具参数。"
            )
            if "select_food_products" in {tool.name for tool in request.tools}:
                prompt += (
                    "商品选品时若本轮所有资料已经齐备，可在select_food_products同时传ready_to_answer=true，"
                    "成功后系统直接进入最终正文，无需再调用finalize_health_answer。若仍需其他工具则传false。"
                )
            if self.fast_family_knowledge and any(t.name == "query_family_nutrition_knowledge" for t in request.tools):
                prompt += (
                    "仅问通用科普且一次家庭知识库检索就足以作答时，单独调用 query_family_nutrition_knowledge "
                    "并传 ready_to_answer=true，查到资料后直接进入最终正文。"
                    "还需多项资料、核对个人档案、已审核证据或商城操作时，勿声明资料齐备。"
                )
            response = await handler(
                request.override(
                    system_message=self._system_message(request, prompt),
                    tool_choice=request.tool_choice if request.tool_choice is not None else "any",
                )
            )
            message = getattr(response, "model_response", response).result[-1]
            if isinstance(message, AIMessage):
                calls = message.tool_calls
                if not calls or any(call["name"] == finalize_health_answer.name for call in calls) and len(calls) != 1:
                    raise HealthVisionError(
                        "answer_finalization_required", "答复准备阶段未正常结束，请重新提交咨询", 422
                    )
            return response

        # 预算已准备本轮模型；继续使用标准 handler，让用量和执行链看到最终请求。
        prompt = (
            "资料准备已经结束。当前只生成给用户的最终正文，不再调用工具或输出分析、工具计划。"
            "以最新用户消息为本轮任务，结合历史理解追问；除非本轮明确要求回顾、比较或汇总，否则不重复回答历史问题，也不自动续答旧轮未完成的问题。"
            "继续遵守原有用途、专业安全与引用规则，只使用本轮实际取得的资料和业务结果。"
        )
        family_ids = self._citation_ids(request, "query_family_nutrition_knowledge", "sources", "source_id")
        evidence_ids = self._citation_ids(request, "query_reviewed_nutrition_knowledge", "citations", "citation_id")
        buffered = bool(family_ids or evidence_ids)
        prompt += "正文不要写资料或证据标记。没有直接支持本题的资料时，如实说明缺口。"
        if buffered:
            final_tool = submit_consultation_segments if self.stream_cited_segments else submit_consultation_answer
            prompt += (
                f"只调用 {final_tool.name} 提交最终答复，不输出普通正文或调用其他工具。"
                + (
                    "每个segment的text是独立完整的自然语言段落；"
                    if self.stream_cited_segments
                    else "answer 是自然语言正文；"
                )
                + "citations 是实际采用的引用数组，"
                "每项仅有 kind 和 id；kind 为 family 或 reviewed。相关背景不必引用，无直接依据时数组为空。"
                "本轮可选 ID：" + json.dumps({"family": family_ids, "reviewed": evidence_ids})
            )
            if self.stream_cited_segments:
                prompt += (
                    "使用segments数组，逐段提交text及该段citations，不传answer字段。"
                    "首段直接回答本轮问题，不写占位或固定寒暄；每段独立完整，包含必要限定。"
                    "自然段到齐就结束该段对象，继续下一段；不要将全文塞进第一段。"
                )
        else:
            final_tool = None
        context = request.runtime.context
        route = {
            "request_id": context.request_id,
            "run_id": context.run_id,
            "thread_id": context.thread_id,
            "message_id": str(uuid4()),
        }
        writer = get_stream_writer()
        callback = HealthFinalAnswerCallback(
            writer,
            route,
            buffer=buffered,
            allow_tool_calls=buffered,
            segment_sources={"family": family_ids, "reviewed": evidence_ids}
            if buffered and self.stream_cited_segments
            else None,
        )
        callbacks = AsyncCallbackManager.configure(inheritable_callbacks=request.model.callbacks)
        callbacks.add_handler(callback, inherit=False)
        model = request.model.model_copy(update={"callbacks": callbacks})
        writer(
            {
                "type": "health_final_answer_start",
                **route,
                **({} if buffered else {"citations": []}),
                **({"format": "segments_v1"} if buffered and self.stream_cited_segments else {}),
            }
        )
        response = await handler(
            request.override(
                model=model,
                tools=[final_tool] if buffered else [],
                tool_choice=final_tool.name if buffered else None,
                response_format=None,
                system_message=self._system_message(request, prompt),
            )
        )
        message = response.result[0]
        if not isinstance(message, AIMessage):
            raise HealthVisionError("answer_stream_empty", "本次咨询未生成答复，请重新提交", 422)
        citations = []
        if buffered:
            calls = message.tool_calls
            if message.invalid_tool_calls or len(calls) != 1 or calls[0]["name"] != final_tool.name:
                raise HealthVisionError("citation_invalid", "本次答复未能核对引用，请重新提交问题", 409)
            try:
                if self.stream_cited_segments:
                    segmented = ConsultationSegmentedAnswer.model_validate(calls[0]["args"])
                    callback.segments.finish(segmented)
                    result = segmented.final_answer()
                else:
                    result = ConsultationAnswer.model_validate(calls[0]["args"])
                available = {"family": set(family_ids), "reviewed": set(evidence_ids)}
                if any(str(ref.id) not in available[ref.kind] for ref in result.citations):
                    raise ValueError("引用不属于本轮")
                answer = result.answer
                citations = [ref.model_dump(mode="json") for ref in result.citations]
            except ValueError as error:
                raise HealthVisionError("citation_invalid", "本次答复未能核对引用，请重新提交问题", 409) from error
            response.result[0] = AIMessage(
                content=answer,
                id=message.id,
                response_metadata=message.response_metadata,
                usage_metadata=message.usage_metadata,
                additional_kwargs={
                    **{key: value for key, value in message.additional_kwargs.items() if key != "tool_calls"},
                    CONSULTATION_CITATIONS_KEY: citations,
                },
            )
        else:
            if not message.text:
                raise HealthVisionError("answer_stream_empty", "本次咨询未生成答复，请重新提交", 422)
            if message.tool_calls or message.invalid_tool_calls:
                raise HealthVisionError("answer_stream_tool_call", "最终答复阶段不允许调用工具，请重新提交咨询", 422)
            answer = message.text
            response.result[0] = message.model_copy(
                update={"additional_kwargs": {**message.additional_kwargs, CONSULTATION_CITATIONS_KEY: []}}
            )
        if buffered and not self.stream_cited_segments:
            writer(
                {"type": "health_final_answer_delta", "content": answer, "offset": 0, "citations": citations, **route}
            )
        writer({"type": "health_final_answer_end", "offset": len(answer) if buffered else callback.offset, **route})
        return response

    def _family_knowledge_ready(self, request, result, messages, request_id):
        """只接受当前用户轮次独立且命中资料的科普调用。"""
        call = request.tool_call
        if (
            not self.fast_family_knowledge
            or call["name"] != "query_family_nutrition_knowledge"
            or call["args"].get("ready_to_answer") is not True
            or not messages
            or not isinstance(messages[-1], AIMessage)
            or len(messages[-1].tool_calls) != 1
            or messages[-1].invalid_tool_calls
            or messages[-1].tool_calls[0]["id"] != call["id"]
        ):
            return False
        human_index = next((i for i in range(len(messages) - 1, -1, -1) if isinstance(messages[i], HumanMessage)), None)
        if human_index is None:
            return False
        human = messages[human_index]
        if (
            human.additional_kwargs.get("health_request_id") != request_id
            or not isinstance(human.content, str)
            or not self._standalone_education_question(human.text)
            or any(
                isinstance(item, ToolMessage)
                and (item.name != "query_family_nutrition_knowledge" or item.status == "error")
                for item in messages[human_index + 1 : -1]
            )
        ):
            return False
        try:
            payload = json.loads(result.content)
        except (TypeError, ValueError):
            return False
        return (
            isinstance(payload, dict)
            and payload.get("status") == "ok"
            and payload.get("scope") == "general_education"
            and isinstance(payload.get("sources"), list)
            and bool(payload["sources"])
        )

    @staticmethod
    def _standalone_education_question(text):
        """通用科普按资料用途判断，不以特定营养词或问句长度限制。"""
        text = text.strip()
        question = text.rstrip("？?")
        return (
            bool(question)
            and (question != text or bool(re.search(r"吗$|么$|如何|怎么|为什么|什么是|有什么", question)))
            and not re.search(
                r"[。！!？?；;\n]|我|家人|家里|孩子|老人|怀孕|哺乳|年龄|岁|公斤|kg|BMI|"
                r"病|偏高|偏低|偏好|过敏|禁忌|指标|报告|档案|记录|记住|保存|日志|回顾|"
                r"吃了|喝了|吃过|刚吃|今天|明天|昨天|昨日|前天|几号|多少号|日期|星期几|周几|刚才|上一|前面|这次|这顿|那个|这个|上面|"
                r"安排|生成|制定|规划|设计|餐单|换菜|审核|指南|出处",
                question,
                re.IGNORECASE,
            )
            and not food_product_intent(question)
        )

    @staticmethod
    def _system_message(request, instruction):
        """保持原系统安全约束，只追加当前阶段说明。"""
        original = request.system_message.text if request.system_message else ""
        return SystemMessage(content=f"{original}\n\n{instruction}")

    @staticmethod
    def _citation_ids(request, tool_name, result_key, id_key):
        messages = request.messages
        index = next((i for i in range(len(messages) - 1, -1, -1) if isinstance(messages[i], HumanMessage)), None)
        if (
            index is None
            or messages[index].additional_kwargs.get("health_request_id") != request.runtime.context.request_id
        ):
            return []
        ids = []
        for message in messages[index + 1 :]:
            if not isinstance(message, ToolMessage) or message.name != tool_name or message.status == "error":
                continue
            try:
                payload = json.loads(message.content)
            except (TypeError, ValueError):
                continue
            entries = payload.get(result_key) if isinstance(payload, dict) else None
            if isinstance(entries, list):
                ids.extend(
                    entry[id_key] for entry in entries if isinstance(entry, dict) and isinstance(entry.get(id_key), str)
                )
        return list(dict.fromkeys(ids))


class HealthFinalAnswerCallback(AsyncCallbackHandler):
    """只绑定本轮最终模型，按装配选择完整缓冲或解析引用段落。"""

    raise_error = True

    def __init__(self, writer, route, *, buffer=False, allow_tool_calls=False, segment_sources=None):
        """回调状态只存于本次模型调用，不进入 checkpoint 或模型输入。"""
        self.writer = writer
        self.route = dict(route)
        self.offset = 0
        self.buffer = buffer
        self.allow_tool_calls = allow_tool_calls
        self.segments = (
            ConsultationSegmentStream(writer, route, segment_sources) if segment_sources is not None else None
        )
        self.segment_block = None
        self.segment_format = None

    async def on_stream_event(self, event, **kwargs):
        """只消费 BaseAgent 的 v3 协议，避免供应商 token 回调和桥接事件重复发布。"""
        if self.segments is not None:
            self._segment_event(event)
            return
        content = event.get("content") or {}
        delta = event.get("delta") or {}
        fields = delta.get("fields") or {}
        if any("tool" in str(value.get("type", "")) for value in (content, delta, fields)):
            if self.allow_tool_calls:
                return
            raise HealthVisionError("answer_stream_tool_call", "最终答复阶段不允许调用工具，请重新提交咨询", 422)
        if event.get("event") == "content-block-delta" and delta.get("type") == "text-delta":
            text = delta.get("text")
            if isinstance(text, str) and text:
                if not self.buffer:
                    self.writer(
                        {"type": "health_final_answer_delta", "content": text, "offset": self.offset, **self.route}
                    )
                self.offset += len(text)

    def _segment_event(self, event):
        """只接收唯一最终工具块，忽略私有普通文本及推理内容。"""
        kind = event.get("event")
        content = event.get("content") or {}
        if kind == "content-block-start" and content.get("type") in {"tool_call", "tool_call_chunk"}:
            if (
                self.segment_block is not None
                or content.get("name") != submit_consultation_segments.name
                or type(event.get("index")) is not int
            ):
                raise HealthVisionError("answer_stream_invalid", "最终段落工具发生变化", 409)
            self.segment_block = event.get("index")
        elif kind == "content-block-delta":
            delta = event.get("delta") or {}
            fields = delta.get("fields") or {}
            snapshot = delta.get("type") == "block-delta" and fields.get("type") == "tool_call_chunk"
            if delta.get("type") == "tool-call-delta" or snapshot:
                if self.segment_block is None or event.get("index") != self.segment_block:
                    raise HealthVisionError("answer_stream_invalid", "段落工具流不完整", 409)
                wire_format = "snapshot" if snapshot else "incremental"
                if self.segment_format not in {None, wire_format}:
                    raise HealthVisionError("answer_stream_invalid", "段落工具流格式发生变化", 409)
                self.segment_format = wire_format
                args = fields.get("args") if snapshot else delta.get("args")
                if snapshot:
                    # core 1.6桥接发送累计参数；只消费稳定前缀后的新增部分。
                    if (
                        fields.get("name") != submit_consultation_segments.name
                        or not isinstance(args, str)
                        or not args.startswith(self.segments.raw)
                    ):
                        raise HealthVisionError("answer_stream_invalid", "累计段落参数发生改写", 409)
                    args = args[len(self.segments.raw) :]
                self.segments.feed(args)
