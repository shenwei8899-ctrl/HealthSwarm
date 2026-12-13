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
