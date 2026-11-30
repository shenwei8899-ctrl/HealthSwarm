"""独立真实PG验证咨询批量依赖、家庭隔离和短事务档案复用。"""

import os
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import event, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from yuxi.repositories.family_repository import FamilyRepository
from yuxi.repositories.health_consultation_repository import HealthConsultationRepository
from yuxi.repositories.health_family_profile_repository import HealthFamilyProfileRepository
from yuxi.repositories.health_memory_repository import HealthMemoryRepository
from yuxi.services import health_memory_context_service as service
from yuxi.services.health_vision_types import HealthVisionError
from yuxi.storage.postgres.models_business import (
    Agent,
    AgentRun,
    Base,
    Conversation,
    Department,
    FamilyArchive,
    FamilyMember as SourceMember,
    Project,
    User,
)
from yuxi.storage.postgres.models_health import (
    FamilyMember,
    HealthConsultation,
    HealthFamilyProfileLink,
    HealthFamilyProfileUse,
    HealthMemoryFact,
    HealthMemoryUse,
)
from yuxi.utils.datetime_utils import utc_now_naive
from test.unit.services.test_health_answer_stream_publication import source_functions
from pathlib import Path

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture(scope="session", autouse=True)
def cleanup_test_sandboxes():
    """独立合成数据库不调用外部沙盒清理。"""
    yield


@pytest.fixture(scope="session", autouse=True)
def cleanup_test_knowledge_resources():
    """本用例不访问外部知识库。"""
    yield


@pytest.fixture(scope="session", autouse=True)
def ensure_live_api_schema():
    """仅使用显式测试DSN，不初始化主库。"""


@pytest_asyncio.fixture
async def consultation_db(monkeypatch):
    """真实表、授权和事务；固定运行入口避免牵涉处理方配置。"""
    url = os.getenv("CONSULTATION_STREAM_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("CONSULTATION_STREAM_TEST_POSTGRES_URL 未配置")
    schema = "consultation_stream_" + uuid4().hex
    bootstrap = create_async_engine(url)
    async with bootstrap.begin() as connection:
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with sessions.begin() as db:
        department = Department(name="合成流测试")
        db.add(department)
        await db.flush()
        db.add_all(
            [
                User(uid=uid, username=uid, password_hash="synthetic", department_id=department.id)
                for uid in ("actor", "outsider")
            ]
        )
        await db.flush()
        db.add_all(
            [
                FamilyArchive(id=fid, owner_uid=uid, name="合成家庭")
                for fid, uid in (("family", "actor"), ("elsewhere", "outsider"))
            ]
        )
        await db.flush()
        profile = {
            "sex": "female",
            "birth_date": "1990-01-01",
            "height_cm": 165,
            "activity_level": "light",
            "goal": "规律饮食",
        }
        for sid, hid, fid, uid, active in (
            ("self", "h-self", "family", "actor", True),
            ("mom", "h-mom", "family", None, True),
            ("inactive", "h-inactive", "family", None, False),
            ("foreign", "h-foreign", "elsewhere", "outsider", True),
        ):
            db.add(
                SourceMember(
                    id=sid,
                    family_id=fid,
                    subject_uid=uid,
                    name=sid,
                    relationship="本人" if uid else "母亲",
                    is_active=active,
                    profile=dict(profile),
                    confirmed_version=1,
                    confirmed_at=utc_now_naive(),
                )
            )
            db.add(FamilyMember(id=hid, owner_uid=uid or "actor", display_name=sid, relationship_label="合成"))
        await db.flush()
        db.add_all(
            [
                HealthFamilyProfileLink(member_id=hid, source_member_id=sid, family_id=fid, actor_uid=uid)
                for sid, hid, fid, uid in (
                    ("self", "h-self", "family", "actor"),
                    ("mom", "h-mom", "family", "actor"),
                    ("inactive", "h-inactive", "family", "actor"),
                    ("foreign", "h-foreign", "elsewhere", "outsider"),
                )
            ]
        )
        db.add(Agent(slug="health-consultation", backend_id="HealthConsultationAgent", name="合成", share_config={}))
        db.add(
            Project(
                id="project",
                uid="actor",
                selection_status="implicit",
                directory_mode="managed",
                workdir_path="projects/synthetic",
            )
        )
        await db.flush()
        conv = Conversation(uid="actor", thread_id="thread", project_id="project", agent_id="health-consultation")
        db.add(conv)
        await db.flush()
        db.add(HealthConsultation(conversation_id=conv.id, member_id="h-self", actor_uid="actor", request_id="binding"))
        db.add(
            AgentRun(
                id="run",
                uid="actor",
                agent_slug="health-consultation",
                conversation_id=conv.id,
                conversation_thread_id="thread",
                runtime_scope_id="thread",
                request_id="request",
                status="running",
                worker_id="worker",
                lease_expires_at=utc_now_naive() + timedelta(minutes=5),
            )
        )

    @asynccontextmanager
    async def transaction():
        """沿用实际服务的提交边界。"""
        async with sessions.begin() as db:
            yield db

    async def bound_run(db, context):
        """仅替代无关的模型处理方审批；实际执行Owner仍由调用尾部核验。"""
        run = await db.get(AgentRun, context.run_id)
        return run, await db.get(HealthConsultation, run.conversation_id)

    monkeypatch.setattr(service.pg_manager, "get_async_session_context", transaction)
    monkeypatch.setattr(service, "memory_run", bound_run)
    context = SimpleNamespace(run_id="run", uid="actor", thread_id="thread", request_id="request", worker_id="worker")
    try:
        yield SimpleNamespace(sessions=sessions, engine=engine, context=context)
    finally:
        await engine.dispose()
        async with bootstrap.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await bootstrap.dispose()


async def test_directory_batches_scoped_links_and_preserves_visible_members(consultation_db):
    """外家庭、未关联和停用成员不能进入当前目录；空集合不查库。"""
    queries = []
    event.listen(
        consultation_db.engine.sync_engine,
        "before_cursor_execute",
        lambda conn, cursor, sql, params, context, many: queries.append(sql),
    )
    async with consultation_db.sessions() as db:
        repo = FamilyRepository(db)
        assert await repo.linked_health_members("family", []) == {}
        assert queries == []
        assert await repo.linked_health_members("family", ["self", "mom", "foreign", "absent"]) == {
            "self": "h-self",
            "mom": "h-mom",
        }
        queries.clear()
        _, directory = await service.memory_directory(db, "actor", "h-self")
        assert set(directory) == {"h-self", "h-mom"}
        lookups = [sql for sql in queries if "health_family_profile_link.source_member_id IN" in sql]
        assert len(lookups) == 1
        assert await repo.linked_health_members("elsewhere", ["self", "mom"]) == {}


async def test_bulk_dependencies_persist_once_with_all_versions(consultation_db):
    """真实PG冲突去重不丢不同事实版本，并只解析一次运行成员。"""
    queries = []
    async with consultation_db.sessions.begin() as db:
        run = await db.get(AgentRun, "run")
        profiles = HealthFamilyProfileRepository(db)
        payloads = [await profiles.read("actor", hid, family_assistant=True) for hid in ("h-self", "h-mom")]
        db.add(
            HealthMemoryFact(
                id="fact",
                actor_uid="actor",
                member_id="h-self",
                fact_key="avoid",
                content="合成偏好",
                kind="preference",
                provenance={},
            )
        )
        await db.flush()
        event.listen(
            consultation_db.engine.sync_engine,
            "before_cursor_execute",
            lambda conn, cursor, sql, params, context, many: queries.append(sql),
        )
        await profiles.record_uses(run, [*payloads, payloads[0], {"status": "not_ready"}])
        await HealthMemoryRepository(db).record_uses(run, [("fact", 1), ("fact", 1), ("fact", 2)])
        assert sum(sql.startswith("INSERT INTO health_family_profile_use") for sql in queries) == 1
        assert sum(sql.startswith("INSERT INTO health_memory_use") for sql in queries) == 1
        assert sum("FROM health_consultation" in sql for sql in queries) == 1
        await profiles.record_uses(run, payloads)
    async with consultation_db.sessions() as db:
        uses = (await db.scalars(select(HealthFamilyProfileUse))).all()
        assert {(row.source_member_id, row.version) for row in uses} == {("self", 1), ("mom", 1)}
        assert all(row.member_id == "h-self" for row in uses)
        assert set((await db.execute(select(HealthMemoryUse.fact_id, HealthMemoryUse.version))).all()) == {
            ("fact", 1),
            ("fact", 2),
        }


async def test_context_reuses_only_current_transaction_verified_profiles(consultation_db, monkeypatch):
    """第二次外呼前仍重新读取，每事务同一档案只读一次且结果不变。"""
    original = HealthFamilyProfileRepository.read
    reads = []

    async def observe(self, uid, hid, **kwargs):
        """观察真实档案读取，不替代权限或字段。"""
        reads.append(hid)
        return await original(self, uid, hid, **kwargs)

    monkeypatch.setattr(HealthFamilyProfileRepository, "read", observe)
    first = await service.memory_context_for_run(consultation_db.context)
    assert sorted(reads) == ["h-mom", "h-self"]
    reads.clear()
    second = await service.memory_context_for_run(consultation_db.context)
    assert sorted(reads) == ["h-mom", "h-self"]
    assert second == first
    assert len(second["profile"]) == 2
    assert all(row["status"] == "ready" for row in second["profile"])


@pytest.mark.parametrize("change", ["version", "membership"])
async def test_next_boundary_rejects_changed_source_or_membership(consultation_db, change):
    """前次调用成功不形成跨事务授权或来源缓存。"""
    await service.memory_context_for_run(consultation_db.context)
    async with consultation_db.sessions.begin() as db:
        if change == "version":
            await db.execute(update(SourceMember).where(SourceMember.id == "mom").values(version=2))
        else:
            await db.execute(update(SourceMember).where(SourceMember.id == "self").values(is_active=False))
    with pytest.raises(HealthVisionError) as error:
        await service.memory_context_for_run(consultation_db.context)
    assert error.value.code == ("profile_source_changed" if change == "version" else "not_found")


@pytest.fixture
def existing_binding(monkeypatch):
    """绑定入口替代不代表运行授权验收，实际事实锁和版本仍在PG验证。"""

    async def binding(self, uid, thread_id, *, lock=False, history_view=False):
        """绕开未改动的Linux工作区初始化，实际事实查询仍使用PG。"""
        assert (uid, thread_id, lock) == ("actor", "thread", True)
        assert history_view is False
        return await self.session.scalar(select(HealthConsultation))

    monkeypatch.setattr(HealthConsultationRepository, "authorize", binding)


async def test_bulk_memory_dependency_still_rejects_revoked_fact(consultation_db, existing_binding):
    """批量登记后仍按事实锁和版本校验撤回，不漏掉记忆依赖。"""
    async with consultation_db.sessions.begin() as db:
        db.add(
            HealthMemoryFact(
                id="fact",
                actor_uid="actor",
                member_id="h-self",
                fact_key="preference",
                content="合成偏好",
                kind="preference",
                provenance={"family_id": "family", "source_member_id": "self", "subject_label": "本人"},
            )
        )
    first = await service.memory_context_for_run(consultation_db.context)
    assert len(first["memories"]) == 1
    async with consultation_db.sessions.begin() as db:
        await db.execute(
            update(HealthMemoryFact).where(HealthMemoryFact.id == "fact").values(version=2, status="revoked")
        )
    with pytest.raises(HealthVisionError, match="memory_changed"):
        await service.memory_context_for_run(consultation_db.context)


@pytest.mark.parametrize("replay", [False, True])
async def test_publication_boundary_reloads_revoked_memory_from_pg(consultation_db, existing_binding, replay):
    """原样生产发布函数重读真实PG事实；外层审批与证据替身不代表HTTP验收。"""
    async with consultation_db.sessions.begin() as db:
        db.add(
            HealthMemoryFact(
                id="fact",
                actor_uid="actor",
                member_id="h-self",
                fact_key="preference",
                content="合成偏好",
                kind="preference",
                provenance={"family_id": "family", "source_member_id": "self", "subject_label": "本人"},
            )
        )
    await service.memory_context_for_run(consultation_db.context)
    sources = Path(__file__).resolve().parents[3] / "package/yuxi/services"
    name = "validate_health_stream_publication" if replay else "validate_health_stream_prefix"
    owner = "agent_run_service.py" if replay else "chat_service.py"
    publish = source_functions(
        sources / owner, [name], {"pg_manager": service.pg_manager, "EDUCATION_HEALTH_AGENTS": {"health-consultation"}}
    )[name]
    async with consultation_db.sessions() as db:
        run = await db.get(AgentRun, "run")
    from types import ModuleType

    profile, evidence = ModuleType("synthetic_profile_boundary"), ModuleType("synthetic_evidence_boundary")
    profile.validate_profile_publication = AsyncMock()
    evidence.validate_evidence_publication = AsyncMock()
    arguments = (
        (run, {"payload": {"chunk": {"validated_prefix": "合成正文", "citation_refs": []}}})
        if replay
        else (consultation_db.context, "合成正文")
    )
    with patch.dict(
        "sys.modules",
        {"yuxi.services.health_family_profile_service": profile, "yuxi.services.health_evidence_service": evidence},
    ):
        await publish(*arguments)
        evidence.validate_evidence_publication.assert_awaited_once()
        evidence.validate_evidence_publication.reset_mock()
        async with consultation_db.sessions.begin() as db:
            await db.execute(
                update(HealthMemoryFact).where(HealthMemoryFact.id == "fact").values(version=2, status="revoked")
            )
        with pytest.raises(HealthVisionError, match="memory_changed"):
            await publish(*arguments)
        evidence.validate_evidence_publication.assert_not_awaited()


async def test_history_view_preserves_main_profile_version_policy(consultation_db):
    """历史回看允许仍可见档案改版，新的生成发布继续拒绝旧版本。"""
    await service.memory_context_for_run(consultation_db.context)
    async with consultation_db.sessions.begin() as db:
        await db.execute(update(SourceMember).where(SourceMember.id == "mom").values(version=2))
    async with consultation_db.sessions.begin() as db:
        run = await db.get(AgentRun, "run")
        await service.validate_memory_publication(db, run, history_view=True)
    async with consultation_db.sessions.begin() as db:
        run = await db.get(AgentRun, "run")
        with pytest.raises(HealthVisionError, match="profile_source_changed"):
            await service.validate_memory_publication(db, run)


async def test_supplied_history_binding_cannot_cross_run_conversation(consultation_db):
    """同账号的其它会话绑定也不能替代当前运行的记忆依赖绑定。"""
    async with consultation_db.sessions.begin() as db:
        db.add(
            HealthMemoryFact(
                id="fact",
                actor_uid="actor",
                member_id="h-self",
                fact_key="preference",
                content="合成偏好",
                kind="preference",
                provenance={"family_id": "family", "source_member_id": "self", "subject_label": "本人"},
            )
        )
    await service.memory_context_for_run(consultation_db.context)
    async with consultation_db.sessions.begin() as db:
        run = await db.get(AgentRun, "run")
        wrong = SimpleNamespace(conversation_id=run.conversation_id + 1, actor_uid="actor", member_id="h-self")
        with pytest.raises(HealthVisionError, match="not_found"):
            await service.validate_memory_publication(db, run, binding=wrong, history_view=True)
