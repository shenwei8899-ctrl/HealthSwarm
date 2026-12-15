"""覆盖 1,020 道菜谱画像、多成员偏好融合、三餐骨架、换一换、专属计划新库双路由与配餐 Agent 选菜松绑。"""

from __future__ import annotations

import ast
import json
import os
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.messages import HumanMessage, ToolMessage


def _load_reference_context_middleware():
    """在 Linux 直接导入模块；在 Windows 无 POSIX O_DIRECTORY 时按 AST 提取纯静态方法做单元验证。"""
    if hasattr(os, "O_DIRECTORY"):
        from yuxi.agents.buildin.health_meal_planner.graph import ReferenceContextMiddleware

        return ReferenceContextMiddleware
    graph_path = Path(__file__).resolve().parents[3] / "package/yuxi/agents/buildin/health_meal_planner/graph.py"
    source = graph_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(graph_path))
    cls_node = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "ReferenceContextMiddleware")
    ns = {"json": json, "AgentMiddleware": object, "ToolMessage": ToolMessage, "HumanMessage": HumanMessage}
    mod = ast.Module(body=[cls_node], type_ignores=[])
    exec(compile(mod, str(graph_path), "exec"), ns)
    return ns["ReferenceContextMiddleware"]
from yuxi.services.daily_dish_swap_service import rank_candidates
from yuxi.services.exclusive_llm_planner import (
    _repair_and_finalize_week,
    build_safe_recipe_pool,
    select_bucketed_candidates,
)
from yuxi.services.exclusive_plan_browse import prepare_documents, source_metadata, source_objects
from yuxi.services.exclusive_plan_images import cached_plan_images
from yuxi.services.health_vision_types import HealthVisionError
from yuxi.services.reference_catalog_recipe import CATALOG_PREFIX, CATALOG_SOURCE, catalog_recipe_text
from yuxi.services.reference_meal_composition import (
    is_plain_reference_staple,
    validate_reference_dish,
    validate_reference_meal_composition,
)
from yuxi.services.reference_meal_profile_engine import (
    CANONICAL_CUISINE_OPTIONS,
    CANONICAL_REGIONAL_CUISINES,
    bundled_recipe_profiles,
    meal_skeleton_issues,
    profile_allows_dish,
    score_dish_profile,
    summarize_member_dietary_rules,
)
from yuxi.services.reference_menu_candidates import reference_menu_options
from yuxi.services.reference_recipe_index import prepare_reference_documents, rank_prepared_reference_recipes
from yuxi.services.reference_recipe_variety import validate_variety, variety_context


def _make_catalog_doc(recipe_id: str, name: str, ingredients: list[str], steps: list[str]):
    content = catalog_recipe_text(name, ingredients, steps)
    assert content is not None
    fid = CATALOG_PREFIX + recipe_id
    rows = [(fid, CATALOG_SOURCE, f"{name}.md", f"fh:{recipe_id}", CATALOG_SOURCE, content)]
    return prepare_reference_documents(rows)[0]


def test_bundled_1020_profiles_integrity_and_edge_isolation():
    profiles = bundled_recipe_profiles()
    assert len(profiles) == 1020

    # 非正餐茶饮/甜品/烘焙/零食必须隔离
    for non_meal_id in (
        "bakery-38",  # 广式莲蓉月饼
        "snack-27",   # 双皮奶
        "therapy-44", # 山楂糕
        "therapy-34", # 姜枣茶
        "therapy-15", # 阿胶红枣糕
        "kb-file_ca87ab07a52e48d1b5864fe708c4cfa3",  # 炸干辣椒
        "kb-file_073246c8d77946aabdbdbe2ca83f5443",  # 清甜红薯糖水
        "kb-file_add5de633f5c4b4097a23dfbea248098",  # 猕猴桃菠菜特调
    ):
        assert non_meal_id in profiles
        assert profiles[non_meal_id]["is_meal_dish"] is False
        assert profiles[non_meal_id]["meal_slots"] == ()
        assert not profile_allows_dish(profiles[non_meal_id], "breakfast")
        assert not profile_allows_dish(profiles[non_meal_id], "lunch")

    # 含中药材药膳默认隔离
    for herbal_id in ("therapy-14", "therapy-30", "therapy-5", "therapy-10", "therapy-9"):
        assert profiles[herbal_id]["is_herbal_therapy"] is True
        assert not profile_allows_dish(profiles[herbal_id], "lunch")
        assert not profile_allows_dish(profiles[herbal_id], "breakfast")

    # 普通家常清汤与无糖杂粮粥照常保留
    for normal_id in ("therapy-49", "therapy-20", "therapy-50", "therapy-12"):
        assert profiles[normal_id]["is_meal_dish"] is True
        assert profiles[normal_id]["is_herbal_therapy"] is False

    # 13 个地域菜系在可上桌菜品中均有覆盖，且有充足快手菜与合规早餐
    meal_dishes = [p for p in profiles.values() if p["is_meal_dish"] and not p["is_herbal_therapy"]]
    for cuisine in CANONICAL_REGIONAL_CUISINES:
        assert any(cuisine in p["cuisine_tags"] for p in meal_dishes), f"Missing dishes for {cuisine}"
    assert sum(1 for p in meal_dishes if p["prep_time_band"] == "quick") >= 300
    bf_ok = [p for p in meal_dishes if profile_allows_dish(p, "breakfast")]
    assert len(bf_ok) >= 120
    assert all(p["heaviness"] != "heavy" and p["dish_role"] != "protein_main" for p in bf_ok)


def test_member_rules_union_hard_guards_and_legacy_custom_cuisine_tolerance():
    members = [
        {
            "id": "m1",
            "age_band": "18–64岁",
            "conditions": [],
            "goals": ["饮食均衡"],
            "dietary": {
                "cuisines": ["川菜", "快手菜", "法餐", "妈妈做的菜"],  # 含老用户历史自定义词
                "tastePreferences": ["微辣"],
                "flavors": [],
            },
        },
        {
            "id": "m2",
            "age_band": "65岁及以上",
            "conditions": ["糖尿病", "高血压"],
            "goals": ["控糖"],
            "dietary": {
                "cuisines": ["粤菜"],
                "tastePreferences": ["不吃辣", "清淡"],
                "flavors": ["清淡"],
            },
        },
    ]
    rules = summarize_member_dietary_rules(members, seed="fam1:2026-12-13")
    # 历史自定义词被静默忽略，不报错
    assert set(rules["regional_cuisines"]) == {"川菜", "粤菜"}
    assert rules["wants_quick"] is True
    # 安全与负向约束取并集（一人不吃辣 + 一人糖尿病 → 全桌从严）
    assert rules["no_spice"] is True
    assert rules["likes_spice"] is False
    assert rules["strict_sugar_control"] is True
    assert rules["has_hypertension"] is True
    assert rules["has_elder_or_toddler"] is True

    # 辣川菜被硬过滤；不辣川菜/粤菜放行
    spicy_sichuan = {
        "is_meal_dish": True,
        "is_herbal_therapy": False,
        "meal_slots": ("lunch", "dinner"),
        "dish_role": "protein_main",
        "heaviness": "heavy",
        "prep_time_band": "quick",
        "cuisine_tags": ("川菜",),
        "flavor_tags": ("麻辣",),
        "cooking_methods": ("煮",),
        "main_ingredients": ("牛肉",),
        "is_high_sugar": False,
        "is_high_sodium": False,
        "is_high_purine": False,
        "is_spicy": True,
    }
    sweet_dish = {**spicy_sichuan, "is_spicy": False, "is_high_sugar": True, "flavor_tags": ("酸甜",)}
    quick_yue = {
        **spicy_sichuan,
        "is_spicy": False,
        "heaviness": "light",
        "prep_time_band": "quick",
        "cuisine_tags": ("粤菜",),
        "flavor_tags": ("清淡",),
        "cooking_methods": ("蒸",),
        "dish_role": "protein_light",
    }
    slow_yue = {**quick_yue, "prep_time_band": "slow"}
    quick_generic = {**quick_yue, "cuisine_tags": ("家常菜",)}

    assert not profile_allows_dish(spicy_sichuan, "lunch", rules)
    assert not profile_allows_dish(sweet_dish, "lunch", rules)
    assert profile_allows_dish(quick_yue, "lunch", rules)
    # 地域菜系 + 快手菜 交集加分高于单命中
    assert score_dish_profile(quick_yue, "lunch", rules) > score_dish_profile(slow_yue, "lunch", rules)
    assert score_dish_profile(quick_yue, "lunch", rules) > score_dish_profile(quick_generic, "lunch", rules)


def test_breakfast_porridge_allowed_and_breakfast_dedup_relaxed_to_3x():
    # 早餐放行小米粥/白粥，午晚餐继续拦白米饭
    assert is_plain_reference_staple("小米粥", ["小米 50克", "水 500毫升"], meal_type="breakfast") is False
    validate_reference_dish("小米粥", ["小米 50克", "水 500毫升"], meal_type="breakfast")
    assert is_plain_reference_staple("白米饭", ["大米 150克", "水 200毫升"], meal_type="lunch") is True
    with pytest.raises(HealthVisionError, match="自行准备"):
        validate_reference_dish("白米饭", ["大米 150克", "水 200毫升"], meal_type="lunch")

    # 7 天内不连续出现 2 次后：早餐允许第 3 次，午餐拦截第 3 次，邻日两者都拦截
    history = [
        ("fam1", "2026-12-08", [{"meal_type": "breakfast", "dishes": [{"file_id": "pg:porridge", "name": "小米粥"}]}]),
        ("fam1", "2026-12-10", [{"meal_type": "breakfast", "dishes": [{"file_id": "pg:porridge", "name": "小米粥"}]}]),
        ("fam1", "2026-12-08", [{"meal_type": "lunch", "dishes": [{"file_id": "pg:fish", "name": "清蒸鲈鱼"}]}]),
        ("fam1", "2026-12-10", [{"meal_type": "lunch", "dishes": [{"file_id": "pg:fish", "name": "清蒸鲈鱼"}]}]),
    ]
    sel = {"family_id": "fam1", "plan_date": "2026-12-13", "participant_ids": ["m1"], "meal_types": ["breakfast", "lunch"]}
    # 早餐第 3 次（非连续日）放行
    validate_variety(history, sel, [{"meal_type": "breakfast", "dishes": [{"file_id": "pg:porridge", "name": "小米粥"}]}])
    # 午餐第 3 次被拦
    with pytest.raises(HealthVisionError, match="重复上限"):
        validate_variety(history, sel, [{"meal_type": "lunch", "dishes": [{"file_id": "pg:fish", "name": "清蒸鲈鱼"}]}])
    # 早餐邻日连续出现仍被拦
    adj_history = [
        ("fam1", "2026-12-12", [{"meal_type": "breakfast", "dishes": [{"file_id": "pg:porridge", "name": "小米粥"}]}]),
    ]
    with pytest.raises(HealthVisionError, match="相邻日期"):
        validate_variety(adj_history, sel, [{"meal_type": "breakfast", "dishes": [{"file_id": "pg:porridge", "name": "小米粥"}]}])


def test_menu_candidates_and_composition_enforce_skeleton_and_stock_priority():
    docs = [
        _make_catalog_doc("bf-porridge", "南瓜小米粥", ["小米 60克", "南瓜 100克"], ["熬粥20分钟"]),
        _make_catalog_doc("bf-egg", "秋葵蒸蛋", ["鸡蛋 2个", "秋葵 50克"], ["蒸10分钟"]),
        _make_catalog_doc("bf-bun", "小笼包", ["面粉 100克", "猪肉 50克"], ["蒸12分钟"]),
        _make_catalog_doc("bf-egg2", "番茄炒蛋", ["鸡蛋 2个", "番茄 150克"], ["快炒5分钟"]),
        _make_catalog_doc("heavy-pork", "红烧肉", ["五花肉 400克", "酱油 20克"], ["炖60分钟"]),
        _make_catalog_doc("light-fish", "清蒸鲈鱼", ["鲈鱼 400克", "姜 10克"], ["蒸10分钟"]),
        _make_catalog_doc("veg-broc", "蒜蓉西兰花", ["西兰花 250克", "蒜 10克"], ["快炒5分钟"]),
        _make_catalog_doc("veg-spinach", "清炒菠菜", ["菠菜 250克", "蒜 10克"], ["快炒4分钟"]),
        _make_catalog_doc("light-shrimp", "白灼虾", ["大虾 250克", "姜 10克"], ["水煮3分钟"]),
        _make_catalog_doc("veg-cabbage", "白灼菜心", ["菜心 250克", "蒜 5克"], ["焯水3分钟"]),
    ]
    profiles = {
        "pg:bf-porridge": {
            "is_meal_dish": True, "is_herbal_therapy": False, "meal_slots": ("breakfast",),
            "dish_role": "staple_light", "heaviness": "light", "prep_time_band": "normal",
            "cuisine_tags": ("家常菜",), "flavor_tags": ("清淡",), "cooking_methods": ("熬粥",),
            "main_ingredients": ("南瓜",), "is_high_sugar": False, "is_high_sodium": False,
            "is_high_purine": False, "is_spicy": False,
        },
        "pg:bf-egg": {
            "is_meal_dish": True, "is_herbal_therapy": False, "meal_slots": ("breakfast", "lunch", "dinner"),
            "dish_role": "protein_light", "heaviness": "light", "prep_time_band": "quick",
            "cuisine_tags": ("粤菜",), "flavor_tags": ("清淡",), "cooking_methods": ("蒸",),
            "main_ingredients": ("鸡蛋",), "is_high_sugar": False, "is_high_sodium": False,
            "is_high_purine": False, "is_spicy": False,
        },
        "pg:bf-bun": {
            "is_meal_dish": True, "is_herbal_therapy": False, "meal_slots": ("breakfast",),
            "dish_role": "staple_light", "heaviness": "light", "prep_time_band": "normal",
            "cuisine_tags": ("苏菜",), "flavor_tags": ("咸鲜",), "cooking_methods": ("蒸",),
            "main_ingredients": ("猪肉",), "is_high_sugar": False, "is_high_sodium": False,
            "is_high_purine": False, "is_spicy": False,
        },
        "pg:bf-egg2": {
            "is_meal_dish": True, "is_herbal_therapy": False, "meal_slots": ("breakfast", "lunch", "dinner"),
            "dish_role": "protein_light", "heaviness": "light", "prep_time_band": "quick",
            "cuisine_tags": ("家常菜",), "flavor_tags": ("酸甜",), "cooking_methods": ("炒",),
            "main_ingredients": ("番茄",), "is_high_sugar": False, "is_high_sodium": False,
            "is_high_purine": False, "is_spicy": False,
        },
        "pg:heavy-pork": {
            "is_meal_dish": True, "is_herbal_therapy": False, "meal_slots": ("lunch", "dinner"),
            "dish_role": "protein_main", "heaviness": "heavy", "prep_time_band": "slow",
            "cuisine_tags": ("家常菜",), "flavor_tags": ("酱香",), "cooking_methods": ("红烧",),
            "main_ingredients": ("猪肉",), "is_high_sugar": False, "is_high_sodium": False,
            "is_high_purine": False, "is_spicy": False,
        },
        "pg:light-fish": {
            "is_meal_dish": True, "is_herbal_therapy": False, "meal_slots": ("lunch", "dinner"),
            "dish_role": "protein_light", "heaviness": "light", "prep_time_band": "quick",
            "cuisine_tags": ("粤菜",), "flavor_tags": ("清淡",), "cooking_methods": ("蒸",),
            "main_ingredients": ("鱼",), "is_high_sugar": False, "is_high_sodium": False,
            "is_high_purine": False, "is_spicy": False,
        },
        "pg:veg-broc": {
            "is_meal_dish": True, "is_herbal_therapy": False, "meal_slots": ("lunch", "dinner"),
            "dish_role": "vegetable", "heaviness": "light", "prep_time_band": "quick",
            "cuisine_tags": ("粤菜",), "flavor_tags": ("清淡",), "cooking_methods": ("炒",),
            "main_ingredients": ("西兰花",), "is_high_sugar": False, "is_high_sodium": False,
            "is_high_purine": False, "is_spicy": False,
        },
        "pg:veg-spinach": {
            "is_meal_dish": True, "is_herbal_therapy": False, "meal_slots": ("lunch", "dinner"),
            "dish_role": "vegetable", "heaviness": "light", "prep_time_band": "quick",
            "cuisine_tags": ("家常菜",), "flavor_tags": ("清淡",), "cooking_methods": ("炒",),
            "main_ingredients": ("菠菜",), "is_high_sugar": False, "is_high_sodium": False,
            "is_high_purine": False, "is_spicy": False,
        },
        "pg:light-shrimp": {
            "is_meal_dish": True, "is_herbal_therapy": False, "meal_slots": ("lunch", "dinner"),
            "dish_role": "protein_light", "heaviness": "light", "prep_time_band": "quick",
            "cuisine_tags": ("粤菜",), "flavor_tags": ("清淡",), "cooking_methods": ("煮",),
            "main_ingredients": ("虾",), "is_high_sugar": False, "is_high_sodium": False,
            "is_high_purine": False, "is_spicy": False,
        },
        "pg:veg-cabbage": {
            "is_meal_dish": True, "is_herbal_therapy": False, "meal_slots": ("lunch", "dinner"),
            "dish_role": "vegetable", "heaviness": "light", "prep_time_band": "quick",
            "cuisine_tags": ("粤菜",), "flavor_tags": ("清淡",), "cooking_methods": ("煮",),
            "main_ingredients": ("青菜油菜",), "is_high_sugar": False, "is_high_sodium": False,
            "is_high_purine": False, "is_spicy": False,
        },
    }
    selection = {
        "family_id": "fam1",
        "plan_date": "2026-12-13",
        "participant_ids": ["m1"],
        "meal_types": ["breakfast", "lunch"],
    }
    members = [{"id": "m1", "dietary": {"cuisines": ["粤菜", "快手菜"], "tastePreferences": ["清淡"]}}]
    variety = variety_context([], selection, members)
    # 模拟商城只有五花肉有货、清蒸鲈鱼缺货：偏好与餐次合理性仍应排在商城满覆盖前面
    products = [
        {
            "product_id": "p1",
            "product_name": "五花肉",
            "sale_status": "available",
            "available_quantity": 10,
            "skus": [{"sku_id": "s1", "sale_status": "available", "available_quantity": 10, "price_cent": 2000}],
        }
    ]
    bf_ranked = rank_prepared_reference_recipes(
        docs, products, {"五花肉"}, "", 20, {}, variety=variety, prefer_market=True, profiles=profiles, meal_type="breakfast"
    )
    assert all(item["file_id"] != "pg:heavy-pork" for item in bf_ranked)
    lunch_ranked = rank_prepared_reference_recipes(
        docs, products, {"五花肉"}, "", 20, {}, variety=variety, prefer_market=True, profiles=profiles, meal_type="lunch"
    )
    # 粤菜+快手+清淡的清蒸鲈鱼/白灼虾虽然缺货，排名高于有货的重口红烧肉
    lunch_ids = [item["file_id"] for item in lunch_ranked]
    assert lunch_ids.index("pg:light-fish") < lunch_ids.index("pg:heavy-pork")

    opts = reference_menu_options(
        [bf_ranked, lunch_ranked],
        selection,
        [],
        (),
        "u1",
        ranked_by_meal={"breakfast": [bf_ranked], "lunch": [lunch_ranked]},
        profiles=profiles,
        member_rules=variety["member_rules"],
    )
    assert opts["menus"]
    for menu in opts["menus"]:
        bf_meal = next(m for m in menu if m["meal_type"] == "breakfast")
        lunch_meal = next(m for m in menu if m["meal_type"] == "lunch")
        assert all(d["file_id"] != "pg:heavy-pork" for d in bf_meal["dishes"])
        assert not meal_skeleton_issues("breakfast", bf_meal["dishes"], profiles, variety["member_rules"])
        assert not meal_skeleton_issues("lunch", lunch_meal["dishes"], profiles, variety["member_rules"])

    # 保存终验护栏拦截把红烧肉硬塞进早餐
    bad_meals = [
        {
            "meal_type": "breakfast",
            "dishes": [
                {"file_id": "pg:heavy-pork", "name": "红烧肉", "ingredients": ["五花肉 400克"]},
                {"file_id": "pg:bf-egg", "name": "秋葵蒸蛋", "ingredients": ["鸡蛋 2个"]},
            ],
        },
        {
            "meal_type": "lunch",
            "dishes": [
                {"file_id": "pg:light-fish", "name": "清蒸鲈鱼", "ingredients": ["鲈鱼 400克"]},
                {"file_id": "pg:veg-broc", "name": "蒜蓉西兰花", "ingredients": ["西兰花 250克"]},
            ],
        },
    ]
    with pytest.raises(HealthVisionError, match="不适合作为早餐"):
        validate_reference_meal_composition(bad_meals, selection, profiles=profiles, member_rules=variety["member_rules"])


def test_dish_swap_uses_meal_type_profile_and_avoids_same_meal_collision():
    docs = [
        _make_catalog_doc("bf-egg", "秋葵蒸蛋", ["鸡蛋 2个", "秋葵 50克"], ["蒸10分钟"]),
        _make_catalog_doc("bf-egg2", "虾仁蒸蛋", ["虾仁 80克", "鸡蛋 2个"], ["蒸10分钟"]),
        _make_catalog_doc("bf-tofu", "清蒸豆腐", ["嫩豆腐 200克", "葱 5克"], ["蒸8分钟"]),
        _make_catalog_doc("heavy-beef", "水煮牛肉", ["牛肉 300克", "辣椒 30克"], ["煮15分钟"]),
    ]
    profiles = {
        "pg:bf-egg": {
            "is_meal_dish": True, "is_herbal_therapy": False, "meal_slots": ("breakfast",),
            "dish_role": "protein_light", "heaviness": "light", "prep_time_band": "quick",
            "cuisine_tags": ("家常菜",), "flavor_tags": ("清淡",), "cooking_methods": ("蒸",),
            "main_ingredients": ("鸡蛋",), "is_high_sugar": False, "is_high_sodium": False,
            "is_high_purine": False, "is_spicy": False,
        },
        "pg:bf-egg2": {
            "is_meal_dish": True, "is_herbal_therapy": False, "meal_slots": ("breakfast",),
            "dish_role": "protein_light", "heaviness": "light", "prep_time_band": "quick",
            "cuisine_tags": ("粤菜",), "flavor_tags": ("清淡",), "cooking_methods": ("蒸",),
            "main_ingredients": ("鸡蛋",), "is_high_sugar": False, "is_high_sodium": False,
            "is_high_purine": False, "is_spicy": False,
        },
        "pg:bf-tofu": {
            "is_meal_dish": True, "is_herbal_therapy": False, "meal_slots": ("breakfast",),
            "dish_role": "protein_light", "heaviness": "light", "prep_time_band": "quick",
            "cuisine_tags": ("粤菜",), "flavor_tags": ("清淡",), "cooking_methods": ("蒸",),
            "main_ingredients": ("豆腐豆制品",), "is_high_sugar": False, "is_high_sodium": False,
            "is_high_purine": False, "is_spicy": False,
        },
        "pg:heavy-beef": {
            "is_meal_dish": True, "is_herbal_therapy": False, "meal_slots": ("lunch", "dinner"),
            "dish_role": "protein_main", "heaviness": "heavy", "prep_time_band": "normal",
            "cuisine_tags": ("川菜",), "flavor_tags": ("麻辣",), "cooking_methods": ("煮",),
            "main_ingredients": ("牛肉",), "is_high_sugar": False, "is_high_sodium": False,
            "is_high_purine": False, "is_spicy": True,
        },
    }
    policy = variety_context(
        [],
        {"family_id": "fam1", "plan_date": "2026-12-13", "participant_ids": ["m1"], "meal_types": ["breakfast"]},
        [{"id": "m1", "dietary": {"cuisines": ["粤菜"], "tastePreferences": ["不吃辣"]}}],
    )
    policy["excluded"].add("file:pg:bf-egg")
    original = {"file_id": "pg:bf-egg", "name": "秋葵蒸蛋", "ingredients": ["鸡蛋 2个", "秋葵 50克"]}
    other_dishes = [{"file_id": "pg:bf-egg", "name": "水煮蛋", "ingredients": ["鸡蛋 1个"]}]
    ranked = rank_candidates(
        original,
        docs,
        [],
        [],
        policy,
        meal_type="breakfast",
        other_dishes=other_dishes,
        profiles=profiles,
    )
    # 排除了重口辣水煮牛肉，也排除了与同餐鸡蛋撞车的虾仁蒸蛋，只留清蒸豆腐
    assert [c["dish"]["file_id"] for c in ranked] == ["pg:bf-tofu"]
    assert ranked[0]["dish"]["recipe_id"] == "bf-tofu"


def test_exclusive_7day_planner_uses_profiles_and_never_puts_heavy_meat_in_breakfast():
    # 从真实 1,020 道画像种子挑一批覆盖早午晚的目录菜，直接跑 7 天终验编排
    all_profiles = bundled_recipe_profiles()
    bf_ids = [rid for rid, p in all_profiles.items() if p["is_meal_dish"] and not p["is_herbal_therapy"] and "breakfast" in p["meal_slots"] and not p["is_high_sugar"]][:18]
    lunch_veg_ids = [rid for rid, p in all_profiles.items() if p["is_meal_dish"] and not p["is_herbal_therapy"] and "lunch" in p["meal_slots"] and p["dish_role"] == "vegetable" and not p["is_spicy"] and not p["is_high_sugar"]][:18]
    lunch_pro_ids = [rid for rid, p in all_profiles.items() if p["is_meal_dish"] and not p["is_herbal_therapy"] and "lunch" in p["meal_slots"] and p["dish_role"] in {"protein_main", "protein_light"} and not p["is_spicy"] and not p["is_high_sugar"]][:18]
    bad_ids = ["bakery-38", "therapy-14", "therapy-34"]
    chosen_ids = list(dict.fromkeys([*bf_ids, *lunch_veg_ids, *lunch_pro_ids, *bad_ids]))

    docs = [
        _make_catalog_doc(rid, f"测试菜{idx}", ["食材A 100克", "食材B 50克"], ["快炒5分钟"])
        for idx, rid in enumerate(chosen_ids)
    ]
    profiles = {CATALOG_PREFIX + rid: all_profiles[rid] for rid in chosen_ids}
    selection = {
        "family_id": "fam1",
        "plan_date": "2026-12-13",
        "participant_ids": ["m1"],
        "meal_types": ["breakfast", "lunch", "dinner"],
    }
    members = [{"id": "m1", "age_band": "18–64岁", "conditions": ["糖尿病"], "goals": ["控糖"], "dietary": {"cuisines": ["粤菜"], "tastePreferences": ["不吃辣"]}}]
    plan_context = {
        "current": {"members": members, "food_restrictions": [], "memory_restrictions": []},
        "documents": docs,
        "profiles": profiles,
        "translations_by_key": {},
    }
    variety = variety_context([], selection, members)
    pool = build_safe_recipe_pool(plan_context, {"items": []}, variety=variety)
    # 烘焙/药膳/茶饮在安全池前置过滤阶段已被彻底清除
    pool_ids = {item["file_id"] for item in pool}
    assert "pg:bakery-38" not in pool_ids
    assert "pg:therapy-14" not in pool_ids
    assert "pg:therapy-34" not in pool_ids

    bucket_lists, _ = select_bucketed_candidates(pool, "standard", (3000, 5000), 1, 6, "seed1")
    days = _repair_and_finalize_week(
        None,
        {},
        bucket_lists,
        pool,
        selection,
        date(2026, 12, 13),
        7,
        [],
        "seed1",
        "standard",
        member_rules=variety["member_rules"],
    )
    assert len(days) == 7
    for _, _, day_meals in days:
        for meal in day_meals:
            for dish in meal["dishes"]:
                prof = profiles[dish["file_id"]]
                assert profile_allows_dish(prof, meal["meal_type"], variety["member_rules"])
                if meal["meal_type"] == "breakfast":
                    assert prof["heaviness"] != "heavy"
                    assert prof["dish_role"] != "protein_main"


@pytest.mark.asyncio
async def test_exclusive_browse_and_images_dual_dispatch_catalog_without_minio_or_doubao(monkeypatch):
    # 模拟专属计划浏览目录菜谱：不触发 MinIO stat/download，也不调豆包生图
    doc = _make_catalog_doc("tu-dou-dun-pai-gu", "土豆炖排骨", ["排骨 300克", "土豆 200克"], ["炖40分钟"])
    fake_catalog_doc = {
        "file_id": "pg:tu-dou-dun-pai-gu",
        "chunk_id": CATALOG_SOURCE,
        "kb_id": CATALOG_SOURCE,
        "recipe_id": "tu-dou-dun-pai-gu",
        "filename": "土豆炖排骨.md",
        "file_hash": doc["source"]["file_hash"],
        "chunks_hash": doc["chunks_hash"],
        "content": doc["content"],
        "catalog_cover": None,
        "profile": bundled_recipe_profiles().get("tu-dou-dun-pai-gu"),
    }

    async def fake_catalog_docs_by_ids(_session, ids):
        assert ids == ["tu-dou-dun-pai-gu"]
        return {("pg:tu-dou-dun-pai-gu", CATALOG_SOURCE): fake_catalog_doc}

    monkeypatch.setattr("yuxi.services.reference_catalog_recipe.catalog_documents_by_ids", fake_catalog_docs_by_ids)

    class _Repo:
        session = object()

        async def sources(self, legacy_ids, kb_ids):
            raise AssertionError("PG catalog dishes must not query legacy KnowledgeFile")

    days = [{"sources": [{"file_id": "pg:tu-dou-dun-pai-gu", "chunk_id": CATALOG_SOURCE}]}]
    meta = await source_metadata(_Repo(), days, {"current": {"sources": {"recipe_kb_ids": []}}})
    assert ("pg:tu-dou-dun-pai-gu", CATALOG_SOURCE) in meta
    assert meta[("pg:tu-dou-dun-pai-gu", CATALOG_SOURCE)]["path"] is None

    # source_objects 对纯 PG 目录计划直接返回空 dict，不接触 MinIO
    objs = await source_objects(meta)
    assert objs == {}

    ctx = {}
    await prepare_documents(ctx, meta, objs)
    assert ctx["verified_documents"][("pg:tu-dou-dun-pai-gu", CATALOG_SOURCE)]["content"] == doc["content"]

    # cached_plan_images 直接返回冻结/审核成品封面，不触发 generated_recipe_image
    async def fail_generated(*_a, **_kw):
        raise AssertionError("Catalog dish with image_url must not hit generated_recipe_image")

    monkeypatch.setattr("yuxi.services.exclusive_plan_images.generated_recipe_image", fail_generated)
    dish_with_cover = {
        "file_id": "pg:tu-dou-dun-pai-gu",
        "recipe_id": "tu-dou-dun-pai-gu",
        "name": "土豆炖排骨",
        "ingredients": ["排骨 300克"],
        "steps": ["炖40分钟"],
        "source": {"file_id": "pg:tu-dou-dun-pai-gu", "chunk_id": CATALOG_SOURCE, "kb_id": CATALOG_SOURCE, "file_hash": "h", "chunks_hash": "c"},
        "image_url": "/minio/public/reference-recipes/catalog/frozen.jpg",
        "image_source": {"image_role": "reference", "label": "菜谱参考图"},
    }
    imgs = await cached_plan_images([dish_with_cover])
    assert imgs == [
        {
            "file_id": "pg:tu-dou-dun-pai-gu",
            "image_url": "/minio/public/reference-recipes/catalog/frozen.jpg",
            "image_source": {"image_role": "reference", "label": "菜谱参考图"},
        }
    ]


def test_planner_middleware_allows_agent_choice_across_menus_and_locks_selected_menu():
    ReferenceContextMiddleware = _load_reference_context_middleware()
    search_payload = {
        "items": [
            {"file_id": "pg:a1", "chunk_id": CATALOG_SOURCE, "name": "南瓜小米粥"},
            {"file_id": "pg:a2", "chunk_id": CATALOG_SOURCE, "name": "秋葵蒸蛋"},
            {"file_id": "pg:b1", "chunk_id": CATALOG_SOURCE, "name": "阳春面"},
            {"file_id": "pg:b2", "chunk_id": CATALOG_SOURCE, "name": "番茄炒蛋"},
        ],
        "menus": [
            [{"meal_type": "breakfast", "dishes": [{"file_id": "pg:a1", "chunk_id": CATALOG_SOURCE}, {"file_id": "pg:a2", "chunk_id": CATALOG_SOURCE}]}],
            [{"meal_type": "breakfast", "dishes": [{"file_id": "pg:b1", "chunk_id": CATALOG_SOURCE}, {"file_id": "pg:b2", "chunk_id": CATALOG_SOURCE}]}],
        ],
    }
    search_msg = ToolMessage(
        content=json.dumps(search_payload, ensure_ascii=False),
        name="search_reference_recipes",
        tool_call_id="call_1",
        status="success",
    )
    # 首次读取前返回全部两套备选菜单的首批
    missing, valid_batches = ReferenceContextMiddleware._reference_menu_missing_options([search_msg], [search_msg])
    assert len(valid_batches) == 2
    assert missing == valid_batches[0]
    assert ReferenceContextMiddleware._user_has_explicit_meal_preference(HumanMessage(content="明早想喝粥，清淡一点")) is True
    assert ReferenceContextMiddleware._user_has_explicit_meal_preference(HumanMessage(content="生成今日餐单")) is False

    # 当模型选定第 2 套并先打开了 pg:b1 后，中间件锁定第 2 套并要求打开剩余的 pg:b2
    read_msg = ToolMessage(
        content=json.dumps({"file_id": "pg:b1", "chunk_id": CATALOG_SOURCE}),
        name="read_reference_recipe",
        tool_call_id="call_2",
        status="success",
    )
    next_missing, next_batches = ReferenceContextMiddleware._reference_menu_missing_options(
        [search_msg, read_msg], [search_msg, read_msg]
    )
    assert next_missing == [{"file_id": "pg:b2", "chunk_id": CATALOG_SOURCE}]
    assert next_batches == [next_missing]


def test_planner_middleware_stops_forcing_reads_after_one_menu_completed_plus_extra_reads():
    """模型读齐某套完整菜单后，为优化搭配再多读其他备选菜谱时，不得误拦截保存或强迫读其余套。"""
    ReferenceContextMiddleware = _load_reference_context_middleware()

    def ref(i):
        return {"file_id": f"pg:d{i}", "chunk_id": CATALOG_SOURCE}

    search_payload = {
        "items": [{**ref(i), "name": f"菜{i}"} for i in range(1, 11)],
        "menus": [
            [{"meal_type": "lunch", "dishes": [ref(1), ref(2)]}],
            [{"meal_type": "lunch", "dishes": [ref(1), ref(3), ref(4)]}],
            [{"meal_type": "lunch", "dishes": [ref(1), ref(5), ref(6)]}],
        ],
    }
    search_msg = ToolMessage(
        content=json.dumps(search_payload, ensure_ascii=False),
        name="search_reference_recipes",
        tool_call_id="call_search",
        status="success",
    )
    # 1. 读完第 1 套完整菜单 {d1, d2}
    read_menu0 = ToolMessage(
        content=json.dumps({"items": [ref(1), ref(2)]}),
        name="read_reference_recipe",
        tool_call_id="call_read_1",
        status="success",
    )
    assert ReferenceContextMiddleware._reference_menu_missing_options(
        [search_msg, read_menu0], [search_msg, read_menu0]
    ) == ([], [])

    # 2. 模型再跨套多读 d3（来自 menu[1]）和 d5（来自 menu[2]），此时 opened={d1,d2,d3,d5} 不是任何单套子集
    #    但 menu[0] 已完整读齐，仍必须返回 ([], [])，不得强迫继续读 d4 或 d6
    read_extra = ToolMessage(
        content=json.dumps({"items": [ref(3), ref(5)]}),
        name="read_reference_recipe",
        tool_call_id="call_read_2",
        status="success",
    )
    assert ReferenceContextMiddleware._reference_menu_missing_options(
        [search_msg, read_menu0, read_extra], [search_msg, read_menu0, read_extra]
    ) == ([], [])


def test_same_reference_document_ignores_profile_and_breakfast_porridge_check():
    from yuxi.services.reference_meal_composition import REFERENCE_MEAL_POLICY_VERSION
    from yuxi.services.reference_meal_plan_service import reference_recipe_check, same_reference_document

    fresh = {
        "scope": "reference_recipe",
        "file_id": "pg:sweet-potato-porridge",
        "chunk_id": CATALOG_SOURCE,
        "kb_id": CATALOG_SOURCE,
        "recipe_id": "sweet-potato-porridge",
        "filename": "红薯小米粥.md",
        "file_hash": "hash_a",
        "chunks_hash": "chunk_a",
        "content": "# 红薯小米粥\n## 食材\n- 小米 50克\n- 红薯 100克\n## 做法\n- 煮粥。",
        "catalog_cover": {"sha256": "0" * 64, "label": "菜谱参考图"},
        "profile": {
            "recipe_id": "sweet-potato-porridge",
            "meal_slots": ("breakfast", "lunch", "dinner"),
            "dish_role": "staple_light",
            "cuisine_tags": ("家常菜",),
        },
    }
    # JSON 往返后 profile 内 tuple 变 list，仍必须通过原文回执一致校验
    roundtripped = json.loads(json.dumps(fresh, ensure_ascii=False))
    assert same_reference_document(fresh, roundtripped) is True
    # 历史会话回执不含 profile 字段也必须兼容通过
    legacy_receipt = {k: v for k, v in roundtripped.items() if k != "profile"}
    assert same_reference_document(fresh, legacy_receipt) is True
    # 真正篡改正文或哈希仍必须拦截
    tampered = {**roundtripped, "content": roundtripped["content"] + "\n- 花生 10克"}
    assert same_reference_document(fresh, tampered) is False

    # 早餐语境下 read_reference_recipe 校验允许小米粥，午晚餐仍拦截
    porridge = "# 小米粥\n## 食材\n- 小米 80克\n- 水 600毫升\n## 做法\n- 熬煮成粥。"
    ok = reference_recipe_check(porridge, [], policy_version=REFERENCE_MEAL_POLICY_VERSION, meal_type="breakfast")
    assert ok["name"] == "小米粥"
    with pytest.raises(HealthVisionError, match="自行准备"):
        reference_recipe_check(porridge, [], policy_version=REFERENCE_MEAL_POLICY_VERSION, meal_type="lunch")


def test_v2_profiles_breakfast_cleanup_and_13_fixes():
    profiles = bundled_recipe_profiles()
    assert len(profiles) == 1020
    assert all(p["profile_version"] == 2 for p in profiles.values())
    assert all(p["content_hash"] != "pending_pg_sync" for p in profiles.values())

    # 午晚餐热炒/蒜蓉/蚝油/上汤青菜已彻底移出早餐
    for stir_fry_veg in (
        "garlic-spinach",
        "lxj-home-104",          # 蒜泥菠菜
        "spinach-superior-soup", # 上汤菠菜
        "garlic-broccoli",
        "garlic-water-spinach",
        "lxj-home-112",          # 清炒菜心
        "stir-fried-romaine",    # 清炒油麦菜
        "oyster-sauce-lettuce",  # 蚝油生菜
    ):
        p = profiles[stir_fry_veg]
        assert "breakfast" not in p["meal_slots"], stir_fry_veg
        assert "lunch" in p["meal_slots"] and "dinner" in p["meal_slots"]

    # 13 处误分类精准修正
    assert profiles["lxj-snack-5"]["is_meal_dish"] is False
    assert profiles["lxj-snack-5"]["non_meal_category"] == "snack"
    assert profiles["xj-38"]["is_meal_dish"] is False
    assert profiles["xj-38"]["non_meal_category"] == "dessert_sweet"
    for snail_id in ("min-35", "xiang2-21"):
        assert profiles[snail_id]["dish_role"] == "protein_main"
        assert profiles[snail_id]["meal_slots"] == ("lunch", "dinner")
    assert profiles["lxj-home-90"]["heaviness"] == "medium"
    assert profiles["lxj-home-90"]["meal_slots"] == ("lunch", "dinner")
    for bread_id in ("min-39", "sesame-flatbread", "pumpkin-pancake", "shan-33"):
        assert profiles[bread_id]["dish_role"] == "staple_light"
        assert "breakfast" in profiles[bread_id]["meal_slots"]
    for main_staple_id in ("sesame-sauce-cold-noodles", "yam-wood-ear-multigrain-rice", "multigrain-rice"):
        assert profiles[main_staple_id]["dish_role"] == "staple_main"
        assert profiles[main_staple_id]["meal_slots"] == ("lunch", "dinner")
    for no_bf_id in ("dian-35", "dian-38", "kb-file_c24326fa68d84096a2c7da036d78a8f8", "lxj-home-117"):
        assert "breakfast" not in profiles[no_bf_id]["meal_slots"]

    # 用户明确保留在早餐的 4 道主食 + 白名单清淡配粥小菜保持到位
    for kept_bf in ("dian-1", "oat-brown-rice", "db-31", "xj-37"):
        assert profiles[kept_bf]["dish_role"] == "staple_light"
        assert "breakfast" in profiles[kept_bf]["meal_slots"]
    assert "breakfast" in profiles["steamed-pumpkin"]["meal_slots"]
    for cold_side_id in ("lxj-home-93", "lxj-home-94", "lxj-home-95"):
        assert profiles[cold_side_id]["dish_role"] == "cold_side"
        assert "breakfast" in profiles[cold_side_id]["meal_slots"]
    # 鸡蛋类主食材识别不再被清洗表误删
    for egg_id in ("steamed-egg-custard", "plain-steamed-egg-custard", "tomato-scrambled-eggs"):
        assert "鸡蛋" in profiles[egg_id]["main_ingredients"]


def test_profile_scoring_ignores_legacy_keyword_bias_and_forbids_double_staple_breakfast():
    from yuxi.services.reference_meal_profile_engine import score_meal_combination

    rules = summarize_member_dietary_rules(
        [{"id": "m1", "goals": ["饮食均衡"], "dietary": {"cuisines": ["家常菜"], "tastePreferences": ["清淡"]}}]
    )
    spinach_prof = {
        "is_meal_dish": True, "is_herbal_therapy": False, "meal_slots": ("lunch", "dinner"),
        "dish_role": "vegetable", "heaviness": "light", "prep_time_band": "quick",
        "cuisine_tags": ("家常菜",), "flavor_tags": ("清淡",), "cooking_methods": ("炒",),
        "main_ingredients": ("菠菜",), "is_high_sugar": False, "is_high_sodium": False,
        "is_high_purine": False, "is_spicy": False,
    }
    lettuce_prof = {**spinach_prof, "main_ingredients": ("青菜油菜",)}
    # 有画像时不再叠加 legacy 文本分偏置
    assert score_dish_profile(spinach_prof, "lunch", rules, fallback_text_score=2) == score_dish_profile(
        lettuce_prof, "lunch", rules, fallback_text_score=0
    )
    # 无画像回退旧文本分仍保持兼容
    assert score_dish_profile(None, "lunch", rules, fallback_text_score=2) == 2

    # 早餐禁止双主食，且「轻主食 + 轻蛋白」组合评分高于「轻主食 + 配粥凉菜」
    bf_profiles = {
        "pg:s1": {**spinach_prof, "meal_slots": ("breakfast",), "dish_role": "staple_light", "main_ingredients": ("南瓜",)},
        "pg:s2": {**spinach_prof, "meal_slots": ("breakfast",), "dish_role": "staple_light", "main_ingredients": ("玉米",)},
        "pg:p1": {**spinach_prof, "meal_slots": ("breakfast",), "dish_role": "protein_light", "main_ingredients": ("鸡蛋",)},
        "pg:c1": {**spinach_prof, "meal_slots": ("breakfast",), "dish_role": "cold_side", "main_ingredients": ("海带紫菜",)},
    }
    double_staple_issues = meal_skeleton_issues(
        "breakfast", [{"file_id": "pg:s1", "name": "小米粥"}, {"file_id": "pg:s2", "name": "玉米饼"}], bf_profiles, rules
    )
    assert any("主食超过 1 样" in msg for msg in double_staple_issues)
    assert not meal_skeleton_issues(
        "breakfast", [{"file_id": "pg:s1", "name": "小米粥"}, {"file_id": "pg:p1", "name": "蒸蛋"}], bf_profiles, rules
    )
    assert not meal_skeleton_issues(
        "breakfast", [{"file_id": "pg:s1", "name": "小米粥"}, {"file_id": "pg:c1", "name": "凉拌海带丝"}], bf_profiles, rules
    )
    positions = {"pg:s1": 0, "pg:p1": 1, "pg:c1": 1}
    assert score_meal_combination(
        "breakfast", ({"file_id": "pg:s1"}, {"file_id": "pg:p1"}), positions, bf_profiles
    ) > score_meal_combination(
        "breakfast", ({"file_id": "pg:s1"}, {"file_id": "pg:c1"}), positions, bf_profiles
    )


def test_exclusive_bucket_caps_and_7day_diversity_with_real_v2_catalog():
    from collections import Counter

    from yuxi.services.exclusive_reference_plan import REFERENCE_POLICY

    assert REFERENCE_POLICY["hash"] == "exclusive-week-v5"

    all_profiles = bundled_recipe_profiles()
    # 使用全量 1,020 道真实 v2 画像构造完整文档池，验证候选分桶与 7 天终验多样性护栏
    docs = [
        _make_catalog_doc(rid, f"菜谱_{rid}", ["主料 100克", "配菜 50克"], ["快炒5分钟"])
        for rid in all_profiles
    ]
    profiles = {CATALOG_PREFIX + rid: prof for rid, prof in all_profiles.items()}
    selection = {
        "family_id": "fam_div",
        "plan_date": "2026-12-13",
        "participant_ids": ["m1"],
        "meal_types": ["breakfast", "lunch", "dinner"],
    }
    members = [{"id": "m1", "age_band": "18–64岁", "conditions": [], "goals": ["饮食均衡"], "dietary": {"cuisines": ["家常菜"], "tastePreferences": ["清淡"]}}]
    plan_context = {
        "current": {"members": members, "food_restrictions": [], "memory_restrictions": []},
        "documents": docs,
        "profiles": profiles,
        "translations_by_key": {},
    }
    variety = variety_context([], selection, members)
    pool = build_safe_recipe_pool(plan_context, {"items": []}, variety=variety)
    bucket_lists, _ = select_bucketed_candidates(pool, "economy", (1000, 2000), 1, 6, "div_seed")

    # 早餐桶按角色分层均衡（有轻主食、轻蛋白与少量配粥小菜），且虾/菠菜不垄断候选桶
    bf_roles = Counter(item["profile"]["dish_role"] for item in bucket_lists["breakfast"])
    assert bf_roles["staple_light"] >= 8
    assert bf_roles["protein_light"] >= 8
    assert bf_roles["cold_side"] + bf_roles["soup"] + bf_roles["vegetable"] <= 5
    veg_mains = Counter(
        item["profile"]["main_ingredients"][0]
        for item in bucket_lists["vegetable"]
        if item["profile"]["main_ingredients"]
    )
    pro_mains = Counter(
        item["profile"]["main_ingredients"][0]
        for item in bucket_lists["protein"]
        if item["profile"]["main_ingredients"]
    )
    assert max(veg_mains.values()) <= 2
    assert pro_mains["虾"] <= 2
    assert max(pro_mains.values()) <= 3

    # 模拟对抗性 LLM 草案：每天早餐企图塞双主食、每天午晚餐企图重复塞菠菜
    spinach_fids = [
        item["file_id"]
        for item in pool
        if item["profile"]["dish_role"] == "vegetable"
        and item["profile"]["main_ingredients"]
        and item["profile"]["main_ingredients"][0] == "菠菜"
    ]
    bf_staples = [item["file_id"] for item in bucket_lists["breakfast"] if item["profile"]["dish_role"] == "staple_light"]
    adversarial_draft = {
        "days": [
            {
                "day_no": d,
                "meals": [
                    {
                        "meal_type": "breakfast",
                        "dishes": [
                            {"file_id": bf_staples[(d * 2) % len(bf_staples)], "alternative_for": [], "replaces_file_id": None},
                            {"file_id": bf_staples[(d * 2 + 1) % len(bf_staples)], "alternative_for": [], "replaces_file_id": None},
                        ],
                    },
                    {
                        "meal_type": "lunch",
                        "dishes": [
                            {"file_id": spinach_fids[d % len(spinach_fids)], "alternative_for": [], "replaces_file_id": None},
                        ],
                    },
                    {
                        "meal_type": "dinner",
                        "dishes": [
                            {"file_id": spinach_fids[(d + 1) % len(spinach_fids)], "alternative_for": [], "replaces_file_id": None},
                        ],
                    },
                ],
            }
            for d in range(1, 8)
        ]
    }
    days = _repair_and_finalize_week(
        adversarial_draft,
        {},
        bucket_lists,
        pool,
        selection,
        date(2026, 12, 13),
        7,
        [],
        "div_seed",
        "economy",
        member_rules=variety["member_rules"],
    )
    assert len(days) == 7
    week_veg_counts = Counter()
    week_pro_counts = Counter()
    for _, _, day_meals in days:
        day_veg_seen = set()
        for meal in day_meals:
            roles = [profiles[d["file_id"]]["dish_role"] for d in meal["dishes"]]
            if meal["meal_type"] == "breakfast":
                assert roles.count("staple_light") == 1
                assert len(roles) == 2
            for d in meal["dishes"]:
                prof = profiles[d["file_id"]]
                mains = prof["main_ingredients"]
                if not mains:
                    continue
                primary = mains[0]
                if prof["dish_role"] in {"vegetable", "cold_side"}:
                    assert primary not in day_veg_seen, f"Same-day duplicate veg {primary}"
                    day_veg_seen.add(primary)
                    week_veg_counts[primary] += 1
                elif prof["dish_role"] in {"protein_main", "protein_light"}:
                    week_pro_counts[primary] += 1
    assert max(week_veg_counts.values()) <= 2
    assert week_pro_counts["虾"] <= 3
    for pro, cnt in week_pro_counts.items():
        assert cnt <= (5 if pro == "鸡蛋" else 4), f"Protein {pro} appeared {cnt} times"


def test_reference_menu_options_prefers_no_cross_meal_duplicate_vegetable():
    docs = [
        _make_catalog_doc("p-fish", "清蒸鲈鱼", ["鲈鱼 300克"], ["蒸10分钟"]),
        _make_catalog_doc("p-tofu", "家常豆腐", ["豆腐 250克"], ["烧8分钟"]),
        _make_catalog_doc("v-spinach1", "清炒菠菜", ["菠菜 250克"], ["炒3分钟"]),
        _make_catalog_doc("v-spinach2", "蒜蓉菠菜", ["菠菜 250克", "蒜 5克"], ["炒3分钟"]),
        _make_catalog_doc("v-broc", "清炒西兰花", ["西兰花 250克"], ["炒4分钟"]),
    ]
    base_prof = {
        "is_meal_dish": True, "is_herbal_therapy": False, "meal_slots": ("lunch", "dinner"),
        "heaviness": "light", "prep_time_band": "quick", "cuisine_tags": ("家常菜",),
        "flavor_tags": ("清淡",), "cooking_methods": ("炒",), "is_high_sugar": False,
        "is_high_sodium": False, "is_high_purine": False, "is_spicy": False,
    }
    profiles = {
        "pg:p-fish": {**base_prof, "dish_role": "protein_light", "main_ingredients": ("鱼",)},
        "pg:p-tofu": {**base_prof, "dish_role": "protein_light", "main_ingredients": ("豆腐豆制品",)},
        "pg:v-spinach1": {**base_prof, "dish_role": "vegetable", "main_ingredients": ("菠菜",)},
        "pg:v-spinach2": {**base_prof, "dish_role": "vegetable", "main_ingredients": ("菠菜",)},
        "pg:v-broc": {**base_prof, "dish_role": "vegetable", "main_ingredients": ("西兰花",)},
    }
    selection = {
        "family_id": "fam_veg",
        "plan_date": "2026-12-13",
        "participant_ids": ["m1"],
        "meal_types": ["lunch", "dinner"],
    }
    members = [{"id": "m1", "dietary": {"cuisines": ["家常菜"], "tastePreferences": ["清淡"]}}]
    variety = variety_context([], selection, members)
    ranked_lunch = [
        {"file_id": d["source"]["file_id"], "chunk_id": d["source"]["chunk_id"], "name": d["parsed"].name, "food_groups": d["food_groups"], "seasoning_only": False}
        for d in docs
    ]
    opts = reference_menu_options(
        [ranked_lunch],
        selection,
        [],
        (),
        "u1",
        ranked_by_meal={"lunch": [ranked_lunch], "dinner": [ranked_lunch]},
        profiles=profiles,
        member_rules=variety["member_rules"],
    )
    assert opts["menus"]
    first_menu = opts["menus"][0]
    veg_mains = [
        profiles[dish["file_id"]]["main_ingredients"][0]
        for meal in first_menu
        for dish in meal["dishes"]
        if profiles[dish["file_id"]]["dish_role"] == "vegetable"
    ]
    assert len(veg_mains) == len(set(veg_mains)), f"Expected distinct veg across meals, got {veg_mains}"


@pytest.mark.asyncio
async def test_pg_catalog_dishes_with_latin_words_skip_english_translation_guard():
    from yuxi.services.recipe_translation_service import attach_chinese_display, checked_chinese_display
    from yuxi.services.reference_meal_plan_service import checked_reference_meals
    from yuxi.services.reference_meal_plan_types import ReferenceMeal

    biang_content = "# biangbiang面\n## 食材\n- 宽面条 200克\n- 油泼辣子 15克\n## 做法\n- 水开下锅煮熟拌匀。"
    q_content = "# 柠檬鸡爪\n## 食材\n- 鸡爪 300克\n- 柠檬 1个\n## 做法\n- 捞出立刻浸冰水 15 分钟，让鸡爪更Q弹。"
    en_content = "# Chicken Salad\n## 食材\n- chicken breast 200g\n## 做法\n- toss with lemon juice."

    biang_dish = {
        "file_id": "pg:shan-2",
        "chunk_id": CATALOG_SOURCE,
        "name": "biangbiang面",
        "ingredients": ["宽面条 200克", "油泼辣子 15克"],
        "steps": ["水开下锅煮熟拌匀。"],
        "portion_quote": None,
        "nutrition_quote": None,
        "source": {
            "file_id": "pg:shan-2",
            "chunk_id": CATALOG_SOURCE,
            "kb_id": CATALOG_SOURCE,
            "filename": "biangbiang面.md",
            "file_hash": "h1",
            "chunks_hash": "c1",
        },
    }
    q_dish = {
        "file_id": "pg:lemon-chicken-feet",
        "chunk_id": CATALOG_SOURCE,
        "name": "柠檬鸡爪",
        "ingredients": ["鸡爪 300克", "柠檬 1个"],
        "steps": ["捞出立刻浸冰水 15 分钟，让鸡爪更Q弹。"],
        "portion_quote": None,
        "nutrition_quote": None,
        "source": {
            "file_id": "pg:lemon-chicken-feet",
            "chunk_id": CATALOG_SOURCE,
            "kb_id": CATALOG_SOURCE,
            "filename": "柠檬鸡爪.md",
            "file_hash": "h2",
            "chunks_hash": "c2",
        },
    }
    en_dish = {
        "file_id": "kb-en-1",
        "chunk_id": "chunk-1",
        "name": "Chicken Salad",
        "ingredients": ["chicken breast 200g"],
        "steps": ["toss with lemon juice."],
        "portion_quote": None,
        "nutrition_quote": None,
        "source": {
            "file_id": "kb-en-1",
            "chunk_id": "chunk-1",
            "kb_id": "kb_legacy",
            "filename": "salad.md",
            "file_hash": "h3",
            "chunks_hash": "c3",
        },
    }

    # 1. checked_chinese_display 放行 pg: 原生中文菜谱，继续严格拦截旧英文知识库菜谱
    assert checked_chinese_display(biang_dish, None)["name"] == "biangbiang面"
    assert checked_chinese_display(q_dish, None)["name"] == "柠檬鸡爪"
    with pytest.raises(HealthVisionError, match="英文菜谱缺少中文译文"):
        checked_chinese_display(en_dish, None)

    # 2. checked_reference_meals 在 require_translation=True 下放行 pg: biangbiang面 & Q弹
    docs = {
        ("pg:shan-2", CATALOG_SOURCE): {**biang_dish["source"], "content": biang_content},
        ("pg:lemon-chicken-feet", CATALOG_SOURCE): {**q_dish["source"], "content": q_content},
        ("kb-en-1", "chunk-1"): {**en_dish["source"], "content": en_content},
    }
    members = [{"id": "m1", "name": "成员A"}]
    meal = ReferenceMeal.model_validate(
        {
            "meal_type": "lunch",
            "dishes": [
                {
                    "file_id": "pg:shan-2",
                    "chunk_id": CATALOG_SOURCE,
                    "name": "biangbiang面",
                    "ingredients": ["宽面条 200克", "油泼辣子 15克"],
                    "steps": ["水开下锅煮熟拌匀。"],
                },
                {
                    "file_id": "pg:lemon-chicken-feet",
                    "chunk_id": CATALOG_SOURCE,
                    "name": "柠檬鸡爪",
                    "ingredients": ["鸡爪 300克", "柠檬 1个"],
                    "steps": ["捞出立刻浸冰水 15 分钟，让鸡爪更Q弹。"],
                },
            ],
        }
    )
    checked = checked_reference_meals(SimpleNamespace(meals=[meal]), docs, members, require_translation=True)
    assert [d["name"] for d in checked[0]["dishes"]] == ["biangbiang面", "柠檬鸡爪"]

    # 旧英文知识库菜谱无 display_zh 仍被拦截
    bad_meal = ReferenceMeal.model_validate(
        {
            "meal_type": "lunch",
            "dishes": [
                {
                    "file_id": "kb-en-1",
                    "chunk_id": "chunk-1",
                    "name": "Chicken Salad",
                    "ingredients": ["chicken breast 200g"],
                    "steps": ["toss with lemon juice."],
                }
            ],
        }
    )
    with pytest.raises(HealthVisionError, match="英文菜谱缺少中文译文"):
        checked_reference_meals(SimpleNamespace(meals=[bad_meal]), docs, members, require_translation=True)

    # 3. attach_chinese_display 对 pg: 菜谱不查库也不标 missing
    attached = await attach_chinese_display(None, {"meal_type": "lunch", "dishes": [biang_dish, q_dish]})
    assert all("translation_status" not in d for d in attached["dishes"])


def test_exclusive_ranking_cost_ignores_seasonings_and_stratifies_three_tiers():
    from decimal import Decimal

    from yuxi.services.exclusive_llm_planner import (
        collect_tier_dish_keys,
        estimate_dish_cost_profile,
        estimate_tier_week_cost_cent,
    )
    from yuxi.services.exclusive_reference_plan import recipe_cost_evidence, recipe_ranking_cost_estimate

    # 1. 严格采购核价继续保持诚实（缺盐/酵母或按"个"计量的鸡蛋仍返回 None），
    #    排菜专用估算跳过水/盐/酵母并按已匹配主食材单位克价汇总。
    catalog = {
        "items": [
            {
                "sku_id": "sku-egg",
                "product_name": "新鲜土鸡蛋",
                "sku_name": "500g",
                "price_cent": 1200,
                "sale_status": "available",
                "available_quantity": 50,
                "ingredients": [
                    {
                        "ingredient_id": "egg",
                        "ingredient_code": "鸡蛋",
                        "name": "鸡蛋",
                        "net_unit": "g",
                        "net_value": 500,
                        "review_status": "approved",
                    }
                ],
            },
            {
                "sku_id": "sku-chicken",
                "product_name": "鸡胸肉",
                "sku_name": "500g",
                "price_cent": 1800,
                "sale_status": "available",
                "available_quantity": 50,
                "ingredients": [
                    {
                        "ingredient_id": "chicken",
                        "ingredient_code": "鸡胸肉",
                        "name": "鸡胸肉",
                        "net_unit": "g",
                        "net_value": 500,
                        "review_status": "approved",
                    }
                ],
            },
            {
                "sku_id": "sku-beef",
                "product_name": "鲜牛肉",
                "sku_name": "500g",
                "price_cent": 4500,
                "sale_status": "available",
                "available_quantity": 50,
                "ingredients": [
                    {
                        "ingredient_id": "beef",
                        "ingredient_code": "牛肉",
                        "name": "牛肉",
                        "net_unit": "g",
                        "net_value": 500,
                        "review_status": "approved",
                    }
                ],
            },
        ]
    }
    egg_ing = ("鸡蛋 2 个", "温水 200 毫升", "盐 少许")
    assert recipe_cost_evidence(egg_ing, catalog) is None
    egg_rank = recipe_ranking_cost_estimate(egg_ing, catalog)
    assert egg_rank["total_main_count"] == 1
    assert egg_rank["matched_main_count"] == 1
    assert egg_rank["matched_cost_cent"] == Decimal("240")  # 100g / 500g * 1200

    beef_rank = recipe_ranking_cost_estimate(("牛肉 250 克", "葱花 少许", "生抽 10 毫升", "盐 2 克"), catalog)
    assert beef_rank["total_main_count"] == 1
    assert beef_rank["matched_main_count"] == 1
    assert beef_rank["matched_cost_cent"] == Decimal("2250")  # 250g / 500g * 4500

    # 2. 复现用户截图案例：馒头/鸡蛋羹 必须归经济档，鸡丝燕麦咸粥/丝瓜炒蛋 归标准档，滑蛋虾仁/三文鱼烘蛋 归品质档
    mantou_cent, mantou_tier, _ = estimate_dish_cost_profile(
        "馒头",
        ["中筋面粉 120 克", "酵母 2 克"],
        ["breakfast"],
        profile={"dish_role": "staple_light", "main_ingredients": ()},
    )
    egg_custard_cent, egg_tier, _ = estimate_dish_cost_profile(
        "鸡蛋羹",
        ["鸡蛋 3 个（约 150 克）", "温水 200 毫升"],
        ["breakfast"],
        profile={"dish_role": "protein_light", "main_ingredients": ("鸡蛋",)},
    )
    oat_chicken_cent, oat_tier, _ = estimate_dish_cost_profile(
        "鸡丝燕麦咸粥",
        ["即食燕麦片 40 克", "鸡胸肉 80 克"],
        ["breakfast"],
        profile={"dish_role": "staple_light", "main_ingredients": ("鸡肉",)},
    )
    loofah_egg_cent, loofah_tier, _ = estimate_dish_cost_profile(
        "丝瓜炒蛋",
        ["丝瓜 250 克", "鸡蛋 2 个"],
        ["breakfast"],
        profile={"dish_role": "protein_light", "main_ingredients": ("鸡蛋", "丝瓜")},
    )
    shrimp_egg_cent, shrimp_tier, _ = estimate_dish_cost_profile(
        "滑蛋虾仁",
        ["虾仁 150 克", "鸡蛋 2 个"],
        ["breakfast"],
        profile={"dish_role": "protein_light", "main_ingredients": ("虾", "鸡蛋")},
    )
    assert mantou_tier == 1 and egg_tier == 1
    assert oat_tier == 2 and loofah_tier == 2
    assert shrimp_tier == 3
    assert mantou_cent + egg_custard_cent < oat_chicken_cent + loofah_egg_cent < oat_chicken_cent + shrimp_egg_cent

    # 3. 1 分偏好差不能压过价格档位，但健康负分（不适宜慢病菜）仍排在健康正分后面
    pool_mini = [
        {
            "file_id": "pg:eco",
            "name": "鸡蛋羹",
            "buckets": ["protein"],
            "profile": {"dish_role": "protein_light", "main_ingredients": ("鸡蛋",)},
            "fit_score": 5,
            "est_cost_cent": Decimal("300"),
            "cost_tier": 1,
            "cost_tier_label": "经济",
            "safe_for_all": True,
        },
        {
            "file_id": "pg:pre",
            "name": "黑椒牛柳",
            "buckets": ["protein"],
            "profile": {"dish_role": "protein_main", "main_ingredients": ("牛肉",)},
            "fit_score": 6,  # 比鸡蛋羹高 1 分偏好，但属于品质档
            "est_cost_cent": Decimal("1600"),
            "cost_tier": 3,
            "cost_tier_label": "品质",
            "safe_for_all": True,
        },
        {
            "file_id": "pg:unhealthy_eco",
            "name": "重盐咸蛋",
            "buckets": ["protein"],
            "profile": {"dish_role": "protein_light", "main_ingredients": ("鸡蛋",)},
            "fit_score": -5,  # 慢病扣分
            "est_cost_cent": Decimal("200"),
            "cost_tier": 1,
            "cost_tier_label": "经济",
            "safe_for_all": True,
        },
    ]
    eco_buckets, _ = select_bucketed_candidates(pool_mini, "economy", (1000, 2000), 1, 6, "seed1")
    pre_buckets, _ = select_bucketed_candidates(pool_mini, "premium", (5000, 10000), 1, 6, "seed1")
    assert [x["file_id"] for x in eco_buckets["protein"]] == ["pg:eco", "pg:pre", "pg:unhealthy_eco"]
    assert [x["file_id"] for x in pre_buckets["protein"]] == ["pg:pre", "pg:eco", "pg:unhealthy_eco"]

    # 4. 真实 1,020 道 v2 画像全量跑三档 7 天：经济 < 标准 < 品质（整周及早餐均严格递增）且三档菜品 0 重叠！
    all_profiles = bundled_recipe_profiles()
    docs = [
        _make_catalog_doc(
            rid,
            prof["recipe_id"],
            [f"{m} 150克" for m in (prof.get("main_ingredients") or ("面粉",))],
            ["正常烹调"],
        )
        for rid, prof in all_profiles.items()
    ]
    profiles_map = {CATALOG_PREFIX + rid: prof for rid, prof in all_profiles.items()}
    selection = {
        "family_id": "fam_tier",
        "plan_date": "2026-12-14",
        "participant_ids": ["m1"],
        "meal_types": ["breakfast", "lunch", "dinner"],
    }
    members = [{"id": "m1", "age_band": "18–64岁", "conditions": [], "goals": ["饮食均衡"], "dietary": {"cuisines": ["家常菜"], "tastePreferences": ["清淡"]}}]
    plan_context = {
        "current": {"members": members, "food_restrictions": [], "memory_restrictions": []},
        "documents": docs,
        "profiles": profiles_map,
        "translations_by_key": {},
    }
    variety = variety_context([], selection, members)
    pool = build_safe_recipe_pool(plan_context, {"items": []}, variety=variety)
    pool_by_id = {c["file_id"]: c for c in pool}

    used_keys: set[str] = set()
    tier_days: dict[str, list[dict]] = {}
    tier_fids: dict[str, set[str]] = {}
    tier_total_costs: dict[str, Decimal] = {}
    tier_bf_costs: dict[str, Decimal] = {}

    for tier, bounds in (("economy", (1000, 2000)), ("standard", (3000, 5000)), ("premium", (5000, 10000))):
        b_lists, _ = select_bucketed_candidates(
            pool, tier, bounds, 1, 6, "tier_seed", excluded_dish_keys=used_keys
        )
        days = _repair_and_finalize_week(
            None,
            {},
            b_lists,
            pool,
            selection,
            date(2026, 12, 14),
            7,
            [],
            "tier_seed",
            tier,
            member_rules=variety["member_rules"],
            excluded_dish_keys=used_keys,
        )
        entries = [{"day": {"day_no": d_no, "plan_date": d_date}, "meals": d_meals} for d_no, d_date, d_meals in days]
        tier_days[tier] = entries
        tier_fids[tier] = {
            d["file_id"] for e in entries for m in e["meals"] for d in m["dishes"]
        }
        tier_total_costs[tier] = estimate_tier_week_cost_cent(entries, pool_by_id=pool_by_id)
        tier_bf_costs[tier] = sum(
            Decimal(pool_by_id[d["file_id"]]["est_cost_cent"])
            for e in entries
            for m in e["meals"]
            if m["meal_type"] == "breakfast"
            for d in m["dishes"]
        )
        used_keys.update(collect_tier_dish_keys(entries))

    # 三档之间完全无重复菜品
    assert not (tier_fids["economy"] & tier_fids["standard"])
    assert not (tier_fids["standard"] & tier_fids["premium"])
    assert not (tier_fids["economy"] & tier_fids["premium"])
    # 整周及早餐估算主料成本均严格满足 经济型 < 标准型 < 品质型
    assert tier_total_costs["economy"] < tier_total_costs["standard"] < tier_total_costs["premium"]
    assert tier_bf_costs["economy"] < tier_bf_costs["standard"] < tier_bf_costs["premium"]


def test_repair_prevents_dinner_staple_light_slot_deadlock_for_1_and_2_diners():
    """复现线上 17:44 故障：大模型在 2 道餐首槽选入 staple_light（或 3 道餐前两槽选 staple_light+soup）绝不能死锁 422。"""
    all_profiles = bundled_recipe_profiles()
    docs = [
        _make_catalog_doc(
            rid,
            f"菜_{rid}",
            [f"{m} 150克" for m in (prof.get("main_ingredients") or ("面粉",))],
            ["正常烹调"],
        )
        for rid, prof in all_profiles.items()
    ]
    profiles_map = {CATALOG_PREFIX + rid: prof for rid, prof in all_profiles.items()}
    staple_light_dinners = [
        CATALOG_PREFIX + rid
        for rid, p in all_profiles.items()
        if p["is_meal_dish"]
        and not p["is_herbal_therapy"]
        and "dinner" in p["meal_slots"]
        and p["dish_role"] == "staple_light"
    ]
    soup_dinners = [
        CATALOG_PREFIX + rid
        for rid, p in all_profiles.items()
        if p["is_meal_dish"]
        and not p["is_herbal_therapy"]
        and "dinner" in p["meal_slots"]
        and p["dish_role"] == "soup"
    ]
    assert staple_light_dinners and soup_dinners

    # 1. 单人家庭（每餐 2 道）：第 1~7 天晚餐首槽均故意塞 staple_light
    selection_1 = {
        "family_id": "fam_deadlock_1",
        "plan_date": "2026-12-14",
        "participant_ids": ["m1"],
        "meal_types": ["breakfast", "lunch", "dinner"],
    }
    members_1 = [{"id": "m1", "age_band": "18–64岁", "conditions": [], "goals": ["饮食均衡"], "dietary": {}}]
    ctx_1 = {
        "current": {"members": members_1, "food_restrictions": [], "memory_restrictions": []},
        "documents": docs,
        "profiles": profiles_map,
        "translations_by_key": {},
    }
    variety_1 = variety_context([], selection_1, members_1)
    pool_1 = build_safe_recipe_pool(ctx_1, {"items": []}, variety=variety_1)
    bl_1, _ = select_bucketed_candidates(pool_1, "standard", (3000, 5000), 1, 6, "dl_seed")
    draft_1 = {
        "days": [
            {
                "day_no": d,
                "meals": [
                    {
                        "meal_type": "dinner",
                        "dishes": [
                            {
                                "file_id": staple_light_dinners[d % len(staple_light_dinners)],
                                "alternative_for": [],
                                "replaces_file_id": None,
                            }
                        ],
                    }
                ],
            }
            for d in range(1, 8)
        ]
    }
    days_1 = _repair_and_finalize_week(
        draft_1,
        {},
        bl_1,
        pool_1,
        selection_1,
        date(2026, 12, 14),
        7,
        [],
        "dl_seed",
        "standard",
        member_rules=variety_1["member_rules"],
    )
    assert len(days_1) == 7
    for _, _, day_meals in days_1:
        dinner = next(m for m in day_meals if m["meal_type"] == "dinner")
        roles = [profiles_map[d["file_id"]]["dish_role"] for d in dinner["dishes"]]
        assert len(roles) == 2
        assert "staple_light" not in roles

    # 2. 双人家庭（午晚 3 道）：前两槽故意塞 staple_light + soup
    selection_2 = {
        "family_id": "fam_deadlock_2",
        "plan_date": "2026-12-14",
        "participant_ids": ["m1", "m2"],
        "meal_types": ["breakfast", "lunch", "dinner"],
    }
    members_2 = [
        {"id": "m1", "age_band": "18–64岁", "conditions": [], "goals": ["饮食均衡"], "dietary": {}},
        {"id": "m2", "age_band": "18–64岁", "conditions": [], "goals": ["饮食均衡"], "dietary": {}},
    ]
    ctx_2 = {
        "current": {"members": members_2, "food_restrictions": [], "memory_restrictions": []},
        "documents": docs,
        "profiles": profiles_map,
        "translations_by_key": {},
    }
    variety_2 = variety_context([], selection_2, members_2)
    pool_2 = build_safe_recipe_pool(ctx_2, {"items": []}, variety=variety_2)
    bl_2, _ = select_bucketed_candidates(pool_2, "standard", (3000, 5000), 2, 8, "dl_seed2")
    draft_2 = {
        "days": [
            {
                "day_no": d,
                "meals": [
                    {
                        "meal_type": "dinner",
                        "dishes": [
                            {
                                "file_id": staple_light_dinners[d % len(staple_light_dinners)],
                                "alternative_for": [],
                                "replaces_file_id": None,
                            },
                            {
                                "file_id": soup_dinners[d % len(soup_dinners)],
                                "alternative_for": [],
                                "replaces_file_id": None,
                            },
                        ],
                    }
                ],
            }
            for d in range(1, 8)
        ]
    }
    days_2 = _repair_and_finalize_week(
        draft_2,
        {},
        bl_2,
        pool_2,
        selection_2,
        date(2026, 12, 14),
        7,
        [],
        "dl_seed2",
        "standard",
        member_rules=variety_2["member_rules"],
    )
    assert len(days_2) == 7
