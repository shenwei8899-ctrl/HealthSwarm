"""真实HTTP和PostgreSQL验证旧餐单封面修订不回写历史或扩大可见范围。"""

# ruff: noqa: F401,F811 -- 复用真实HTTP与隔离数据库fixture。
from copy import deepcopy
from datetime import date
from uuid import uuid4

import pytest
from sqlalchemy import select

from test.integration.services.test_reference_meal_plan_http import (
    family_profile_http,
    ensure_live_api_schema,
    cleanup_test_sandboxes,
    cleanup_test_knowledge_resources,
    isolate_delivery,
    setup_reference,
)
from yuxi.storage.postgres.models_health import HealthDailyMealPlan

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_old_catalog_cover_is_revised_in_today_list_and_archive_without_snapshot_write(
    family_profile_http,
    monkeypatch,
):
    """权限内的三种页面投影返回成品图，PG原始快照和版本仍保持不变。"""
    current = await setup_reference(family_profile_http, monkeypatch)
    client, sessions, users, _, _, choice = current
    day = date.fromisoformat(choice["plan_date"])
    prefix = f"/api/family/{choice['family_id']}/daily-meal-plans"
    source_url = (
        "/minio/public/reference-recipes/catalog/939364214300049eed8d22878ca425644df5b7afba49faba02e5da4cc14fea6c.jpg"
    )
    dish = {
        "file_id": "pg:tu-dou-dun-pai-gu",
        "name": "土豆炖排骨",
        "ingredients": ["排骨750克", "土豆300克"],
        "steps": ["炖熟"],
        "image_url": source_url,
        "image_source": {"label": "AI 参考图（同名菜，非实拍）"},
    }
    snapshot = {"lunch": {"meal_type": "lunch", "members": [], "dishes": [dish]}}
    identifier = str(uuid4())
    async with sessions.begin() as db:
        db.add(
            HealthDailyMealPlan(
                id=identifier,
                actor_uid="self",
                family_id=choice["family_id"],
                plan_date=day,
                is_shared=True,
                version=7,
                pending={},
                archive_meals=deepcopy(snapshot),
                meal_sources={
                    "lunch": {"kind": "selection", "dish_sources": [{"frozen": {"meal": snapshot["lunch"]}}]},
                    "_roster": {"lunch": {"status": "pending"}},
                },
            )
        )
    listing = await client.get(prefix, headers=users["self"])
    detail = await client.get(prefix + f"/{day}/archive", headers=users["self"])
    today = await client.get(prefix + f"/{day}", headers=users["self"])
    assert listing.status_code == detail.status_code == today.status_code == 200
    listed = listing.json()["plans"][0]["meals"][0]["dishes"][0]
    archived = detail.json()["meals"][0]["dishes"][0]
    current_dish = today.json()["meals"][0]["meal"]["dishes"][0]
    assert listed["image_url"] == archived["image_url"] == current_dish["image_url"] != source_url
    assert listed["image_source"] == archived["image_source"] == dish["image_source"]
    assert listed["ingredients"] == dish["ingredients"] and listed["steps"] == dish["steps"]
    async with sessions.begin() as db:
        row = await db.get(HealthDailyMealPlan, identifier)
        assert row.archive_meals == snapshot and row.version == 7
    assert (await client.get(prefix, headers=users["other"])).status_code == 404
    assert (await client.get(prefix + f"/{day}/archive", headers=users["other"])).status_code == 404
