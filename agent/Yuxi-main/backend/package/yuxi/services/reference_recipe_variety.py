"""家庭历史、人群慢病/目标软偏好和公共菜品曝光参与参考选菜，保存按放宽去重规则复验。"""

import re
import unicodedata
from collections import Counter
from datetime import date
from hashlib import sha256

from yuxi.services.health_vision_types import HealthVisionError
from yuxi.services.reference_meal_profile_engine import score_dish_profile, summarize_member_dietary_rules


BREAKFAST_WEEK_REPEAT_LIMIT = 3
MAIN_MEAL_WEEK_REPEAT_LIMIT = 2


def dish_keys(dish):
    """来源身份、原菜名和中文展示名同时识别重复，避免中英文来源同名菜跨日撞车。"""
    names = set()
    display_zh = dish.get("display_zh") if isinstance(dish.get("display_zh"), dict) else {}
    for candidate in (dish.get("name", ""), dish.get("display_name", ""), display_zh.get("name", "")):
        key = recipe_name_key(candidate)
        if key:
            names.add("name:" + key)
    file_id = (dish.get("source") or {}).get("file_id") or dish.get("file_id")
    return names | ({"file:" + str(file_id)} if file_id else set())


def recipe_name_key(name):
    """规范原始菜名，保留不同食材和做法的文字差异。"""
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", name or "").casefold())


def unique_reference_candidates(items, limit=24):
    """保留排名靠前的完整记录，去重后再限制可见数量。"""
    result, seen = [], set()
    for item in items:
        keys = dish_keys(item)
        if keys & seen:
            continue
        result.append(item)
        seen.update(keys)
        if len(result) == limit:
            break
    return result


def variety_context(history, selection, members=()):
    """同家庭邻日不重、7天内午晚单菜最多2次、早餐基础菜最多3次，并汇总建档偏好与人群规则。"""
    day = date.fromisoformat(selection["plan_date"])
    adjacent_excluded, recent, popular, week_counts = set(), Counter(), Counter(), Counter()
    for family, saved_day, meals in history:
        age = (day - date.fromisoformat(saved_day)).days
        keys = set().union(*(dish_keys(d) for m in meals for d in m.get("dishes", [])))
        popular.update(keys)
        if family == selection["family_id"]:
            if abs(age) <= 1:
                adjacent_excluded.update(keys)
            else:
                if abs(age) <= 6:
                    week_counts.update(keys)
                if 1 < age <= 14:
                    recent.update(keys)
    excluded_main = set(adjacent_excluded) | {
        key for key, count in week_counts.items() if count >= MAIN_MEAL_WEEK_REPEAT_LIMIT
    }
    excluded_breakfast = set(adjacent_excluded) | {
        key for key, count in week_counts.items() if count >= BREAKFAST_WEEK_REPEAT_LIMIT
    }
    excluded = set(excluded_main)

    preferences, stage_goals, goals, conditions, age_bands = [], [], [], [], []
    for member in members or ():
        stage_goals.extend(str(g).strip() for g in (member.get("stage_goals") or ()) if str(g).strip())
        dietary = member.get("dietary") or {}
        member_goals = member.get("goals") if member.get("goals") is not None else dietary.get("goals", [])
        goals.extend(str(g).strip() for g in (member_goals or ()) if str(g).strip())
        member_conds = member.get("conditions")
        if member_conds is None and dietary.get("healthStatus") in {"set", None}:
            member_conds = dietary.get("conditions", [])
        conditions.extend(str(c).strip() for c in (member_conds or ()) if str(c).strip())
        if member.get("age_band"):
            age_bands.append(str(member["age_band"]))
        for field in ("cuisines", "flavors", "tastePreferences"):
            preferences.extend(str(value).strip() for value in dietary.get(field, []) if str(value).strip())
    seed = f"{selection['family_id']}:{selection['plan_date']}"
    member_rules = summarize_member_dietary_rules(members or (), seed=seed)
    return {
        "excluded": excluded,
        "adjacent_excluded": adjacent_excluded,
        "excluded_by_meal": {
            "breakfast": excluded_breakfast,
            "lunch": excluded_main,
            "dinner": excluded_main,
        },
        "week_counts": week_counts,
        "recent": recent,
        "popular": popular,
        "preferences": preferences,
        "stage_goals": stage_goals,
        "goals": goals,
        "conditions": conditions,
        "age_bands": age_bands,
        "member_rules": member_rules,
        "seed": seed,
    }


def score_recipe_for_members(content: str, variety: dict | None) -> int:
    """结合口味、人群年龄段、慢病及饮食目标计算软排序分值（正分优先、负分降权）。"""
    if not variety:
        return 0
    text = (content or "").casefold()
    prefs = [str(w).strip() for w in variety.get("preferences", []) if str(w).strip()]
    neg_spice = any(w in {"不吃辣", "不喜欢辣", "忌辣", "不辣", "免辣"} for w in prefs)
    preference = sum(word.casefold() in text for word in prefs if not word.startswith(("不", "忌", "免", "少", "无")))

    stage_goals = set(variety.get("stage_goals", []))
    all_goals = stage_goals | {g for g in variety.get("goals", []) if not str(g).startswith(("不", "不要", "无需"))}
    conditions = set(variety.get("conditions", []))
    age_bands = set(variety.get("age_bands", []))

    if all_goals & {"增加蔬菜搭配", "丰富蔬菜搭配", "改善蔬菜摄入"}:
        preference += int(
            bool(
                re.search(
                    r"菠菜|西兰花|白菜|胡萝卜|番茄|青菜|芹菜|生菜|茄子|西葫芦|芦笋|黄瓜|"
                    r"\b(?:broccoli|spinach|cabbage|carrot|zucchini|cucumber|lettuce|asparagus)\b",
                    text,
                )
            )
        )
    if "增加蒸煮菜品" in all_goals:
        preference += int(bool(re.search(r"清蒸|水煮|白灼|\b(?:steam\w*|poach\w*|boil\w*)\b", text)))

    if any("清淡" in word for word in prefs):
        preference += int(bool(re.search(r"清蒸|水煮|白灼|\b(?:steam\w*|poach\w*|boil\w*)\b", text)))
        preference -= int(bool(re.search(r"油炸|油煎|干锅|\bdeep[- ]fr\w*\b", text)))
    if neg_spice:
        preference -= 2 * int(
            bool(
                re.search(
                    r"辣椒|小米椒|朝天椒|麻辣|香辣|\b(?:chill?i|spicy|sichuan|szechuan|cayenne|jalape[nñ]o)\b", text
                )
            )
        )
    elif any(re.fullmatch(r"(?:微辣|中辣|重辣|特辣|香辣|麻辣|辣)", word) for word in prefs):
        preference += int(bool(re.search(r"辣椒|\b(?:chill?i|spicy|sichuan|szechuan)\b", text)))

    # 2.2 慢病、目标与年龄段加减权矩阵
    if any("糖尿病" in c for c in conditions) or "控糖" in all_goals:
        preference += 2 * int(
            bool(
                re.search(
                    r"杂粮|糙米|燕麦|荞麦|菠菜|西兰花|芹菜|黄瓜|香菇|蘑菇|清蒸|白灼|水煮|三文鱼|鳕鱼|鲈鱼|鸡胸|豆腐|"
                    r"\b(?:brown\s+rice|oats?|oatmeal|buckwheat|broccoli|spinach|mushroom|steam\w*|poach\w*|salmon|cod|tofu|chicken\s+breast)\b",
                    text,
                )
            )
        )
        preference -= 3 * int(
            bool(
                re.search(
                    r"糖醋|拔丝|蜜汁|冰糖|白砂糖|红糖|蜂蜜|糖浆|"
                    r"\b(?:sugar|honey|syrup|sweet\s+and\s+sour|glazed|candied|caramel)\b",
                    text,
                )
            )
        )

    if any("高血压" in c for c in conditions) or "控压" in all_goals or any("少盐" in w for w in prefs):
        preference += 2 * int(
            bool(
                re.search(
                    r"清蒸|水煮|白灼|清炒|香菇|木耳|芹菜|番茄|菠菜|西兰花|\b(?:steam\w*|poach\w*|boil\w*|celery|spinach|broccoli)\b",
                    text,
                )
            )
        )
        preference -= 3 * int(
            bool(
                re.search(
                    r"腊肉|咸肉|香肠|培根|火腿|咸菜|榨菜|泡菜|酸菜|腐乳|酱爆|卤味|卤|豆瓣酱|咸蛋|"
                    r"\b(?:bacon|ham|sausage|pickled|cured|salted)\b",
                    text,
                )
            )
        )

    if any("高血脂" in c for c in conditions) or bool(all_goals & {"控脂", "减脂"}) or any("少油" in w for w in prefs):
        preference += 2 * int(
            bool(
                re.search(
                    r"鸡胸|三文鱼|鳕鱼|鲈鱼|虾|豆腐|西兰花|黄瓜|清蒸|水煮|白灼|凉拌|"
                    r"\b(?:chicken\s+breast|salmon|cod|shrimp|tofu|broccoli|steam\w*|poach\w*|boil\w*)\b",
                    text,
                )
            )
        )
        preference -= 3 * int(
            bool(
                re.search(
                    r"油炸|酥炸|干炸|干锅|五花肉|肥牛|猪蹄|猪脚|肥肠|内脏|猪肝|奶油|黄油|浓汤|"
                    r"\b(?:deep[- ]fr\w*|fried|heavy\s+cream|pork\s+belly|lard|organ|liver)\b",
                    text,
                )
            )
        )

    if any("尿酸" in c or "痛风" in c for c in conditions) or "低嘌呤" in all_goals:
        preference += 2 * int(
            bool(
                re.search(
                    r"鸡蛋|牛奶|黄瓜|西葫芦|胡萝卜|白菜|土豆|红薯|冬瓜|\b(?:eggs?|milk|cucumber|zucchini|carrot|cabbage|potato)\b",
                    text,
                )
            )
        )
        preference -= 3 * int(
            bool(
                re.search(
                    r"蛤蜊|生蚝|牡蛎|扇贝|沙丁鱼|浓肉汤|浓汤|肉汤|高汤|骨汤|内脏|猪肝|鸡肝|腰花|肥肠|"
                    r"\b(?:broth|stock|liver|organ|shellfish|clams?|oysters?|scallops?|sardines?|anchov(?:y|ies))\b",
                    text,
                )
            )
        )

    if any("肾" in c for c in conditions):
        preference += int(bool(re.search(r"清蒸|水煮|清炒|\b(?:steam\w*|poach\w*|boil\w*)\b", text)))
        preference -= 3 * int(
            bool(
                re.search(
                    r"腊肉|咸肉|咸菜|腌|火腿|培根|香肠|浓汤|高汤|肉汤|加工肉|\b(?:bacon|ham|sausage|pickled|cured|broth|stock)\b",
                    text,
                )
            )
        )

    if all_goals & {"增肌", "补充蛋白质"}:
        preference += 2 * int(
            bool(
                re.search(
                    r"鸡胸|鸡肉|牛肉|三文鱼|鳕鱼|鲈鱼|鱼|虾|鸡蛋|豆腐|牛奶|"
                    r"\b(?:chicken|beef|salmon|cod|fish|shrimp|eggs?|tofu|milk)\b",
                    text,
                )
            )
        )

    if age_bands & {"0–2岁", "3–5岁", "65岁及以上"}:
        preference += 2 * int(
            bool(
                re.search(
                    r"蒸蛋|蛋羹|肉末|肉泥|豆腐|炖|煮|粥|软烂|清蒸|"
                    r"\b(?:steamed\s+egg|minced|ground|tofu|stew\w*|simmer\w*|porridge|congee|poach\w*|steam\w*)\b",
                    text,
                )
            )
        )
        preference -= 3 * int(
            bool(
                re.search(
                    r"整粒花生|整颗坚果|重辣|麻辣|朝天椒|小米椒|刺身|生腌|冰镇|"
                    r"\b(?:whole\s+nuts?|whole\s+peanuts?|habanero|cayenne|sichuan\s+pepper|sashimi|raw\s+fish)\b",
                    text,
                )
            )
        )

    return preference


def candidate_priority(keys, content, variety, *, profile=None, meal_type=None):
    """合格相关候选先尊重结构化菜谱画像与人群偏好，再减少近期与公共重复。"""
    if not variety:
        return ()
    text_score = score_recipe_for_members(content, variety)
    if profile is not None:
        preference = score_dish_profile(
            profile,
            meal_type,
            variety.get("member_rules"),
            fallback_text_score=text_score,
        )
    else:
        preference = text_score
    return (
        preference,
        -max((variety["recent"][key] for key in keys), default=0),
        -max((variety["popular"][key] for key in keys), default=0),
    )


def candidate_rotation(keys, variety):
    """同等候选按家庭和日期稳定打散，重试不抽签且不共享最终餐单。"""
    if not variety or not variety.get("seed"):
        return 0
    value = variety["seed"] + ":" + ":".join(sorted(keys))
    return int.from_bytes(sha256(value.encode()).digest()[:8], "big")


def balanced_candidates(ranked, limit=24):
    """轮流取各关键词的命中，第四类食材不会被前面候选截断。"""
    result, seen = [], set()
    for position in range(max(map(len, ranked), default=0)):
        for matches in ranked:
            if position >= len(matches):
                continue
            item = matches[position]
            if item["file_id"] in seen:
                continue
            result.append(item)
            seen.add(item["file_id"])
            if len(result) == limit:
                return result
    return result


def validate_variety(history, selection, meals, *, current_menus=(), actor_uid=None):
    """同家庭邻日不重、7天内午晚最多2次、早餐最多3次；跨家庭同日整套验重保留。"""
    policy = variety_context(history, selection)
    by_meal = policy.get("excluded_by_meal") or {}
    for meal in meals:
        meal_excluded = by_meal.get(meal.get("meal_type"), policy["excluded"])
        if any(dish_keys(d) & meal_excluded for d in meal["dishes"]):
            raise HealthVisionError(
                "reference_recipe_repeated",
                "所选菜品在本家庭当天/相邻日期已安排，或7天内已达重复上限，请检索其他菜谱",
                422,
            )
    own = {}
    if actor_uid is not None:
        own = next(
            (
                {m["meal_type"]: m for m in saved}
                for family, actor, saved in current_menus
                if family == selection["family_id"] and actor == actor_uid
            ),
            {},
        )
    own.update({meal["meal_type"]: meal for meal in meals})
    if set(own) != {"breakfast", "lunch", "dinner"}:
        return
    alternatives = [
        {m["meal_type"]: m for m in saved} for family, actor, saved in current_menus if family != selection["family_id"]
    ]
    # 仅保留跨家庭同日整套去重，取消同家庭14天整套不重限制。
    alternatives.extend(
        {m["meal_type"]: m for m in saved}
        for family, day, saved in history
        if family != selection["family_id"] and day == selection["plan_date"]
    )
    for other in alternatives:
        if set(other) != set(own):
            continue
        if any(menu_signature(own, kind) == menu_signature(other, kind) for kind in ("name:", "file:")):
            raise HealthVisionError("reference_menu_repeated", "本次三餐组合重复，请从合格候选中更换菜品后保存", 422)


def menu_signature(meals, kind):
    """忽略菜品排列和餐次交换，避免同一套菜仅换位置。"""
    return tuple(
        sorted(
            key for meal in meals.values() for dish in meal["dishes"] for key in dish_keys(dish) if key.startswith(kind)
        )
    )
