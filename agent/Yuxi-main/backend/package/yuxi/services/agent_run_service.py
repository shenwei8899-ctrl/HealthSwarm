"""AgentRun lifecycle service.

This module owns the durable ``AgentRun`` contract: validating the run scope,
persisting the input message, creating the run row, enqueueing worker execution,
streaming run events, loading final results and requesting cancellation.

Keep source-specific orchestration outside this file. Normal chat, external
invocation and subagent tools may all create AgentRun records, but each caller
should translate its own request shape into this module's public run APIs first.
Workers execute every run through the same ``chat_service`` runtime path, so
this module must not depend on agent-call, evaluation or
subagent presentation details.
"""

from __future__ import annotations

from yuxi.repositories.health_consultation_repository import (
    CONSULTATION_SLUG,
    EDUCATION_HEALTH_AGENTS,
    HEALTH_AGENT_BACKENDS,
    PLANNER_SLUG,
)
import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from random import uniform
from time import monotonic
from typing import Any, Literal

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from yuxi.agents.buildin import AgentBackendNotFoundError, get_agent_backend
from yuxi.agents.tool_approval import DEFAULT_TOOL_APPROVAL_MODE, normalize_tool_approval_mode
from yuxi.config.options import system_options
from yuxi.models.providers.cache import model_cache
from yuxi.repositories.agent_repository import AgentRepository
from yuxi.repositories.agent_run_output_repository import AgentRunOutputRepository
from yuxi.repositories.agent_run_repository import TERMINAL_RUN_STATUSES, AgentRunRepository
from yuxi.repositories.conversation_repository import ConversationRepository
from yuxi.services.input_message_service import (
    AgentRunInputMessage,
    build_resume_input_message,
)
from yuxi.services.langfuse_service import get_trace_url_by_id_async
from yuxi.services.run_queue_service import (
    build_run_event_envelope,
    get_arq_pool,
    list_recent_run_stream_events,
    list_run_stream_events,
    normalize_after_seq,
    publish_cancel_signals,
)
from yuxi.services.worker_health_service import CONSULTATION_QUEUE_NAME, consultation_queue_enabled
from yuxi.storage.postgres.manager import pg_manager
from yuxi.storage.postgres.models_business import AgentRun, Message, User, build_agent_run_timing
from yuxi.utils.datetime_utils import utc_now_naive
from yuxi.utils.hash_utils import hash_id
from yuxi.utils.logging_config import logger
from yuxi.utils.sse_utils import (
    SSE_HEARTBEAT_SECONDS,
    SSE_MAX_CONNECTION_MINUTES,
    format_heartbeat,
    format_sse,
)

RUN_PROGRESS_RECENT_EVENT_SCAN_LIMIT = 100
RUN_PROGRESS_MESSAGE_LIMIT = 3
RUN_PROGRESS_CONTENT_MAX_CHARS = 800
RUN_SSE_ACTIVE_POLL_SECONDS = 0.1
RUN_SSE_SHORT_IDLE_MAX_POLL_SECONDS = 1.0
RUN_SSE_LONG_IDLE_AFTER_SECONDS = 120.0
RUN_SSE_LONG_IDLE_MAX_POLL_SECONDS = 4.0
RUN_SSE_STATUS_POLL_SECONDS = 5.0
RUN_SSE_POLL_JITTER_RATIO = 0.2


class AgentRunWaitTimeout(Exception):
    """等待结束但 run 尚未进入终态。"""

    def __init__(self, result: dict[str, Any]) -> None:
        self.result = result
        status = str(result.get("status") or "unknown")
        run_id = str(result.get("agent_run_id") or result.get("run_id") or "")
        super().__init__(f"agent run {run_id} is still {status} after waiting")


def load_agent_run_context(agent_item, agent_backend):
    """用 Agent 配置的 context 片段实例化并填充运行上下文，供 run 解析器读取配置字段。"""
    context = agent_backend.context_schema()
    config_json = getattr(agent_item, "config_json", None) or {}
    config_context = config_json.get("context") if isinstance(config_json, dict) else {}
    if isinstance(config_context, dict):
        context.update_config(config_context)
    return context


async def resolve_agent_run_model_spec(
    requested_model: str | None,
    configured_model: str | None,
    db: AsyncSession | None = None,
) -> str:
    """按请求、Agent 配置、系统默认的顺序解析并校验聊天模型。"""
    model_spec = next(
        (
            candidate.strip()
            for candidate in (requested_model, configured_model)
            if isinstance(candidate, str) and candidate.strip()
        ),
        None,
    )
    if model_spec is None:
        model_spec = str((await system_options.get(db))["default_model"]).strip()

    info = model_cache.get_model_info(model_spec)
    if not info or info.model_type != "chat":
        # dict detail 带 code/message 属于用户可见业务错误契约，前端按形态透传 message；message 不得包含敏感信息。
        raise HTTPException(
            status_code=422,
            detail={
                "code": "chat_model_not_found",
                "message": f"未找到可用聊天模型: '{model_spec}'",
            },
        )
    return model_spec


def resolve_agent_run_tool_approval_mode(requested_mode: str | None, configured_mode: str | None) -> str:
    """解析本次 run 的工具审批模式：显式覆盖优先，否则使用 Agent 配置与默认值。"""
    source = requested_mode if requested_mode is not None else configured_mode or DEFAULT_TOOL_APPROVAL_MODE
    try:
        return normalize_tool_approval_mode(source)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


async def resolve_agent_run_config(
    model_spec: str | None,
    tool_approval_mode: str | None,
    agent_item,
    agent_backend,
    db: AsyncSession | None = None,
) -> tuple[str, str]:
    """一次性解析 model_spec 与 tool_approval_mode，共享同一份运行上下文。"""
    context = load_agent_run_context(agent_item, agent_backend)
    resolved_model_spec = await resolve_agent_run_model_spec(
        model_spec,
        getattr(context, "model", None),
        db,
    )
    resolved_tool_approval_mode = resolve_agent_run_tool_approval_mode(
        tool_approval_mode,
        getattr(context, "tool_approval_mode", None),
    )
    return resolved_model_spec, resolved_tool_approval_mode


def _build_run_response(run) -> dict:
    return {
        "run_id": run.id,
        "thread_id": run.conversation_thread_id,
        "status": run.status,
        "request_id": run.request_id,
        "stream_url": f"/api/agent/runs/{run.id}/events",
    }


def _validate_resume_input(resume: object) -> None:
    if not isinstance(resume, dict) or "decisions" not in resume:
        return
    decisions = resume.get("decisions")
    if not isinstance(decisions, list) or not decisions:
        raise HTTPException(status_code=422, detail="decisions 必须是非空数组")
    for decision in decisions:
        if not isinstance(decision, dict) or decision.get("type") not in {"approve", "reject"}:
            raise HTTPException(status_code=422, detail="decision.type 只支持 approve 或 reject")


def _compact_message_dict(message: dict) -> dict:
    compact = {
        key: message[key] for key in ("id", "role", "content", "type", "message_type") if message.get(key) is not None
    }
    extra_metadata = message.get("extra_metadata")
    if isinstance(extra_metadata, dict) and extra_metadata.get("attachments"):
        compact["extra_metadata"] = {"attachments": extra_metadata["attachments"]}
    return compact


def _compact_semantic_stream_event(stream_event: dict) -> dict:
    event_type = stream_event.get("type")
    if event_type == "message_delta":
        return {
            key: stream_event[key]
            for key in ("type", "message_id", "content", "reasoning_content", "additional_reasoning_content")
            if stream_event.get(key)
        }

    if event_type in {"tool_call", "tool_call_delta"}:
        compact = {
            key: stream_event[key]
            for key in ("type", "message_id", "tool_call_id", "name", "args", "args_delta")
            if stream_event.get(key) is not None and stream_event.get(key) != ""
        }
        if stream_event.get("index"):
            compact["index"] = stream_event["index"]
        return compact

    return {key: value for key, value in stream_event.items() if key not in {"thread_id", "namespace"}}


def _compact_tool_stream_event(event: dict) -> dict:
    compact = {key: event[key] for key in ("method",) if event.get(key)}
    data = event.get("data")
    if isinstance(data, dict):
        compact_data = {
            key: data[key]
            for key in ("event", "tool_call_id", "tool_name", "output", "error")
            if data.get(key) is not None and data.get(key) != ""
        }
        if compact_data:
            compact["data"] = compact_data
    return compact


def _compact_stream_chunk(chunk: dict) -> dict:
    compact = {
        key: chunk[key]
        for key in (
            "status",
            "run_id",
            "message",
            "error_type",
            "error_message",
            "retryable",
            "job_try",
            "questions",
            "approval",
            "interrupt_info",
            "source",
            "agent_state",
            "compression",
        )
        if chunk.get(key) is not None and chunk.get(key) != ""
    }
    if isinstance(chunk.get("msg"), dict):
        compact["msg"] = _compact_message_dict(chunk["msg"])
    if isinstance(chunk.get("stream_event"), dict):
        compact["stream_event"] = _compact_semantic_stream_event(chunk["stream_event"])
    if isinstance(chunk.get("event"), dict):
        compact["event"] = _compact_tool_stream_event(chunk["event"])
    return compact


def _request_id_from_chunk(chunk: object) -> str | None:
    if not isinstance(chunk, dict):
        return None
    request_id = chunk.get("request_id")
    if isinstance(request_id, str) and request_id:
        return request_id
    msg = chunk.get("msg")
    extra_metadata = msg.get("extra_metadata") if isinstance(msg, dict) else None
    if isinstance(extra_metadata, dict):
        request_id = extra_metadata.get("request_id")
        if isinstance(request_id, str) and request_id:
            return request_id
    return None


def _request_id_from_payload(payload: object) -> str | None:
    if not isinstance(payload, dict):
        return None
    request_id = payload.get("request_id")
    if isinstance(request_id, str) and request_id:
        return request_id
    request_id = _request_id_from_chunk(payload.get("chunk"))
    if request_id:
        return request_id
    items = payload.get("items")
    if isinstance(items, list):
        for item in items:
            request_id = _request_id_from_chunk(item)
            if request_id:
                return request_id
    return None


def _compact_run_event_payload(event_type: str, payload: dict | None) -> dict:
    if not isinstance(payload, dict):
        return {}

    if event_type == "messages":
        compact: dict = {}
        if isinstance(payload.get("items"), list):
            compact["items"] = [
                _compact_stream_chunk(item) if isinstance(item, dict) else item for item in payload["items"]
            ]
        if isinstance(payload.get("chunk"), dict):
            compact["chunk"] = _compact_stream_chunk(payload["chunk"])
        return compact

    compact = {key: value for key, value in payload.items() if key not in {"chunk", "request_id"}}
    if isinstance(payload.get("chunk"), dict):
        compact["chunk"] = _compact_stream_chunk(payload["chunk"])
    return compact


def _is_empty_agent_state(agent_state: object) -> bool:
    if not isinstance(agent_state, dict):
        return False
    return all(not value for value in agent_state.values())


def _compact_run_event_envelope(envelope: dict) -> dict | None:
    event_type = str(envelope.get("event") or "")
    payload = envelope.get("payload")
    if event_type == "metadata":
        compact = {key: envelope[key] for key in ("run_id", "thread_id") if key in envelope}
        compact["payload"] = {
            key: payload[key] for key in ("run_type", "source") if isinstance(payload, dict) and key in payload
        }
        return compact
    if event_type == "custom" and isinstance(payload, dict) and payload.get("name") == "yuxi.agent_state":
        state = payload.get("agent_state")
        chunk = payload.get("chunk") if isinstance(payload.get("chunk"), dict) else {}
        if _is_empty_agent_state(state) or _is_empty_agent_state(chunk.get("agent_state")):
            return None

    compact = {key: envelope[key] for key in ("run_id", "thread_id") if key in envelope}
    request_id = _request_id_from_payload(payload)
    if request_id:
        compact["request_id"] = request_id
    compact["payload"] = _compact_run_event_payload(event_type, payload)
    return compact


def _progress_message_from_chunk(chunk: dict, *, seq: str) -> dict | None:
    """把单个消息 chunk 转成 status 可展示的一条进度。"""
    stream_event = chunk.get("stream_event")
    if not isinstance(stream_event, dict):
        return None
    stream_type = stream_event.get("type")
    message_id = str(stream_event.get("message_id") or "").strip()

    content = ""
    kind = ""
    if stream_type == "message_delta":
        content = (
            stream_event.get("content")
            or stream_event.get("reasoning_content")
            or stream_event.get("additional_reasoning_content")
            or ""
        )
        kind = "assistant_message" if stream_event.get("content") else "assistant_reasoning"
    elif stream_type in {"tool_call", "tool_call_delta"}:
        tool_name = str(stream_event.get("name") or stream_event.get("tool_call_id") or "工具").strip()
        content = f"调用工具 {tool_name}" if stream_type == "tool_call" else f"正在准备工具 {tool_name}"
        kind = stream_type
    else:
        return None

    content = str(content).strip()
    if not content:
        return None
    if len(content) > RUN_PROGRESS_CONTENT_MAX_CHARS:
        content = "..." + content[-RUN_PROGRESS_CONTENT_MAX_CHARS:]

    base = {"seq": seq}
    if message_id:
        base["message_id"] = message_id
    tool_call_id = str(stream_event.get("tool_call_id") or "").strip()
    if tool_call_id:
        base["tool_call_id"] = tool_call_id
    return {**base, "kind": kind, "content": content}


async def get_agent_run_progress(
    run_id: str, *, message_limit: int = RUN_PROGRESS_MESSAGE_LIMIT, agent_slug: str | None = None
) -> dict:
    """读取适合 status 轮询返回的轻量运行进度快照。"""
    try:
        events = await list_recent_run_stream_events(run_id, limit=RUN_PROGRESS_RECENT_EVENT_SCAN_LIMIT)
    except Exception as e:
        logger.warning(f"Failed to read run progress events for run {run_id}: {e}")
        return {"last_seq": "0-0", "messages": []}

    last_seq = str(events[0]["seq"]) if events else "0-0"
    if agent_slug in EDUCATION_HEALTH_AGENTS:
        return {"last_seq": last_seq, "messages": []}
    limit = max(1, int(message_limit or RUN_PROGRESS_MESSAGE_LIMIT))
    messages = []

    for event in events:
        envelope = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        if event.get("event_type") != "messages" and envelope.get("event") != "messages":
            continue
        payload = envelope.get("payload")
        if not isinstance(payload, dict):
            continue

        chunks = []
        if isinstance(payload.get("chunk"), dict):
            chunks.append(payload["chunk"])
        if isinstance(payload.get("items"), list):
            chunks.extend(item for item in payload["items"] if isinstance(item, dict))

        for chunk in reversed(chunks):
            message = _progress_message_from_chunk(chunk, seq=str(event.get("seq") or ""))
            if message:
                messages.append(message)
            if len(messages) >= limit:
                return {"last_seq": last_seq, "messages": list(reversed(messages))}

    return {"last_seq": last_seq, "messages": list(reversed(messages))}


async def create_resume_run_view(
    *,
    agent_slug: str,
    thread_id: str,
    meta: dict,
    current_uid: str,
    db: AsyncSession,
    resume: object,
    created_by_run_id: str | None = None,
    source: str | None = None,
    channel: str | None = None,
    external_id: str | None = None,
    origin_metadata: dict[str, Any] | None = None,
) -> dict:
    """继承中断 Run 的配置创建恢复运行，提交后投递 worker。"""
    if agent_slug in HEALTH_AGENT_BACKENDS:
        raise HTTPException(status_code=422, detail="专属咨询不支持恢复审批，请重新发送文字咨询")
    meta = meta or {}
    if resume is None:
        raise HTTPException(status_code=422, detail="resume 不能为空")
    _validate_resume_input(resume)
    if meta.get("request_id"):
        request_id = str(meta["request_id"])
    else:
        resume_key = json.dumps(resume, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
        request_id = hash_id("resume:", f"{created_by_run_id}:{resume_key}", length=64)

    scope = await prepare_agent_run_creation_scope(
        agent_slug=agent_slug,
        conversation_thread_id=thread_id,
        current_uid=current_uid,
        db=db,
        request_id=request_id,
        run_type="resume",
        agent_kind="main",
        created_by_run_id=created_by_run_id,
    )
    if scope.existing_run:
        if scope.existing_run.status == "pending":
            await _commit_and_enqueue(db, scope.existing_run.id)
        return _build_run_response(scope.existing_run)

    parent_run = scope.parent_run
    input_payload = {
        "model_spec": parent_run.input_payload["model_spec"],
        # 历史 interrupted Run 可能没有审批模式，沿用原默认值。
        "tool_approval_mode": parent_run.input_payload.get("tool_approval_mode", DEFAULT_TOOL_APPROVAL_MODE),
    }
    metadata = {"request_id": request_id, "resume": resume, "source": "ask_user_question_resume"}
    if attachment_file_ids := (meta.get("attachment_file_ids") or []):
        metadata["attachment_file_ids"] = attachment_file_ids
    if isinstance(meta.get("agent_invocation_meta"), dict):
        metadata["agent_invocation_meta"] = meta["agent_invocation_meta"]
    persisted_input_message = await create_agent_run_input_message(
        db=db,
        conversation_id=scope.conversation.id,
        request_id=request_id,
        input_message=build_resume_input_message(resume).with_metadata(metadata),
    )
    if source is None:
        source = getattr(parent_run, "source", None) or "chat"
    if channel is None:
        channel = getattr(parent_run, "channel", None) or "web"
    if external_id is None:
        external_id = getattr(parent_run, "external_id", None)
    if origin_metadata is None:
        origin_metadata = getattr(parent_run, "origin_metadata", None) or {}

    run, created = await persist_agent_run_record(
        agent_slug=agent_slug,
        conversation_thread_id=thread_id,
        current_uid=current_uid,
        db=db,
        request_id=request_id,
        conversation_id=scope.conversation.id,
        run_type="resume",
        input_payload=input_payload,
        persisted_input_message=persisted_input_message,
        created_by_run_id=created_by_run_id,
        source=source,
        channel=channel,
        external_id=external_id,
        origin_metadata=origin_metadata,
    )
    if created:
        await _commit_and_enqueue(db, run.id)

    return _build_run_response(run)


async def _commit_and_enqueue(db: AsyncSession, run_id: str) -> None:
    await db.commit()
    await enqueue_agent_run(run_id)


@dataclass(frozen=True)
class AgentRunCreationScope:
    """run 创建前置校验后的数据库作用域，避免和 Agent runtime context 混淆。"""

    conversation: Any
    agent_item: Any
    agent_backend: Any
    existing_run: Any | None
    parent_run: Any | None = None


def _same_run_request_scope(
    run,
    *,
    uid: str,
    agent_slug: str,
    conversation_thread_id: str,
    run_type: str,
    created_by_run_id: str | None = None,
    subagent_thread_relation_id: int | None = None,
) -> bool:
    """判断幂等命中的 run 是否确实属于同一次语义创建请求。"""
    return (
        run.uid == str(uid)
        and run.agent_slug == agent_slug
        and run.conversation_thread_id == conversation_thread_id
        and run.run_type == run_type
        and run.created_by_run_id == created_by_run_id
        and getattr(run, "subagent_thread_relation_id", None) == subagent_thread_relation_id
    )


def _run_busy_exception(*, active_run, agent_slug: str, conversation_thread_id: str) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={
            "code": "run_busy",
            "message": "该智能体线程正在运行，请等待、查询或取消当前运行后再继续",
            "active_run_id": active_run.id,
            "active_run_status": active_run.status,
            "agent_slug": agent_slug,
            "thread_id": conversation_thread_id,
        },
    )


async def create_agent_run_input_message(
    *,
    db: AsyncSession,
    conversation_id: int,
    request_id: str,
    input_message: AgentRunInputMessage,
    delivery_status: str = "complete",
) -> Message:
    """先落库输入消息；run 创建后再回填 run_id，避免 Message 外键先指向不存在的 run。"""
    message = Message(
        conversation_id=conversation_id,
        role="user",
        content=input_message.content,
        message_type=input_message.message_type,
        image_content=input_message.image_content,
        request_id=request_id,
        delivery_status=delivery_status,
        extra_metadata=input_message.extra_metadata,
    )
    db.add(message)
    await db.flush()
    return message


async def persist_agent_run_record(
    *,
    agent_slug: str,
    conversation_thread_id: str,
    runtime_scope_id: str | None = None,
    current_uid: str,
    db: AsyncSession,
    request_id: str,
    conversation_id: int,
    run_type: str,
    input_payload: dict,
    persisted_input_message: Message,
    created_by_run_id: str | None = None,
    subagent_thread_relation_id: int | None = None,
    source: str = "chat",
    channel: str = "web",
    external_id: str | None = None,
    origin_metadata: dict[str, Any] | None = None,
) -> tuple[Any, bool]:
    """登记一条 AgentRun 并绑定已创建的输入消息，返回是否为本次新建。"""
    run_id = str(uuid.uuid4())
    try:
        async with db.begin_nested():
            run = await AgentRunRepository(db).create_run(
                run_id=run_id,
                conversation_thread_id=conversation_thread_id,
                runtime_scope_id=runtime_scope_id,
                agent_slug=agent_slug,
                uid=str(current_uid),
                request_id=request_id,
                input_payload=input_payload,
                source=source,
                channel=channel,
                external_id=external_id,
                origin_metadata=origin_metadata,
                conversation_id=conversation_id,
                created_by_run_id=created_by_run_id,
                subagent_thread_relation_id=subagent_thread_relation_id,
                run_type=run_type,
                input_message_id=persisted_input_message.id,
            )
            persisted_input_message.run_id = run_id
            await db.flush()
    except IntegrityError:
        run_repo = AgentRunRepository(db)
        existing = await run_repo.get_run_by_request_id(request_id)
        if existing and _same_run_request_scope(
            existing,
            uid=str(current_uid),
            agent_slug=agent_slug,
            conversation_thread_id=conversation_thread_id,
            run_type=run_type,
            created_by_run_id=created_by_run_id,
            subagent_thread_relation_id=subagent_thread_relation_id,
        ):
            await db.delete(persisted_input_message)
            await db.flush()
            return existing, False
        active_run = await run_repo.get_active_run_by_thread_for_user(
            agent_slug=agent_slug,
            conversation_thread_id=conversation_thread_id,
            uid=str(current_uid),
        )
        if active_run:
            raise _run_busy_exception(
                active_run=active_run,
                agent_slug=agent_slug,
                conversation_thread_id=conversation_thread_id,
            )
        raise HTTPException(status_code=409, detail="request_id 冲突")

    return run, True


async def prepare_agent_run_creation_scope(
    *,
    agent_slug: str,
    conversation_thread_id: str,
    current_uid: str,
    db: AsyncSession,
    request_id: str,
    run_type: Literal["chat", "resume", "subagent"],
    agent_kind: Literal["main", "subagent"],
    created_by_run_id: str | None = None,
    subagent_thread_relation_id: int | None = None,
) -> AgentRunCreationScope:
    """校验 run 创建作用域，加载对话、智能体、后端和幂等状态，并拒绝同线程并发写入。"""
    if not conversation_thread_id:
        raise HTTPException(status_code=422, detail="conversation_thread_id 不能为空")

    conversation = await ConversationRepository(db).lock_conversation_by_thread_id(conversation_thread_id)
    if not conversation or conversation.uid != str(current_uid) or conversation.status == "deleted":
        raise HTTPException(status_code=404, detail="对话线程不存在")
    # Conversation.agent_id 是历史字段名，实际保存的是 Agent.slug。
    if conversation.agent_id != agent_slug:
        raise HTTPException(status_code=409, detail="已有线程已绑定智能体，不能切换")

    user_result = await db.execute(select(User).where(User.uid == str(current_uid)))
    current_user = user_result.scalar_one_or_none()
    if not current_user:
        raise HTTPException(status_code=404, detail="用户不存在")

    agent_repo = AgentRepository(db)
    agent_item = await agent_repo.get_visible_by_slug(slug=agent_slug, user=current_user, kind=agent_kind)
    if not agent_item:
        raise HTTPException(status_code=404, detail="智能体不存在")

    try:
        agent_backend = get_agent_backend(agent_item.backend_id)
    except AgentBackendNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    run_repo = AgentRunRepository(db)
    existing = await run_repo.get_run_by_request_id(request_id)
    if existing and existing.uid != str(current_uid):
        raise HTTPException(status_code=409, detail="request_id 冲突")
    if existing and not _same_run_request_scope(
        existing,
        uid=str(current_uid),
        agent_slug=agent_slug,
        conversation_thread_id=conversation_thread_id,
        run_type=run_type,
        created_by_run_id=created_by_run_id,
        subagent_thread_relation_id=subagent_thread_relation_id,
    ):
        raise HTTPException(status_code=409, detail="request_id 冲突")
    parent_run = None
    if run_type == "resume":
        if not created_by_run_id:
            raise HTTPException(status_code=422, detail="created_by_run_id 不能为空")
        if not existing:
            parent_run = await run_repo.get_run_for_user(created_by_run_id, str(current_uid))
            if (
                not parent_run
                or parent_run.conversation_thread_id != conversation_thread_id
                or parent_run.agent_slug != agent_slug
            ):
                raise HTTPException(status_code=404, detail="被恢复的运行任务不存在")
            if parent_run.status != "interrupted":
                raise HTTPException(status_code=409, detail="只有 interrupted run 可以恢复")
            latest_run = await run_repo.get_latest_chat_or_resume_run(
                uid=str(current_uid),
                agent_slug=agent_slug,
                conversation_thread_id=conversation_thread_id,
            )
            if latest_run and latest_run.id != parent_run.id:
                raise HTTPException(
                    status_code=409,
                    detail={"code": "resume_superseded", "message": "中断运行已被后续运行超越"},
                )
            parent_payload = parent_run.input_payload
            if not isinstance(parent_payload, dict) or not parent_payload.get("model_spec"):
                raise HTTPException(status_code=409, detail="被恢复的运行任务缺少模型快照")
    if not existing:
        active_run = await run_repo.get_active_run_by_thread_for_user(
            agent_slug=agent_slug,
            conversation_thread_id=conversation_thread_id,
            uid=str(current_uid),
        )
        if active_run:
            raise _run_busy_exception(
                active_run=active_run,
                agent_slug=agent_slug,
                conversation_thread_id=conversation_thread_id,
            )
    return AgentRunCreationScope(
        conversation=conversation,
        agent_item=agent_item,
        agent_backend=agent_backend,
        existing_run=existing,
        parent_run=parent_run,
    )


async def enqueue_agent_run(run_id: str) -> None:
    """根据已提交的 Run 角色统一选择正常派发和恢复队列。"""
    queue_name = None
    if consultation_queue_enabled():
        async with pg_manager.get_async_session_context() as db:
            slug = await db.scalar(select(AgentRun.agent_slug).where(AgentRun.id == run_id))
        if slug == CONSULTATION_SLUG:
            queue_name = CONSULTATION_QUEUE_NAME
    queue = await get_arq_pool()
    route = {"_queue_name": queue_name} if queue_name else {}
    # ARQ 跨队列去重。切换时旧唤醒可以滞留，PG lease 仍保证只有一个执行者。
    job_id = f"consultation:run:{run_id}" if queue_name else f"run:{run_id}"
    await queue.enqueue_job("process_agent_run", run_id, _job_id=job_id, **route)


async def get_agent_run_view(*, run_id: str, current_uid: str, db: AsyncSession) -> dict:
    repo = AgentRunRepository(db)
    run = await repo.get_run_for_user(run_id, str(current_uid))
    if not run:
        raise HTTPException(status_code=404, detail="运行任务不存在")
    return {"run": _public_run_view(run)}


async def get_agent_run_result(*, run_id: str, current_uid: str, db: AsyncSession) -> dict:
    """加载某个 run 的最终结果（状态/输出/Langfuse trace/错误），供 chat/eval/cron 等统一复用。"""
    run = await AgentRunRepository(db).get_run_for_user(run_id, str(current_uid))
    if not run:
        return {
            "status": "failed",
            "agent_run_id": run_id,
            "output": "",
            "error": {"type": "run_not_found", "message": "运行任务不存在"},
        }

    output_message = None
    source_titles = {}
    if run.agent_slug in EDUCATION_HEALTH_AGENTS:
        if run.status == "completed":
            from yuxi.services.health_evidence_service import read_public_consultation_answer
            from yuxi.services.health_vision_types import HealthVisionError

            try:
                output_message = await read_public_consultation_answer(
                    db, run, str(current_uid), source_titles=source_titles
                )
            except HealthVisionError as exc:
                raise HTTPException(status_code=exc.status, detail={"code": exc.code, "message": exc.message}) from exc
    elif run.conversation_id is not None:
        output_message = await AgentRunOutputRepository(db).get_output_message(
            run_id=run.id,
            conversation_id=run.conversation_id,
            output_message_id=run.output_message_id,
            allow_legacy_fallback=run.status == "completed",
        )
    output_metadata = (
        output_message.extra_metadata if output_message and isinstance(output_message.extra_metadata, dict) else {}
    )

    payload: dict[str, Any] = {
        "status": run.status,
        "output": output_message.content if output_message else "",
        **(
            {"citations": source_titles[output_message.id]}
            if output_message and output_message.id in source_titles
            else {}
        ),
        "agent_slug": run.agent_slug,
        "thread_id": run.conversation_thread_id,
        "conversation_id": run.conversation_id,
        "agent_run_id": run.id,
        "request_id": run.request_id,
        "final_message_id": output_message.id if output_message else None,
        "langfuse_trace_id": getattr(run, "langfuse_trace_id", None) or output_metadata.get("langfuse_trace_id"),
        "token_usage": getattr(run, "token_usage", None) or {},
        "timing": build_agent_run_timing(
            created_at=getattr(run, "created_at", None),
            started_at=getattr(run, "started_at", None),
            prepared_at=getattr(run, "prepared_at", None),
            first_output_at=getattr(run, "first_output_at", None),
            finished_at=getattr(run, "finished_at", None),
            first_model_request_at=getattr(run, "first_model_request_at", None),
        ),
    }
    if run.agent_slug in EDUCATION_HEALTH_AGENTS:
        payload["token_usage"] = project_health_token_usage(
            payload["token_usage"], (getattr(run, "input_payload", None) or {}).get("model_spec")
        ) or {"available": False}
    if run.error_type or run.error_message:
        payload["error"] = (
            _public_health_error(run.error_type)
            if run.agent_slug in EDUCATION_HEALTH_AGENTS
            else {"type": run.error_type, "message": run.error_message}
        )
    return payload


async def get_agent_run_langfuse_link(*, run_id: str, current_uid: str, db: AsyncSession) -> dict:
    """按用户可见 Run 自身的 trace 关联解析 Langfuse 跳转地址。"""
    result = await get_agent_run_result(run_id=run_id, current_uid=current_uid, db=db)
    if result.get("error", {}).get("type") == "run_not_found":
        raise HTTPException(status_code=404, detail="运行任务不存在")

    trace_id = result.get("langfuse_trace_id")
    if not isinstance(trace_id, str) or not trace_id.strip():
        return {"run_id": run_id, "available": False, "reason": "trace_not_available"}

    # 远端项目解析可能等待数秒，先结束只读事务并归还数据库连接。
    await db.commit()
    trace_url = await get_trace_url_by_id_async(trace_id)
    if not trace_url:
        return {"run_id": run_id, "available": False, "reason": "langfuse_unavailable"}

    return {"run_id": run_id, "available": True, "url": trace_url}


async def load_agent_run_result(*, run_id: str, current_uid: str) -> dict:
    """自开独立会话读取 run 结果，用于流结束/后台调用等请求会话已不可用的场景。"""
    async with pg_manager.get_async_session_context() as db:
        return await get_agent_run_result(run_id=run_id, current_uid=current_uid, db=db)


async def await_agent_run_result(*, run_id: str, current_uid: str) -> dict:
    """阻塞至 run 终结并返回最终结果，供 cron 等 in-process 调用。

    复用有限事件流 ``stream_agent_run_events``：它在 run 终结或超时后自然结束，
    因此排空即等待，无需额外轮询。等待上限继承事件流内部的 ``SSE_MAX_CONNECTION_MINUTES``。
    如果等待结束后 run 仍非终态，抛出 ``AgentRunWaitTimeout``，避免调用方把非终态误当最终结果。
    """
    async for _ in stream_agent_run_events(run_id=run_id, after_seq="0-0", current_uid=current_uid, verbose=False):
        pass
    result = await load_agent_run_result(run_id=run_id, current_uid=current_uid)
    if str(result.get("status") or "") not in TERMINAL_RUN_STATUSES:
        raise AgentRunWaitTimeout(result)
    return result


async def request_cancel_agent_run(
    *,
    run_id: str,
    current_uid: str,
    db: AsyncSession,
    cascade_children: bool = False,
):
    """请求取消一个 run，并可同时向仍活跃的子 run 发布取消信号。"""
    repo = AgentRunRepository(db)
    run, cancelled_ids = await repo.request_cancel_execution_tree(
        run_id=run_id,
        uid=str(current_uid),
        cascade_descendants=cascade_children,
    )
    if run is None:
        raise HTTPException(status_code=404, detail="运行任务不存在")
    await db.commit()
    await publish_cancel_signals(cancelled_ids)
    return run


async def cancel_agent_run_view(*, run_id: str, current_uid: str, db: AsyncSession) -> dict:
    """HTTP 取消入口：取消父 run 时默认级联取消活跃子 run。"""
    run = await request_cancel_agent_run(run_id=run_id, current_uid=current_uid, db=db, cascade_children=True)
    return {"run": _public_run_view(run) if run else None}


def project_health_token_usage(usage: object, model_spec: str | None) -> dict | None:
    """公开健康用量只保留数字和已批准模型配置，过滤 Provider 自由文本。"""
    if not isinstance(usage, dict) or usage.get("schema_version") != 2:
        return None
    total = usage.get("total")
    token_keys = ("input_tokens", "output_tokens", "total_tokens")
    if not isinstance(total, dict) or any(type(total.get(key)) is not int or total[key] < 0 for key in token_keys):
        return None
    counts = ("model_call_count", "usage_reported_call_count", "usage_unavailable_call_count")
    result = {"schema_version": 2, "models": {}, "total": {key: total[key] for key in token_keys}}
    result.update({key: usage[key] for key in counts if type(usage.get(key)) is int and usage[key] >= 0})
    result["complete"] = usage.get("complete") is True
    models = usage.get("models")
    bucket = models.get(model_spec) if isinstance(models, dict) and isinstance(model_spec, str) else None
    if isinstance(bucket, dict):
        model_usage = bucket.get("usage")
        if isinstance(model_usage, dict) and all(
            type(model_usage.get(key)) is int and model_usage[key] >= 0 for key in token_keys
        ):
            result["models"][model_spec] = {
                "model": {"configured_model_spec": model_spec},
                "usage": {key: model_usage[key] for key in token_keys},
                **{key: bucket[key] for key in counts if type(bucket.get(key)) is int and bucket[key] >= 0},
            }
    return result


def _public_run_view(run) -> dict:
    """普通健康状态读取不公开执行器异常的自由文本。"""
    view = run.to_dict()
    if getattr(run, "agent_slug", None) in EDUCATION_HEALTH_AGENTS:
        view["token_usage"] = project_health_token_usage(
            view.get("token_usage"), (getattr(run, "input_payload", None) or {}).get("model_spec")
        ) or {"available": False}
        if run.error_type or run.error_message:
            error = _public_health_error(run.error_type)
            view.update(error_type=error["type"], error_message=error["message"])
    return view


def _public_health_error(error_type: str | None) -> dict[str, str]:
    """健康解释错误只公开服务端固定文案，细节留在审计与日志。"""
    errors = {
        "cancelled": "咨询已取消",
        "interrupted": "咨询已中断，请重新发送文字咨询",
        "output_persistence_error": "答复来源或输出校验未通过，请重新咨询",
        "daily_plan_version_changed": "餐单已更新，请查看新餐单后再调整",
        "health_execution_timeout": "咨询执行超时，请重新咨询",
        "worker_lease_expired": "咨询执行已停止，请重新咨询",
        "budget_exceeded": "健康 AI 费用账本已冻结，可使用人工录入",
        "budget_price_unavailable": "健康 AI 计费依据未就绪，可使用人工录入",
        "reference_translation_correction_invalid": "餐单译文修正未通过，请重新生成餐单",
        "reference_save_correction_exhausted": "餐单修正未通过，请重新生成餐单",
        "reference_recipe_repeated": "菜品已在本家庭近期餐单中安排，请重新选择菜谱",
        "reference_menu_repeated": "本次三餐组合重复，请重新选择菜谱",
        "reference_variety_exhausted": "多次选菜仍与已有餐单重复，请重新生成餐单",
        "reference_meal_incomplete": "本餐待补齐，当前可核对的菜品无法覆盖就餐人数和搭配要求",
    }
    code = error_type if error_type in errors else "health_execution_failed"
    return {"type": code, "message": errors.get(code, "健康解释执行失败，请重新咨询")}


def _public_health_run_event(run, event_type: str, envelope: dict) -> dict | None:
    """只公开进度及经过来源校验的科普增量，终态仍以持久结果为准。"""
    payload = envelope.get("payload") if isinstance(envelope, dict) else None
    payload = payload if isinstance(payload, dict) else {}
    chunk = payload.get("chunk") if isinstance(payload.get("chunk"), dict) else {}
    identity = {"run_id": run.id, "thread_id": run.conversation_thread_id, "request_id": run.request_id}
    public_payload: dict[str, Any]
    if event_type == "metadata":
        public_payload = {"run_type": run.run_type, "source": run.source}
    elif event_type == "end":
        if run.status not in TERMINAL_RUN_STATUSES:
            return None  # Redis 不拥有终态，旧候选事件不能冒充已提交的完成事实。
        public_payload = {"status": run.status, "request_id": run.request_id}
    elif event_type == "error":
        error = _public_health_error(chunk.get("error_type"))
        public_payload = {
            "chunk": {**identity, "status": "error", "error_type": error["type"], "error_message": error["message"]},
            "retryable": payload.get("retryable") is True,
        }
    elif event_type == "interrupt":
        public_payload = {
            "reason": "interrupted",
            "chunk": {**identity, "status": "interrupted", "message": "咨询已中断，请重新发送文字咨询"},
        }
    elif event_type == "custom" and payload.get("name") == "yuxi.health_answer_delta":
        delta = chunk.get("delta") if isinstance(chunk.get("delta"), dict) else {}
        content, offset, message_id = delta.get("content"), delta.get("offset"), delta.get("message_id")
        prefix = chunk.get("validated_prefix")
        if (
            run.status not in {"running", "completed"}
            or not isinstance(content, str)
            or not content
            or len(content) > 32000
            or type(offset) is not int
            or not 0 <= offset <= 32000
            or not isinstance(message_id, str)
            or not 0 < len(message_id) <= 200
            or not isinstance(prefix, str)
            or len(prefix) > 32000
            or prefix[offset:] != content
        ):
            return None
        public_payload = {
            "name": "yuxi.health_answer_delta",
            "chunk": {
                **identity,
                "status": "health_answer_delta",
                "content": content,
                "offset": offset,
                "message_id": message_id,
            },
        }
    elif event_type == "custom" and payload.get("name") == "yuxi.health_progress":
        from yuxi.services.health_answer_stream import HEALTH_PROGRESS_MESSAGES

        candidate_phase = chunk.get("phase")
        phase = (
            candidate_phase
            if isinstance(candidate_phase, str) and candidate_phase in HEALTH_PROGRESS_MESSAGES
            else "running"
        )
        message = HEALTH_PROGRESS_MESSAGES[phase]
        public_payload = {
            "name": "yuxi.health_progress",
            "chunk": {**identity, "status": "health_progress", "phase": phase, "message": message},
        }
    elif event_type == "custom" and payload.get("name") == "yuxi.init":
        public_payload = {"name": "yuxi.init", "chunk": {**identity, "status": "init"}}
    else:
        return None
    return {**identity, "event": event_type, "payload": public_payload}


async def validate_health_stream_publication(run, envelope: dict) -> None:
    """实时读取和断线重放均重验前缀来源，撤回资料后不重放旧正文。"""
    from yuxi.services.health_evidence_service import validate_evidence_publication
    from yuxi.services.health_family_profile_service import validate_profile_publication
    from yuxi.services.health_memory_context_service import validate_memory_publication

    chunk = envelope["payload"]["chunk"]
    prefix = chunk["validated_prefix"]
    refs = chunk.get("citation_refs")
    from anyio import CancelScope, fail_after

    # ASGI断连取消可重复触发；短事务结束后才响应取消，避免遗留锁和连接。
    with CancelScope(shield=True):
        async with pg_manager.get_async_session_context() as session:
            with fail_after(5):
                await validate_profile_publication(session, run)
                await validate_memory_publication(session, run)
                if refs is None:
                    await validate_evidence_publication(session, run, prefix)
                else:
                    await validate_evidence_publication(session, run, prefix, refs=refs)


async def _load_stream_run_for_user(run_id: str, current_uid: str):
    """读取当前用户可见的 Run，供 SSE 建连鉴权。"""
    from anyio import CancelScope, fail_after

    # ASGI断连取消可重复触发；短事务结束后才响应取消，避免遗留锁和连接。
    with CancelScope(shield=True):
        async with pg_manager.get_async_session_context() as db:
            with fail_after(5):
                return await AgentRunRepository(db).get_run_for_user(run_id, str(current_uid))


async def _load_stream_run(run_id: str):
    """按 ID 读取 Run 的权威状态，供已鉴权 SSE 低频终态补偿。"""
    from anyio import CancelScope, fail_after

    # ASGI断连取消可重复触发；短事务结束后才响应取消，避免遗留锁和连接。
    with CancelScope(shield=True):
        async with pg_manager.get_async_session_context() as db:
            with fail_after(5):
                return await AgentRunRepository(db).get_run(run_id)


def _next_run_sse_poll_interval(current_interval: float, idle_seconds: float) -> float:
    """按空闲时长扩大 Run 事件轮询间隔。"""
    max_interval = (
        RUN_SSE_LONG_IDLE_MAX_POLL_SECONDS
        if idle_seconds >= RUN_SSE_LONG_IDLE_AFTER_SECONDS
        else RUN_SSE_SHORT_IDLE_MAX_POLL_SECONDS
    )
    return min(max(current_interval * 2, RUN_SSE_ACTIVE_POLL_SECONDS), max_interval)


def _jitter_run_sse_poll_interval(interval: float) -> float:
    """为轮询间隔增加有限抖动，分散并发连接尖峰。"""
    multiplier = uniform(1 - RUN_SSE_POLL_JITTER_RATIO, 1 + RUN_SSE_POLL_JITTER_RATIO)
    return interval * multiplier


async def stream_agent_run_events(
    *,
    run_id: str,
    after_seq: str,
    current_uid: str,
    verbose: bool = True,
) -> AsyncIterator[str]:
    """按 SSE 格式读取 run 事件流；终结事件缺失时根据数据库状态补发 end。"""
    started_at = utc_now_naive()
    last_heartbeat_ts = started_at
    last_seq = normalize_after_seq(after_seq)
    started_monotonic = monotonic()
    last_event_at = started_monotonic
    next_status_check_at = started_monotonic + RUN_SSE_STATUS_POLL_SECONDS
    poll_interval = RUN_SSE_ACTIVE_POLL_SECONDS

    try:
        try:
            run = await _load_stream_run_for_user(run_id, current_uid)
            if not run:
                yield format_sse({"run_id": run_id, "message": "运行任务不存在"}, event="error")
                return
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"Run SSE DB error for run {run_id}: {e}")
            yield format_sse(
                {
                    "run_id": run_id,
                    "message": "运行事件流暂时不可用，请重连",
                    "reason": "db_error",
                },
                event="error",
            )
            return

        while True:
            if run.agent_slug in HEALTH_AGENT_BACKENDS:
                run = await _load_stream_run_for_user(run_id, current_uid)
                if run is None:
                    yield format_sse({"run_id": run_id, "message": "运行任务不存在或无权访问"}, event="error")
                    return
            try:
                events = await list_run_stream_events(run_id, after_seq=last_seq, limit=200)
            except Exception as e:
                logger.warning(f"Run SSE redis error for run {run_id}: {e}")
                yield format_sse(
                    {
                        "run_id": run_id,
                        "message": "运行事件流暂时不可用，请重连",
                        "reason": "redis_error",
                    },
                    event="error",
                )
                return

            if events:
                last_event_at = monotonic()
                poll_interval = RUN_SSE_ACTIVE_POLL_SECONDS

            emitted_terminal = False
            for event in events:
                if run.agent_slug in HEALTH_AGENT_BACKENDS:
                    run = await _load_stream_run_for_user(run_id, current_uid)
                    if run is None:
                        yield format_sse({"run_id": run_id, "message": "运行任务不存在或无权访问"}, event="error")
                        return
                seq = str(event.get("seq") or "0-0")
                last_seq = seq
                event_type = event.get("event_type") or "message"
                envelope = event.get("payload") or {}
                planner_progress = False
                if run.agent_slug in EDUCATION_HEALTH_AGENTS:
                    original_envelope = envelope
                    envelope = _public_health_run_event(run, event_type, envelope)
                    if envelope is None:
                        continue
                    if envelope.get("payload", {}).get("name") == "yuxi.health_answer_delta":
                        try:
                            await validate_health_stream_publication(run, original_envelope)
                        except Exception:
                            yield format_sse(
                                {
                                    "run_id": run.id,
                                    "request_id": run.request_id,
                                    "thread_id": run.conversation_thread_id,
                                    "message": "答复来源或授权已变化，请重新读取本次任务",
                                },
                                event="error",
                            )
                            return
                elif (
                    run.agent_slug == PLANNER_SLUG
                    and event_type == "custom"
                    and isinstance(envelope, dict)
                    and isinstance(envelope.get("payload"), dict)
                    and envelope["payload"].get("name") == "yuxi.health_progress"
                ):
                    envelope = _public_health_run_event(run, event_type, envelope)
                    if envelope is None:
                        continue
                    planner_progress = True
                if (
                    not verbose
                    and run.agent_slug not in EDUCATION_HEALTH_AGENTS
                    and not planner_progress
                    and isinstance(envelope, dict)
                ):
                    envelope = _compact_run_event_envelope(envelope)
                    if envelope is None:
                        continue
                yield format_sse(envelope, event=event_type, event_id=seq)
                if event_type == "end":
                    emitted_terminal = True

            if emitted_terminal:
                return

            now_monotonic = monotonic()
            if now_monotonic >= next_status_check_at:
                try:
                    run = await _load_stream_run(run_id)
                    if not run:
                        yield format_sse({"run_id": run_id, "message": "运行任务不存在"}, event="error")
                        return
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.warning(f"Run SSE DB error for run {run_id}: {e}")
                    yield format_sse(
                        {
                            "run_id": run_id,
                            "message": "运行事件流暂时不可用，请重连",
                            "reason": "db_error",
                        },
                        event="error",
                    )
                    return
                next_status_check_at = monotonic() + RUN_SSE_STATUS_POLL_SECONDS

            if (
                run.status in TERMINAL_RUN_STATUSES
                and not bool(getattr(run, "runtime_cleanup_pending", False))
                and not events
            ):
                # 数据库补发通知没有 Redis ID，不能复用已消费事件的游标。
                terminal_envelope = build_run_event_envelope(
                    run_id=run_id,
                    thread_id=run.conversation_thread_id,
                    event_type="end",
                    payload={"status": run.status, "request_id": run.request_id},
                    created_at=utc_now_naive().isoformat(),
                )
                if run.agent_slug in EDUCATION_HEALTH_AGENTS:
                    terminal_envelope = _public_health_run_event(run, "end", terminal_envelope)
                if not verbose and run.agent_slug not in EDUCATION_HEALTH_AGENTS:
                    terminal_envelope = _compact_run_event_envelope(terminal_envelope)
                yield format_sse(
                    terminal_envelope,
                    event="end",
                )
                return

            now = utc_now_naive()
            elapsed_seconds = (now - started_at).total_seconds()
            heartbeat_elapsed = (now - last_heartbeat_ts).total_seconds()
            if heartbeat_elapsed >= SSE_HEARTBEAT_SECONDS:
                yield format_heartbeat()
                last_heartbeat_ts = now

            if elapsed_seconds >= SSE_MAX_CONNECTION_MINUTES * 60:
                return

            status_check_delay = max(0.0, next_status_check_at - monotonic())
            sleep_seconds = min(_jitter_run_sse_poll_interval(poll_interval), status_check_delay)
            await asyncio.sleep(sleep_seconds)
            if not events:
                idle_seconds = monotonic() - last_event_at
                poll_interval = _next_run_sse_poll_interval(poll_interval, idle_seconds)
    except asyncio.CancelledError:
        return


async def get_active_run_by_thread(*, thread_id: str, current_uid: str, db: AsyncSession) -> dict:
    """读取线程当前仍需前端关注的最近一个 chat/resume run。"""
    from yuxi.storage.postgres.models_business import AgentRun

    # 线程内的 run 是串行的，最近一条 run 即代表线程当前状态。
    # 已被回复的 interrupted run 会被更晚创建的 resume run 取代，因此不会再被当作待处理中断返回。
    result = await db.execute(
        select(AgentRun)
        .where(
            AgentRun.conversation_thread_id == thread_id,
            AgentRun.uid == str(current_uid),
            AgentRun.run_type.in_(["chat", "resume"]),
        )
        .order_by(AgentRun.created_at.desc())
        .limit(1)
    )
    run = result.scalar_one_or_none()
    if run and run.status in ("pending", "running", "cancel_requested", "interrupted"):
        if run.agent_slug in HEALTH_AGENT_BACKENDS:
            if await AgentRunRepository(db).get_run_for_user(run.id, str(current_uid)) is None:
                return {"run": None}
        return {"run": _public_run_view(run)}
    return {"run": None}
