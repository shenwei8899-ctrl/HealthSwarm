"""隔离API/ARQ/Redis/PG：引用首段、断线续读及最终持久化。"""

import asyncio
import json
import os
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from test.e2e.test_health_consultation_e2e import isolated_health, wait_until  # noqa: F401
from test.integration.services.test_health_vision_http import ROOT, create_member, health_http  # noqa: F401
from test.support.health_budget_e2e import approve_synthetic_budget
from yuxi.agents.backends.sandbox.provider import sandbox_id_for_thread
from yuxi.storage.postgres.manager import pg_manager
from yuxi.storage.postgres.models_business import AgentRun, AgentRunAttempt, Message, ServiceNoticeAcknowledgement
from yuxi.storage.postgres.models_health import HealthMemoryProcessing, NutritionEvidenceCitation

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.asyncio,
    pytest.mark.slow,
    pytest.mark.skipif(os.getenv("HEALTH_CONSULTATION_E2E_ISOLATED") != "true", reason="仅限独立合成槽位"),
]
MODEL = "deterministic-segment-publication-20261130"
KEY = "synthetic-segment-publication-key"


@pytest_asyncio.fixture
async def segment_runtime(isolated_health):  # noqa: F811
    """替代模型传输及未创建沙盒的发现响应，其余使用生产实现。"""
    assert os.getenv("SANDBOX_PROVISIONER_URL") == "http://api:8779", "需配置独立沙盒发现替身"
    client, users, config, previous_model = isolated_health
    client.timeout = 30
    state = {"release": threading.Event(), "chunks": 0, "finished": False, "phases": [], "sandbox_lookups": []}

    class Provider(BaseHTTPRequestHandler):
        """固定合成供应商，以门闩证明首段公开先于后续生成。"""

        def log_message(self, *args):
            """不记录含合成用户消息的HTTP内容。"""

        def do_GET(self):  # noqa: N802
            """咨询未创建沙盒，仅对当前作用域的真实清理发现返回不存在。"""
            if self.headers.get("Authorization") != "Bearer " + os.environ["SANDBOX_PROVISIONER_TOKEN"]:
                self.send_error(403)
                return
            if self.path != "/api/sandboxes/" + state.get("sandbox_id", "unset"):
                self.send_error(503)
                return
            state["sandbox_lookups"].append(self.path)
            self.send_error(404)

        def do_POST(self):  # noqa: N802
            """只接受该模型，记忆提取为空，主图执行真实审核科普工具。"""
            if self.headers.get("Authorization") != "Bearer " + KEY:
                self.send_error(403)
                return
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.response_id = "synthetic-segment-" + uuid4().hex
            if body.get("model") != MODEL:
                self.send_error(422)
                return
            tools = {tool["function"]["name"] for tool in body.get("tools", [])}
            if not tools:
                if body.get("stream"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.chunk(
                        {
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {"role": "assistant", "content": '{"candidates":[],"questions":[]}'},
                                    "finish_reason": None,
                                }
                            ]
                        }
                    )
                    self.chunk(
                        {
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                            "usage": {"prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12},
                        }
                    )
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                    return
                payload = {
                    "id": "memory",
                    "object": "chat.completion",
                    "model": MODEL,
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": '{"candidates":[],"questions":[]}'},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12},
                }
                encoded = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)
                return
            receipts = [
                json.loads(item["content"])
                for item in body["messages"]
                if item.get("role") == "tool" and item.get("tool_call_id") == "call-knowledge"
            ]
            if tools == {"submit_consultation_segments"}:
                assert len(receipts) == 1 and len(receipts[0]["citations"]) == 1
                ref = {"kind": "reviewed", "id": receipts[0]["citations"][0]["citation_id"]}
                first = {"text": "合成首段：核对当前资料后逐段解释，不提供个人治疗方案。", "citations": [ref]}
                second = {"text": "合成后段：继续解释一般饮食知识，保持资料来源及未知信息。", "citations": [ref]}
                state.update(first=first["text"], second=second["text"], refs=[ref])
                name, phase = "submit_consultation_segments", "answer"
                pieces = [
                    '{"segments":[' + json.dumps(first, ensure_ascii=True) + ",",
                    json.dumps(second, ensure_ascii=False) + "]}",
                ]
            elif not receipts:
                name, phase = "query_reviewed_nutrition_knowledge", "knowledge"
                pieces = [json.dumps({"query": state["query"]})]
            else:
                name, phase, pieces = "finalize_health_answer", "finalize", ["{}"]
            state["phases"].append(phase)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                for index, piece in enumerate(pieces):
                    if phase == "answer" and index == 1:
                        assert state["release"].wait(90), "首段门闩超时"
                    function = {"arguments": piece}
                    call = {"index": 0, "function": function}
                    if index == 0:
                        function["name"] = name
                        call.update(id="call-" + phase, type="function")
                    delta = {"tool_calls": [call]}
                    if index == 0:
                        delta.update(role="assistant", reasoning_content="PRIVATE_SEGMENT_REASONING")
                    self.chunk({"choices": [{"index": 0, "delta": delta, "finish_reason": None}]})
                    if phase == "answer":
                        state["chunks"] = index + 1
                self.chunk(
                    {
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                        "usage": {"prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12},
                    }
                )
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                if phase == "answer":
                    state["finished"] = True
            except (BrokenPipeError, ConnectionResetError):
                pass

        def chunk(self, value):
            """按真实Chat Completions wire协议发送工具参数增量。"""
            value.update(id=self.response_id, object="chat.completion.chunk", model=MODEL)
            self.wfile.write(("data: " + json.dumps(value, ensure_ascii=False) + "\n\n").encode())
            self.wfile.flush()

    server = ThreadingHTTPServer(("0.0.0.0", 8779), Provider)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    provider = "segment-replay-" + uuid4().hex[:12]
    admin = users[2]["headers"]
    registered_created = configured_applied = False
    try:
        registered = await client.post(
            "/api/system/model-providers",
            headers=admin,
            json={
                "provider_id": provider,
                "display_name": "Synthetic segment replay",
                "provider_type": "openai",
                "base_url": "http://api:8779/v1",
                "api_key": KEY,
                "capabilities": ["chat"],
                "is_enabled": True,
                "enabled_models": [{"id": MODEL, "display_name": MODEL, "type": "chat", "source": "manual"}],
            },
        )
        registered_created = registered.status_code == 200
        assert registered_created, registered.text
        model = provider + ":" + MODEL
        configured = await client.put(
            ROOT + "/configuration",
            headers=admin,
            json={
                "consultation_model": model,
                "policy_version": config["policy_version"],
                "cloud_processing_reviewed": True,
            },
        )
        configured_applied = configured.status_code == 200
        assert configured_applied and configured.json()["consultation"]["available"], configured.text
        await approve_synthetic_budget(client, admin, model)
        notice = await client.get("/api/service-notice")
        assert notice.status_code == 200, notice.text
        accepted = await client.post(
            "/api/account/service-notice",
            headers=users[0]["headers"],
            json={
                "version": notice.json()["version"],
                "content_hash": notice.json()["content_hash"],
                "acknowledged": True,
            },
        )
        assert accepted.status_code == 200 and accepted.json()["acknowledged"], accepted.text
        yield SimpleNamespace(client=client, users=users, config=configured.json(), state=state)
    finally:
        state["release"].set()
        server.shutdown()
        server.server_close()
        if configured_applied:
            restored = await client.put(
                ROOT + "/configuration",
                headers=admin,
                json={
                    "consultation_model": previous_model,
                    "policy_version": config["policy_version"],
                    "cloud_processing_reviewed": True,
                },
            )
            assert restored.status_code == 200
        if registered_created:
            assert (await client.delete("/api/system/model-providers/" + provider, headers=admin)).status_code == 200
        async with pg_manager.get_async_session_context() as session:
            await session.execute(
                delete(ServiceNoticeAcknowledgement).where(ServiceNoticeAcknowledgement.actor_uid == users[0]["uid"])
            )


async def stream_events(client, headers, run_id, *, after="0-0"):
    """真实TCP SSE保留事件ID；调用方关闭生成器只断连而不取消运行。"""
    async with client.stream(
        "GET", f"/api/agent/runs/{run_id}/events", headers=headers, params={"after_seq": after}
    ) as response:
        assert response.status_code == 200
        kind, sequence, lines = "message", None, []
        async for line in response.aiter_lines():
            if line.startswith("event:"):
                kind = line[6:].strip()
            elif line.startswith("id:"):
                sequence = line[3:].strip()
            elif line.startswith("data:"):
                lines.append(line[5:].strip())
            elif not line and lines:
                value = json.loads("\n".join(lines))
                assert "PRIVATE_SEGMENT_REASONING" not in json.dumps(value)
                yield kind, value, sequence
                lines = []
                if kind in {"end", "error"}:
                    return


@pytest.mark.parametrize("withdraw", [False, True])
async def test_segment_live_reconnect_and_authoritative_pg(segment_runtime, withdraw):
    """首段后断连、续读和撤回；最终PG消息须逐字等于公开段落。"""
    runtime = segment_runtime
    client, state = runtime.client, runtime.state
    headers, admin = runtime.users[0]["headers"], runtime.users[2]["headers"]
    state["query"] = "segmente2e" + uuid4().hex
    member = await create_member(client, headers)
    consent = await client.post(
        f"{ROOT}/members/{member}/processing-consents",
        headers=headers,
        json={
            "purpose": "consultation",
            "accepted": True,
            "processor": runtime.config["consultation"]["processor"],
            "policy_version": runtime.config["policy_version"],
        },
    )
    assert consent.status_code == 200, consent.text
    now = datetime.now(UTC)
    source = await client.post(
        ROOT + "/nutrition-evidence",
        headers=admin,
        json={
            "source_ref": "synthetic://segment/" + uuid4().hex,
            "source_version": "1",
            "title": "合成段落依据",
            "content": state["query"] + " 合成首段和后段，仅用于一般科普协议验证，无个人治疗建议。",
            "review_ref": "synthetic://review",
            "reviewed_by": "synthetic-reviewer",
            "reviewed_at": (now - timedelta(days=1)).isoformat(),
            "valid_until": (now + timedelta(days=1)).isoformat(),
        },
    )
    assert source.status_code == 201, source.text
    key = str(uuid4())
    binding = await client.post(
        f"{ROOT}/members/{member}/consultations",
        headers={**headers, "Idempotency-Key": key},
        json={"client_request_id": key},
    )
    assert binding.status_code == 201, binding.text
    state["sandbox_id"] = sandbox_id_for_thread(binding.json()["thread_id"], uid=runtime.users[0]["uid"])
    request = str(uuid4())
    submitted = await client.post(
        "/api/agent/runs",
        headers=headers,
        json={
            "agent_slug": "health-consultation",
            "thread_id": binding.json()["thread_id"],
            "query": "燕麦有哪些营养成分？",
            "meta": {"request_id": request},
        },
    )
    assert submitted.status_code == 200, submitted.text
    run_id = submitted.json()["run_id"]
    stream = stream_events(client, headers, run_id)
    first = None
    async with asyncio.timeout(70):
        async for kind, payload, sequence in stream:
            if kind == "custom" and payload.get("payload", {}).get("name") == "yuxi.health_answer_delta":
                first = payload["payload"]["chunk"]
                last_sequence = sequence
                break
            assert kind != "error", payload
    await stream.aclose()
    assert first is not None and first["content"] == state["first"] and first["offset"] == 0
    assert state["chunks"] == 1 and not state["finished"] and not state["release"].is_set()
    async with pg_manager.get_async_session_context() as db:
        running = await db.get(AgentRun, run_id)
        assert running.status == "running" and running.output_message_id is None
    if withdraw:
        revoked = await client.delete(ROOT + "/nutrition-evidence/" + source.json()["evidence_id"], headers=admin)
        assert revoked.status_code == 200, revoked.text
    resumed = []

    async def reconnect():
        """从首段事件ID恢复，只接受后续当前仍有效的公开增量。"""
        async for event in stream_events(client, headers, run_id, after=last_sequence):
            resumed.append(event)

    reader = asyncio.create_task(reconnect())
    state["release"].set()
    await asyncio.wait_for(reader, 20)

    async def persisted():
        """以真实数据库Run终态而非SSE结束作为完成依据。"""
        async with pg_manager.get_async_session_context() as db:
            return await db.get(AgentRun, run_id)

    final_run = await wait_until(
        persisted,
        lambda row: row.status in {"completed", "failed", "cancelled"} and row.runtime_cleanup_pending is False,
        timeout=40,
    )
    assert final_run.runtime_cleanup_pending is False and state["sandbox_lookups"]
    public = [
        payload["payload"]["chunk"]
        for kind, payload, _ in resumed
        if kind == "custom" and payload.get("payload", {}).get("name") == "yuxi.health_answer_delta"
    ]
    async with pg_manager.get_async_session_context() as db:
        if withdraw:
            assert final_run.status == "failed" and final_run.output_message_id is None
            assert public == []
            assert not list(
                await db.scalars(
                    select(Message).where(
                        Message.run_id == run_id, Message.role == "assistant", Message.message_type == "text"
                    )
                )
            )
        else:
            assert final_run.status == "completed", (final_run.error_type, final_run.error_message)
            assert public == [{**first, "content": "\n\n" + state["second"], "offset": len(state["first"])}]
            expected = state["first"] + "\n\n" + state["second"]
            message = await db.get(Message, final_run.output_message_id)
            assert message.content == expected and message.delivery_status == "complete"
            assert message.run_id == run_id and message.request_id == request
            attempts = list(await db.scalars(select(AgentRunAttempt).where(AgentRunAttempt.run_id == run_id)))
            assert len(attempts) == 1 and attempts[0].outcome == "completed"
            citations = list(
                await db.scalars(select(NutritionEvidenceCitation).where(NutritionEvidenceCitation.run_id == run_id))
            )
            assert len(citations) == 1 and citations[0].id == state["refs"][0]["id"]
    result = await client.get(f"/api/agent/runs/{run_id}/result", headers=headers)
    assert result.status_code == 200
    assert result.json()["output"] == ("" if withdraw else expected)
    assert state["phases"] == ["knowledge", "finalize", "answer"]
    # 空提取收据也依赖Run；成功验收后先清理本测试收据，再交还旧版账号fixture。
    async with pg_manager.get_async_session_context() as db:
        await db.execute(
            delete(HealthMemoryProcessing).where(HealthMemoryProcessing.actor_uid == runtime.users[0]["uid"])
        )
