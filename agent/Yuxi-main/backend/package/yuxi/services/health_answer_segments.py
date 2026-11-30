"""普通咨询工具参数流：只将完整段落交给既有可信发布层。"""

import json

from yuxi.services.health_evidence_types import ConsultationAnswerSegment, ConsultationSegmentedAnswer
from yuxi.services.health_vision_types import HealthVisionError


class ConsultationSegmentStream:
    """单次最终工具调用的有界增量解析，扫描游标不反复遍历正文。"""

    def __init__(self, writer, route, sources):
        """仅允许本轮已检索来源，段序和偏移由服务端生成。"""
        self.writer, self.route = writer, dict(route)
        self.sources = {kind: set(ids) for kind, ids in sources.items()}
        self.raw, self.cursor, self.state = "", 0, "open"
        self.segments, self.offset = [], 0
        self.pending = None
        self.object_start = 0
        self.depth, self.quoted, self.escaped = 0, False, False

    def feed(self, fragment):
        """接收工具参数原文，完整段对象及其分隔符到齐后才输出候选。"""
        if not isinstance(fragment, str):
            self._invalid()
        if len(self.raw) + len(fragment) > 512000:
            self._invalid()
        self.raw += fragment
        while self.cursor < len(self.raw):
            if self.state == "segment":
                if not self._scan_segment():
                    return
                continue
            char = self.raw[self.cursor]
            if char.isspace():
                self.cursor += 1
                continue
            if self.state == "key":
                try:
                    key, end = json.JSONDecoder().raw_decode(self.raw, self.cursor)
                except json.JSONDecodeError:
                    return
                if key != "segments":
                    self._invalid()
                self.cursor, self.state = end, "colon"
            elif self.state in {"open", "colon", "array", "close"}:
                expected, following = {
                    "open": ("{", "key"),
                    "colon": (":", "array"),
                    "array": ("[", "item"),
                    "close": ("}", "done"),
                }[self.state]
                if char != expected:
                    self._invalid()
                self.cursor += 1
                self.state = following
            elif self.state in {"item", "next"}:
                if char != "{" or len(self.segments) >= 64:
                    self._invalid()
                self.object_start = self.cursor
                self.depth, self.quoted, self.escaped = 0, False, False
                self.state = "segment"
            elif self.state == "delimiter":
                if char not in {",", "]"}:
                    self._invalid()
                self._publish()
                self.cursor += 1
                self.state = "next" if char == "," else "close"
            else:
                self._invalid()

    def finish(self, answer: ConsultationSegmentedAnswer):
        """完整模型结果必须与已收到的段落逐项一致，禁止修改公开前缀。"""
        if self.state != "done" or self.segments != answer.segments:
            self._invalid()
        if self.offset != len(answer.final_answer().answer):
            self._invalid()

    def _scan_segment(self):
        """仅扫描本次新增字符，字符串内括号和转义不作为边界。"""
        while self.cursor < len(self.raw):
            char = self.raw[self.cursor]
            self.cursor += 1
            if self.quoted:
                if self.escaped:
                    self.escaped = False
                elif char == "\\":
                    self.escaped = True
                elif char == '"':
                    self.quoted = False
            elif char == '"':
                self.quoted = True
            elif char in "{[":
                self.depth += 1
            elif char in "}]":
                self.depth -= 1
                if self.depth == 0:
                    try:
                        value = json.loads(self.raw[self.object_start : self.cursor], object_pairs_hook=_unique_object)
                        self.pending = ConsultationAnswerSegment.model_validate(value)
                    except ValueError as error:
                        self._invalid(error)
                    self.state = "delimiter"
                    return True
        return False

    def _publish(self):
        """引用归属先做结构校验，实时权限与来源由异步可信流继续核对。"""
        segment = self.pending
        if any(str(ref.id) not in self.sources.get(ref.kind, ()) for ref in segment.citations):
            raise HealthVisionError("citation_invalid", "段落引用必须来自本轮资料", 409)
        content = ("\n\n" if self.segments else "") + segment.text
        if self.offset + len(content) > 32000:
            self._invalid()
        self.writer(
            {
                "type": "health_final_answer_segment",
                "segment_index": len(self.segments),
                "content": content,
                "offset": self.offset,
                "citations": [ref.model_dump(mode="json") for ref in segment.citations],
                **self.route,
            }
        )
        self.segments.append(segment)
        self.offset += len(content)
        self.pending = None

    @staticmethod
    def _invalid(cause=None):
        """协议失败立即终止，残缺或歧义数据不进入公开段落。"""
        raise HealthVisionError("answer_stream_invalid", "答复段落协议无法核对，请重新提交", 409) from cause


def _unique_object(pairs):
    """禁止重复JSON键覆盖同一段文字或引用字段。"""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("重复段落字段")
        result[key] = value
    return result
