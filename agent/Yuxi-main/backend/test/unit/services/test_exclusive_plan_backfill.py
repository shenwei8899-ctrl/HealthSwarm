"""专属计划定时补跑测试：稳定请求号复用与服务声明 SQL 过滤。"""

import asyncio
from contextlib import asynccontextmanager
from uuid import UUID

import pytest
from sqlalchemy.dialects import postgresql

from yuxi.services import exclusive_plan_backfill as backfill
from yuxi.services.service_notice_service import NOTICE_HASH, NOTICE_VERSION


def test_backfill_reuses_stable_first_request_without_trade_policy(monkeypatch):
    calls = []

    async def owners(cursor):
        return {
            "": ([], "page-1"),
            "page-1": ([("family", "owner")], "page-2"),
            "page-2": ([], None),
        }[cursor]

    async def start(uid, fid, data, **options):
        calls.append((uid, fid, data.client_request_id, options))
        return None

    monkeypatch.setattr(backfill, "eligible_owners", owners)
    monkeypatch.setattr(backfill, "start_exclusive_plan", start)

    async def run_twice():
        await backfill.prepare_missing_exclusive_plans({})
        await backfill.prepare_missing_exclusive_plans({})

    asyncio.run(run_twice())
    assert len(calls) == 2 and calls[0] == calls[1]
    assert calls[0][:2] == ("owner", "family")
    assert isinstance(calls[0][2], UUID)
    assert calls[0][3] == {"only_missing": True}


class _EmptyResult:
    def all(self):
        return []


class _CapturingSession:
    def __init__(self):
        self.statements = []

    async def execute(self, stmt):
        self.statements.append(stmt)
        return _EmptyResult()


@pytest.mark.asyncio
async def test_eligible_owners_filters_by_current_service_notice_acknowledgement(monkeypatch):
    """未确认当前版本服务声明的账号在 SQL 层即排除，避免每分钟触发 403 回滚。"""
    session = _CapturingSession()

    @asynccontextmanager
    async def fake_session_context():
        yield session

    monkeypatch.setattr(backfill.pg_manager, "get_async_session_context", fake_session_context)

    owners, cursor = await backfill.eligible_owners("")

    assert owners == []
    assert cursor is None
    assert len(session.statements) == 1

    compiled = session.statements[0].compile(dialect=postgresql.dialect())
    sql = str(compiled)
    params = compiled.params

    assert "service_notice_acknowledgement" in sql
    assert "service_notice_acknowledgement.actor_uid = family_archives.owner_uid" in sql
    assert "service_notice_acknowledgement.notice_version =" in sql
    assert "service_notice_acknowledgement.content_hash =" in sql
    assert NOTICE_VERSION in params.values()
    assert NOTICE_HASH in params.values()
