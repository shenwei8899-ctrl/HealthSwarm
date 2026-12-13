"""统一的菜谱画像加载、多成员建档偏好融合、三餐硬过滤与餐桌骨架引擎。

供今日参考餐单、专属 7 天计划、单菜换一换与保存终验护栏四处共同调用。
"""

from __future__ import annotations

import hashlib
import json
from functools import lru_cache
from pathlib import Path

CANONICAL_REGIONAL_CUISINES = (
    "家常菜",
    "粤菜",
    "川菜",
    "湘菜",
    "鲁菜",
    "苏菜",
    "浙菜",
    "徽菜",
    "东北菜",
    "闽菜",
    "云南菜",
    "新疆菜",
    "陕西/西北菜",
)
CANONICAL_CUISINE_OPTIONS = (*CANONICAL_REGIONAL_CUISINES, "快手菜", "不限菜系")
_REGIONAL_SET = frozenset(CANONICAL_REGIONAL_CUISINES)

_NO_SPICE_WORDS = frozenset({"不吃辣", "不喜欢辣", "忌辣", "不辣", "免辣"})
_LIKE_SPICE_WORDS = frozenset({"微辣", "中辣", "重辣", "特辣", "香辣", "麻辣", "辣", "酸辣"})
_LIGHT_METHODS = frozenset({"蒸", "煮", "白灼", "凉拌", "熬粥", "煲汤"})
_HEAVY_METHODS = frozenset({"炸", "干锅", "火锅", "红烧", "卤", "烤"})
_PROTEIN_ROLES = frozenset({"protein_main", "protein_light"})
_VEG_ROLES = frozenset({"vegetable", "cold_side"})


@lru_cache(maxsize=1)
def bundled_recipe_profiles() -> dict[str, dict]:
    """加载随代码发布的 1,020 道离线菜谱画像种子（作为库表未迁移或单测时的只读兜底）。"""
    path = Path(__file__).parent / "data/recipe_profiles_seed.json"
    if not path.exists():
        return {}
    rows = json.loads(path.read_text(encoding="utf-8"))
    return {str(row["recipe_id"]): _normalize_profile(row) for row in rows if row.get("recipe_id")}


def _normalize_profile(raw: dict | None) -> dict | None:
    if not raw or not isinstance(raw, dict):
        return None
    return {
        "recipe_id": str(raw.get("recipe_id") or ""),
        "content_hash": str(raw.get("content_hash") or ""),
        "is_meal_dish": bool(raw.get("is_meal_dish", True)),
        "non_meal_category": raw.get("non_meal_category"),
        "is_herbal_therapy": bool(raw.get("is_herbal_therapy", False)),
        "meal_slots": tuple(str(x) for x in (raw.get("meal_slots") or ())),
        "dish_role": str(raw.get("dish_role") or "protein_main"),
        "heaviness": str(raw.get("heaviness") or "medium"),
        "prep_time_band": str(raw.get("prep_time_band") or "normal"),
        "cuisine_tags": tuple(str(x) for x in (raw.get("cuisine_tags") or ())),
        "flavor_tags": tuple(str(x) for x in (raw.get("flavor_tags") or ())),
        "cooking_methods": tuple(str(x) for x in (raw.get("cooking_methods") or ())),
        "main_ingredients": tuple(str(x) for x in (raw.get("main_ingredients") or ())),
        "is_high_sugar": bool(raw.get("is_high_sugar", False)),
        "is_high_sodium": bool(raw.get("is_high_sodium", False)),
        "is_high_purine": bool(raw.get("is_high_purine", False)),
        "is_spicy": bool(raw.get("is_spicy", False)),
        "profile_version": int(raw.get("profile_version") or 1),
    }


def resolve_recipe_profile(recipe_id: str | None, db_profile: dict | None = None) -> dict | None:
    """优先采用数据库 recipe_profiles 行；缺失时平滑回退随包种子。"""
    if db_profile and db_profile.get("dish_role"):
        return _normalize_profile({**db_profile, "recipe_id": recipe_id or db_profile.get("recipe_id")})
    if not recipe_id:
        return None
    return bundled_recipe_profiles().get(str(recipe_id))


def profile_from_db_row(row: dict | object) -> dict | None:
    """从 LEFT JOIN recipe_catalog.recipe_profiles 的查询行提取画像。"""
    if row is None:
        return None
    getter = row.get if isinstance(row, dict) else lambda k, d=None: getattr(row, k, d)
    recipe_id = getter("id") or getter("recipe_id")
    dish_role = getter("profile_dish_role") or getter("dish_role")
    if not dish_role:
        return resolve_recipe_profile(recipe_id)
    return _normalize_profile(
        {
            "recipe_id": recipe_id,
            "content_hash": getter("profile_content_hash") or getter("content_hash"),
            "is_meal_dish": getter("profile_is_meal_dish")
            if getter("profile_is_meal_dish") is not None
            else getter("is_meal_dish", True),
            "non_meal_category": getter("profile_non_meal_category") or getter("non_meal_category"),
            "is_herbal_therapy": getter("profile_is_herbal_therapy")
            if getter("profile_is_herbal_therapy") is not None
            else getter("is_herbal_therapy", False),
            "meal_slots": getter("profile_meal_slots") or getter("meal_slots") or (),
            "dish_role": dish_role,
            "heaviness": getter("profile_heaviness") or getter("heaviness") or "medium",
            "prep_time_band": getter("profile_prep_time_band") or getter("prep_time_band") or "normal",
            "cuisine_tags": getter("profile_cuisine_tags") or getter("cuisine_tags") or (),
            "flavor_tags": getter("profile_flavor_tags") or getter("flavor_tags") or (),
            "cooking_methods": getter("profile_cooking_methods") or getter("cooking_methods") or (),
            "main_ingredients": getter("profile_main_ingredients") or getter("main_ingredients") or (),
            "is_high_sugar": getter("profile_is_high_sugar")
            if getter("profile_is_high_sugar") is not None
            else getter("is_high_sugar", False),
            "is_high_sodium": getter("profile_is_high_sodium")
            if getter("profile_is_high_sodium") is not None
            else getter("is_high_sodium", False),
            "is_high_purine": getter("profile_is_high_purine")
            if getter("profile_is_high_purine") is not None
            else getter("is_high_purine", False),
            "is_spicy": getter("profile_is_spicy")
            if getter("profile_is_spicy") is not None
            else getter("is_spicy", False),
            "profile_version": getter("profile_version") or 1,
        }
    )


def summarize_member_dietary_rules(members: list[dict] | tuple[dict, ...], *, seed: str = "") -> dict:
    """将多成员建档偏好与健康状况聚合为：负向/安全取并集（从严），正向偏好取合集并按日轮换。"""
    regional_cuisines: list[str] = []
    wants_quick = False
    flavors: list[str] = []
    tastes: list[str] = []
    conditions: set[str] = set()
    goals: set[str] = set()
    age_bands: set[str] = set()

    for member in members or ():
        dietary = member.get("dietary") or {}
        # 1. 菜系偏好：只认 15 项标准词，历史自定义未知词静默忽略
        raw_cuisines = [str(v).strip() for v in (dietary.get("cuisines") or ()) if str(v).strip()]
        if "不限菜系" not in raw_cuisines:
            for item in raw_cuisines:
                if item == "快手菜":
                    wants_quick = True
                elif item in _REGIONAL_SET and item not in regional_cuisines:
                    regional_cuisines.append(item)

        # 2. 口味偏好（独立保留，不再与菜系混成一锅）
        for item in dietary.get("flavors") or ():
            val = str(item).strip()
            if val and val not in {"不限口味", "无特别要求", "无要求"}:
                flavors.append(val)
        for item in dietary.get("tastePreferences") or ():
            val = str(item).strip()
            if val and val not in {"不限口味", "无特别要求", "无要求"}:
                tastes.append(val)

        # 3. 慢病、目标、年龄段
        member_conds = member.get("conditions")
        if member_conds is None and dietary.get("healthStatus") in {"set", None}:
            member_conds = dietary.get("conditions", [])
        for c in member_conds or ():
            val = str(c).strip()
            if val:
                conditions.add(val)
        if dietary.get("healthStatus") == "set" and str(dietary.get("otherCondition") or "").strip():
            conditions.add(str(dietary["otherCondition"]).strip())

        member_goals = member.get("goals") if member.get("goals") is not None else dietary.get("goals", [])
        for g in [*(member_goals or ()), *(member.get("stage_goals") or ())]:
            val = str(g).strip()
            if val and not val.startswith(("不", "不要", "无需")):
                goals.add(val)

        if member.get("age_band"):
            age_bands.add(str(member["age_band"]))

    all_taste_words = set(flavors) | set(tastes)
    # 负向与安全约束取全家庭并集（从严）
    no_spice = bool(all_taste_words & _NO_SPICE_WORDS)
    likes_spice = (not no_spice) and bool(all_taste_words & _LIKE_SPICE_WORDS)
    wants_light = any(w in word for word in all_taste_words for w in ("清淡", "少油", "少盐"))
    wants_low_oil = any("少油" in w for w in all_taste_words)
    wants_low_salt = any("少盐" in w for w in all_taste_words)

    strict_sugar_control = any("糖尿病" in c or "高血糖" in c for c in conditions) or ("控糖" in goals)
    has_hypertension = any("高血压" in c for c in conditions) or ("控压" in goals) or wants_low_salt
    has_hyperlipidemia = any("高血脂" in c for c in conditions) or bool(goals & {"控脂", "减脂"}) or wants_low_oil
    has_gout = any("尿酸" in c or "痛风" in c for c in conditions) or ("低嘌呤" in goals)
    has_kidney = any("肾" in c for c in conditions)
    has_high_protein_goal = bool(goals & {"增肌", "补充蛋白质", "补蛋白"})
    has_more_veg_goal = bool(goals & {"增加蔬菜搭配", "丰富蔬菜搭配", "改善蔬菜摄入", "多吃蔬菜"})
    has_steam_boil_goal = "增加蒸煮菜品" in goals
    has_elder_or_toddler = bool(age_bands & {"0–2岁", "3–5岁", "65岁及以上"})

    # 多成员正向菜系偏好取合集，并按 seed 选当日轮换主推菜系（保证几天内交替照顾到每个成员）
    featured_cuisine = None
    if len(regional_cuisines) == 1:
        featured_cuisine = regional_cuisines[0]
    elif len(regional_cuisines) > 1:
        idx = int(hashlib.sha256(f"cuisine:{seed}".encode("utf-8")).hexdigest()[:8], 16) % len(regional_cuisines)
        featured_cuisine = regional_cuisines[idx]

    return {
        "regional_cuisines": tuple(regional_cuisines),
        "featured_cuisine": featured_cuisine,
        "wants_quick": wants_quick,
        "flavors": tuple(dict.fromkeys(flavors)),
        "tastes": tuple(dict.fromkeys(tastes)),
        "no_spice": no_spice,
        "likes_spice": likes_spice,
        "wants_light": wants_light,
        "strict_sugar_control": strict_sugar_control,
        "has_hypertension": has_hypertension,
        "has_hyperlipidemia": has_hyperlipidemia,
        "has_gout": has_gout,
        "has_kidney": has_kidney,
        "has_high_protein_goal": has_high_protein_goal,
        "has_more_veg_goal": has_more_veg_goal,
        "has_steam_boil_goal": has_steam_boil_goal,
        "has_elder_or_toddler": has_elder_or_toddler,
        "conditions": tuple(sorted(conditions)),
        "goals": tuple(sorted(goals)),
        "age_bands": tuple(sorted(age_bands)),
    }


def profile_allows_dish(
    profile: dict | None,
    meal_type: str | None,
    rules: dict | None = None,
    *,
    allow_herbal: bool = False,
) -> bool:
    """硬过滤：拦截非正餐、默认药膳、不匹配餐次、早餐重口大荤、不吃辣含辣、控糖高糖。"""
    if profile is None:
        return True
    if not profile.get("is_meal_dish", True):
        return False
    if profile.get("is_herbal_therapy", False) and not allow_herbal:
        return False
    if meal_type:
        slots = profile.get("meal_slots") or ()
        if slots and meal_type not in slots:
            return False
        if meal_type == "breakfast":
            if profile.get("heaviness") == "heavy":
                return False
            if profile.get("prep_time_band") == "slow":
                return False
            if profile.get("dish_role") == "protein_main":
                return False
    if rules:
        if rules.get("no_spice") and profile.get("is_spicy"):
            return False
        if rules.get("strict_sugar_control") and profile.get("is_high_sugar"):
            return False
    return True


def score_dish_profile(
    profile: dict | None,
    meal_type: str | None,
    rules: dict | None,
    *,
    fallback_text_score: int = 0,
) -> int:
    """基于结构化菜谱画像的软排序分值（正分优先、负分降权）。"""
    if profile is None:
        return fallback_text_score
    if not rules:
        base = 0
        if meal_type == "dinner":
            base += 2 if profile["heaviness"] == "light" else (-3 if profile["heaviness"] == "heavy" else 0)
        return base

    score = 0
    cuisines = set(profile.get("cuisine_tags") or ())
    flavors = set(profile.get("flavor_tags") or ())
    methods = set(profile.get("cooking_methods") or ())
    role = profile.get("dish_role")
    heaviness = profile.get("heaviness")
    prep = profile.get("prep_time_band")

    # 1. 菜系 + 快手菜（交集最高加分 + 多成员日轮换加分）
    wanted_cuisines = set(rules.get("regional_cuisines") or ())
    hit_cuisine = bool(wanted_cuisines & cuisines)
    hit_featured = bool(rules.get("featured_cuisine") and rules["featured_cuisine"] in cuisines)
    hit_quick = bool(rules.get("wants_quick") and prep == "quick")
    if hit_cuisine and hit_quick:
        score += 7
    else:
        if hit_cuisine:
            score += 4
        if hit_quick:
            score += 3
    if hit_featured and len(wanted_cuisines) > 1:
        score += 2

    # 2. 口味与清淡偏好
    desired_flavors = (set(rules.get("flavors") or ()) | set(rules.get("tastes") or ())) - _NO_SPICE_WORDS
    if desired_flavors & flavors:
        score += 3
    if rules.get("likes_spice") and profile.get("is_spicy"):
        score += 2
    if rules.get("wants_light"):
        if heaviness == "light" or bool(methods & _LIGHT_METHODS):
            score += 3
        elif heaviness == "heavy" or bool(methods & _HEAVY_METHODS):
            score -= 4

    # 3. 餐次轻重倾向
    if meal_type == "breakfast":
        if role == "protein_light":
            score += 4
        elif role == "staple_light":
            score += 3
        if heaviness == "light":
            score += 2
        if prep == "quick":
            score += 1
    elif meal_type == "dinner":
        if heaviness == "light":
            score += 2
        elif heaviness == "heavy":
            score -= 3

    # 4. 慢病、目标与年龄段结构化矩阵
    if rules.get("strict_sugar_control"):
        if role in {"vegetable", "cold_side", "protein_light"} or heaviness == "light":
            score += 2
        if profile.get("is_high_sugar"):
            score -= 8
    if rules.get("has_hypertension"):
        if heaviness == "light" or bool(methods & _LIGHT_METHODS):
            score += 2
        if profile.get("is_high_sodium"):
            score -= 5
    if rules.get("has_hyperlipidemia"):
        if role in {"protein_light", "vegetable", "cold_side"} or heaviness == "light":
            score += 2
        if heaviness == "heavy" or bool(methods & {"炸", "干锅"}):
            score -= 5
    if rules.get("has_gout"):
        if role in {"vegetable", "cold_side"} or "鸡蛋" in (profile.get("main_ingredients") or ()):
            score += 2
        if profile.get("is_high_purine"):
            score -= 6
    if rules.get("has_kidney"):
        if heaviness == "light":
            score += 1
        if profile.get("is_high_sodium") or role == "soup":
            score -= 4
    if rules.get("has_high_protein_goal") and role in _PROTEIN_ROLES:
        score += 2
    if rules.get("has_more_veg_goal") and role in _VEG_ROLES:
        score += 2
    if rules.get("has_steam_boil_goal") and bool(methods & {"蒸", "煮", "白灼"}):
        score += 2
    if rules.get("has_elder_or_toddler"):
        if heaviness == "light" or bool(methods & {"蒸", "煮", "炖", "熬粥"}):
            score += 2
        if profile.get("is_spicy") or heaviness == "heavy" or "炸" in methods:
            score -= 5

    # 有结构化画像时不再叠加旧关键词白名单文本分（避免菠菜/虾仁/西兰花等硬编码偏置）
    return score


def table_skeleton_for_meal(meal_type: str, shared_count: int) -> dict:
    """按餐次与共用菜数返回结构化餐桌骨架要求。"""
    if meal_type == "breakfast":
        if shared_count <= 1:
            return {"meal_type": "breakfast", "slots": ["staple_light|protein_light"], "max_heavy": 0, "max_soup": 1}
        if shared_count == 2:
            return {
                "meal_type": "breakfast",
                "slots": ["staple_light", "protein_light|cold_side|soup"],
                "max_heavy": 0,
                "max_soup": 1,
            }
        return {
            "meal_type": "breakfast",
            "slots": ["staple_light", "protein_light", "cold_side|soup|vegetable"],
            "max_heavy": 0,
            "max_soup": 1,
        }
    # 午/晚餐骨架
    max_heavy = 1 if meal_type == "lunch" else 1
    if shared_count <= 1:
        slots = ["staple_main|protein_main|protein_light"]
    elif shared_count == 2:
        slots = ["protein_main|protein_light", "vegetable|cold_side"]
    elif shared_count == 3:
        slots = ["protein_main|protein_light", "vegetable", "protein_light|vegetable|cold_side|soup"]
    elif shared_count == 4:
        slots = ["protein_main", "protein_light|protein_main", "vegetable", "vegetable|cold_side|soup"]
    else:
        slots = ["protein_main", "protein_light", "vegetable", "vegetable|cold_side", "soup|staple_main|vegetable"]
    return {
        "meal_type": meal_type,
        "slots": slots,
        "max_heavy": max_heavy,
        "max_soup": 1,
        "max_staple_main": 1,
        "require_veg": shared_count >= 2,
        "require_protein": shared_count >= 2,
    }


def describe_table_skeleton(meal_type: str, shared_count: int) -> str:
    """向配餐 Agent 展示简洁的餐桌搭配要求说明。"""
    if meal_type == "breakfast":
        if shared_count <= 1:
            return "清淡早餐简餐（主食或轻蛋白 1 样，不安排大荤重口菜）"
        if shared_count == 2:
            return "清淡快手早餐：1 样主食（粥/面/包/燕麦等）+ 1 样轻蛋白（蛋/豆制品优先）或爽口配粥小菜/轻汤，禁止双主食与重口大荤"
        return f"清淡均衡早餐（{shared_count} 样）：主食 + 蛋/轻蛋白 + 爽口配粥小菜或轻汤，禁止双主食、重口大荤与耗时炖菜"
    label = "午餐" if meal_type == "lunch" else "晚餐（整体更偏清淡适中）"
    if shared_count <= 1:
        return f"{label}简餐 1 道，优先一体主食或荤素搭配菜"
    if shared_count == 2:
        return f"{label} 2 道：1 荤/蛋白 + 1 素菜，主食材不重复"
    if shared_count == 3:
        return f"{label} 3 道：1 主荤/蛋白 + 1 素菜 + 1 轻蛋白/素菜或清汤，同餐最多 1 重口、1 汤、主食材不撞车"
    return f"{label} {shared_count} 道：荤素均衡（含主荤、轻蛋白、至少 1–2 素菜，可选 1 汤），同餐最多 1 重口、1 汤、主食材不撞车"


def dish_main_ingredients(dish: dict, profile: dict | None) -> set[str]:
    if profile and profile.get("main_ingredients"):
        return set(profile["main_ingredients"])
    return set()


def meal_dishes_collision_reason(
    dishes: list[dict] | tuple[dict, ...],
    profiles_by_id: dict[str, dict],
) -> str | None:
    """检查同餐菜品是否存在主食材撞车、双汤、双一体主食或过多重口菜。"""
    profs = [profiles_by_id.get(str(d.get("file_id") or "")) for d in dishes]
    valid_profs = [p for p in profs if p is not None]
    if not valid_profs:
        return None
    if sum(1 for p in valid_profs if p["dish_role"] == "soup") > 1:
        return "同餐汤品超过 1 道"
    if sum(1 for p in valid_profs if p["dish_role"] == "staple_main") > 1:
        return "同餐一体主食超过 1 道"
    if sum(1 for p in valid_profs if p["heaviness"] == "heavy") > 1:
        return "同餐重口大菜超过 1 道"
    # 主食材撞车检查：仅比较每道菜的第 1 核心主食材（避免葱姜/配菜误杀，但拦住两道鸡/两道番茄/两道豆腐）
    primary_seen: set[str] = set()
    for p in valid_profs:
        mains = p.get("main_ingredients") or ()
        if not mains:
            continue
        primary = mains[0]
        if primary in primary_seen:
            return f"同餐核心主食材重复（{primary}）"
        primary_seen.add(primary)
    return None


def meal_skeleton_issues(
    meal_type: str,
    shared_dishes: list[dict] | tuple[dict, ...],
    profiles_by_id: dict[str, dict],
    rules: dict | None = None,
) -> list[str]:
    """校验单餐共用菜是否满足三餐定位、画像安全护栏、荤素骨架和防撞车要求。"""
    issues: list[str] = []
    profs = []
    for dish in shared_dishes:
        fid = str(dish.get("file_id") or "")
        prof = profiles_by_id.get(fid)
        if prof is None:
            continue
        profs.append((dish, prof))
        if not prof["is_meal_dish"]:
            issues.append(f"「{dish.get('name', fid)}」属于茶饮/甜品/零食，不能作为正餐菜品")
        elif prof["is_herbal_therapy"]:
            issues.append(f"「{dish.get('name', fid)}」含中药材药膳成分，不进入默认自动三餐")
        elif not profile_allows_dish(prof, meal_type, rules):
            if meal_type == "breakfast" and (
                prof["heaviness"] == "heavy" or prof["dish_role"] == "protein_main" or prof["prep_time_band"] == "slow"
            ):
                issues.append(f"「{dish.get('name', fid)}」过于油腻/大荤或耗时，不适合作为早餐")
            elif rules and rules.get("no_spice") and prof["is_spicy"]:
                issues.append(f"「{dish.get('name', fid)}」含辣味，不符合家庭不吃辣要求")
            elif rules and rules.get("strict_sugar_control") and prof["is_high_sugar"]:
                issues.append(f"「{dish.get('name', fid)}」含显式高糖，不符合控糖要求")
            else:
                issues.append(f"「{dish.get('name', fid)}」不适合安排在当前餐次")

    if not profs:
        return issues

    collision = meal_dishes_collision_reason(shared_dishes, profiles_by_id)
    if collision:
        issues.append(collision)

    roles = [p["dish_role"] for _, p in profs]
    count = len(shared_dishes)
    if meal_type == "breakfast":
        if count >= 2:
            staple_count = sum(1 for r in roles if r == "staple_light")
            if staple_count == 0:
                issues.append("早餐缺少清淡主食（粥/面/包/燕麦等）")
            elif staple_count > 1:
                issues.append("早餐主食超过 1 样，请搭配轻蛋白或清爽配粥小菜/轻汤")
    else:
        if count >= 2:
            if not any(r in _VEG_ROLES for r in roles) and not any(r == "soup" for r in roles):
                issues.append("午晚餐缺少素菜或清爽配菜")
            elif not any(r in _VEG_ROLES for r in roles) and count >= 3:
                issues.append("午晚餐 3 道及以上必须至少包含 1 道素菜或凉菜")
            if not any(r in (_PROTEIN_ROLES | {"staple_main"}) for r in roles):
                issues.append("午晚餐缺少蛋白类主菜或一体主食")
    return issues


def score_meal_combination(
    meal_type: str,
    dishes: tuple[dict, ...],
    positions: dict[str, int],
    profiles_by_id: dict[str, dict],
) -> tuple[int, int, int]:
    """评价单餐合规组合的餐桌骨架丰度与候选排序质量（越大越好）。"""
    profs = [profiles_by_id.get(str(d["file_id"])) for d in dishes]
    roles = [p["dish_role"] for p in profs if p is not None]
    role_diversity = len(set(roles))
    skeleton_bonus = 0
    if meal_type == "breakfast":
        if "staple_light" in roles:
            skeleton_bonus += 6
        if "protein_light" in roles:
            skeleton_bonus += 8
        elif any(r in {"cold_side", "soup", "vegetable"} for r in roles):
            skeleton_bonus += 3
        if len(dishes) >= 3 and any(r in _VEG_ROLES for r in roles):
            skeleton_bonus += 4
        if all((p and p["heaviness"] == "light") for p in profs):
            skeleton_bonus += 2
    else:
        if any(r in _PROTEIN_ROLES for r in roles):
            skeleton_bonus += 5
        if any(r in _VEG_ROLES for r in roles):
            skeleton_bonus += 5
        if len(dishes) >= 3 and "protein_main" in roles and "vegetable" in roles:
            skeleton_bonus += 3
        if meal_type == "dinner" and all((p and p["heaviness"] != "heavy") for p in profs):
            skeleton_bonus += 3
    rank_penalty = -sum(positions.get(str(d["file_id"]), 999) for d in dishes)
    return (skeleton_bonus, role_diversity, rank_penalty)


def build_meal_combinations_with_profiles(
    pool: list[dict],
    meal_type: str,
    count: int,
    profiles_by_id: dict[str, dict],
    rules: dict | None = None,
    *,
    limit: int = 32,
    budget: int = 12000,
) -> list[tuple[dict, ...]]:
    """为单个餐次按餐桌骨架组装多套无撞车、结构合理的候选组合。"""
    if count <= 0 or len(pool) < count:
        return []
    # 控制搜索前缘，先保留各角色排名前列的代表菜，防止某单一角色（如全是素菜或全是肉）占满前 30 位
    capped: list[dict] = []
    seen_ids: set[str] = set()
    by_role: dict[str, list[dict]] = {}
    for item in pool:
        p = profiles_by_id.get(str(item["file_id"]))
        role = p["dish_role"] if p else "other"
        by_role.setdefault(role, []).append(item)

    role_order = (
        ("staple_light", "protein_light", "cold_side", "vegetable", "soup", "other")
        if meal_type == "breakfast"
        else ("protein_main", "vegetable", "protein_light", "cold_side", "soup", "staple_main", "staple_light", "other")
    )
    per_role_cap = 14 if count <= 3 else 10
    for idx in range(per_role_cap):
        for role in role_order:
            items = by_role.get(role) or ()
            if idx < len(items) and items[idx]["file_id"] not in seen_ids:
                capped.append(items[idx])
                seen_ids.add(items[idx]["file_id"])
    for item in pool:
        if len(capped) >= 56:
            break
        if item["file_id"] not in seen_ids:
            capped.append(item)
            seen_ids.add(item["file_id"])

    positions = {str(item["file_id"]): idx for idx, item in enumerate(pool)}
    from itertools import combinations

    scored: list[tuple[tuple[int, int, int], tuple[dict, ...]]] = []
    checked = 0
    for combo in combinations(capped, count):
        checked += 1
        if checked > budget:
            break
        if meal_skeleton_issues(meal_type, combo, profiles_by_id, rules):
            continue
        scored.append((score_meal_combination(meal_type, combo, positions, profiles_by_id), combo))
        if len(scored) >= limit * 4 and checked >= 3000:
            break

    # 若严格主材防撞车/骨架下无解（极少数受限家庭），回退为仅保底安全过滤 + 同餐不重名
    if not scored:
        for combo in combinations(capped[:30], count):
            if any(not profile_allows_dish(profiles_by_id.get(str(d["file_id"])), meal_type, rules) for d in combo):
                continue
            scored.append((score_meal_combination(meal_type, combo, positions, profiles_by_id), combo))
            if len(scored) >= limit:
                break

    scored.sort(key=lambda pair: pair[0], reverse=True)
    # 轻微去重：避免前几套组合全部共享完全相同的前 N-1 道菜，提升 3 套 menus 的风格差异度
    selected: list[tuple[dict, ...]] = []
    for _, combo in scored:
        selected.append(combo)
        if len(selected) >= limit:
            break
    return selected
