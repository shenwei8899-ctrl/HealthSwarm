"""按商品保存的参考菜可以生成采购建议，缺口与既有事实保持独立。"""

from copy import deepcopy
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from yuxi.services import meal_dish_service as service
from yuxi.services.daily_commerce_service import group_catalog_products
from yuxi.services.health_vision_types import HealthVisionError
from yuxi.services.reference_meal_plan_service import reference_product, reference_product_group
from yuxi.services.commerce_sku_selection import merchant_identity


def purchase_case():
    """米按质量凑包，盐用量未知，罗勒保持真实缺口。"""
    rice = {
        "product_id": "rice",
        "sku_id": "rice-250",
        "product_name": "大米",
        "sku_name": "250克",
        "net_content": {"value": "250", "unit": "g"},
        "price_cent": 400,
        "sale_status": "available",
        "available_quantity": 20,
        "ingredients": [],
        "product_description": "大米",
        "allergen_codes": [],
        "category_code": "grain",
    }
    salt = {
        **rice,
        "product_id": "salt",
        "sku_id": "salt-500",
        "product_name": "盐",
        "product_description": "盐",
        "sku_name": "500克",
        "price_cent": 200,
    }
    other = {**rice, "product_id": "other", "sku_id": "other", "product_name": "晚餐食材"}
    catalog = {"version": "synthetic", "items": [rice, salt, other]}
    products = group_catalog_products(catalog["items"])
    original = {"ingredients": ["大米300克", "Salt", "Basil", "~½ tablespoon water"]}
    source = {
        "members": [],
        "meals": [{"dishes": [original]}],
        "purchase_items": [],
        "product_matches": [
            reference_product_group(products[0], ["大米300克"]),
            reference_product_group(products[1], ["Salt"]),
            reference_product_group(products[2], ["晚餐食材100克"]),
        ],
        "purchase_gaps": [
            {"ingredient": "Basil", "reason": "needs_confirmation", "sku_id": None},
            {"ingredient": "~½ tablespoon water", "reason": "needs_confirmation", "sku_id": None},
        ],
    }
    return original, source, catalog


@pytest.mark.asyncio
async def test_product_matches_reach_purchase_and_gaps_remain_unmatched(monkeypatch):
    original, source, catalog = purchase_case()
    saved = deepcopy(source)
    monkeypatch.setattr(service, "read_origin", AsyncMock(return_value=(original, {}, [], source)))
    items, requirements, gaps = await service.purchase_items(
        None, "self", "family", [{"origin": {"source": {"kind": "reference"}}}], catalog
    )
    assert [(i["sku_id"], i["quantity"]) for i in items] == [("rice-250", 2), ("salt-500", 1)]
    assert requirements == []
    assert {g["ingredient"] for g in gaps} == {"Basil", "~½ tablespoon water"}
    assert all(g["purchase_mode"] == "self_purchase" and g["sku_id"] is None for g in gaps)
    assert source == saved


@pytest.mark.parametrize(
    "mutation,code",
    [
        ("sold_out", "dish_stock_missing"),
        ("off_sale", "dish_stock_missing"),
        ("removed", "dish_stock_missing"),
        ("renamed", "dish_product_changed"),
        ("description", "dish_product_changed"),
        ("restriction", "reference_restriction_conflict"),
    ],
)
def test_changed_or_conflicting_products_cannot_be_purchased(mutation, code):
    original, source, catalog = purchase_case()
    if mutation == "sold_out":
        catalog["items"][0]["available_quantity"] = 0
    if mutation == "off_sale":
        catalog["items"][0]["sale_status"] = "off_sale"
    if mutation == "removed":
        catalog["items"].pop(0)
    if mutation == "renamed":
        catalog["items"][0]["product_name"] = "其他商品"
    if mutation == "description":
        catalog["items"][0]["product_description"] = "资料已改变"
    if mutation == "restriction":
        source["members"] = [{"allergens": ["大米"]}]
    with pytest.raises(HealthVisionError, match=code):
        service.reference_product_packages(original, source, catalog)


def test_current_specs_and_prices_are_used_without_changing_saved_product():
    original, source, catalog = purchase_case()
    catalog["items"].append(
        {
            **catalog["items"][0],
            "sku_id": "rice-500",
            "sku_name": "500克",
            "net_content": {"value": "500", "unit": "g"},
            "price_cent": 600,
        }
    )
    chosen = service.reference_product_packages(original, source, catalog)
    assert chosen[0]["sku_id"] == "rice-500" and chosen[0]["quantity"] == 1
    assert chosen[0]["price_cent"] == 600


def test_known_mass_does_not_choose_cheaper_unconvertible_pack():
    original, source, catalog = purchase_case()
    catalog["items"].append(
        {
            **catalog["items"][0],
            "sku_id": "unknown-pack",
            "price_cent": 1,
            "net_content": {"value": "1", "unit": "piece"},
        }
    )
    chosen = service.reference_product_packages(original, source, catalog)
    assert chosen[0]["sku_id"] == "rice-250" and chosen[0]["quantity"] == 2
    catalog["items"][0]["net_content"] = None
    chosen = service.reference_product_packages(original, source, catalog)
    assert chosen[0]["sku_id"] == "unknown-pack" and chosen[0]["quantity"] == 1
    assert chosen[0]["quantity_basis"] == "needs_confirmation"


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", ["missing", "duplicate", "gap_overlap"])
async def test_incomplete_or_overlapping_matches_still_fail(monkeypatch, mutation):
    original, source, catalog = purchase_case()
    if mutation == "missing":
        source["product_matches"].pop(0)
    if mutation == "duplicate":
        source["product_matches"].append(deepcopy(source["product_matches"][0]))
    if mutation == "gap_overlap":
        source["purchase_gaps"].append({"ingredient": "大米300克", "reason": "no_match"})
    monkeypatch.setattr(service, "read_origin", AsyncMock(return_value=(original, {}, [], source)))
    with pytest.raises(HealthVisionError, match="dish_ingredients_missing"):
        await service.purchase_items(None, "self", "family", [{"origin": {"source": {"kind": "reference"}}}], catalog)


@pytest.mark.asyncio
async def test_legacy_sku_snapshot_remains_supported(monkeypatch):
    original, source, catalog = purchase_case()
    source["product_matches"] = []
    source["purchase_items"] = [
        {**reference_product(catalog["items"][0], 2), "ingredient_refs": ["大米300克"]},
        {**reference_product(catalog["items"][1], 1), "ingredient_refs": ["Salt"]},
    ]
    monkeypatch.setattr(service, "read_origin", AsyncMock(return_value=(original, {}, [], source)))
    items, _, _ = await service.purchase_items(
        None, "self", "family", [{"origin": {"source": {"kind": "reference"}}}], catalog
    )
    assert [(i["sku_id"], i["quantity"]) for i in items] == [("rice-250", 2), ("salt-500", 1)]


@pytest.mark.asyncio
async def test_shared_product_is_scoped_per_dish_then_mass_is_merged(monkeypatch):
    original, source, catalog = purchase_case()
    source["meals"].append({"dishes": [deepcopy(original)]})
    monkeypatch.setattr(service, "read_origin", AsyncMock(return_value=(original, {}, [], source)))
    dishes = [{"origin": {"source": {"kind": "reference"}}}] * 2
    items, _, gaps = await service.purchase_items(None, "self", "family", dishes, catalog)
    assert [(i["sku_id"], i["quantity"]) for i in items] == [("rice-250", 3), ("salt-500", 1)]
    assert len(gaps) == 2


def test_dish_purchase_rechecks_resolved_ingredient_codes_and_memory():
    from yuxi.services.meal_dish_service import validate_purchase_restrictions

    members = [{"id": "member", "avoidances": ["花生"]}]
    resolved = [(None, None, members, {
        "food_restrictions": [{
            "member_id": "member", "field": "avoidances", "raw": "花生",
            "code": "ING-PEANUT", "aliases": ["花生"],
        }],
        "purchase_restrictions": ["牛肉"],
    })]
    sku = {
        "product_name": "大米", "data_completeness": "complete",
        "allergen_information_status": "recorded_unreviewed",
        "ingredients": [{"ingredient_code": "ING-RICE", "review_status": "approved", "role": "primary"}],
        "allergen_codes": [],
    }
    validate_purchase_restrictions(resolved, [sku])
    with pytest.raises(HealthVisionError, match="reference_restriction_conflict"):
        validate_purchase_restrictions(resolved, [{**sku, "allergen_codes": ["ING-PEANUT"]}])
    with pytest.raises(HealthVisionError, match="reference_restriction_conflict"):
        validate_purchase_restrictions(resolved, [{**sku, "product_name": "牛肉"}])
    with pytest.raises(HealthVisionError, match="reference_restriction_unverified"):
        validate_purchase_restrictions(resolved, [{**sku, "ingredients": []}])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ref,net,suggested,basis",
    [
        ("大米100克", {"value": "950", "unit": "ml"}, 1, "needs_confirmation"),
        ("大米600克", {"value": "250", "unit": "g"}, 3, "recipe_quantity"),
        ("大米1.2千克", {"value": "500", "unit": "g"}, 3, "recipe_quantity"),
        ("大米1200毫升", {"value": "0.5", "unit": "l"}, 3, "recipe_quantity"),
        ("大米1.2升", {"value": "500", "unit": "ml"}, 3, "recipe_quantity"),
        ("大米12枚", {"value": "10", "unit": "piece"}, 2, "recipe_quantity"),
        ("大米12枚", {"value": "1", "unit": "pack"}, 1, "needs_confirmation"),
        ("大米适量", {"value": "500", "unit": "g"}, 1, "needs_confirmation"),
        ("大米1/2克", {"value": "500", "unit": "g"}, 1, "needs_confirmation"),
        ("大米100克", {"value": "NaN", "unit": "g"}, 1, "needs_confirmation"),
    ],
)
async def test_mall_specs_generate_editable_suggestions_through_purchase(monkeypatch, ref, net, suggested, basis):
    original, source, catalog = purchase_case()
    original["ingredients"][0] = ref
    catalog["items"][0]["net_content"] = net
    source["product_matches"][0]["ingredient_refs"] = [ref]
    monkeypatch.setattr(service, "read_origin", AsyncMock(return_value=(original, {}, [], source)))
    items, _, _ = await service.purchase_items(
        None, "self", "family", [{"origin": {"source": {"kind": "reference"}}}], catalog
    )
    rice = items[0]
    assert rice["quantity"] == rice["suggested_quantity"] == suggested
    assert rice["quantity_basis"] == basis
    assert rice["sku"]["net_content"] == net
    assert "调整" in rice["quantity_notice"]


@pytest.mark.asyncio
async def test_combined_suggestion_exceeds_stock_but_available_quantity_can_be_edited(monkeypatch):
    original, source, catalog = purchase_case()
    catalog["items"][0]["available_quantity"] = 2
    monkeypatch.setattr(service, "read_origin", AsyncMock(return_value=(original, {}, [], source)))
    items, _, _ = await service.purchase_items(
        None, "self", "family", [{"origin": {"source": {"kind": "reference"}}}] * 2, catalog
    )
    assert items[0]["quantity"] == 2
    assert items[0]["suggested_quantity"] == 3
    assert "当前最多可购2件" in items[0]["quantity_notice"]
    assert "尚未覆盖" in items[0]["quantity_notice"]


@pytest.mark.asyncio
async def test_unknown_ref_does_not_erase_known_demand_or_multiply_one_piece_per_dish(monkeypatch):
    original, source, catalog = purchase_case()
    original["ingredients"].append("大米适量")
    source["product_matches"][0]["ingredient_refs"].append("大米适量")
    monkeypatch.setattr(service, "read_origin", AsyncMock(return_value=(original, {}, [], source)))
    items, _, _ = await service.purchase_items(
        None, "self", "family", [{"origin": {"source": {"kind": "reference"}}}] * 2, catalog
    )
    assert items[0]["quantity"] == 3
    assert items[0]["quantity_basis"] == "needs_confirmation"
    assert "无法按商城规格换算" in items[0]["quantity_notice"]
    assert items[1]["quantity"] == 1


def test_invalid_price_is_not_reported_as_out_of_stock():
    original, source, catalog = purchase_case()
    catalog["items"][0]["price_cent"] = None
    with pytest.raises(HealthVisionError, match="dish_price_missing.*大米"):
        service.reference_product_packages(original, source, catalog)


@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize("stock,quantity", [(2, 2), (20, 3)])
def test_formal_and_reference_demand_share_stock_and_final_suggestion(direct, stock, quantity):
    _, _, catalog = purchase_case()
    sku = catalog["items"][0]
    sku["available_quantity"] = stock
    sku["data_completeness"] = "complete"
    sku["ingredients"] = [
        {
            "ingredient_id": "rice",
            "ingredient_code": "rice",
            "net_value": "250",
            "net_unit": "g",
            "convert_ratio": "1",
            "loss_rate": "0",
            "review_status": "approved",
        }
    ]
    if direct:
        requirement = {
            "sku_id": "rice-250",
            "required_value": "300",
            "required_unit": "g",
            "merchant_snapshot": merchant_identity(sku),
        }
    else:
        requirement = {"ingredient_code": "rice", "required_value": "300", "required_unit": "g"}
    items = service.selection_packages([requirement], catalog, {"rice-250": Decimal("1.2")})
    assert len(items) == 1
    assert items[0]["quantity"] == quantity
    assert items[0]["suggested_quantity"] == 3
    assert "建议3件" in items[0]["quantity_notice"]
    if stock == 2:
        assert "当前最多可购2件" in items[0]["quantity_notice"]
    sku["available_quantity"] = 1
    assert service.selection_packages([requirement], catalog, {"rice-250": Decimal("1.2")}) is None


def test_formal_alternative_spec_is_used_before_reducing_reference_quantity():
    _, _, catalog = purchase_case()
    sku = catalog["items"][0]
    sku.update({"available_quantity": 1, "data_completeness": "complete"})
    sku["ingredients"] = [
        {
            "ingredient_id": "rice",
            "ingredient_code": "rice",
            "net_value": "250",
            "net_unit": "g",
            "convert_ratio": "1",
            "loss_rate": "0",
            "review_status": "approved",
        }
    ]
    alternate = {**deepcopy(sku), "sku_id": "rice-alternate", "price_cent": 500}
    catalog["items"].append(alternate)
    requirement = {"ingredient_code": "rice", "required_value": "250", "required_unit": "g"}
    items = service.selection_packages([requirement], catalog, {"rice-250": Decimal(1)})
    assert {(item["sku_id"], item["quantity"]) for item in items} == {("rice-250", 1), ("rice-alternate", 1)}
    assert all("尚未覆盖" not in item.get("quantity_notice", "") for item in items)
