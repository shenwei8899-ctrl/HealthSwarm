"""读取独立的 PostgreSQL 参考菜谱目录。"""

from sqlalchemy import select, text
from sqlalchemy.exc import ProgrammingError

from yuxi.services.health_vision_types import HealthVisionError
from yuxi.storage.postgres.models_health import FoodRecord, RecipeVersion

_CATALOG_ROWS_BASE = """
    SELECT r.id, r.name, r.ingredients, r.steps, r.image_mime, r.image_label, r.image_sha256,
           (SELECT array_agg(i.raw_text ORDER BY i.position)
            FROM recipe_catalog.reference_recipe_ingredient i WHERE i.recipe_id = r.id) AS ingredient_lines
    FROM recipe_catalog.recipes r
"""

_CATALOG_ROWS_WITH_PROFILES = """
    SELECT r.id, r.name, r.ingredients, r.steps, r.image_mime, r.image_label, r.image_sha256,
           (SELECT array_agg(i.raw_text ORDER BY i.position)
            FROM recipe_catalog.reference_recipe_ingredient i WHERE i.recipe_id = r.id) AS ingredient_lines,
           p.content_hash AS profile_content_hash,
           p.is_meal_dish AS profile_is_meal_dish,
           p.non_meal_category AS profile_non_meal_category,
           p.is_herbal_therapy AS profile_is_herbal_therapy,
           p.meal_slots AS profile_meal_slots,
           p.dish_role AS profile_dish_role,
           p.heaviness AS profile_heaviness,
           p.prep_time_band AS profile_prep_time_band,
           p.cuisine_tags AS profile_cuisine_tags,
           p.flavor_tags AS profile_flavor_tags,
           p.cooking_methods AS profile_cooking_methods,
           p.main_ingredients AS profile_main_ingredients,
           p.is_high_sugar AS profile_is_high_sugar,
           p.is_high_sodium AS profile_is_high_sodium,
           p.is_high_purine AS profile_is_high_purine,
           p.is_spicy AS profile_is_spicy,
           p.profile_version AS profile_version
    FROM recipe_catalog.recipes r
    LEFT JOIN recipe_catalog.recipe_profiles p ON p.recipe_id = r.id
"""

_CATALOG_ROWS = _CATALOG_ROWS_BASE


async def _catalog_query_with_profiles(session, suffix, params=None):
    """优先联合读取 recipe_profiles；若附表尚未迁移则平滑回退到基础查询。"""
    try:
        async with session.begin_nested():
            return (await _catalog_query(session, _CATALOG_ROWS_WITH_PROFILES + suffix, params)).mappings().all()
    except HealthVisionError as error:
        if error.code != "reference_catalog_unavailable":
            raise
        return (await _catalog_query(session, _CATALOG_ROWS_BASE + suffix, params)).mappings().all()


async def catalog_recipe_rows(session):
    """读取轻量菜谱事实及画像，不读取图片二进制。"""
    return await _catalog_query_with_profiles(session, " ORDER BY r.id")


async def catalog_recipe_rows_by_ids(session, recipe_ids):
    """按 ID 列表批量读取菜谱正文与画像，供专属计划浏览与校验复用。"""
    ids = sorted({str(rid) for rid in (recipe_ids or ()) if rid})
    if not ids:
        return []
    return await _catalog_query_with_profiles(session, " WHERE r.id = ANY(:recipe_ids) ORDER BY r.id", {"recipe_ids": ids})


async def catalog_recipe_fingerprint(session):
    """读取公共目录轻量指纹（不含图片字节），供单菜换一换缓存失效判断。"""
    try:
        async with session.begin_nested():
            rows = (
                await _catalog_query(
                    session,
                    """
                    SELECT r.id, r.image_sha256, r.imported_at, p.profile_version, p.updated_at
                    FROM recipe_catalog.recipes r
                    LEFT JOIN recipe_catalog.recipe_profiles p ON p.recipe_id = r.id
                    ORDER BY r.id
                    """,
                )
            ).all()
            return tuple((r[0], r[1], str(r[2]), r[3], str(r[4])) for r in rows)
    except HealthVisionError as error:
        if error.code != "reference_catalog_unavailable":
            raise
        rows = (
            await _catalog_query(
                session,
                "SELECT r.id, r.image_sha256, r.imported_at FROM recipe_catalog.recipes r ORDER BY r.id",
            )
        ).all()
        return tuple((r[0], r[1], str(r[2])) for r in rows)


async def catalog_recipe_row(session, recipe_id, *, include_image=False):
    """锁定当前正文或读取待冻结到公共图片存储的原图。"""
    if include_image:
        statement = "SELECT image_bytes, image_mime, image_sha256 FROM recipe_catalog.recipes WHERE id = :recipe_id FOR SHARE"
        return (await _catalog_query(session, statement, {"recipe_id": recipe_id})).mappings().one_or_none()
    rows = await _catalog_query_with_profiles(session, " WHERE r.id = :recipe_id FOR SHARE OF r", {"recipe_id": recipe_id})
    return rows[0] if rows else None


async def catalog_nutrition_recipe(session, recipe_id, file_hash):
    """只读取显式绑定当前参考目录版本的已发布配方。"""
    return await session.scalar(
        select(RecipeVersion).where(
            RecipeVersion.record_code == "reference:" + recipe_id,
            RecipeVersion.dataset_version == file_hash,
        )
    )


async def catalog_nutrition_foods(session, ids):
    """按配方中的实际食品版本编号读取营养，不按名称猜测。"""
    return {food.id: food for food in (await session.scalars(select(FoodRecord).where(FoodRecord.id.in_(ids)))).all()}


async def _catalog_query(session, statement, params=None):
    """单独报告目录未配置；其他数据库错误按原错误处理。"""
    try:
        return await session.execute(text(statement), params)
    except ProgrammingError as error:
        if getattr(error.orig, "sqlstate", None) in {"42P01", "3F000"}:
            raise HealthVisionError("reference_catalog_unavailable", "菜谱数据库尚未导入或配置", 503) from error
        raise
