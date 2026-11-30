"""完整引用段落增量、坏帧与累计公开边界。"""

import json

import pytest

from yuxi.services.health_answer_segments import ConsultationSegmentStream
from yuxi.services.health_answer_stream import TrustedHealthFinalAnswerStream
from yuxi.services.health_evidence_types import ConsultationSegmentedAnswer
from yuxi.services.health_vision_types import HealthVisionError

FIRST_ID = "11111111-1111-4111-8111-111111111111"
SECOND_ID = "22222222-2222-4222-8222-222222222222"
ROUTE = {"request_id": "request", "run_id": "run", "thread_id": "thread", "message_id": "message"}


def segment(text, source=FIRST_ID):
    """引用全部使用合成标识。"""
    return {"text": text, "citations": [{"kind": "family", "id": source}] if source else []}


def parser(events):
    """两条本轮来源与一个稳定运行身份。"""
    return ConsultationSegmentStream(events.append, ROUTE, {"family": [FIRST_ID, SECOND_ID], "reviewed": []})


def test_complete_first_segment_emits_while_second_is_incomplete():
    events = []
    stream = parser(events)
    first = segment('首段🙂含转义"、括号 } ] 与换行\n仍完整。')
    second = segment("后续独立段落。", SECOND_ID)
    prefix = '{"segments":[' + json.dumps(first, ensure_ascii=True) + ","
    for char in prefix:
        stream.feed(char)
    assert len(events) == 1
    assert events[0]["content"] == first["text"]
    stream.feed('{"text":"后续')
    assert len(events) == 1
    stream.feed('独立段落。","citations":' + json.dumps(second["citations"]) + "}]}")
    answer = ConsultationSegmentedAnswer(segments=[first, second])
    stream.finish(answer)
    assert events[1]["offset"] == len(first["text"])
    assert events[1]["content"] == "\n\n" + second["text"]
    assert answer.final_answer().answer == first["text"] + "\n\n" + second["text"]


@pytest.mark.parametrize(
    "wire",
    [
        '{"segments":[]}',
        '{"segments":[{"text":"x","citations":[]},]}',
        '{"segments":[{"text":"x","text":"y","citations":[] }]}',
        '{"segments":[{"text":"x","citations":[],"private":"hidden"}]}',
        '{"segments":[{"text":"x","citations":[]}],"extra":1}',
        '{"wrong":[]}',
    ],
)
def test_invalid_protocol_is_not_a_successful_answer(wire):
    stream = parser([])
    with pytest.raises(HealthVisionError):
        stream.feed(wire)


def test_incomplete_root_and_final_rewrite_fail_closed():
    stream = parser([])
    stream.feed('{"segments":[' + json.dumps(segment("首段")) + "]")
    with pytest.raises(HealthVisionError):
        stream.finish(ConsultationSegmentedAnswer(segments=[segment("首段")]))
    stream.feed("}")
    with pytest.raises(HealthVisionError):
        stream.finish(ConsultationSegmentedAnswer(segments=[segment("被改写")]))


def test_foreign_reference_and_size_limits_never_emit_the_bad_segment():
    events = []
    stream = parser(events)
    with pytest.raises(HealthVisionError, match="citation_invalid"):
        stream.feed(json.dumps({"segments": [segment("不能公开", "33333333-3333-4333-8333-333333333333")]}))
    assert not events
    for wire in [
        json.dumps({"segments": [segment("x" * 32001)]}),
        " " * 512001,
        json.dumps({"segments": [segment("x")] * 65}),
    ]:
        with pytest.raises(HealthVisionError):
            parser([]).feed(wire)


@pytest.mark.asyncio
async def test_publication_uses_cumulative_refs_and_keeps_failed_segment_out_of_prefix():
    checked = []
    revoked = False

    async def validate(prefix, *, refs):
        checked.append((prefix, refs))
        if revoked:
            raise HealthVisionError("source_invalidated", "synthetic withdrawal", 410)

    events = []
    stream = parser(events)
    stream.feed(json.dumps({"segments": [segment("首段🙂"), segment("第二段", SECOND_ID)]}))
    trusted = TrustedHealthFinalAnswerStream(
        validate, **{key: ROUTE[key] for key in ["request_id", "run_id", "thread_id"]}
    )
    await trusted.consume({"type": "health_final_answer_start", "format": "segments_v1", **ROUTE})
    first = await trusted.consume(events[0])
    assert first["content"] == "首段🙂"
    assert trusted.citations == segment("x")["citations"]
    revoked = True
    with pytest.raises(HealthVisionError, match="source_invalidated"):
        await trusted.consume(events[1])
    assert trusted.prefix == "首段🙂"
    assert trusted.published == len("首段🙂")
    revoked = False
    await trusted.consume(events[1])
    assert checked[-1][1] == segment("x")["citations"] + segment("x", SECOND_ID)["citations"]
    assert trusted.prefix == "首段🙂\n\n第二段"


@pytest.mark.asyncio
async def test_complete_segment_citation_failure_is_not_silently_waited_out():
    async def reject(prefix, *, refs):
        raise HealthVisionError("citation_invalid", "synthetic rejection", 409)

    stream = TrustedHealthFinalAnswerStream(
        reject, **{key: ROUTE[key] for key in ["request_id", "run_id", "thread_id"]}
    )
    await stream.consume({"type": "health_final_answer_start", "format": "segments_v1", **ROUTE})
    events = []
    parser(events).feed(json.dumps({"segments": [segment("首段")]}))
    with pytest.raises(HealthVisionError, match="citation_invalid"):
        await stream.consume(events[0])
    assert stream.prefix == "" and stream.citations is None


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["index", "offset", "separator", "legacy", "restart"])
async def test_public_segment_protocol_cannot_reset_or_skip_committed_prefix(change):
    """段序、偏移和格式不能被伪造事件改写，重启事件也不能清空累计引用。"""

    async def validate(prefix, *, refs):
        return None

    trusted = TrustedHealthFinalAnswerStream(
        validate, request_id=ROUTE["request_id"], run_id=ROUTE["run_id"], thread_id=ROUTE["thread_id"]
    )
    events = []
    parser(events).feed(json.dumps({"segments": [segment("首段"), segment("后段")]}))
    start = {"type": "health_final_answer_start", "format": "segments_v1", **ROUTE}
    await trusted.consume(start)
    await trusted.consume(events[0])
    bad = dict(events[1])
    if change == "index":
        bad["segment_index"] = True
    elif change == "offset":
        bad["offset"] = 0
    elif change == "separator":
        bad["content"] = "省略段分隔"
    elif change == "legacy":
        bad["type"] = "health_final_answer_delta"
    else:
        bad = start
    with pytest.raises(HealthVisionError):
        await trusted.consume(bad)
    assert trusted.prefix == "首段" and trusted.citations == segment("首段")["citations"]
