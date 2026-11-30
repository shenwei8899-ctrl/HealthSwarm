"""专用最终模型生成期间，校验完整句段后公开咨询正文。"""

import json

from yuxi.services.health_vision_types import HealthVisionError
from yuxi.services.health_evidence_types import ConsultationAnswer

MAX_PREFIX_CHARS = 32000


HEALTH_PROGRESS_MESSAGES = {
    "running": "正在结合资料整理建议",
    "validating": "正在核对内容与资料来源",
    "reading_profile": "正在读取已确认的健康资料",
    "reading_categories": "正在整理食材分类",
    "choosing_categories": "正在结合健康资料筛选食材",
    "reading_products": "正在核对食材资料",
    "choosing_products": "正在挑选搭配食材",
    "selecting_products": "正在核对所选食材",
    "preparing_answer": "正在整理食材推荐说明",
    "searching_recipes": "正在查找合适的菜谱",
    "reading_recipes": "正在核对菜谱原文和食材",
    "saving_meal_plan": "正在核对并保存餐单",
}


def health_catalog_tool_phase(event):
    """仅从真实工具生命周期投影固定阶段，不公开参数或工具正文。"""
    if not isinstance(event, dict) or event.get("method") != "tools":
        return None
    data = event.get("data") or {}
    if not isinstance(data, dict):
        return None
    output = data.get("output")
    name = data.get("tool_name") or (output.get("name") if isinstance(output, dict) else None)
    stages = {
        "get_complete_health_profile": ("reading_profile", "choosing_categories"),
        "get_food_categories": ("reading_categories", "choosing_categories"),
        "find_food_packages": ("reading_products", "choosing_products"),
        "select_food_products": ("selecting_products", "preparing_answer"),
        "get_reference_plan_context": ("reading_profile", "choosing_categories"),
        "find_reference_products": ("reading_products", "searching_recipes"),
        "search_reference_recipes": ("searching_recipes", "reading_recipes"),
        "read_reference_recipe": ("reading_recipes", "saving_meal_plan"),
        "save_reference_meal_plan": ("saving_meal_plan", "validating"),
    }
    if not isinstance(name, str) or name not in stages:
        return None
    if data.get("event") == "tool-started":
        return stages[name][0]
    if data.get("event") == "tool-finished" and not (isinstance(output, dict) and output.get("status") == "error"):
        if name == "select_food_products":
            try:
                payload = json.loads(output.get("content", "")) if isinstance(output, dict) else None
            except (ValueError, TypeError):
                return None
            if not isinstance(payload, dict) or payload.get("ready_to_answer") is not True:
                return None
        return stages[name][1]
    return None


class TrustedHealthFinalAnswerStream:
    """只接受当前请求专用最终调用的候选，完整句段校验后公开。"""

    def __init__(self, validate, *, request_id, run_id, thread_id):
        self.validate = validate
        self.route = {"request_id": request_id, "run_id": run_id, "thread_id": thread_id}
        self.message_id = ""
        self.prefix = ""
        self.published = 0
        self.checked = 0
        self.finished = False
        self.citations = None
        self.segmented = False
        self.segment_index = 0

    async def consume(self, event: dict) -> dict | None:
        """忽略普通custom和其他执行的事件，禁止偏移缺口与中途换消息。"""
        if not isinstance(event, dict) or any(event.get(key) != value for key, value in self.route.items()):
            return None
        kind = event.get("type")
        if kind not in {
            "health_final_answer_start",
            "health_final_answer_delta",
            "health_final_answer_segment",
            "health_final_answer_end",
        }:
            return None
        message_id = event.get("message_id")
        if not isinstance(message_id, str) or not message_id:
            return None
        if kind == "health_final_answer_start":
            if self.message_id:
                raise HealthVisionError("answer_stream_conflict", "答复流发生变化，请重新提交咨询", 409)
            self.message_id = message_id
            self.citations = event.get("citations")
            self.segmented = event.get("format") == "segments_v1"
            return None
        if not self.message_id or message_id != self.message_id or self.finished:
            return None
        if kind == "health_final_answer_segment":
            return await self._consume_segment(event)
        offset = event.get("offset")
        if type(offset) is not int or offset < 0:
            raise HealthVisionError("answer_stream_offset", "答复流不完整，请重新提交咨询", 409)
        if kind == "health_final_answer_delta":
            if self.segmented:
                raise HealthVisionError("answer_stream_conflict", "段落流不能混入旧正文格式", 409)
            text = event.get("content")
            if not isinstance(text, str) or not text:
                return None
            if offset < len(self.prefix) and self.prefix[offset : offset + len(text)] == text:
                return None
            if offset != len(self.prefix):
                raise HealthVisionError("answer_stream_offset", "答复流不完整，请重新提交咨询", 409)
            if len(self.prefix) + len(text) > MAX_PREFIX_CHARS:
                raise HealthVisionError("answer_stream_limit", "本次咨询答复过长，已停止答复预览", 422)
            self.prefix += text
            if "citations" in event:
                self.citations = event["citations"]
                boundary = len(self.prefix)
            else:
                boundary = self._complete_boundary()
            if "citations" not in event and boundary - self.checked < 32:
                return None
        else:
            if offset != len(self.prefix):
                raise HealthVisionError("answer_stream_offset", "答复流不完整，请重新提交咨询", 409)
            self.finished = True
            boundary = len(self.prefix)
        if boundary <= self.published or boundary <= self.checked:
            return None
        self.checked = boundary
        try:
            if self.citations is None:
                await self.validate(self.prefix[:boundary])
            else:
                await self.validate(self.prefix[:boundary], refs=self.citations)
        except HealthVisionError as error:
            if error.code == "citation_invalid":
                return None  # 引用可能在后续句段，等待完整可校验前缀。
            raise
        delta = {"content": self.prefix[self.published : boundary], "offset": self.published, "message_id": message_id}
        self.published = boundary
        return delta

    async def _consume_segment(self, event):
        """完整段落按累计引用校验成功后才提交本地前缀状态。"""
        text, offset, index = event.get("content"), event.get("offset"), event.get("segment_index")
        if (
            not self.segmented
            or self.segment_index >= 64
            or type(index) is not int
            or index != self.segment_index
            or type(offset) is not int
            or offset != len(self.prefix)
            or not isinstance(text, str)
            or not text
            or self.prefix
            and not text.startswith("\n\n")
            or len(self.prefix) + len(text) > MAX_PREFIX_CHARS
        ):
            raise HealthVisionError("answer_stream_offset", "答复段落顺序或偏移无法核对", 409)
        try:
            segment = ConsultationAnswer(answer=text, citations=event.get("citations"))
        except ValueError as error:
            raise HealthVisionError("citation_invalid", "段落引用格式无法核对", 409) from error
        references = {(ref["kind"], ref["id"]): ref for ref in self.citations or []}
        for ref in segment.citations:
            value = ref.model_dump(mode="json")
            references.setdefault((value["kind"], value["id"]), value)
        refs = list(references.values())
        prefix = self.prefix + text
        # 完整段已携带引用，校验失败不能暂存等待后续段补齐。
        await self.validate(prefix, refs=refs)
        self.prefix, self.citations = prefix, refs
        self.checked = self.published = len(prefix)
        self.segment_index += 1
        return {"content": text, "offset": offset, "message_id": self.message_id}

    def _complete_boundary(self):
        """引用及文件名括号完整闭合后，才在句号、换行或段落末公开。"""
        stack, boundary = [], 0
        closing = {"]": "[", ")": "(", "）": "（"}
        for index, char in enumerate(self.prefix):
            if char in {"[", "(", "（"}:
                stack.append(char)
            elif char in closing and stack and stack[-1] == closing[char]:
                stack.pop()
            if not stack and char in "。！？!?\n":
                boundary = index + 1
        return boundary
