"""核对参考餐单的食材建议和成员熟食份量。"""

from copy import deepcopy
import re
import unicodedata

from yuxi.services.health_vision_types import HealthVisionError
from yuxi.services.reference_meal_plan_types import REFERENCE_SPOON_UNITS, ReferenceServingSuggestion

_SPOON_LABELS = "|".join(
    re.escape(unit) + (r"(?![a-z])" if unit.isascii() else "")
    for unit in sorted(REFERENCE_SPOON_UNITS, key=lambda unit: (-len(unit), unit))
)
_RECIPE_SPOON_AMOUNT = re.compile(
    rf"(?:[\d一二三四五六七八九十两半]|\b(?:a|an|one|two|three|four|five|half|quarter)(?:\s+a)?)"
    rf"\s*(?:{_SPOON_LABELS})",
    re.IGNORECASE,
)


class ReferenceServingError(HealthVisionError):
    """携带本轮待修正的菜位及固定校验说明。"""

    def __init__(self, issues):
        super().__init__("reference_amounts_invalid", "请修正本轮菜品指出的份量字段", 422)
        self.issues = issues


def normalize_reference_serving(suggestion, ingredients, meal_index, dish_index):
    """根据已核对的原料行过滤勺量，再验证可保存的数值结构。"""
    if suggestion is None:
        return None
    issues, amounts = [], []
    for index, item in enumerate(suggestion.ingredient_amounts):
        if item.position >= len(ingredients):
            field = f"ingredient_amounts[{index}].position"
            message = "整菜用量必须指向已读原菜谱的食材"
        elif _RECIPE_SPOON_AMOUNT.search(unicodedata.normalize("NFKC", ingredients[item.position])):
            # 保留原谱；也不使用模型自行猜测的克或毫升。
            continue
        elif item.unit in REFERENCE_SPOON_UNITS:
            field = f"ingredient_amounts[{index}].unit"
            message = "原谱该项没有标为勺量，请用有依据的单位或省略该项"
        else:
            amounts.append(item.model_dump())
            continue
        issues.append({"meal_index": meal_index, "dish_index": dish_index, "field": field, "message": message})
    if issues:
        raise ReferenceServingError(issues)
    data = suggestion.model_dump(mode="json")
    data["ingredient_amounts"] = amounts
    return ReferenceServingSuggestion.model_validate(data)


def checked_member_servings(suggestion, diners, member_names, *, required=False):
    """只接受该菜实际食用者的建议熟食克数。"""
    people = suggestion.members if suggestion else []
    if not people:
        if required:
            raise HealthVisionError("reference_amounts_invalid", "请为本菜每位就餐成员规划熟食克数", 422)
        return []
    if {str(person.member_id) for person in people} != set(diners):
        raise HealthVisionError("reference_amounts_invalid", "成员份量须与本菜实际就餐成员一致", 422)
    return [
        {
            "member_id": str(person.member_id),
            "name": member_names[str(person.member_id)],
            "cooked_grams": person.cooked_grams,
            "basis": "cooked_edible",
            "source": "model_estimate",
        }
        for person in people
    ]


def public_serving_suggestion(value):
    """共享菜谱只保留分餐事实，不传播可能夹带健康信息的模型自由描述。"""
    result = deepcopy(value)
    if result:
        for person in result.get("members", []):
            person.pop("description", None)
    return result
