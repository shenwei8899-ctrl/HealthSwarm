"""专属计划定时补跑筛选测试：仅扫描已确认当前服务声明的家庭。"""

from contextlib import asynccontextmanager

import pytest
from sqlalchemy.dialects import postgresql

from yuxi.services import exclusive_plan_backfill
from yuxi.services.service_notice_service import NOTICE_HASH, NOTICE_VERSION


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

    monkeypatch.setattr(exclusive_plan_backfill.pg_manager, "get_async_session_context", fake_session_context)

    owners, cursor = await exclusive_plan_backfill.eligible_owners("")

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
