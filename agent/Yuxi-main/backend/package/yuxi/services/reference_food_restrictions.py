"""参考菜谱与实际商品规格共用商城食材身份。"""

import re

from yuxi.repositories.shop_catalog_repository import lookup_restriction_ingredients
from yuxi.services.health_vision_types import HealthVisionError
from yuxi.services.reference_recipe_matching import ingredient_food

UNVERIFIED_REFERENCE_SKU_DETAIL = "暂无已核对该饮食限制的商城规格，请核对配料资料后再准备。"

_GROUP_OR_CLINICAL = {
    "麸质",
    "面筋",
    "麸质谷物",
    "含麸质谷物",
    "坚果",
    "含坚果",
    "鱼类",
    "甲壳类",
    "含甲壳类",
    "海鲜",
    "乳",
    "含乳",
    "奶",
    "乳糖",
    "乳制品",
    "奶制品",
    "豆制品",
    "辛辣",
    "葱蒜",
    "蛋",
    "含蛋",
    "牛羊肉",
    "鱼",
    "肉",
    "dairy",
    "gluten",
    "lactose",
    "nuts",
    "tree nuts",
    "fish",
    "seafood",
    "shellfish",
    "meat",
}
_UNVERIFIED_COMPOSITION = re.compile(
    r"酱|醬|高汤|高湯|调味料|調味料|腌料|醃料|勾芡|"
    r"\b(?:sauces?|grav(?:y|ies)|broth|stock|seasonings?|marinade|dressing|paste|flour|powder)\b",
    re.IGNORECASE,
)


async def resolve_reference_food_restrictions(members):
    """对明确的单项档案事实批量查证，记忆和医嘱仍由原规则处理。"""
    from yuxi.services.reference_meal_plan_service import unverified_reference_restrictions

    entries = []
    for member in members:
        for field in ("allergens", "avoidances", "intolerances"):
            raw_values = member.get(field) or ()
            for value in (raw_values,) if isinstance(raw_values, str) else raw_values:
                raw = str(value).strip()
                if not raw or not unverified_reference_restrictions([raw]):
                    continue
                name = _direct_ingredient(raw, field)
                if name:
                    entries.append({"member_id": member.get("id"), "field": field, "raw": raw, "name": name})
    if not entries:
        return []
    try:
        matches = await lookup_restriction_ingredients(
            sorted({entry["name"] for entry in entries}), include_aliases=True
        )
    except HealthVisionError as error:
        if error.code not in {"commerce_not_configured", "commerce_unavailable"}:
            raise
        return []
    return [
        {
            **entry,
            "code": match["code"],
            "aliases": sorted({alias.strip() for alias in match["aliases"] if alias.strip()} | {entry["name"]}),
        }
        for entry in entries
        if (match := matches.get(entry["name"])) and match.get("code") and match.get("aliases")
    ]


def coded_recipe_issue(content, parsed, rules):
    """读取完整原文，身份不确定的原料仍需核对。"""
    if not rules:
        return None
    if _contains_alias(content, rules):
        return "conflict"
    if parsed is None:
        return "unverified"
    identities = [ingredient_food(line) for line in parsed.ingredients]
    if _contains_alias(" ".join(food for food in identities if food), rules):
        return "conflict"
    if (
        parsed.review_sections
        or any(food in {None, "豆腐"} for food in identities)
        or any(_UNVERIFIED_COMPOSITION.search(line) for line in (parsed.name, *parsed.steps))
    ):
        return "unverified"
    return None


def coded_sku_issue(sku, rules):
    """按实际规格核对编码及审核证据，空列表不代表没有冲突。"""
    if not rules:
        return None
    ingredients = sku.get("ingredients") or []
    codes = {row.get("ingredient_code") for row in ingredients if isinstance(row, dict)}
    codes.update(sku.get("allergen_codes") or [])
    if codes.intersection(rule["code"] for rule in rules) or _contains_alias(
        " ".join(str(sku.get(key) or "") for key in ("product_name", "sku_name", "product_description")), rules
    ):
        return "conflict"
    if any(rule["field"] == "allergens" for rule in rules):
        # 商城当前仅提供已录入未核实或未录入状态，两者均缺少过敏原完整性证据。
        return "unverified"
    if (
        sku.get("data_completeness") != "complete"
        or sku.get("allergen_information_status") != "recorded_unreviewed"
        or not ingredients
        or any(
            not isinstance(row, dict)
            or not row.get("ingredient_code")
            or row.get("review_status") != "approved"
            or row.get("role") not in {"primary", "component"}
            for row in ingredients
        )
    ):
        return "unverified"
    return None


def _direct_ingredient(raw, field):
    """只解释字段内明确的单一名称，完整文本由商城精确匹配。"""
    value = raw.strip().rstrip("。！!").strip()
    if field == "allergens":
        value = re.sub(r"^对\s+|过敏$", "", value).strip()
        if value in {"含花生", "含大豆"}:
            value = value[1:].strip()
    elif field == "intolerances":
        value = re.sub(r"不耐受$", "", value).strip()
    else:
        value = re.sub(r"^(?:不吃|不食用|避免食用|忌食)\s*", "", value)
    normalized = " ".join(value.casefold().split())
    if not normalized or normalized in _GROUP_OR_CLINICAL or re.search(r"[，,。；;、/\n]", value):
        return None
    return normalized.replace(" ", "")


def _contains_alias(content, rules):
    """完整原文和成分说明中的同义名可给出明确冲突。"""
    lines = [re.sub(r"\s+", "", line.casefold()) for line in content.splitlines()]
    return any(
        compact_alias in line
        for rule in rules
        for alias in rule["aliases"]
        if (compact_alias := re.sub(r"\s+", "", alias.casefold()))
        for line in lines
    )
