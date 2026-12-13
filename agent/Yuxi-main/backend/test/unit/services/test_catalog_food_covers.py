"""独立成品封面只改变展示，不能更改菜谱来源和历史快照。"""

import copy
import hashlib
import io
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from yuxi.services import reference_catalog_recipe as catalog
from yuxi.services import meal_archive_service as archive
from yuxi.services import daily_meal_plan_service as daily
from yuxi.services.health_vision_types import HealthVisionError


def card_dish():
    """构造已知公开菜谱身份，不包含用户数据。"""
    return {
        "recipe_id": "tu-dou-dun-pai-gu",
        "file_id": "pg:tu-dou-dun-pai-gu",
        "name": "土豆炖排骨",
        "ingredients": ["排骨750克", "土豆300克"],
        "steps": ["炖熟"],
        "image_url": (
            "/minio/public/reference-recipes/catalog/"
            "939364214300049eed8d22878ca425644df5b7afba49faba02e5da4cc14fea6c.jpg"
        ),
        "image_source": {"image_role": "reference", "label": "AI 参考图（同名菜，非实拍）"},
    }


def test_all_reviewed_covers_are_separate_valid_food_assets():
    covers = catalog.reviewed_catalog_covers()
    assert len(covers) == 75
    assert (
        covers["tu-dou-dun-pai-gu"]["source_sha256"]
        == "939364214300049eed8d22878ca425644df5b7afba49faba02e5da4cc14fea6c"
    )
    for revision in covers.values():
        data = (Path(catalog.__file__).parent / "data/catalog-food-covers" / (revision["sha256"] + ".jpg")).read_bytes()
        assert hashlib.sha256(data).hexdigest() == revision["sha256"] != revision["source_sha256"]
        assert catalog.catalog_image_mime(data) == "image/jpeg"
        with Image.open(io.BytesIO(data)) as image:
            image.load()
            assert min(image.size) >= 400 and max(image.size) <= 960


def test_display_changes_only_exact_cover_url_and_preserves_ai_label():
    old = card_dish()
    before = copy.deepcopy(old)
    result = catalog.catalog_cover_display(old)
    assert old == before and result != old
    assert {k: v for k, v in result.items() if k != "image_url"} == {k: v for k, v in old.items() if k != "image_url"}
    assert catalog.catalog_cover_display(result) == result


@pytest.mark.parametrize(
    "change",
    [
        {"recipe_id": "different-id"},
        {"file_id": "pg:different-id"},
        {"recipe_id": None, "file_id": "different-id"},
        {"image_url": "/minio/public/reference-recipes/catalog/" + "a" * 64 + ".jpg"},
        {"image_url": "https://untrusted.example/card.jpg"},
        {"image_url": ""},
    ],
)
def test_wrong_identity_or_other_image_is_not_replaced(change):
    dish = {**card_dish(), **change}
    assert catalog.catalog_cover_display(dish) == dish


def test_legacy_archive_uses_exact_pg_file_id_without_recipe_id():
    dish = card_dish()
    dish.pop("recipe_id")
    assert catalog.catalog_cover_display(dish)["image_url"] != dish["image_url"]


def test_cover_revision_does_not_change_recipe_document_fingerprint(monkeypatch):
    row = dict(
        id="tu-dou-dun-pai-gu",
        name="土豆炖排骨",
        ingredients=["排骨750克", "土豆300克"],
        ingredient_lines=["排骨750克", "土豆300克"],
        steps=["炖熟"],
        image_mime="image/jpeg",
        image_label="AI 参考图（同名菜，非实拍）",
        image_sha256="939364214300049eed8d22878ca425644df5b7afba49faba02e5da4cc14fea6c",
    )
    original = copy.deepcopy(row)
    current = catalog._catalog_document(row)
    monkeypatch.setattr(catalog, "reviewed_catalog_covers", lambda: {})
    assert current == catalog._catalog_document(row)
    assert row == original


@pytest.mark.asyncio
async def test_new_save_publishes_checked_crop_and_preserves_original_document(monkeypatch):
    source = b"\xff\xd8\xffsynthetic-original-card"
    source_sha = hashlib.sha256(source).hexdigest()
    revision = catalog.reviewed_catalog_covers()["tu-dou-dun-pai-gu"]
    monkeypatch.setattr(
        catalog, "reviewed_catalog_covers", lambda: {"tu-dou-dun-pai-gu": {**revision, "source_sha256": source_sha}}
    )
    monkeypatch.setattr(
        catalog, "catalog_recipe_row", AsyncMock(return_value={"image_bytes": source, "image_mime": "image/jpeg"})
    )
    storage = SimpleNamespace(aupload_file=AsyncMock())
    monkeypatch.setattr("yuxi.storage.minio.get_minio_client", lambda: storage)
    document = {
        "recipe_id": "tu-dou-dun-pai-gu",
        "file_hash": "immutable-source",
        "catalog_cover": {"sha256": source_sha, "label": "AI 参考图（同名菜，非实拍）"},
    }
    before = copy.deepcopy(document)
    result = await catalog.freeze_catalog_cover(None, document)
    assert result["image_url"].endswith(revision["sha256"] + ".jpg")
    uploaded = storage.aupload_file.await_args.args
    assert uploaded[0] == "public" and hashlib.sha256(uploaded[2]).hexdigest() == revision["sha256"]
    assert result["image_source"]["label"] == document["catalog_cover"]["label"]
    assert document == before


@pytest.mark.asyncio
async def test_corrupt_original_is_rejected_before_upload(monkeypatch):
    monkeypatch.setattr(
        catalog, "catalog_recipe_row", AsyncMock(return_value={"image_bytes": b"broken", "image_mime": "image/jpeg"})
    )
    with pytest.raises(HealthVisionError, match="不一致"):
        await catalog.freeze_catalog_cover(
            None, {"recipe_id": "tu-dou-dun-pai-gu", "catalog_cover": {"sha256": "a" * 64, "label": "AI"}}
        )


@pytest.mark.asyncio
async def test_corrupt_cropped_bytes_are_rejected_before_upload(monkeypatch):
    source = b"\xff\xd8\xffsynthetic-source-card"
    source_sha = hashlib.sha256(source).hexdigest()
    revision = catalog.reviewed_catalog_covers()["tu-dou-dun-pai-gu"]
    monkeypatch.setattr(
        catalog,
        "reviewed_catalog_covers",
        lambda: {"tu-dou-dun-pai-gu": {**revision, "source_sha256": source_sha}},
    )
    monkeypatch.setattr(
        catalog, "catalog_recipe_row", AsyncMock(return_value={"image_bytes": source, "image_mime": "image/jpeg"})
    )
    original_read = Path.read_bytes
    monkeypatch.setattr(
        Path,
        "read_bytes",
        lambda path: b"\xff\xd8\xffcorrupt-crop" if path.name == revision["sha256"] + ".jpg" else original_read(path),
    )
    storage = SimpleNamespace(aupload_file=AsyncMock())
    monkeypatch.setattr("yuxi.storage.minio.get_minio_client", lambda: storage)
    with pytest.raises(HealthVisionError, match="审核成品封面校验失败"):
        await catalog.freeze_catalog_cover(
            None, {"recipe_id": "tu-dou-dun-pai-gu", "catalog_cover": {"sha256": source_sha, "label": "AI"}}
        )
    storage.aupload_file.assert_not_awaited()


def test_daily_projection_revises_frozen_dish_without_mutating_saved_source():
    dish = card_dish()
    plan = {
        "meals": [
            {
                "meal_type": "lunch",
                "source": {"kind": "selection", "id": "synthetic", "version": 1},
                "meal": {"dishes": [dish]},
            }
        ]
    }
    before = copy.deepcopy(plan)
    result = daily.daily_plan_response(plan)
    assert result["meals"][0]["meal"]["dishes"][0]["image_url"] != dish["image_url"]
    assert plan == before


@pytest.mark.asyncio
async def test_archive_projection_updates_legacy_url_without_writing_snapshot(monkeypatch):
    dish = card_dish()
    dish.pop("recipe_id")
    dish["recipe_image_key"] = "recipe-illustrations/gpt-v1/" + "a" * 64 + ".webp"
    row = SimpleNamespace(
        id="synthetic",
        family_id="synthetic",
        plan_date=date(2026, 12, 2),
        version=1,
        meal_sources={},
        archive_meals={"lunch": {"meal_type": "lunch", "dishes": [dish]}},
    )
    before = copy.deepcopy(row.archive_meals)
    monkeypatch.setattr(archive, "stored_recipe_image", AsyncMock(return_value={}))
    result = await archive.archive_with_images(None, [row])
    assert result[0]["meals"][0]["dishes"][0]["image_url"] != dish["image_url"]
    assert row.archive_meals == before


@pytest.mark.asyncio
async def test_historical_chat_plan_revises_cover_without_live_reads(monkeypatch):
    from yuxi.services import reference_meal_plan_service as reference

    plan = {"meals": [{"meal_type": "lunch", "dishes": [card_dish()]}]}
    before = copy.deepcopy(plan)
    read = AsyncMock(side_effect=AssertionError("历史封面展示不能回源或查询商品"))
    monkeypatch.setattr(reference, "reference_meal_media", read)
    monkeypatch.setattr(reference, "current_reference_products", read)
    result = await reference.reference_plan_display(None, plan, history_view=True)
    assert result["meals"][0]["dishes"][0]["image_url"] != plan["meals"][0]["dishes"][0]["image_url"]
    assert result["history_read_only"] is True and result["purchase_ready"] is False
    assert plan == before
    read.assert_not_awaited()
