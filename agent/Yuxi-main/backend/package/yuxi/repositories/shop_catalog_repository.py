"""只读查询商城 PostgreSQL 中当前可见的商品候选。"""

import os
import re
import time

import asyncpg

from yuxi.services.health_vision_types import HealthVisionError


SEARCH_SQL = r"""
SELECT s.id AS sku_id
FROM fa_shop_goods_sku AS s
JOIN fa_shop_goods AS g ON g.id = s.goods_id
WHERE g.agent_visible = 1 AND g.catalog_status = 'published'
  AND g.status = 'normal' AND g.deletetime IS NULL
  AND g.business_category_code = ANY($5::text[])
  AND s.stocks - s.reserved_stock - s.safety_stock > 0
  AND ($1 = ''
    OR regexp_replace(g.title, '[[:space:]]+', '', 'g') ILIKE $2 ESCAPE E'\\'
    OR regexp_replace(s.sku_id, '[[:space:]]+', '', 'g') ILIKE $2 ESCAPE E'\\'
    OR regexp_replace(s.sku_code, '[[:space:]]+', '', 'g') ILIKE $2 ESCAPE E'\\'
    OR regexp_replace(g.business_category_code, '[[:space:]]+', '', 'g') ILIKE $2 ESCAPE E'\\'
    OR EXISTS (
      SELECT 1 FROM fa_shop_category AS c
      WHERE c.business_category_code = g.business_category_code
        AND c.status = 'normal' AND c.agent_visible = 1
        AND regexp_replace(c.name, '[[:space:]]+', '', 'g') ILIKE $2 ESCAPE E'\\')
    OR EXISTS (
      SELECT 1 FROM fa_shop_ingredient_sku_map AS m
      JOIN fa_shop_ingredient AS i ON i.id = m.ingredient_id
      LEFT JOIN fa_shop_ingredient_alias AS a
        ON a.ingredient_id = i.id AND a.status = 'normal'
      WHERE m.sku_id = s.id AND m.goods_id = g.id
        AND m.status = 'normal' AND m.review_status = 'approved'
        AND m.valid_from <= $4 AND (m.valid_to = 0 OR m.valid_to > $4)
        AND i.status = 'normal' AND i.deletetime IS NULL
        AND (regexp_replace(i.name, '[[:space:]]+', '', 'g') ILIKE $2 ESCAPE E'\\'
          OR regexp_replace(i.ingredient_code, '[[:space:]]+', '', 'g') ILIKE $2 ESCAPE E'\\'
          OR regexp_replace(a.alias, '[[:space:]]+', '', 'g') ILIKE $2 ESCAPE E'\\')
    ))
ORDER BY s.id
LIMIT 4 OFFSET $3
"""


async def search_shop_catalog(query: str, offset: int, category_codes: list[str]) -> dict:
    """以只读事务读取有限候选和目录版本，不向模型暴露数据库连接。"""
    dsn = os.environ.get("HEALTH_COMMERCE_SEARCH_DSN", "")
    if not dsn:
        raise HealthVisionError("commerce_not_configured", "商城商品搜索尚未配置", 503)
    normalized_query = re.sub(r"\s+", "", query).casefold()
    pattern = "%" + normalized_query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    connection = None
    try:
        connection = await asyncpg.connect(dsn=dsn, timeout=3, command_timeout=5)
        async with connection.transaction(isolation="repeatable_read", readonly=True):
            rows = await connection.fetch(
                SEARCH_SQL, normalized_query, pattern, offset, int(time.time()), category_codes
            )
            version = await connection.fetchval(
                "SELECT catalog_version FROM fa_shop_catalog_version ORDER BY id DESC LIMIT 1"
            )
    except (asyncpg.PostgresError, OSError, TimeoutError, ValueError):
        raise HealthVisionError("commerce_unavailable", "商城商品搜索暂时不可用", 503) from None
    finally:
        if connection is not None:
            await connection.close()
    items = [dict(row) for row in rows[:3]]
    return {
        "items": items,
        "version": version or "catalog_0",
        "next_offset": offset + 3 if len(rows) > 3 else None,
    }


async def lookup_restriction_codes(names: list[str]) -> dict[str, str | None]:
    """兼容只需要编码的咨询商品查询。"""
    matches = await lookup_restriction_ingredients(names)
    return {name: item["code"] if item else None for name, item in matches.items()}


async def lookup_restriction_ingredients(
    names: list[str], *, include_aliases=False, category_keywords: list[str] | None = None
) -> dict[str, dict | None]:
    """按商城上层分类与下层食材名/有效别名解析限制；include_aliases 时合并多编码。"""
    normalized_names = sorted({re.sub(r"\s+", "", n).casefold() for n in (names or []) if n and n.strip()})
    normalized_cats = sorted({re.sub(r"\s+", "", c).casefold() for c in (category_keywords or []) if c and c.strip()})
    if not normalized_names and not normalized_cats:
        return {}
    dsn = os.environ.get("HEALTH_COMMERCE_SEARCH_DSN", "")
    if not dsn:
        raise HealthVisionError("commerce_not_configured", "商城商品搜索尚未配置", 503)
    connection = None
    rows = []
    cat_rows = []
    try:
        connection = await asyncpg.connect(dsn=dsn, timeout=3, command_timeout=5)
        transaction = (
            connection.transaction(isolation="repeatable_read", readonly=True)
            if include_aliases or normalized_cats
            else connection.transaction(readonly=True)
        )
        async with transaction:
            if normalized_names:
                rows = await connection.fetch(
                    """
                    SELECT lower(regexp_replace(term, '[[:space:]]+', '', 'g')) AS name, ingredient_code
                    FROM (
                        SELECT i.name AS term, i.ingredient_code
                        FROM fa_shop_ingredient AS i
                        WHERE i.status = 'normal' AND i.deletetime IS NULL
                        UNION ALL
                        SELECT a.alias AS term, i.ingredient_code
                        FROM fa_shop_ingredient_alias AS a
                        JOIN fa_shop_ingredient AS i ON i.id = a.ingredient_id
                        WHERE a.status = 'normal' AND i.status = 'normal' AND i.deletetime IS NULL
                    ) AS terms
                    WHERE lower(regexp_replace(term, '[[:space:]]+', '', 'g')) = ANY($1::text[])
                    """,
                    normalized_names,
                )
            if normalized_cats:
                cat_rows = await connection.fetch(
                    """
                    SELECT kw AS category_keyword, i.ingredient_code
                    FROM unnest($1::text[]) AS kw
                    JOIN fa_shop_ingredient AS i
                      ON i.status = 'normal' AND i.deletetime IS NULL
                     AND (
                       lower(regexp_replace(i.category_code, '[[:space:]]+', '', 'g')) = kw
                       OR EXISTS (
                         SELECT 1 FROM fa_shop_category AS c
                         WHERE c.status = 'normal'
                           AND (
                             lower(regexp_replace(c.name, '[[:space:]]+', '', 'g')) = kw
                             OR lower(regexp_replace(c.diyname, '[[:space:]]+', '', 'g')) = kw
                             OR lower(regexp_replace(c.business_category_code, '[[:space:]]+', '', 'g')) = kw
                           )
                           AND (
                             (c.business_category_code <> '' AND i.category_code = c.business_category_code)
                             OR (c.diyname <> '' AND i.category_code = c.diyname)
                             OR EXISTS (
                               SELECT 1 FROM fa_shop_goods AS g
                               JOIN fa_shop_ingredient_sku_map AS m ON m.goods_id = g.id AND m.ingredient_id = i.id
                               WHERE g.deletetime IS NULL AND g.status = 'normal'
                                 AND m.status = 'normal' AND m.review_status = 'approved'
                                 AND (
                                   g.category_id = c.id
                                   OR (
                                     c.business_category_code <> ''
                                     AND g.business_category_code = c.business_category_code
                                   )
                                 )
                             )
                           )
                       )
                     )
                    """,
                    normalized_cats,
                )
            aliases = {}
            all_codes = sorted({row["ingredient_code"] for row in rows} | {row["ingredient_code"] for row in cat_rows})
            if include_aliases and all_codes:
                aliases = dict(
                    (
                        row["ingredient_code"],
                        row["terms"],
                    )
                    for row in await connection.fetch(
                        """
                        SELECT i.ingredient_code, ARRAY[i.name] || COALESCE(
                            array_agg(a.alias ORDER BY a.alias) FILTER (WHERE a.alias IS NOT NULL), ARRAY[]::varchar[]
                        ) AS terms
                        FROM fa_shop_ingredient AS i
                        LEFT JOIN fa_shop_ingredient_alias AS a ON i.id = a.ingredient_id AND a.status = 'normal'
                        WHERE i.ingredient_code = ANY($1::text[]) AND i.status = 'normal' AND i.deletetime IS NULL
                        GROUP BY i.id
                        """,
                        all_codes,
                    )
                )
    except (asyncpg.PostgresError, OSError, TimeoutError, ValueError):
        raise HealthVisionError("commerce_unavailable", "商城食材限制暂时无法核对", 503) from None
    finally:
        if connection is not None:
            await connection.close()
    codes: dict[str, dict | None] = {}
    for row in rows:
        name, code = row["name"], row["ingredient_code"]
        if not include_aliases:
            if name not in codes:
                codes[name] = {"code": code, "aliases": []}
            elif codes[name] is not None and codes[name]["code"] != code:
                codes[name] = None
        else:
            entry = codes.setdefault(name, {"code": code, "codes": [], "aliases": []})
            if entry is not None:
                merged_codes = sorted(set(entry["codes"]) | {code})
                merged_aliases = sorted(set(entry["aliases"]) | set(aliases.get(code, [])))
                entry.update(code=merged_codes[0], codes=merged_codes, aliases=merged_aliases)
    cat_grouped: dict[str, set[str]] = {}
    for row in cat_rows:
        cat_grouped.setdefault(row["category_keyword"], set()).add(row["ingredient_code"])
    for kw, kw_codes in sorted(cat_grouped.items()):
        sorted_codes = sorted(kw_codes)
        merged_aliases = sorted({term for c in sorted_codes for term in aliases.get(c, [])})
        codes[f"category:{kw}"] = {"code": sorted_codes[0], "codes": sorted_codes, "aliases": merged_aliases}
    return codes
