"""验证家庭只读查询不加排他行锁，且商城 HTTP 与 MinIO 探测均在数据库事务外执行。"""

from contextlib import asynccontextmanager
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.dialects import postgresql

from yuxi.repositories.family_repository import FamilyRepository, read_only_family_scope
from yuxi.services import (
    daily_commerce_service,
    daily_meal_plan_service,
    meal_archive_service,
    reference_meal_plan_service,
)
from yuxi.services.health_vision_types import HealthVisionError
from yuxi.services.reference_meal_plan_types import REFERENCE_CATALOG_CHAIN_VERSION


def _compile_pg(statement) -> str:
    return str(statement.compile(dialect=postgresql.dialect()))


@pytest.mark.asyncio
async def test_family_repository_get_family_locks_only_when_required():
    statements = []

    class FakeSession:
        async def scalar(self, stmt):
            statements.append(_compile_pg(stmt))
            return None

    repo = FamilyRepository(FakeSession())

    await repo.get_family("fam-1", "uid-1")
    await repo.get_family("fam-1", "uid-1", lock=False)
    with read_only_family_scope():
        await repo.get_family("fam-1", "uid-1")
        await repo.get_family("fam-1", "uid-1", lock=True)

    assert "FOR UPDATE" in statements[0]
    assert "FOR UPDATE" not in statements[1]
    assert "FOR UPDATE" not in statements[2]
    assert "FOR UPDATE" in statements[3]


@pytest.mark.asyncio
async def test_current_row_with_write_lock_still_forces_family_for_update_inside_readonly_scope():
    statements = []

    class FakeSession:
        async def scalar(self, stmt):
            statements.append(_compile_pg(stmt))
            if "family_archives" in statements[-1]:
                return SimpleNamespace(id="fam-1")
            if "family_members" in statements[-1]:
                return SimpleNamespace(id="mem-1", is_active=True)
            return None

        async def execute(self, stmt, params=None):
            return None

    with read_only_family_scope():
        await daily_meal_plan_service.current_row(FakeSession(), "uid-1", "fam-1", date(2026, 12, 14), lock=True)

    family_sql = next(sql for sql in statements if "family_archives" in sql)
    assert "FOR UPDATE" in family_sql


@pytest.mark.asyncio
async def test_read_current_plan_runs_commerce_and_minio_outside_db_session(monkeypatch):
    state = {"in_session": False, "lock_flags": [], "commerce_in_session": [], "minio_in_session": []}
    day = date(2026, 12, 14)

    preview_snapshot = {
        "catalog_chain_version": REFERENCE_CATALOG_CHAIN_VERSION,
        "plan_date": day.isoformat(),
        "sources": {"family_id": "fam-1"},
        "members": [{"id": "m-1", "name": "本人"}],
        "food_restrictions": [],
        "product_matches": [{"product_id": "p-1", "ingredient_refs": ["鸡蛋"]}],
        "meals": [
            {
                "meal_type": "breakfast",
                "members": [{"id": "m-1", "name": "本人"}],
                "dishes": [
                    {
                        "name": "水煮蛋",
                        "file_id": "f-1",
                        "chunk_id": "c-1",
                        "ingredients": ["鸡蛋"],
                        "steps": ["煮熟"],
                        "source": {"kb_id": "kb-1", "file_id": "f-1", "file_hash": "h1", "chunks_hash": "ch1"},
                    }
                ],
            }
        ],
    }
    row = SimpleNamespace(
        id="plan-1",
        version=3,
        family_id="fam-1",
        plan_date=day,
        meal_sources={"breakfast": {"kind": "reference", "id": "prev-1"}},
        archive_meals={},
        pending={},
    )
    preview = SimpleNamespace(
        id="prev-1",
        actor_uid="uid-1",
        selection={"family_id": "fam-1", "plan_date": day.isoformat()},
        snapshot=preview_snapshot,
    )

    class FakeSession:
        async def get(self, model, pk):
            assert state["in_session"] is True
            return preview if pk == "prev-1" else None

    @asynccontextmanager
    async def fake_session_ctx():
        state["in_session"] = True
        try:
            yield FakeSession()
        finally:
            state["in_session"] = False

    async def fake_current_row(session, uid, fid, d, *, lock=False, lock_family=None):
        assert state["in_session"] is True
        state["lock_flags"].append(lock_family)
        return row

    async def fake_read_pub_ref(session, fid, d, pid, *, lock_family=None, validate_commerce=True):
        assert state["in_session"] is True
        assert lock_family is False
        assert validate_commerce is False
        return SimpleNamespace(uid="uid-1"), preview_snapshot

    async def fake_db_media(session, meal):
        assert state["in_session"] is True
        return meal

    async def fake_attach_images(meal):
        state["minio_in_session"].append(state["in_session"])
        return meal

    async def fake_products(matches, restrictions):
        state["commerce_in_session"].append(state["in_session"])
        return [
            {
                "product_id": "p-1",
                "product_name": "农家鸡蛋",
                "ingredient_refs": ["鸡蛋"],
                "availability": "published",
                "skus": [],
            }
        ]

    monkeypatch.setattr(daily_meal_plan_service.pg_manager, "get_async_session_context", fake_session_ctx)
    monkeypatch.setattr(daily_meal_plan_service, "current_row", fake_current_row)
    monkeypatch.setattr(daily_meal_plan_service, "read_published_reference_source", fake_read_pub_ref)
    monkeypatch.setattr(daily_meal_plan_service, "pending_request", AsyncMock(return_value=None))
    monkeypatch.setattr("yuxi.services.meal_roster_service.current_roster", AsyncMock(return_value={}))
    monkeypatch.setattr(reference_meal_plan_service, "reference_meal_db_media", fake_db_media)
    monkeypatch.setattr(reference_meal_plan_service, "attach_reference_meal_images", fake_attach_images)
    monkeypatch.setattr(reference_meal_plan_service, "current_reference_products", fake_products)

    result = await daily_meal_plan_service.read_current_plan("uid-1", "fam-1", day)

    assert result["status"] == "ready"
    assert len(result["meals"]) == 1
    assert state["lock_flags"] == [False]
    assert state["commerce_in_session"] == [False]
    assert state["minio_in_session"] == [False]


@pytest.mark.asyncio
async def test_read_current_plan_stale_product_falls_back_to_archive_outside_db_session(monkeypatch):
    state = {"in_session": False, "archive_resolve_in_session": []}
    day = date(2026, 12, 14)

    preview_snapshot = {
        "catalog_chain_version": REFERENCE_CATALOG_CHAIN_VERSION,
        "plan_date": day.isoformat(),
        "sources": {"family_id": "fam-1"},
        "members": [{"id": "m-1", "name": "本人"}],
        "food_restrictions": [],
        "product_matches": [{"product_id": "p-1", "ingredient_refs": ["鸡蛋"]}],
        "meals": [
            {
                "meal_type": "breakfast",
                "members": [{"id": "m-1", "name": "本人"}],
                "dishes": [{"name": "水煮蛋", "ingredients": ["鸡蛋"], "steps": ["煮熟"]}],
            }
        ],
    }
    archived_breakfast = {
        "meal_type": "breakfast",
        "members": [{"id": "m-1", "name": "本人"}],
        "dishes": [{"name": "水煮蛋", "ingredients": ["鸡蛋"], "steps": ["煮熟"]}],
    }
    row = SimpleNamespace(
        id="plan-1",
        version=3,
        family_id="fam-1",
        plan_date=day,
        meal_sources={"breakfast": {"kind": "reference", "id": "prev-1"}},
        archive_meals={"breakfast": archived_breakfast},
        pending={},
    )
    preview = SimpleNamespace(
        id="prev-1",
        actor_uid="uid-1",
        selection={"family_id": "fam-1", "plan_date": day.isoformat()},
        snapshot=preview_snapshot,
    )

    class FakeSession:
        async def get(self, model, pk):
            return preview if pk == "prev-1" else None

    @asynccontextmanager
    async def fake_session_ctx():
        state["in_session"] = True
        try:
            yield FakeSession()
        finally:
            state["in_session"] = False

    async def fake_prepare_archive(session, rows):
        assert state["in_session"] is True
        return [{"meals": [archived_breakfast]}], {"recipe-illustrations/gpt-v1/" + "a" * 64 + ".webp": []}

    async def fake_resolve_archive(plans, pending):
        state["archive_resolve_in_session"].append(state["in_session"])
        return plans

    async def stale_products(matches, restrictions):
        assert state["in_session"] is False
        raise HealthVisionError("reference_product_changed", "商品配料已变化", 410)

    monkeypatch.setattr(daily_meal_plan_service.pg_manager, "get_async_session_context", fake_session_ctx)
    monkeypatch.setattr(daily_meal_plan_service, "current_row", AsyncMock(return_value=row))
    monkeypatch.setattr(
        daily_meal_plan_service,
        "read_published_reference_source",
        AsyncMock(return_value=(SimpleNamespace(uid="uid-1"), preview_snapshot)),
    )
    monkeypatch.setattr(daily_meal_plan_service, "pending_request", AsyncMock(return_value=None))
    monkeypatch.setattr("yuxi.services.meal_roster_service.current_roster", AsyncMock(return_value={}))
    monkeypatch.setattr(reference_meal_plan_service, "reference_meal_db_media", AsyncMock(side_effect=lambda _, m: m))
    monkeypatch.setattr(reference_meal_plan_service, "attach_reference_meal_images", AsyncMock(side_effect=lambda m: m))
    monkeypatch.setattr(reference_meal_plan_service, "current_reference_products", stale_products)
    monkeypatch.setattr(meal_archive_service, "prepare_archive_images", fake_prepare_archive)
    monkeypatch.setattr(meal_archive_service, "resolve_archive_images", fake_resolve_archive)

    result = await daily_meal_plan_service.read_current_plan("uid-1", "fam-1", day)

    assert result["needs_regeneration"] == ["breakfast"]
    assert result["regeneration_participants"] == {"breakfast": ["m-1"]}
    assert result["meals"][0]["purchase_ready"] is False
    assert state["archive_resolve_in_session"] == [False]


@pytest.mark.asyncio
async def test_read_current_plan_propagates_commerce_503_fail_closed(monkeypatch):
    day = date(2026, 12, 14)
    preview_snapshot = {
        "catalog_chain_version": REFERENCE_CATALOG_CHAIN_VERSION,
        "plan_date": day.isoformat(),
        "sources": {"family_id": "fam-1"},
        "members": [{"id": "m-1", "name": "本人"}],
        "food_restrictions": [],
        "product_matches": [{"product_id": "p-1", "ingredient_refs": ["鸡蛋"]}],
        "meals": [
            {
                "meal_type": "breakfast",
                "members": [{"id": "m-1", "name": "本人"}],
                "dishes": [{"name": "水煮蛋", "ingredients": ["鸡蛋"], "steps": ["煮熟"]}],
            }
        ],
    }
    row = SimpleNamespace(
        id="plan-1",
        version=3,
        family_id="fam-1",
        plan_date=day,
        meal_sources={"breakfast": {"kind": "reference", "id": "prev-1"}},
        archive_meals={},
        pending={},
    )
    preview = SimpleNamespace(
        id="prev-1",
        actor_uid="uid-1",
        selection={"family_id": "fam-1", "plan_date": day.isoformat()},
        snapshot=preview_snapshot,
    )

    class FakeSession:
        async def get(self, model, pk):
            return preview if pk == "prev-1" else None

    @asynccontextmanager
    async def fake_session_ctx():
        yield FakeSession()

    monkeypatch.setattr(daily_meal_plan_service.pg_manager, "get_async_session_context", fake_session_ctx)
    monkeypatch.setattr(daily_meal_plan_service, "current_row", AsyncMock(return_value=row))
    monkeypatch.setattr(
        daily_meal_plan_service,
        "read_published_reference_source",
        AsyncMock(return_value=(SimpleNamespace(uid="uid-1"), preview_snapshot)),
    )
    monkeypatch.setattr(daily_meal_plan_service, "pending_request", AsyncMock(return_value=None))
    monkeypatch.setattr("yuxi.services.meal_roster_service.current_roster", AsyncMock(return_value={}))
    monkeypatch.setattr(reference_meal_plan_service, "reference_meal_db_media", AsyncMock(side_effect=lambda _, m: m))
    monkeypatch.setattr(reference_meal_plan_service, "attach_reference_meal_images", AsyncMock(side_effect=lambda m: m))
    monkeypatch.setattr(
        reference_meal_plan_service,
        "current_reference_products",
        AsyncMock(side_effect=HealthVisionError("commerce_unavailable", "商城不可用", 503)),
    )

    with pytest.raises(HealthVisionError, match="commerce_unavailable"):
        await daily_meal_plan_service.read_current_plan("uid-1", "fam-1", day)


@pytest.mark.asyncio
async def test_meal_archive_reads_resolve_minio_images_after_session_closes(monkeypatch):
    state = {"in_session": False, "resolve_in_session": []}
    row = SimpleNamespace(
        id="plan-1",
        family_id="fam-1",
        plan_date=date(2026, 12, 14),
        version=1,
        archive_meals={"breakfast": {"meal_type": "breakfast", "dishes": []}},
        meal_sources={},
    )

    @asynccontextmanager
    async def fake_session_ctx():
        state["in_session"] = True
        try:
            yield SimpleNamespace()
        finally:
            state["in_session"] = False

    async def fake_resolve(plans, pending):
        state["resolve_in_session"].append(state["in_session"])
        return plans

    monkeypatch.setattr(meal_archive_service.pg_manager, "get_async_session_context", fake_session_ctx)
    monkeypatch.setattr(meal_archive_service, "archive_family_visible", AsyncMock(return_value=True))
    monkeypatch.setattr(meal_archive_service, "archive_rows", AsyncMock(return_value=[row]))
    monkeypatch.setattr(meal_archive_service, "archive_row", AsyncMock(return_value=row))
    monkeypatch.setattr(meal_archive_service, "resolve_archive_images", fake_resolve)

    listed = await meal_archive_service.list_meal_archive("uid-1", "fam-1")
    detail = await meal_archive_service.read_meal_archive("uid-1", "fam-1", date(2026, 12, 14))

    assert len(listed["plans"]) == 1
    assert detail["id"] == "plan-1"
    assert state["resolve_in_session"] == [False, False]


@pytest.mark.asyncio
async def test_commerce_catalog_warmup_skips_unconfigured_and_fails_safe(monkeypatch):
    daily_commerce_service.reset_catalog_cache()
    monkeypatch.delenv("HEALTH_COMMERCE_URL", raising=False)
    monkeypatch.delenv("HEALTH_COMMERCE_API_URL", raising=False)
    monkeypatch.delenv("HEALTH_COMMERCE_CLIENT_ID", raising=False)
    monkeypatch.delenv("HEALTH_COMMERCE_CLIENT_SECRET", raising=False)

    assert await daily_commerce_service.warm_catalog_snapshot() is None
    assert daily_commerce_service._catalog_snapshot is None

    monkeypatch.setenv("HEALTH_COMMERCE_URL", "http://127.0.0.1:8080")
    monkeypatch.setenv("HEALTH_COMMERCE_CLIENT_ID", "cid")
    monkeypatch.setenv("HEALTH_COMMERCE_CLIENT_SECRET", "sec")
    monkeypatch.setattr(
        daily_commerce_service,
        "commerce_request",
        AsyncMock(side_effect=HealthVisionError("commerce_unavailable", "down", 503)),
    )

    # 启动后台预热失败不得抛出异常，也不得写入伪造缓存。
    assert await daily_commerce_service.warm_catalog_snapshot_safe() is None
    assert daily_commerce_service._catalog_snapshot is None

    # 同事件循环内复用共享 httpx.AsyncClient，关闭后清理引用。
    first_client = daily_commerce_service._get_commerce_client()
    second_client = daily_commerce_service._get_commerce_client()
    assert first_client is second_client
    await daily_commerce_service.close_commerce_client()
    assert first_client.is_closed
    assert daily_commerce_service._commerce_client is None
    daily_commerce_service.reset_catalog_cache()
