"""原谱选择装配的 schema、匹配及拒绝；不代替 PG、对象和 Worker 验收。"""

from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock
import json
import sys

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode
from langgraph.prebuilt.tool_node import ToolRuntime
from pydantic import ValidationError

from yuxi.agents.toolkits.meal_planner import save_reference_meal_plan
from yuxi.services import recipe_translation_service as translations, reference_meal_selection_service as selection
from yuxi.services.health_vision_types import HealthVisionError
from yuxi.services.reference_meal_plan_service import checked_reference_meals
from yuxi.services.reference_meal_plan_types import REFERENCE_TOOLS, ReferencePlanDraft
from yuxi.services.reference_recipe_matching import reference_candidate_key, reference_ingredient_candidates

RAW = "# Rice\n\n## Ingredients\n- 100 g rice\n- 1 cup water\n\n## Directions\n1. Boil rice and water.\n"
SOURCE = {
    "file_id": "rice-file",
    "chunk_id": "rice-chunk",
    "kb_id": "recipe-kb",
    "filename": "Rice.md",
    "file_hash": "original-file-hash",
    "chunks_hash": "original-chunks-hash",
}
CHINESE = {
    "name": "米饭",
    "ingredients": ["100 g 大米", "1杯水"],
    "steps": ["将大米和水煮熟。"],
    "portion_quote": None,
    "nutrition_quote": None,
}


def payload():
    """模型只作来源选择，不重写原始字段。"""
    return {
        "use_read_recipes": True,
        "auto_purchase_matches": True,
        "meals": [{"meal_type": "breakfast", "dishes": [{"file_id": "rice-file", "chunk_id": "rice-chunk"}]}],
        "product_matches": [
            {"product_id": "rice-product", "candidate_keys": [reference_candidate_key("100 g rice")]}
        ],
    }


def legacy_payload():
    """旧 SKU 选择只用于覆盖历史匹配函数，不再进入新写入 schema。"""
    return {
        "purchase_items": [
            {"sku_id": "rice-sku", "quantity": 2, "candidate_keys": [reference_candidate_key("100 g rice")]}
        ],
    }


def legacy_choices(body=None):
    return [
        selection.ReferenceReadPurchase.model_validate(item)
        for item in (body or legacy_payload())["purchase_items"]
    ]


def product(sku_id="rice-sku", name="大米", price=800, product_id=None):
    """仅为词法匹配提供合成已读商品，价格不是营养事实。"""
    return {
        "sku_id": sku_id,
        "product_id": product_id or ("rice-product" if name == "大米" else sku_id.removesuffix("-sku") + "-product"),
        "product_name": name,
        "price_cent": price,
        "available_quantity": 10,
        "sale_status": "available",
    }


@pytest.mark.parametrize("flag", ["use_read_recipes", "auto_purchase_matches"])
@pytest.mark.parametrize("value", [None, False, 1, "true"])
def test_source_selection_requires_explicit_boolean_flags(flag, value):
    """两个分支开关都必须由调用方明确给出布尔真。"""
    body = payload()
    if value is None:
        body.pop(flag)
    else:
        body[flag] = value
    with pytest.raises(ValidationError):
        selection.ReferenceReadSelection.model_validate(body)


@pytest.mark.parametrize(
    "field,value",
    [("name", "invented"), ("ingredients", ["invented"]), ("steps", ["invented"]), ("portion_quote", "one")],
)
def test_selection_cannot_overwrite_source_quotes(field, value):
    """新分支不接受任何用来改写原文的字段。"""
    body = payload()
    body["meals"][0]["dishes"][0][field] = value
    with pytest.raises(ValidationError):
        selection.ReferenceReadSelection.model_validate(body)


def test_new_read_selection_rejects_legacy_sku_purchase_items():
    """新餐单只保存商品身份；SKU 级 purchase_items 仅供旧快照读取兼容。"""
    body = {
        "use_read_recipes": True,
        "auto_purchase_matches": True,
        "meals": payload()["meals"],
        "product_matches": [
            {
                "product_id": "rice-product",
                "candidate_keys": [reference_candidate_key("100 g rice")],
            }
        ],
        "purchase_items": legacy_payload()["purchase_items"],
    }

    with pytest.raises(ValidationError):
        selection.ReferenceReadSelection.model_validate(body)


@pytest.mark.parametrize("value", [True, 0, 100, "2", 1.5])
def test_packaging_quantity_is_explicit_bounded_integer(value):
    """布尔、字符串和越界数量不能作为包装选择。"""
    body = legacy_payload()
    body["purchase_items"][0]["quantity"] = value
    with pytest.raises(ValidationError):
        legacy_choices(body)


@pytest.mark.parametrize("target", ["meals", "product_matches"])
def test_duplicate_meal_or_product_cannot_hide_choices(target):
    """餐次与商品不能通过重复项覆盖已有决定。"""
    body = payload()
    body[target].append(deepcopy(body[target][0]))
    with pytest.raises(ValidationError):
        selection.ReferenceReadSelection.model_validate(body)


def test_ingredient_references_are_exact_and_gaps_preserve_real_status():
    """原文完整对应，水、缺货、待确认和可选缺口分别保存。"""
    ingredients = ["100 g rice", "1 cup water", "1 tomato", "1 tablespoon soy sauce", "parsley (optional)"]
    meals = [{"dishes": [{"ingredients": ingredients}]}]
    choices = legacy_choices()
    items, gaps = selection._purchase_choices(meals, choices, {"rice-sku": product()})
    assert items == [{"sku_id": "rice-sku", "quantity": 2, "ingredient_refs": ["100 g rice"]}]
    assert [(gap["ingredient"], gap["reason"]) for gap in gaps] == [
        ("1 cup water", "not_sold"),
        ("1 tomato", "no_match"),
        ("1 tablespoon soy sauce", "needs_confirmation"),
        ("parsley (optional)", "optional_not_selected"),
    ]
    assert ingredients == ["100 g rice", "1 cup water", "1 tomato", "1 tablespoon soy sauce", "parsley (optional)"]


def test_product_selection_keeps_all_specs_and_ignores_stock_until_purchase():
    ingredient = "100 g rice"
    key = reference_candidate_key(ingredient)
    meals = [{"dishes": [{"ingredients": [ingredient]}]}]
    group = {
        "product_id": "rice-product",
        "product_name": "大米",
        "ingredients": [{"name": "大米", "ingredient_code": "rice", "aliases": ["rice"]}],
        "skus": [
            {**product("rice-small"), "product_id": "rice-product", "sku_name": "500克"},
            {
                **product("rice-large"),
                "product_id": "rice-product",
                "sku_name": "1千克",
                "sale_status": "unavailable",
                "available_quantity": 0,
            },
        ],
    }
    choices = selection.ReferenceReadSelection.model_validate(
        {
            "use_read_recipes": True,
            "auto_purchase_matches": True,
            "meals": payload()["meals"],
            "product_matches": [{"product_id": "rice-product", "candidate_keys": [key]}],
        }
    ).product_matches

    items, gaps = selection._product_choices(
        meals,
        choices,
        {"rice-product": group},
        issued_candidates={key: {"rice-product"}},
    )

    assert items == [{"product_id": "rice-product", "ingredient_refs": [ingredient]}]
    assert gaps == []


def test_product_selection_rejects_an_explicitly_empty_issued_candidate_set():
    """原谱回执明确没有候选商品时，不能用稍后重算结果绕过签发边界。"""
    ingredient = "100 g rice"
    key = reference_candidate_key(ingredient)
    meals = [{"dishes": [{"ingredients": [ingredient]}]}]
    group = {
        "product_id": "rice-product",
        "product_name": "大米",
        "ingredients": [{"name": "大米", "ingredient_code": "rice", "aliases": ["rice"]}],
        "skus": [{**product("rice-small"), "product_id": "rice-product", "sku_name": "500克"}],
    }
    choices = selection.ReferenceReadSelection.model_validate(
        {
            "use_read_recipes": True,
            "auto_purchase_matches": True,
            "meals": payload()["meals"],
            "product_matches": [{"product_id": "rice-product", "candidate_keys": [key]}],
        }
    ).product_matches

    with pytest.raises(HealthVisionError) as failed:
        selection._product_choices(
            meals,
            choices,
            {"rice-product": group},
            issued_candidates={key: set()},
        )

    assert failed.value.code == "reference_ingredient_mismatch"


@pytest.mark.parametrize("issued", [[], ["one"], ["one", "two"]])
def test_omitted_product_uses_current_issued_same_food_candidate(issued):
    """多个合法同类商品可稳定推荐一个；交集为空仍拒绝。"""
    ingredient = "100 g rice"
    key = reference_candidate_key(ingredient)
    groups = {
        pid: {"product_id": pid, "product_name": "大米", "skus": [product(product_id=pid)]}
        for pid in ("one", "two")
    }
    args = ([{"dishes": [{"ingredients": [ingredient]}]}], [], groups)
    if issued:
        assert selection._product_choices(*args, issued_candidates={key: set(issued)}) == (
            [{"product_id": "one", "ingredient_refs": [ingredient]}], []
        )
    else:
        with pytest.raises(HealthVisionError, match="reference_ingredient_mismatch"):
            selection._product_choices(*args, issued_candidates={key: set(issued)})


def test_available_required_product_without_quantity_cannot_be_called_a_gap():
    """已知有对应商品时不能为省略包装选择伪造无匹配。"""
    meals = [{"dishes": [{"ingredients": ["100 g rice", "1 tomato"]}]}]
    choices = legacy_choices()
    seen = {"rice-sku": product(), "tomato-sku": product("tomato-sku", "番茄")}
    with pytest.raises(HealthVisionError) as failed:
        selection._purchase_choices(meals, choices, seen)
    assert failed.value.code == "reference_ingredient_mismatch"


def test_retry_turns_unresolved_candidate_into_self_purchase_instead_of_guessing():
    """Agent 修正后仍漏选时，后台保留餐单但不擅自选商品或包装数量。"""
    meals = [{"dishes": [{"ingredients": ["100 g rice", "1 tomato"]}]}]
    body = legacy_payload()
    body["purchase_items"].append({"sku_id": "unknown-sku", "quantity": 3, "candidate_keys": ["ingredient:invalid"]})
    choices = legacy_choices(body)
    seen = {
        "rice-sku": product(),
        "tomato-expensive": product("tomato-expensive", "番茄", 900),
        "tomato-cheap": product("tomato-cheap", "番茄", 500),
        "unknown-sku": product("unknown-sku", "未识别原料", 100),
    }
    items, gaps = selection._purchase_choices(meals, choices, seen, allow_purchase_fallback=True)
    assert items == [{"sku_id": "rice-sku", "quantity": 2, "ingredient_refs": ["100 g rice"]}]
    assert [(gap["ingredient"], gap["reason"]) for gap in gaps] == [("1 tomato", "needs_confirmation")]


def test_optional_product_can_remain_unselected_even_when_available():
    """原谱可选食材不因商城有货变成强制采购。"""
    meals = [{"dishes": [{"ingredients": ["100 g rice", "1 tomato (optional)"]}]}]
    choices = legacy_choices()
    seen = {"rice-sku": product(), "tomato-sku": product("tomato-sku", "番茄")}
    items, gaps = selection._purchase_choices(meals, choices, seen)
    assert len(items) == 1 and gaps[0]["reason"] == "optional_not_selected"


def test_explicit_valid_alternative_sku_is_used_instead_of_guessing_cheapest():
    """相同食材的合法已读规格尊重明确选择及数量。"""
    meals = [{"dishes": [{"ingredients": ["100 g rice"]}]}]
    body = legacy_payload()
    body["purchase_items"] = [
        {"sku_id": "chosen", "quantity": 3, "candidate_keys": [reference_candidate_key("100 g rice")]}
    ]
    seen = {"cheap": product("cheap", price=100), "chosen": product("chosen", price=200)}
    items, gaps = selection._purchase_choices(
        meals, legacy_choices(body), seen
    )
    assert items == [{"sku_id": "chosen", "quantity": 3, "ingredient_refs": ["100 g rice"]}]
    assert gaps == []


def test_selected_sku_must_belong_to_candidate_group_issued_in_recipe_receipt():
    """即使后来读取到同名 SKU，也不能越过菜谱回执原先签发的候选边界。"""
    ingredient = "100 g rice"
    key = reference_candidate_key(ingredient)
    meals = [{"dishes": [{"ingredients": [ingredient]}]}]
    body = legacy_payload()
    body["purchase_items"] = [{"sku_id": "rice-new", "quantity": 1, "candidate_keys": [key]}]
    choices = legacy_choices(body)
    seen = {"rice-old": product("rice-old"), "rice-new": product("rice-new")}
    with pytest.raises(HealthVisionError) as failed:
        selection._purchase_choices(meals, choices, seen, issued_candidates={key: {"rice-old"}})
    assert failed.value.code == "reference_ingredient_mismatch"


def test_unused_sku_is_rejected_from_model_purchase_selection():
    """模型附带的多余规格没有服务端候选键，正常保存不能静默接受。"""
    meals = [{"dishes": [{"ingredients": ["100 g rice"]}]}]
    body = legacy_payload()
    body["purchase_items"].append({"sku_id": "tomato-sku", "quantity": 1, "candidate_keys": ["ingredient:unrelated"]})
    seen = {"rice-sku": product(), "tomato-sku": product("tomato-sku", "番茄")}
    with pytest.raises(HealthVisionError) as failed:
        selection._purchase_choices(meals, legacy_choices(body), seen)
    assert failed.value.code == "reference_ingredient_mismatch"


def test_two_valid_skus_for_one_ingredient_still_fail():
    """同一食材的第二个有效规格不能被当作无关选品静默删掉。"""
    body = legacy_payload()
    body["purchase_items"].append(
        {"sku_id": "rice-alt", "quantity": 3, "candidate_keys": [reference_candidate_key("100 g rice")]}
    )
    with pytest.raises(HealthVisionError) as failed:
        selection._purchase_choices(
            [{"dishes": [{"ingredients": ["100 g rice"]}]}],
            legacy_choices(body),
            {"rice-sku": product(), "rice-alt": product("rice-alt")},
        )
    assert failed.value.code == "reference_ingredient_mismatch"


def test_out_of_stock_same_food_cannot_become_self_prepare_gap():
    """目录已读的零库存同类规格不能被当成无关商品剔除。"""
    meals = [{"dishes": [{"ingredients": ["100 g rice", "1 tomato"]}]}]
    body = legacy_payload()
    body["purchase_items"].append(
        {"sku_id": "tomato-sku", "quantity": 1, "candidate_keys": [reference_candidate_key("1 tomato")]}
    )
    seen = {"rice-sku": product(), "tomato-sku": {**product("tomato-sku", "番茄"), "available_quantity": 0}}
    with pytest.raises(HealthVisionError) as failed:
        selection._purchase_choices(meals, legacy_choices(body), seen)
    assert failed.value.code == "reference_ingredient_mismatch"


def test_unrecognized_product_cannot_be_assumed_unrelated():
    """商品身份无法识别时不能擅自删除明确选择。"""
    meals = [{"dishes": [{"ingredients": ["100 g rice"]}]}]
    body = legacy_payload()
    body["purchase_items"].append({"sku_id": "unknown-sku", "quantity": 1, "candidate_keys": ["ingredient:unknown"]})
    seen = {"rice-sku": product(), "unknown-sku": product("unknown-sku", "未识别原料")}
    with pytest.raises(HealthVisionError) as failed:
        selection._purchase_choices(meals, legacy_choices(body), seen)
    assert failed.value.code == "reference_ingredient_mismatch"


def test_unrelated_sku_cannot_replace_required_product():
    """多余规格不能使缺少已知必需商品的餐单通过。"""
    meals = [{"dishes": [{"ingredients": ["100 g rice"]}]}]
    body = legacy_payload()
    body["purchase_items"] = [
        {"sku_id": "tomato-sku", "quantity": 1, "candidate_keys": [reference_candidate_key("100 g rice")]}
    ]
    seen = {"rice-sku": product(), "tomato-sku": product("tomato-sku", "番茄")}
    with pytest.raises(HealthVisionError) as failed:
        selection._purchase_choices(meals, legacy_choices(body), seen)
    assert failed.value.code == "reference_ingredient_mismatch"


def test_no_matched_sku_becomes_self_purchase_instead_of_failing_plan():
    """没有同名商城商品时仍保存菜谱，并把原料明确标成自行购买。"""
    meals = [{"dishes": [{"ingredients": ["100 g rice"]}]}]
    body = legacy_payload()
    body["purchase_items"] = []
    items, gaps = selection._purchase_choices(
        meals,
        legacy_choices(body),
        {"tomato-sku": product("tomato-sku", "番茄")},
    )
    assert items == []
    assert gaps == [
        {
            "ingredient": "100 g rice",
            "reason": "no_match",
            "detail": "需自行购买：本轮已查询的商城商品名称中未找到对应食材。",
        }
    ]


def test_product_name_owns_candidate_matching_and_returns_every_available_sku():
    """候选只由商品名决定；详情冲突不改变同名候选，多规格全部交给 Agent 选择。"""
    products = [
        {
            **product("rice-small", "大米", 500),
            "sku_name": "500克",
            "net_content": {"value": 500, "unit": "g"},
            "product_description": "写着番茄也不能改变商品名身份",
            "ingredients": ["番茄"],
            "allergen_codes": ["花生"],
        },
        {
            **product("rice-large", "大米", 800),
            "sku_name": "1千克",
            "net_content": {"value": 1, "unit": "kg"},
        },
    ]
    groups = reference_ingredient_candidates(("100 g rice",), products)
    assert len(groups) == 1
    assert {key: groups[0][key] for key in ("candidate_key", "ingredient", "food", "status")} == {
        "candidate_key": reference_candidate_key("100 g rice"),
        "ingredient": "100 g rice",
        "food": "大米",
        "status": "matched",
    }
    assert [item["sku_id"] for item in groups[0]["candidate_skus"]] == ["rice-small", "rice-large"]
    assert len(groups[0]["candidate_products"]) == 1
    candidate_product = groups[0]["candidate_products"][0]
    assert candidate_product["product_id"] == "rice-product"
    assert candidate_product["product_name"] == "大米"
    assert [sku["sku_id"] for sku in candidate_product["skus"]] == ["rice-small", "rice-large"]


def test_ambiguous_recipe_ingredient_does_not_guess_a_product_name():
    """菜谱写替代关系时不猜商城商品，保持自行购买待核对。"""
    groups = reference_ingredient_candidates(("1 tbsp vegetable or peanut oil",), [product("oil", "橄榄油")])
    assert groups == [
        {
            "candidate_key": reference_candidate_key("1 tbsp vegetable or peanut oil"),
            "ingredient": "1 tbsp vegetable or peanut oil",
            "food": None,
            "status": "needs_confirmation",
            "candidate_skus": [],
            "candidate_products": [],
        }
    ]


@pytest.fixture
def assembly(monkeypatch):
    """隔离数据库和授权依赖，保留真实 parser、DTO 与采购匹配。"""
    document = {"scope": "reference_recipe", **SOURCE, "content": RAW}
    opened = {
        **deepcopy(document),
        "recipe_check": {
            "ingredient_matches": reference_ingredient_candidates(("100 g rice", "1 cup water"), [product()])
        },
    }
    state = SimpleNamespace(
        document=document,
        documents={("rice-file", "rice-chunk"): document},
        ingredient_check=opened["recipe_check"],
        opened=[opened],
        selected_meals=["breakfast"],
        participant_ids=["00000000-0000-4000-8000-000000000001"],
        products=[product()],
        context=SimpleNamespace(uid="synthetic-user"),
        cached=None,
    )
    run = SimpleNamespace(id="synthetic-run")

    @asynccontextmanager
    async def session():
        """只提供合成会话，不接触真实数据库。"""
        yield "synthetic-session"

    async def current(*args):
        """当前餐次选择由合成服务边界提供。"""
        return {"selection": {"meal_types": state.selected_meals, "participant_ids": state.participant_ids}}

    async def receipts(db, selected_run, tool):
        """不同工具的成功回执只属于所选合成 Run。"""
        assert db == "synthetic-session" and selected_run is run
        return state.opened if tool == "read_reference_recipe" else [{"catalog": state.products}]

    async def fresh(db, file_id, chunk_id):
        """模拟对象重读，不替代真实原始字节验收。"""
        return deepcopy(state.documents[(file_id, chunk_id)])

    fake_service = ModuleType("yuxi.services.reference_meal_plan_service")
    fake_service.bound_reference_context = current
    fake_service.tool_payloads = receipts
    fake_service.recipe_document = fresh
    fake_service.same_reference_document = lambda doc, receipt: all(
        receipt.get(key) == value for key, value in doc.items()
    )
    fake_planner = ModuleType("yuxi.services.health_meal_plan_service")
    fake_planner.require_planner_run = AsyncMock(return_value=(run, SimpleNamespace(initial_planner_selection={})))
    fake_manager = ModuleType("yuxi.storage.postgres.manager")
    fake_manager.pg_manager = SimpleNamespace(get_async_session_context=session)
    monkeypatch.setitem(sys.modules, fake_service.__name__, fake_service)
    monkeypatch.setitem(sys.modules, fake_planner.__name__, fake_planner)
    monkeypatch.setitem(sys.modules, fake_manager.__name__, fake_manager)
    monkeypatch.setattr(translations, "cached_chinese_display", AsyncMock(side_effect=lambda *args: state.cached))
    return state


@dataclass
class SaveContext:
    """合成保存请求的身份与工具配置。"""

    uid: str = "synthetic-user"
    request_id: str = "synthetic-request"
    tools: tuple = REFERENCE_TOOLS


def selection_with_options(assembly, meal_dish_counts):
    """建立不同原谱与真实的菜谱选项映射。"""
    chosen = payload()
    chosen["meals"] = []
    assembly.selected_meals = list(meal_dish_counts)
    assembly.opened.clear()
    for meal_type, count in meal_dish_counts.items():
        dishes = []
        for _ in range(count):
            index = len(assembly.opened)
            dish_id = f"test-recipe-{index}"
            option = f"r{index:016x}"
            document = {
                **assembly.document, "file_id": dish_id, "chunk_id": f"chunk-{index}",
                "content": RAW.replace("# Rice", f"# Rice {index}"),
            }
            assembly.documents[dish_id, document["chunk_id"]] = document
            assembly.opened.append({
                **document, "recipe_option": option, "recipe_check": deepcopy(assembly.ingredient_check),
            })
            dishes.append({
                "recipe_option": option, "cooking_minutes": index + 10,
                "serving_suggestion": serving_for(assembly.participant_ids),
            })
        chosen["meals"].append({"meal_type": meal_type, "dishes": dishes})
    return chosen


def serving_for(member_ids):
    return {"members": [{"member_id": member, "cooked_grams": 123} for member in member_ids]}


def checked_servings(assembly, draft):
    members = [{"id": member, "name": f"成员{i}"} for i, member in enumerate(assembly.participant_ids)]
    return checked_reference_meals(draft, assembly.documents, members, require_translation=False, require_servings=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_file_ids", [False, True])
async def test_single_diner_cross_meal_replacement_recovers_all_six_dishes(assembly, legacy_file_ids):
    chosen = selection_with_options(assembly, {"breakfast": 2, "lunch": 2, "dinner": 2})
    dishes = [dish for meal in chosen["meals"] for dish in meal["dishes"]]
    if legacy_file_ids:
        for dish, document in zip(dishes, assembly.opened, strict=True):
            dish.pop("recipe_option")
            dish.update(file_id=document["file_id"], chunk_id=document["chunk_id"])
        dishes[5]["replaces_file_id"] = dishes[2]["file_id"]
    else:
        dishes[5]["replaces_recipe_option"] = dishes[2]["recipe_option"]

    async def save(context, draft):
        return {"preview_id": "synthetic-preview", "meals": checked_servings(assembly, draft)}

    saved = AsyncMock(side_effect=save)
    sys.modules["yuxi.services.reference_meal_plan_service"].save_reference_plan = saved
    context = SaveContext()
    graph = StateGraph(MessagesState, context_schema=SaveContext)
    graph.add_node("tools", ToolNode([save_reference_meal_plan]))
    graph.add_edge(START, "tools")
    graph.add_edge("tools", END)
    compiled = graph.compile()
    human = HumanMessage("合成单人三餐", additional_kwargs={"health_request_id": context.request_id})
    first = AIMessage(content="", tool_calls=[
        {"id": "first", "name": save_reference_meal_plan.name, "args": {"read_selection": chosen}}
    ])
    state = await compiled.ainvoke({"messages": [human, first]}, context=context)
    feedback = state["messages"][-1]
    assert isinstance(feedback, ToolMessage) and feedback.status == "error"
    error = json.loads(feedback.content)
    assert error["error_code"] == "reference_replacement_invalid"
    assert [(issue["meal_index"], issue["dish_index"], issue["field"]) for issue in error["issues"]] == [
        (2, 1, "replacement")
    ]
    saved.assert_not_awaited()

    repair = AIMessage(content="", tool_calls=[{
        "id": "repair", "name": save_reference_meal_plan.name,
        "args": {"replacement_correction": [{"meal_index": 2, "dish_index": 1, "replacement": None}]},
    }])
    state = await compiled.ainvoke({"messages": [*state["messages"], repair]}, context=context)
    receipt = state["messages"][-1]
    assert isinstance(receipt, ToolMessage) and receipt.status == "success"
    assert json.loads(receipt.content)["preview_id"] == "synthetic-preview"
    saved.assert_awaited_once()
    persisted = saved.await_args.args[1]
    assert len(persisted.product_matches) == 1
    assert [len(meal.dishes) for meal in persisted.meals] == [2, 2, 2]
    for index, dish in enumerate(dish for meal in persisted.meals for dish in meal.dishes):
        assert dish.file_id == assembly.opened[index]["file_id"] and dish.cooking_minutes == index + 10
        assert not dish.alternative_for and dish.replaces_file_id is None
        assert dish.serving_suggestion.members[0].cooked_grams == 123


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target, members, other_target, other_members, expected",
    [
        (4, [0], None, [], [(2, "target_dish_index")]),
        (2, [0], None, [], [(2, "target_dish_index")]),
        (0, [2], None, [], [(2, "member_ids")]),
        (0, [0, 0], None, [], [(2, "member_ids")]),
        (0, [0, 1], None, [], [(2, "member_ids")]),
        (0, [0], 0, [0], [(3, "member_ids")]),
        (0, [0], 0, [1], [(2, "member_ids"), (3, "member_ids")]),
        (0, [0], 2, [1], [(3, "target_dish_index")]),
    ],
)
async def test_multi_diner_replacement_rejects_invalid_dish_or_members(
    assembly, target, members, other_target, other_members, expected
):
    people = [f"00000000-0000-4000-8000-{i:012d}" for i in range(1, 4)]
    assembly.participant_ids = people[:2]
    chosen = selection_with_options(assembly, {"breakfast": 4, "lunch": 4})
    dishes = chosen["meals"][1]["dishes"]
    dishes[2]["replacement"] = {"target_dish_index": target, "member_ids": [people[i] for i in members]}
    if other_target is not None:
        dishes[3]["replacement"] = {"target_dish_index": other_target, "member_ids": [people[i] for i in other_members]}

    with pytest.raises(selection.ReferenceReplacementError) as rejected:
        await selection.assemble_reference_selection(assembly.context, chosen)
    assert [
        (issue["dish_index"], issue["field"].removeprefix("replacement.")) for issue in rejected.value.issues
        if issue["meal_index"] == 1
    ] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_file_ids", [False, True])
async def test_multi_diner_repair_revalidates_both_actual_dish_servings(assembly, legacy_file_ids):
    first = assembly.participant_ids[0]
    second = "00000000-0000-4000-8000-000000000002"
    assembly.participant_ids.append(second)
    chosen = selection_with_options(assembly, {"breakfast": 3})
    dishes = chosen["meals"][0]["dishes"]
    if legacy_file_ids:
        for dish, document in zip(dishes, assembly.opened, strict=True):
            dish.pop("recipe_option")
            dish.update(file_id=document["file_id"], chunk_id=document["chunk_id"])
        dishes[2].update(alternative_for=[second], replaces_file_id=dishes[2]["file_id"])
    else:
        dishes[2]["replacement"] = {"target_dish_index": 2, "member_ids": [second]}
    dishes[2]["serving_suggestion"] = serving_for([first])

    async def save(context, draft):
        assert draft.meals[0].dishes[2].replaces_file_id == draft.meals[0].dishes[0].file_id
        assert list(map(str, draft.meals[0].dishes[2].alternative_for)) == [second]
        return {"preview_id": "synthetic-preview", "meals": checked_servings(assembly, draft)}

    saved = AsyncMock(side_effect=save)
    sys.modules["yuxi.services.reference_meal_plan_service"].save_reference_plan = saved
    context = SaveContext()
    messages = [HumanMessage("合成两人餐", additional_kwargs={"health_request_id": context.request_id})]

    async def submit(call_id, **args):
        messages.append(AIMessage(
            content="", tool_calls=[{"id": call_id, "name": save_reference_meal_plan.name, "args": args}]
        ))
        runtime = ToolRuntime({"messages": messages}, context, {}, lambda _: None, call_id, None)
        return await save_reference_meal_plan.coroutine(runtime=runtime, **args)

    rejected = await submit("invalid", read_selection=chosen)
    assert json.loads(rejected.content)["error_code"] == "reference_replacement_invalid"
    messages.append(rejected)
    stale = await submit("replacement", replacement_correction=[
        {"meal_index": 0, "dish_index": 2, "replacement": {"target_dish_index": 0, "member_ids": [second]}}
    ])
    issues = json.loads(stale.content)["issues"]
    assert [(issue["dish_index"], issue["field"]) for issue in issues] == [(0, "members"), (2, "members")]
    messages.append(stale)
    result = await submit("serving", serving_correction=[
        {"meal_index": 0, "dish_index": 0, "serving_suggestion": serving_for([first])},
        {"meal_index": 0, "dish_index": 2, "serving_suggestion": serving_for([second])},
    ])
    assert result["preview_id"] == "synthetic-preview" and saved.await_count == 2
    assert [
        [item["member_id"] for item in dish["serving_suggestion"]["members"]]
        for dish in result["meals"][0]["dishes"]
    ] == [[first], [first, second], [second]]


@pytest.mark.asyncio
async def test_read_selection_unconfirmed_chicken_sku_keeps_real_gap(assembly):
    """未证实的加工规格不进入采购，原谱食材保留待确认缺口。"""
    assembly.document["content"] = (
        "# Pan-Seared Chicken Breast\n\n## Ingredients\n"
        "- 2 boneless skinless chicken breasts\n- 1 clove garlic\n\n"
        "## Directions\n1. Cook chicken and garlic.\n"
    )
    assembly.products = [product("garlic-sku", "大蒜"), product("chicken-sku", "鸡胸肉")]
    assembly.opened = [
        {
            **deepcopy(assembly.document),
            "recipe_check": {
                "ingredient_matches": reference_ingredient_candidates(
                    ("2 boneless skinless chicken breasts", "1 clove garlic"), assembly.products
                )
            },
        }
    ]
    context = SaveContext()
    saved = AsyncMock(return_value={"preview_id": "synthetic-preview"})
    sys.modules["yuxi.services.reference_meal_plan_service"].save_reference_plan = saved
    graph = StateGraph(MessagesState, context_schema=SaveContext)
    graph.add_node("tools", ToolNode([save_reference_meal_plan]))
    graph.add_edge(START, "tools")
    graph.add_edge("tools", END)
    compiled = graph.compile()
    chosen = payload()
    chosen["product_matches"] = [
        {
            "product_id": "garlic-product",
            "candidate_keys": [reference_candidate_key("1 clove garlic")],
        },
    ]
    result = await compiled.ainvoke(
        {
            "messages": [
                HumanMessage("合成晚餐", additional_kwargs={"health_request_id": context.request_id}),
                AIMessage(
                    "",
                    tool_calls=[
                        {
                            "id": "first-save",
                            "name": "save_reference_meal_plan",
                            "args": {"read_selection": chosen},
                        }
                    ],
                ),
            ]
        },
        context=context,
    )
    assert result["messages"][-1].content == '{"preview_id": "synthetic-preview"}'
    saved.assert_awaited_once()
    draft = saved.await_args.args[1]
    assert [item.model_dump() for item in draft.product_matches] == [
        {
            "product_id": "garlic-product",
            "ingredient_refs": ["1 clove garlic"],
        }
    ]
    assert [(gap.ingredient, gap.reason) for gap in draft.purchase_gaps] == [
        ("2 boneless skinless chicken breasts", "needs_confirmation"),
    ]


@pytest.mark.asyncio
async def test_assembly_copies_full_parsed_source_and_keeps_missing_translation(assembly):
    """标准稿直接使用 parser 的完整字段，不伪造英文译文。"""
    from yuxi.services.recipe_translation_service import checked_chinese_display

    original = payload()
    result = await selection.assemble_reference_selection(assembly.context, original)
    assert isinstance(result, ReferencePlanDraft)
    dish = result.meals[0].dishes[0]
    assert (dish.name, dish.ingredients, dish.steps) == (
        "Rice",
        ["100 g rice", "1 cup water"],
        ["Boil rice and water."],
    )
    assert dish.display_zh is None
    assert result.product_matches[0].model_dump() == {
        "product_id": "rice-product",
        "ingredient_refs": ["100 g rice"],
    }
    assert [(gap.ingredient, gap.reason) for gap in result.purchase_gaps] == [("1 cup water", "not_sold")]
    assert original == payload()
    with pytest.raises(HealthVisionError) as failed:
        checked_chinese_display(dish.model_dump(exclude={"display_zh"}), None)
    assert failed.value.code == "recipe_translation_missing"


@pytest.mark.asyncio
async def test_assembly_allows_every_ingredient_to_be_self_purchased(assembly):
    """商城没有同名商品时，仍装配完整菜谱并保留全部自行购买缺口。"""
    body = payload()
    body["product_matches"] = []
    assembly.products = [product("tomato-sku", "番茄")]
    assembly.opened[0]["recipe_check"]["ingredient_matches"] = reference_ingredient_candidates(
        ("100 g rice", "1 cup water"), assembly.products
    )
    result = await selection.assemble_reference_selection(assembly.context, body)
    assert result.purchase_items == []
    assert [(gap.ingredient, gap.reason) for gap in result.purchase_gaps] == [
        ("100 g rice", "no_match"),
        ("1 cup water", "not_sold"),
    ]


@pytest.mark.asyncio
async def test_opened_recipe_authorizes_product_outside_first_category_even_without_stock(assembly):
    """原谱已签发的其他分类缺货商品仍可装配，购买时另验库存。"""
    assembly.products = [product("tomato-sku", "番茄")]
    rice = {**product(), "available_quantity": 0, "sale_status": "unavailable"}
    assembly.opened[0]["recipe_check"]["ingredient_matches"] = reference_ingredient_candidates(
        ("100 g rice", "1 cup water"), [rice]
    )
    result = await selection.assemble_reference_selection(assembly.context, payload())
    assert result.product_matches[0].product_id == "rice-product"
    assert result.purchase_items == []


@pytest.mark.asyncio
async def test_assembly_rejects_same_name_product_not_issued_by_opened_recipe(assembly):
    """后来读到的同名商品不能越过已打开菜谱当时签发的候选集合。"""
    key = reference_candidate_key("100 g rice")
    assembly.opened[0]["recipe_check"] = {
        "ingredient_matches": [
            {
                "candidate_key": key,
                "candidate_skus": [{"sku_id": "rice-old"}],
                "candidate_products": [{"product_id": "rice-old-product"}],
            }
        ]
    }
    assembly.products = [
        product("rice-old", product_id="rice-old-product"),
        product("rice-new", product_id="rice-new-product"),
    ]
    body = payload()
    body["product_matches"] = [{"product_id": "rice-new-product", "candidate_keys": [key]}]
    with pytest.raises(HealthVisionError) as failed:
        await selection.assemble_reference_selection(assembly.context, body)
    assert failed.value.code == "reference_ingredient_mismatch"


@pytest.mark.asyncio
async def test_all_three_meals_are_assembled_and_explicit_translation_is_preserved(assembly):
    """明确三餐得到完整标准稿，食材采购只映射一次。"""
    body = payload()
    body["meals"][0]["dishes"][0]["display_zh"] = CHINESE
    body["meals"][0]["dishes"][0]["cooking_minutes"] = 25
    body["meals"] = [{**deepcopy(body["meals"][0]), "meal_type": kind} for kind in ["breakfast", "lunch", "dinner"]]
    assembly.selected_meals = ["breakfast", "lunch", "dinner"]
    result = await selection.assemble_reference_selection(assembly.context, body)
    assert [meal.meal_type for meal in result.meals] == ["breakfast", "lunch", "dinner"]
    assert all(meal.dishes[0].display_zh.model_dump() == CHINESE for meal in result.meals)
    assert all(meal.dishes[0].cooking_minutes == 25 for meal in result.meals)
    translations.cached_chinese_display.assert_not_awaited()
    assert result.product_matches[0].product_id == "rice-product"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure,code",
    [
        ("unopened", "reference_receipt_invalid"),
        ("source", "source_invalidated"),
        ("review", "reference_quote_invalid"),
        ("parse", "reference_quote_invalid"),
        ("meal", "reference_meals_mismatch"),
        ("unread_product", "reference_product_changed"),
        ("no_products", "reference_product_required"),
        ("missing_candidates", "reference_receipt_invalid"),
    ],
)
async def test_assembly_rejects_missing_or_changed_authority(assembly, failure, code):
    """来源、餐次与商品边界失败时不产生可保存稿。"""
    body = payload()
    if failure == "unopened":
        assembly.opened = []
    elif failure == "source":
        assembly.document["file_hash"] = "changed"
    elif failure == "review":
        assembly.document["content"] += "\n## Notes\nAdd butter.\n"
        assembly.opened = [{**deepcopy(assembly.document), "recipe_check": {"ingredient_matches": []}}]
    elif failure == "parse":
        assembly.document["content"] = "only a directory"
        assembly.opened = [{**deepcopy(assembly.document), "recipe_check": {"ingredient_matches": []}}]
    elif failure == "meal":
        assembly.selected_meals = ["dinner"]
    elif failure == "unread_product":
        body["product_matches"][0]["product_id"] = "unread"
    elif failure == "missing_candidates":
        assembly.opened[0].pop("recipe_check")
    else:
        assembly.products = []
        assembly.opened[0]["recipe_check"]["ingredient_matches"] = []
    with pytest.raises(HealthVisionError) as failed:
        await selection.assemble_reference_selection(assembly.context, body)
    assert failed.value.code == code


@pytest.mark.asyncio
async def test_cached_translation_is_only_filled_when_input_did_not_supply_one(assembly):
    """只有未提交译文时才补充已验证缓存结果。"""
    assembly.cached = CHINESE
    result = await selection.assemble_reference_selection(assembly.context, payload())
    assert result.meals[0].dishes[0].display_zh.model_dump() == CHINESE


@pytest.mark.asyncio
async def test_explicit_invalid_translation_cannot_be_silently_replaced_by_valid_cache(assembly):
    """坏的显式译文仍交原校验拒绝，不能由缓存静默改为成功。"""
    body = payload()
    body["meals"][0]["dishes"][0]["display_zh"] = deepcopy(CHINESE)
    body["meals"][0]["dishes"][0]["display_zh"]["steps"][0] = "Boil rice and water."
    assembly.cached = CHINESE
    result = await selection.assemble_reference_selection(assembly.context, body)
    dish = result.meals[0].dishes[0]
    assert dish.display_zh.steps == ["Boil rice and water."]
    translations.cached_chinese_display.assert_not_awaited()
    with pytest.raises(HealthVisionError) as failed:
        translations.checked_chinese_display(dish.model_dump(exclude={"display_zh"}), dish.display_zh.model_dump())
    assert failed.value.code == "recipe_translation_invalid"


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["missing", "source", "quantity", "english", "schema"])
async def test_invalid_cache_never_becomes_an_approved_translation(monkeypatch, invalid):
    """坏缓存、变源、改数量和未译英文保持译文缺失。"""
    dish = {
        "name": "Rice",
        "ingredients": ["100 g rice", "1 cup water"],
        "steps": ["Boil rice and water."],
        "portion_quote": None,
        "nutrition_quote": None,
    }
    record = SimpleNamespace(source=deepcopy(SOURCE), display=deepcopy(CHINESE))
    if invalid == "missing":
        record = None
    elif invalid == "source":
        record.source["file_hash"] = "wrong-source"
    elif invalid == "quantity":
        record.display["ingredients"][0] = "200 g 大米"
    elif invalid == "english":
        record.display["steps"][0] = "Boil rice and water."
    else:
        record.display = {"name": "米饭"}
    repository = ModuleType("yuxi.repositories.recipe_translation_repository")
    repository.RecipeTranslationRepository = lambda db: SimpleNamespace(get=AsyncMock(return_value=record))
    monkeypatch.setitem(sys.modules, repository.__name__, repository)
    assert await translations.cached_chinese_display("synthetic-session", {**dish, "source": SOURCE}) is None


@pytest.mark.asyncio
async def test_valid_cache_uses_current_source_and_canonical_quote_key(monkeypatch):
    """实际译文校验通过后，只按当前来源和标准引句键复用。"""
    from yuxi.services.recipe_translation_service import translation_key

    dish = {
        "name": "Rice",
        "ingredients": ["100 g rice", "1 cup water"],
        "steps": ["Boil rice and water."],
        "portion_quote": None,
        "nutrition_quote": None,
    }
    get = AsyncMock(return_value=SimpleNamespace(source=deepcopy(SOURCE), display=deepcopy(CHINESE)))
    repository = ModuleType("yuxi.repositories.recipe_translation_repository")
    repository.RecipeTranslationRepository = lambda db: SimpleNamespace(get=get)
    monkeypatch.setitem(sys.modules, repository.__name__, repository)
    result = await translations.cached_chinese_display("synthetic-session", {**dish, "source": SOURCE})
    assert result == CHINESE
    get.assert_awaited_once_with(translation_key({**dish, "source": SOURCE}))
