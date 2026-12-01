"""逐人熟食克数、原谱备菜量及确定性营养的边界。"""

from copy import deepcopy
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from yuxi.services.health_vision_types import HealthVisionError
from yuxi.services.reference_meal_plan_types import (
    ReferenceMeal,
    ReferencePlanDraft,
    ReferenceServingInput,
    ReferenceServingSuggestion,
)
from yuxi.services.reference_serving import checked_member_servings, normalize_reference_serving
from yuxi.services.reference_serving_nutrition import calculate_reference_nutrition

A = "00000000-0000-4000-8000-000000000001"
B = "00000000-0000-4000-8000-000000000002"


def suggestion():
    """模拟两位成员对同一道菜有不同的建议熟食份量。"""
    return {
        "ingredient_amounts": [
            {"position": 0, "amount": 100, "unit": "克"},
            {"position": 1, "amount": 200, "unit": "克"},
        ],
        "members": [{"member_id": A, "cooked_grams": 120}, {"member_id": B, "cooked_grams": 160}],
    }


def test_member_servings_preserve_identity_basis_and_estimate():
    value = ReferenceServingSuggestion.model_validate(suggestion())
    people = checked_member_servings(value, {A, B}, {A: "成员甲", B: "成员乙"}, required=True)
    assert [(p["name"], p["cooked_grams"]) for p in people] == [("成员甲", 120), ("成员乙", 160)]
    assert all(p["source"] == "model_estimate" and p["basis"] == "cooked_edible" for p in people)
    assert all(set(p) == {"member_id", "name", "cooked_grams", "basis", "source"} for p in people)


@pytest.mark.parametrize("fault", ["missing", "other_member"])
def test_servings_must_cover_exactly_the_actual_diners(fault):
    raw = suggestion()
    if fault == "missing":
        raw["members"] = raw["members"][:1]
    else:
        raw["members"][1]["member_id"] = "00000000-0000-4000-8000-000000000003"
    with pytest.raises(HealthVisionError, match="reference_amounts_invalid"):
        checked_member_servings(
            ReferenceServingSuggestion.model_validate(raw), {A, B}, {A: "甲", B: "乙"}, required=True
        )


@pytest.mark.parametrize(
    "fault", ["duplicate", "nan", "zero", "duplicate_ingredient", "model_nutrition", "description", "allocation"]
)
def test_model_cannot_submit_invalid_servings_or_obsolete_fields(fault):
    raw = suggestion()
    if fault == "duplicate":
        raw["members"][1]["member_id"] = A
    elif fault == "nan":
        raw["members"][0]["cooked_grams"] = float("nan")
    elif fault == "zero":
        raw["members"][0]["cooked_grams"] = 0
    elif fault == "model_nutrition":
        raw["members"][0]["nutrition"] = {"energyKcal": 100}
    elif fault == "description":
        raw["members"][0]["description"] = "按人分餐"
    elif fault == "allocation":
        raw["members"][0]["ingredient_amounts"] = raw["ingredient_amounts"]
    else:
        raw["ingredient_amounts"].append(deepcopy(raw["ingredient_amounts"][0]))
    with pytest.raises(ValidationError):
        ReferenceServingSuggestion.model_validate(raw)


def test_legacy_missing_servings_remain_readable_without_new_save_requirement():
    assert checked_member_servings(None, {A}, {A: "甲"}) == []


@pytest.mark.parametrize(
    "ingredient", ["盐 ½ 茶匙", "soy sauce 1 tablespoon", "生抽 １ 勺", "salt half a teaspoon", "1 tbsp生抽"]
)
@pytest.mark.parametrize("unit", ["克", "tablespoon"])
def test_spoon_recipe_amounts_do_not_become_numeric_suggestions(ingredient, unit):
    suggestion = ReferenceServingInput.model_validate({
        "ingredient_amounts": [{"position": 0, "amount": 1, "unit": unit}],
        "members": [{"member_id": A, "cooked_grams": 120}],
    })
    saved = normalize_reference_serving(suggestion, [ingredient], 0, 0)
    assert saved.ingredient_amounts == []
    assert saved.members[0].cooked_grams == 120


def test_whole_nutrition_uses_original_recipe_grams_and_preserves_unknown():
    recipe = SimpleNamespace(
        ingredients=[
            {"food": {"id": "meat"}, "grams": "100"},
            {"food": {"id": "vegetable"}, "grams": "200"},
        ],
        yield_grams=280,
    )
    foods = {
        "meat": SimpleNamespace(nutrients={"energy_kcal": 200, "protein_g": 20, "sodium_mg": 0}),
        "vegetable": SimpleNamespace(nutrients={"energy_kcal": 20, "protein_g": 2, "sodium_mg": 0}),
    }
    total = calculate_reference_nutrition(recipe, foods)
    assert total["energyKcal"] == 240
    assert total["proteinG"] == 24
    assert total["sodiumMg"] == 0
    assert total["fatG"] is None and total["fiberG"] is None
    assert total["basis"] == "whole_dish" and total["quantity_basis"] == "source_recipe"
    recipe.yield_grams = 1000
    assert calculate_reference_nutrition(recipe, foods) == total


def test_incomplete_recipe_ingredients_cannot_be_reported_as_whole_dish_nutrition():
    for ingredients in [[], [{"food": {"id": "unknown"}}]]:
        assert calculate_reference_nutrition(SimpleNamespace(ingredients=ingredients), {}) is None


def test_archive_preserves_nutrition_quantity_basis_without_mutating_legacy_data():
    """旧计划量保持原样，原食谱总量标记随公开快照保留。"""
    from yuxi.services.meal_archive_projection import archive_meal

    old = {"name": "旧菜", "nutrition_total": {"basis": "whole_dish", "energyKcal": 240}}
    current = {
        "name": "原谱菜",
        "nutrition_total": {"basis": "whole_dish", "quantity_basis": "source_recipe", "energyKcal": 580},
    }
    meal = {"meal_type": "dinner", "dishes": [old, current]}
    before = deepcopy(meal)
    saved = archive_meal(meal)
    assert saved["dishes"][0]["nutrition_total"] == old["nutrition_total"]
    assert saved["dishes"][1]["nutrition_total"]["quantity_basis"] == "source_recipe"
    assert meal == before


def test_shared_archive_never_contains_model_health_reasoning():
    """归档仅展示程序生成的原料分配，不复制模型接触过的健康资料。"""
    import json
    from yuxi.services.meal_archive_projection import archive_meal
    from yuxi.services.daily_meal_plan_service import shared_meal_view

    raw = suggestion()
    raw["members"][0]["description"] = "合成私密诊断及医嘱，不应出现在共享页"
    raw["members"][0]["ingredient_amounts"] = [{"position": 0, "amount": 80, "unit": "克"}]
    people = [{"member_id": A, "name": "甲", "cooked_grams": 120, "description": "公开原料甲"}]
    dish = {"name": "合成旧菜", "serving_suggestion": raw, "member_servings": people}
    meal = {"meal_type": "dinner", "members": [{"id": A, "name": "甲"}], "dishes": [dish]}
    for public in [archive_meal(meal), shared_meal_view(meal, meal["members"])]:
        assert "合成私密诊断" not in json.dumps(public, ensure_ascii=False)
        assert "公开原料甲" in json.dumps(public, ensure_ascii=False)
    assert raw["members"][0]["description"].startswith("合成私密诊断")


@pytest.mark.parametrize("recipe_id", [None, "synthetic-catalog-id"])
def test_new_save_checks_all_recipe_sources_for_missing_member_servings(recipe_id):
    from yuxi.services.reference_meal_plan_service import checked_reference_meals
    from yuxi.services.reference_serving import ReferenceServingError

    doc = {
        "file_id": "doc", "chunk_id": "chunk", "kb_id": "kb", "filename": "清粥.md",
        "file_hash": "hash", "chunks_hash": "chunks", "recipe_id": recipe_id,
        "content": "# 清粥\\n## 食材\\n- 大米100克\\n## 做法\\n- 加水煮熟",
    }
    doc["content"] = doc["content"].replace("\\n", "\n")
    recipe = {
        "file_id": "doc", "chunk_id": "chunk", "name": "清粥",
        "ingredients": ["大米100克"], "steps": ["加水煮熟"],
    }
    meal = ReferenceMeal.model_validate({"meal_type": "breakfast", "dishes": [recipe]})
    draft = SimpleNamespace(meals=[meal])
    documents = {("doc", "chunk"): doc}
    members = [{"id": A, "name": "甲", "dietary": {}}]
    with pytest.raises(ReferenceServingError) as caught:
        checked_reference_meals(draft, documents, members, require_translation=False, require_servings=True)
    assert [(issue["meal_index"], issue["dish_index"]) for issue in caught.value.issues] == [(0, 0)]
    value = suggestion()
    value["members"] = value["members"][:1]
    value["ingredient_amounts"] = value["ingredient_amounts"][:1]
    meal = ReferenceMeal.model_validate({"meal_type": "breakfast", "dishes": [{**recipe, "serving_suggestion": value}]})
    draft.meals = [meal]
    saved = checked_reference_meals(draft, documents, members, require_translation=False, require_servings=True)
    assert saved[0]["dishes"][0]["member_servings"][0]["member_id"] == A



def test_three_meals_keep_original_spoon_lines_and_save_without_numeric_estimates_for_them():
    from yuxi.services.reference_meal_plan_service import checked_reference_meals

    meals = []
    documents = {}
    for meal_type, ingredient, unit in (
        ("breakfast", "生抽 1 勺", "勺"),
        ("lunch", "淀粉 半小勺", "小勺"),
        ("dinner", "生抽 1 tbsp", "毫升"),
    ):
        dishes = []
        for num in range(2):
            dish_id = f"{meal_type}-{num}"
            name = f"合成菜{dish_id}"
            ingredients = ["大米 100克", ingredient]
            content = f"# {name}\n## 食材\n- {ingredients[0]}\n- {ingredients[1]}\n## 做法\n- 加水煮熟"
            dish = {
                "file_id": dish_id, "chunk_id": "chunk", "name": name,
                "ingredients": ingredients, "steps": ["加水煮熟"], "cooking_minutes": 18 + num,
                "serving_suggestion": {"members": [{"member_id": A, "cooked_grams": 120}]},
            }
            if num == 1:
                dish["serving_suggestion"]["ingredient_amounts"] = [
                    {"position": 0, "amount": 90, "unit": "克"},
                    {"position": 1, "amount": 1, "unit": unit},
                ]
            dishes.append(dish)
            documents[dish_id, "chunk"] = {
                "file_id": dish_id, "chunk_id": "chunk", "kb_id": "kb", "filename": f"{name}.md",
                "file_hash": "hash", "chunks_hash": "chunks", "content": content,
            }
        meals.append({"meal_type": meal_type, "dishes": dishes})

    draft = ReferencePlanDraft.model_validate({
        "meals": meals, "purchase_items": [],
        "purchase_gaps": [
            {"ingredient": ingredient, "reason": "no_match", "detail": "自行准备"}
            for ingredient in ["大米 100克", "生抽 1 勺", "淀粉 半小勺", "生抽 1 tbsp"]
        ],
    })
    members = [{"id": A, "name": "甲", "dietary": {}}]
    initial = checked_reference_meals(draft, documents, members, require_translation=False, require_servings=True)
    for source, saved in zip(meals, initial, strict=True):
        for original, result in zip(source["dishes"], saved["dishes"], strict=True):
            assert result["ingredients"] == original["ingredients"]
            assert result["cooking_minutes"] == original["cooking_minutes"]
            assert result["serving_suggestion"]["members"] == [{"member_id": A, "cooked_grams": 120}]
            assert result["member_servings"][0]["cooked_grams"] == 120
        plain, mixed = saved["dishes"]
        assert plain["portion_note"] == "用量参考原菜谱。"
        assert plain["serving_suggestion"]["ingredient_amounts"] == []
        assert mixed["serving_suggestion"]["ingredient_amounts"] == [{"position": 0, "amount": 90, "unit": "克"}]

    draft.meals[0].dishes[1].serving_suggestion.members.clear()
    draft.meals[0].dishes[1].serving_suggestion.ingredient_amounts[0].unit = "勺"
    from yuxi.services.reference_serving import ReferenceServingError

    with pytest.raises(ReferenceServingError) as error:
        checked_reference_meals(draft, documents, members, require_translation=False, require_servings=True)
    assert [(i["meal_index"], i["dish_index"], i["field"]) for i in error.value.issues] == [
        (0, 1, "ingredient_amounts[0].unit"), (0, 1, "members"),
    ]


@pytest.mark.parametrize("alternative_diner", [A, B])
def test_invalid_alternative_diner_fails_composition_before_serving_validation(alternative_diner):
    from yuxi.services.reference_meal_plan_service import checked_reference_meals

    dishes, documents = [], {}
    for key in ("shared", "alternate"):
        name = f"合成菜 {key}"
        ingredients = ["大米 100克"]
        steps = ["加水煮熟"]
        doc = {"file_id": key, "chunk_id": "chunk"}
        documents[key, "chunk"] = {
            **doc, "kb_id": "kb", "filename": f"{key}.md", "file_hash": "hash", "chunks_hash": "chunks",
            "content": f"# {name}\n## 食材\n- {ingredients[0]}\n## 做法\n- {steps[0]}",
        }
        dish = {
            **doc, "name": name, "ingredients": ingredients, "steps": steps,
            "serving_suggestion": {"members": [{"member_id": A, "cooked_grams": 120}]},
        }
        if key == "alternate":
            dish.update(alternative_for=[alternative_diner], replaces_file_id="shared")
            dish["serving_suggestion"]["members"][0]["member_id"] = alternative_diner
        dishes.append(dish)
    draft = SimpleNamespace(meals=[ReferenceMeal.model_validate({"meal_type": "breakfast", "dishes": dishes})])
    with pytest.raises(HealthVisionError, match="reference_meal_incomplete"):
        checked_reference_meals(
            draft, documents, [{"id": A, "name": "成员甲", "dietary": {}}],
            require_translation=False, require_servings=True,
        )
