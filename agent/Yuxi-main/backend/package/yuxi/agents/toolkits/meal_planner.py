"""配餐师固定工具，只检索发布菜谱并计算未审核预览。"""

import json

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.prebuilt.tool_node import ToolRuntime
from pydantic import Field, ValidationError, model_validator
from pydantic.json_schema import SkipJsonSchema

from yuxi.agents.toolkits.registry import tool
from yuxi.agents.toolkits.health import HealthKnowledgeInput, HealthReadInput
from yuxi.services.health_meal_plan_types import MealPlanSpec
from yuxi.services.health_family_planner_types import FamilySwapToolInput, FamilyParticipationToolInput
from yuxi.services.reference_meal_plan_types import (
    REFERENCE_TERMINAL_SAVE_MESSAGE,
    REFERENCE_TOOLS,
    reference_terminal_save_error,
)
from yuxi.services.reference_serving import ReferenceServingError
from yuxi.services.reference_meal_selection_service import (
    ReferenceCommonOptionSelection,
    ReferenceOptionSelection,
    ReferenceOptionTranslationCorrection,
    ReferenceReadSelection,
    ReferenceReplacementCorrection,
    ReferenceReplacementError,
    ReferenceServingCorrection,
    ReferenceTranslationCorrection,
)
from yuxi.services.health_vision_types import HealthDTO, HealthVisionError


class RecipeSearch(HealthReadInput):
    """关键词不接受账号、成员或模型参数。"""

    query: str = Field(default="", max_length=80)


class ReferenceRecipeSearch(HealthReadInput):
    """一次最多检索四个简短关键词，旧单词调用保持兼容。"""

    query: str | None = Field(default=None, min_length=1, max_length=80)
    queries: list[str] | None = Field(default=None, min_length=1, max_length=4)
    market_only: SkipJsonSchema[bool] = Field(default=False, strict=True)

    @model_validator(mode="after")
    def one_search_mode(self):
        """同一调用只使用单词或批量模式。"""
        if (self.query is None) == (self.queries is None):
            raise ValueError("须提供单个query或一组queries")
        if self.queries is not None and (
            any(not isinstance(value, str) or not 1 <= len(value.strip()) <= 80 for value in self.queries)
            or len({value.strip() for value in self.queries}) != len(self.queries)
        ):
            raise ValueError("菜谱关键词须非空、不重复且每项不超过80字")
        return self


class MealPlanToolInput(MealPlanSpec, HealthReadInput):
    """ToolNode注入身份；HTTP和模型JSON均不能提供运行对象。"""


class ReferenceRecipeRef(HealthDTO):
    """一次批量原谱读取中的稳定文件与片段身份。"""

    file_id: str = Field(min_length=1, max_length=64)
    chunk_id: str = Field(min_length=1, max_length=128)


class ReferenceRecipeInput(HealthReadInput):
    """单份或批量打开本 Run 已检索的原谱。"""

    file_id: str | None = Field(default=None, min_length=1, max_length=64)
    chunk_id: str | None = Field(default=None, min_length=1, max_length=128)
    recipes: list[ReferenceRecipeRef] | None = Field(default=None, min_length=1, max_length=3)

    @model_validator(mode="after")
    def one_read_mode(self):
        """避免混合参数或重复原谱绕过本 Run 来源检查。"""
        if self.recipes is None:
            if self.file_id is None or self.chunk_id is None:
                raise ValueError("单份原谱必须同时提供文件和片段标识")
        elif (
            self.file_id is not None
            or self.chunk_id is not None
            or len({(item.file_id, item.chunk_id) for item in self.recipes}) != len(self.recipes)
        ):
            raise ValueError("批量原谱不能混用单份参数或重复来源")
        return self


class ReferencePlanToolInput(HealthReadInput):
    """只允许选择本轮已读原谱，原文、商品对应和缺口均由服务端拥有。"""

    read_selection: ReferenceOptionSelection | ReferenceReadSelection | None = None
    translation_correction: list[ReferenceOptionTranslationCorrection | ReferenceTranslationCorrection] | None = Field(
        default=None, min_length=1, max_length=15
    )

    serving_correction: list[ReferenceServingCorrection] | None = Field(default=None, min_length=1, max_length=30)
    replacement_correction: SkipJsonSchema[list[ReferenceReplacementCorrection] | None] = Field(
        default=None, min_length=1, max_length=30
    )

    @model_validator(mode="after")
    def explicit_mode(self):
        """首次选择或局部修正只提交一种操作。"""
        operations = (
            self.read_selection, self.translation_correction, self.serving_correction, self.replacement_correction
        )
        if sum(value is not None for value in operations) != 1:
            raise ValueError("首次选择和局部修正须且只能提交一种")
        return self


class ReferenceSingleSaveToolInput(ReferencePlanToolInput):
    read_selection: ReferenceCommonOptionSelection | None = None


class ReferenceMultiSaveToolInput(ReferencePlanToolInput):
    read_selection: ReferenceOptionSelection | None = None


class ReferenceReplacementClear(ReferenceReplacementCorrection):
    replacement: None


class ReferenceReplacementClearToolInput(HealthReadInput):
    replacement_correction: list[ReferenceReplacementClear] = Field(min_length=1, max_length=30)


class ReferenceReplacementRepairToolInput(HealthReadInput):
    replacement_correction: list[ReferenceReplacementCorrection] = Field(min_length=1, max_length=30)


@tool(category="health", display_name="日常参考餐单上下文", args_schema=HealthReadInput)
async def get_reference_plan_context(runtime: ToolRuntime) -> dict:
    """读取当前已选成员与可售商品分类，不读取全量商品。"""
    from yuxi.services.reference_meal_plan_service import get_reference_context

    return await get_reference_context(runtime.context)


@tool(category="health", display_name="按商城分类读取参考食材", args_schema=HealthReadInput)
async def find_reference_products(runtime: ToolRuntime) -> dict:
    """程序从本轮真实分类读取主要食材，模型不抄写分类编号。"""
    from yuxi.services.reference_meal_plan_service import find_reference_products as find

    return await find(runtime.context)


@tool(category="health", display_name="检索参考菜谱", args_schema=ReferenceRecipeSearch)
async def search_reference_recipes(
    runtime: ToolRuntime, query: str | None = None, queries: list[str] | None = None, market_only: bool = False
) -> dict:
    """用已读商品检索相关食谱；候选允许有缺项，需打开完整原文核对。"""
    from yuxi.services.reference_meal_plan_service import search_reference_recipes as search

    keywords = queries if queries is not None else query
    return await search(runtime.context, keywords)


def reference_recipe_search_validation_error(_: ValidationError) -> str:
    """给模型固定的单次或批量关键词纠错提示。"""
    return "请提供非空query，或提供1至4个不重复的queries关键词。"


search_reference_recipes.handle_validation_error = reference_recipe_search_validation_error


@tool(category="health", display_name="读取参考菜谱原文", args_schema=ReferenceRecipeInput)
async def read_reference_recipe(
    runtime: ToolRuntime,
    file_id: str | None = None,
    chunk_id: str | None = None,
    recipes: list[ReferenceRecipeRef] | None = None,
) -> dict | ToolMessage:
    """打开完整原文并发放 recipe_option，供本轮保存时选择；逐项返回商品核对状态。"""
    from yuxi.services.reference_meal_plan_service import read_reference_recipe as read

    try:
        if recipes is None:
            return await read(runtime.context, file_id, chunk_id)
        return {"items": [await read(runtime.context, item.file_id, item.chunk_id) for item in recipes]}
    except HealthVisionError as error:
        if error.code != "reference_receipt_invalid" or error.message != "请先检索当前菜谱资料再打开原文":
            raise
        return ToolMessage(
            name="read_reference_recipe",
            tool_call_id=runtime.tool_call_id,
            status="error",
            content=json.dumps(
                {"error_code": "reference_recipe_not_searched", "message": "该菜谱不在本轮检索结果中"},
                ensure_ascii=False,
            ),
        )


@tool(category="health", display_name="保存日常参考餐单", args_schema=ReferencePlanToolInput)
async def save_reference_meal_plan(
    runtime: ToolRuntime,
    read_selection: dict | None = None,
    translation_correction: list | None = None,
    serving_correction: list | None = None,
    replacement_correction: list | None = None,
) -> dict | ToolMessage:
    """用 recipe_option 选择本轮已打开的原谱，服务端核对回执并保存。"""
    from yuxi.services.reference_meal_plan_service import save_reference_plan
    from yuxi.services.reference_meal_selection_service import (
        apply_reference_replacement_correction,
        apply_reference_serving_correction,
        apply_reference_translation_correction,
        assemble_reference_selection,
    )

    translation_failure = None
    serving_failure = None
    replacement_failure = None
    try:
        messages = runtime.state.get("messages", [])
        translation_failure = reference_save_failure_index(
            messages, runtime.context.request_id, error_code="recipe_translation_invalid"
        )
        purchase_failure = reference_save_failure_index(
            messages, runtime.context.request_id, error_code="reference_ingredient_mismatch"
        )
        serving_failure = reference_save_failure_index(
            messages, runtime.context.request_id, error_code="reference_amounts_invalid"
        )
        replacement_failure = reference_save_failure_index(
            messages, runtime.context.request_id, error_code="reference_replacement_invalid"
        )
        active_failure = reference_save_failure_index(messages, runtime.context.request_id)
        if replacement_correction is not None or (
            replacement_failure is not None and active_failure == replacement_failure
        ):
            if replacement_failure is None or active_failure != replacement_failure or replacement_correction is None:
                raise HealthVisionError("reference_save_correction_exhausted", "本轮只能修正指定菜品的替代关系", 422)
            try:
                original = reference_correction_source(
                    messages, replacement_failure, runtime.context.request_id, "reference_save_correction_exhausted"
                )
                issues = json.loads(messages[replacement_failure].content)["issues"]
                corrected = apply_reference_replacement_correction(original, replacement_correction, issues)
            except (ValueError, KeyError, IndexError, TypeError) as error:
                raise HealthVisionError(
                    "reference_save_correction_exhausted", "餐单替代关系修正未通过，请重新安排", 422
                ) from error
            draft = await assemble_reference_selection(
                runtime.context, corrected, allow_purchase_fallback=purchase_failure is not None,
            )
        elif serving_correction is not None or (serving_failure is not None and active_failure == serving_failure):
            if serving_failure is None or active_failure != serving_failure or serving_correction is None:
                raise HealthVisionError("reference_save_correction_exhausted", "本轮只能修正指定菜品的份量", 422)
            try:
                original = reference_correction_source(
                    messages, serving_failure, runtime.context.request_id, "reference_save_correction_exhausted"
                )
                issues = json.loads(messages[serving_failure].content)["issues"]
                corrected = apply_reference_serving_correction(original, serving_correction, issues)
            except (ValueError, KeyError, IndexError, TypeError) as error:
                raise HealthVisionError(
                    "reference_save_correction_exhausted", "餐单份量修正未通过，请重新安排", 422
                ) from error
            draft = await assemble_reference_selection(
                runtime.context, corrected, allow_purchase_fallback=purchase_failure is not None,
            )
        elif translation_correction is not None:
            if translation_failure is None or active_failure != translation_failure:
                raise HealthVisionError("reference_translation_correction_invalid", "本轮没有待修正的菜谱译文", 422)
            original = reference_correction_source(
                messages, translation_failure, runtime.context.request_id, "reference_translation_correction_invalid"
            )
            try:
                corrected = apply_reference_translation_correction(original, translation_correction)
            except ValidationError as error:
                raise HealthVisionError(
                    "reference_translation_correction_invalid", "中文译文修正结构未通过校验", 422
                ) from error
            draft = await assemble_reference_selection(
                runtime.context,
                corrected,
                allow_purchase_fallback=purchase_failure is not None,
            )
        elif translation_failure is not None and active_failure == translation_failure:
            raise HealthVisionError("reference_translation_correction_invalid", "译文修正只能提交原菜谱的中文译文", 422)
        elif read_selection is not None:
            draft = await assemble_reference_selection(
                runtime.context, read_selection, allow_purchase_fallback=purchase_failure is not None
            )
        else:
            raise HealthVisionError("reference_selection_required", "只能提交本轮已读原谱选择", 422)
        return await save_reference_plan(runtime.context, draft)
    except HealthVisionError as error:
        if replacement_failure is not None and error.code == "reference_replacement_invalid":
            raise HealthVisionError(
                "reference_save_correction_exhausted", "餐单替代关系修正未通过，请重新安排", 422
            ) from error
        if serving_failure is not None and error.code == "reference_amounts_invalid":
            raise HealthVisionError(
                "reference_save_correction_exhausted", "餐单份量修正未通过，请重新安排", 422
            ) from error
        if translation_failure is not None and error.code in {
            "recipe_translation_missing",
            "recipe_translation_invalid",
        }:
            raise HealthVisionError(
                "reference_translation_correction_invalid", "中文译文修正后仍未通过原文校验", 422
            ) from error
        tools = tuple(
            name for name in getattr(runtime.context, "tools", ()) if name != "query_family_nutrition_knowledge"
        )
        if (
            error.code
            not in {
                "reference_quote_invalid",
                "reference_recipe_option_invalid",
                "reference_recipe_repeated",
                "reference_menu_repeated",
                "reference_meal_incomplete",
                "reference_ingredient_mismatch",
                "reference_amounts_invalid",
                "reference_replacement_invalid",
                "recipe_translation_missing",
                "recipe_translation_invalid",
            }
            or tools != REFERENCE_TOOLS
        ):
            raise
        messages = runtime.state.get("messages", [])
        human_index = next((i for i in range(len(messages) - 1, -1, -1) if isinstance(messages[i], HumanMessage)), None)
        if (
            human_index is None
            or messages[human_index].additional_kwargs.get("health_request_id") != runtime.context.request_id
        ):
            raise
        latest = messages[-1]
        if (
            not isinstance(latest, AIMessage)
            or sum(
                call["id"] == runtime.tool_call_id and call["name"] == "save_reference_meal_plan"
                for call in latest.tool_calls
            )
            != 1
        ):
            raise
        variety_error = error.code in {"reference_recipe_repeated", "reference_menu_repeated"}
        if not variety_error and reference_save_failure_index(
            messages, runtime.context.request_id, error_code=error.code
        ) is not None:
            raise
        if variety_error:
            failures = 0
            for message in messages[human_index + 1:]:
                if not isinstance(message, ToolMessage) or message.name != "save_reference_meal_plan":
                    continue
                try:
                    receipt = json.loads(message.content)
                except (ValueError, TypeError):
                    continue
                if (isinstance(receipt, dict) and receipt.get("request_id") == runtime.context.request_id
                        and receipt.get("error_code") in {"reference_recipe_repeated", "reference_menu_repeated"}):
                    failures += 1
            if failures >= 2:
                raise HealthVisionError(
                    "reference_variety_exhausted", "多次选菜仍与已有餐单重复，请重新生成餐单", 422
                )
        return ToolMessage(
            name="save_reference_meal_plan",
            tool_call_id=runtime.tool_call_id,
            status="error",
            content=json.dumps(
                {
                    "error_code": error.code,
                    "request_id": runtime.context.request_id,
                    "message": error.message,
                    "retryable": True,
                    **(
                        {"issues": error.issues}
                        if isinstance(error, (ReferenceServingError, ReferenceReplacementError))
                        else {}
                    ),
                },
                ensure_ascii=False,
            ),
        )


def reference_correction_source(messages, failure_index, request_id, code):
    """按同轮工具回执重放已提交的局部修正，恢复下一次修正的原稿。"""
    from yuxi.services.reference_meal_selection_service import (
        apply_reference_replacement_correction,
        apply_reference_serving_correction,
        apply_reference_translation_correction,
    )

    corrections = []
    while failure_index is not None:
        failed = messages[failure_index]
        for index in range(failure_index - 1, -1, -1):
            message = messages[index]
            if isinstance(message, HumanMessage):
                raise HealthVisionError(code, "无法核对本轮首次餐单选择", 422)
            if not isinstance(message, AIMessage):
                continue
            calls = [
                call for call in message.tool_calls
                if call["id"] == failed.tool_call_id and call["name"] == "save_reference_meal_plan"
            ]
            if len(calls) == 1:
                break
        else:
            break
        args = calls[0]["args"]
        selected = args.get("read_selection")
        if isinstance(selected, (ReferenceReadSelection, ReferenceOptionSelection)):
            selected = selected.model_dump(mode="json")
        if isinstance(selected, dict):
            for kind, patch, feedback in reversed(corrections):
                if kind == "serving":
                    selected = apply_reference_serving_correction(selected, patch, feedback["issues"])
                elif kind == "replacement":
                    selected = apply_reference_replacement_correction(selected, patch, feedback["issues"])
                else:
                    selected = apply_reference_translation_correction(selected, patch)
            return selected

        failure_index = reference_save_failure_index(messages[:index], request_id)
        if failure_index is None:
            break
        feedback = json.loads(messages[failure_index].content)
        kind = reference_save_error_group(feedback["error_code"])
        if kind not in {"serving", "translation", "replacement"} or not (patch := args.get(f"{kind}_correction")):
            break
        corrections.append((kind, patch, feedback))
    raise HealthVisionError(code, "首次餐单选择无法核对", 422)


def reference_quote_failure_index(messages, request_id):
    """定位本请求真实保存调用的首次引文失败，不采纳旧轮次或模型正文。"""
    return _reference_save_failure_index(messages, request_id, include_validation=False)


def reference_save_failure_index(messages, request_id, *, error_code=None):
    """定位最新真实保存失败；原文、采购结构、译文各允许一次修正。"""
    return _reference_save_failure_index(messages, request_id, include_validation=True, error_code=error_code)


def _reference_save_failure_index(messages, request_id, *, include_validation, error_code=None):
    """仅接受当前请求唯一声明的工具调用及静态可修复错误回执。"""
    human_index = next((i for i in range(len(messages) - 1, -1, -1) if isinstance(messages[i], HumanMessage)), None)
    if human_index is None or messages[human_index].additional_kwargs.get("health_request_id") != request_id:
        return None
    declared = {}
    failures = []
    for index in range(human_index + 1, len(messages)):
        message = messages[index]
        if isinstance(message, AIMessage):
            for call in message.tool_calls:
                if not call["id"]:
                    if call["name"] == "save_reference_meal_plan":
                        raise HealthVisionError(
                            "reference_save_correction_invalid", "保存调用标识缺失，无法核对回执，本轮已停止", 422
                        )
                    continue
                if call["id"] in declared:
                    previous = declared[call["id"]]
                    if call["name"] == "save_reference_meal_plan" or (
                        previous is not None and previous[0] == "save_reference_meal_plan"
                    ):
                        raise HealthVisionError(
                            "reference_save_correction_invalid", "保存调用标识重复，无法核对回执，本轮已停止", 422
                        )
                    declared[call["id"]] = None
                else:
                    declared[call["id"]] = (call["name"], index)
    for index in range(human_index + 1, len(messages)):
        message = messages[index]
        if (
            isinstance(message, ToolMessage)
            and message.status == "error"
            and message.name == "save_reference_meal_plan"
        ):
            declaration = declared.get(message.tool_call_id)
            if declaration is None or declaration[0] != message.name or declaration[1] >= index:
                continue
            try:
                payload = json.loads(message.content)
            except (ValueError, TypeError):
                continue
            if not isinstance(payload, dict) or payload.get("request_id", request_id) != request_id:
                continue
            if (
                error_code is None
                and include_validation
                and payload.get("failure_kind") == "meal_level_cooking_minutes"
                and reference_terminal_save_error(message.content)
            ):
                raise HealthVisionError("reference_save_correction_exhausted", REFERENCE_TERMINAL_SAVE_MESSAGE, 422)
            if (payload.get("error_code") in {"reference_recipe_repeated", "reference_menu_repeated"}
                    and payload.get("request_id") == request_id and payload.get("retryable") is True):
                # 新菜谱重新检索后拥有自己的结构修正；重选次数由保存工具独立限制。
                failures.clear()
            if (
                error_code == "reference_meal_incomplete"
                and payload.get("error_code") == error_code
                and payload.get("request_id") == request_id
                and payload.get("retryable") is True
            ):
                failures.append((index, "composition"))
            if payload.get("error_code") == "reference_quote_invalid" and payload.get("request_id") == request_id:
                failures.append((index, "quote"))
            if (
                include_validation
                and payload.get("error_code")
                in {
                    "reference_duplicate_meals",
                    "reference_duplicate_sku",
                    "reference_purchase_coverage_invalid",
                    "reference_ingredient_mismatch",
                    "reference_recipe_option_invalid",
                    "reference_amounts_invalid",
                    "reference_replacement_invalid",
                    "recipe_translation_missing",
                    "recipe_translation_invalid",
                }
                and payload.get("retryable") is True
                and payload.get("request_id", request_id) == request_id
                and (
                    payload["error_code"] not in {"reference_amounts_invalid", "reference_replacement_invalid"}
                    or bool(payload.get("issues"))
                )
            ):
                failures.append((index, reference_save_error_group(payload["error_code"])))
    if error_code is not None:
        group = reference_save_error_group(error_code)
        return next((index for index, kind in failures if kind == group), None)
    if not failures:
        return None
    index, group = failures[-1]
    if sum(kind == group for _, kind in failures) > 1:
        raise HealthVisionError(
            f"reference_{'quote' if group == 'quote' else 'save'}_correction_exhausted",
            "同类餐单保存问题修正后仍未通过，本轮已停止，请重新生成",
            422,
        )
    return index


def reference_save_error_group(code):
    """有限错误类别共享各自预算，改变错误码不能绕过次数限制。"""
    if code == "reference_meal_incomplete":
        return "composition"
    if code == "reference_quote_invalid":
        return "quote"
    if code == "reference_recipe_option_invalid":
        return "recipe_option"
    if code == "reference_amounts_invalid":
        return "serving"
    if code == "reference_replacement_invalid":
        return "replacement"
    if code in {"recipe_translation_missing", "recipe_translation_invalid"}:
        return "translation"
    return "purchase"


def _reference_save_validation_error(error: ValidationError) -> str:
    """只公开固定校验说明，不把稿件、运行对象或异常正文送回模型。"""
    details = (
        error.errors(include_input=False, include_url=False, include_context=False)
        if isinstance(error, ValidationError)
        else []
    )
    if details and all(len(item["loc"]) > 1 and item["loc"][0] == "read_selection" for item in details):
        branches = {item["loc"][1] for item in details}
        for branch in branches:
            errors = [item for item in details if item["loc"][1] == branch]
            if all("display_zh" in item["loc"][2:] for item in errors):
                details = errors
                break
    payload = {
        "error_code": "reference_plan_validation_failed",
        "message": "保存参数未通过校验，本次未保存；请停止本轮保存并如实说明失败。",
        "retryable": False,
    }
    if any(item["loc"] and item["loc"][0] == "runtime" for item in details):
        payload = {
            "error_code": "reference_runtime_invalid",
            "message": "保存工具的服务端运行上下文校验失败，本次未保存；请停止本轮保存，不能补造运行对象。",
            "retryable": False,
        }
    elif any(
        item["type"] == "extra_forbidden"
        and len(item["loc"]) == 5
        and item["loc"][0] == "read_selection"
        and item["loc"][2] == "meals"
        and isinstance(item["loc"][3], int)
        and item["loc"][4] == "cooking_minutes"
        for item in details
    ):
        payload["failure_kind"] = "meal_level_cooking_minutes"
    elif issues := reference_replacement_validation_issues(details):
        payload = {
            "error_code": "reference_replacement_invalid",
            "message": "请仅修正指定菜位的替代关系",
            "retryable": True,
            "issues": issues,
        }
    elif issues := reference_serving_validation_issues(details):
        payload = {
            "error_code": "reference_amounts_invalid",
            "message": "请仅修正指定菜位的报错份量字段",
            "retryable": True,
            "issues": issues,
        }
    elif details and all("display_zh" in item["loc"] for item in details):
        payload = {
            "error_code": "recipe_translation_invalid",
            "message": "中文译文结构不完整或超限；只修正display_zh，保留原文、条目顺序及数量单位。",
            "retryable": True,
        }
    elif len(details) == 1 and details[0]["loc"] == () and details[0]["type"] == "value_error":
        known_errors = {
            "Value error, 参考餐次不能重复": (
                "reference_duplicate_meals",
                "餐次不能重复；仅提交所选餐次，每个餐次一次。",
            ),
            "Value error, 相同规格须合并数量": (
                "reference_duplicate_sku",
                "相同SKU须合并为一项并合计包装数量；每条食材原文仍只对应一个采购决定。",
            ),
            "Value error, 相同商品须合并食材引用": (
                "reference_duplicate_product",
                "相同商品须合并为一项；每条食材原文仍只对应一个商品决定。",
            ),
            "Value error, 每种食材原文必须且只能对应一个采购商品或一条未选原因": (
                "reference_purchase_coverage_invalid",
                "每条食材原文必须且只能对应一个采购商品或一条未选原因；检查重复、遗漏和多余对应，"
                "逐字使用已读取原文，不移除食材或放宽限制。",
            ),
        }
        if match := known_errors.get(details[0]["msg"]):
            payload = {"error_code": match[0], "message": match[1], "retryable": True}
            if match[0] == "reference_purchase_coverage_invalid":
                draft = error.errors(include_input=True, include_url=False, include_context=False)[0]["input"]
                payload["issues"] = reference_coverage_feedback(draft)
                payload["message"] += (
                    "按issues中的字段路径修正；extra_decision_paths是多余的采购决定，应删除；不得删除原谱食材。"
                )
    return json.dumps(payload, ensure_ascii=False)


def reference_replacement_validation_issues(details):
    """仅定位独立的替代参数错误，不回显模型输入。"""
    branches = {}
    for item in details:
        location = item["loc"]
        if len(location) < 2 or location[0] != "read_selection":
            return []
        path = location[2:]
        branches.setdefault(location[1], []).append(path)
    for locations in branches.values():
        if all(
            len(loc) >= 5 and loc[0] == "meals" and isinstance(loc[1], int)
            and loc[2] == "dishes" and isinstance(loc[3], int)
            and loc[4] in {"replacement", "alternative_for", "replaces_recipe_option", "replaces_file_id"}
            for loc in locations
        ):
            positions = {
                (loc[1], loc[3], f"replacement.{loc[5]}")
                if loc[4] == "replacement" and len(loc) > 5 and loc[5] in {"target_dish_index", "member_ids"}
                else (loc[1], loc[3], "replacement")
                for loc in locations if loc[4:] != ("replacement", "none")
            }
            return [
                {"meal_index": meal, "dish_index": dish, "field": field}
                for meal, dish, field in sorted(positions)
            ]
    return []


def reference_serving_validation_issues(details):
    """仅为独立的份量错误生成补丁位置，不回显输入或模型自造字段。"""
    branches = {}
    for item in details:
        location = item["loc"]
        if len(location) < 2 or location[0] != "read_selection":
            return []
        path = location[2:]
        if path[4:] == ("serving_suggestion", "none") and item["type"] == "none_required":
            continue
        if path[4:6] == ("serving_suggestion", "ReferenceServingInput"):
            path = path[:5] + path[6:]
        branches.setdefault(location[1], []).append(path)
    fields = {"members", "ingredient_amounts"}
    leaf_fields = {"member_id", "cooked_grams", "position", "amount", "unit"}
    for locations in branches.values():
        if not all(
            len(loc) >= 5 and loc[0] == "meals" and isinstance(loc[1], int)
            and loc[2] == "dishes" and isinstance(loc[3], int) and loc[4] == "serving_suggestion"
            and (len(loc) == 5 or loc[5] in fields | {"shares"})
            for loc in locations
        ):
            continue
        paths = set()
        for loc in locations:
            root, *rest = loc[5:] or ["members"]
            path = "members" if root == "shares" else root
            if rest and isinstance(rest[0], int):
                path += f"[{rest[0]}]"
                if len(rest) > 1 and rest[1] in leaf_fields:
                    path += f".{rest[1]}"
            paths.add((loc[1], loc[3], path))
        return [{"meal_index": meal, "dish_index": dish, "field": path} for meal, dish, path in sorted(paths)]
    return []


def reference_coverage_feedback(draft):
    """只返回错项字段路径与数量，不回显稿件或运行上下文。"""
    ingredients = {}
    for mi, meal in enumerate(draft["meals"]):
        for di, dish in enumerate(meal["dishes"]):
            for ii, ingredient in enumerate(dish["ingredients"]):
                ingredients.setdefault(ingredient.strip(), f"meals[{mi}].dishes[{di}].ingredients[{ii}]")
    decisions = {}
    for pi, item in enumerate(draft.get("product_matches", [])):
        for ri, ingredient in enumerate(item["ingredient_refs"]):
            decisions.setdefault(ingredient.strip(), []).append(f"product_matches[{pi}].ingredient_refs[{ri}]")
    for pi, item in enumerate(draft.get("purchase_items", [])):
        for ri, ingredient in enumerate(item["ingredient_refs"]):
            decisions.setdefault(ingredient.strip(), []).append(f"purchase_items[{pi}].ingredient_refs[{ri}]")
    for gi, gap in enumerate(draft["purchase_gaps"]):
        decisions.setdefault(gap["ingredient"].strip(), []).append(f"purchase_gaps[{gi}].ingredient")
    issues = {
        "missing_ingredient_paths": [path for ingredient, path in ingredients.items() if ingredient not in decisions],
        "extra_decision_paths": [
            path for ingredient, paths in decisions.items() if ingredient not in ingredients for path in paths
        ],
        "duplicate_decision_paths": [paths for paths in decisions.values() if len(paths) > 1],
    }
    return {key: [p[:12] if isinstance(p, list) else p for p in paths[:12]] for key, paths in issues.items()} | {
        "counts": {key: len(paths) for key, paths in issues.items()}
    }


save_reference_meal_plan.handle_validation_error = _reference_save_validation_error


@tool(category="health", display_name="初始配餐当前上下文", args_schema=HealthReadInput)
async def get_initial_plan_context(runtime: ToolRuntime) -> dict:
    """读取服务器固定的全员选择及已同意营养投影和批准目录。"""
    from yuxi.services.health_initial_planner_service import read_initial_context_for_run

    return await read_initial_context_for_run(runtime.context)


@tool(category="health", display_name="批准目录初始三餐预览", args_schema=HealthReadInput)
async def preview_initial_meal_plan(runtime: ToolRuntime) -> dict:
    """固定选择生成三餐，仅保存本Run只读回执，不保存或采用。"""
    from yuxi.services.health_initial_planner_service import preview_initial_for_run

    return await preview_initial_for_run(runtime.context)


@tool(category="health", display_name="配餐营养依据检索", args_schema=HealthKnowledgeInput)
async def query_initial_nutrition_knowledge(query: str, runtime: ToolRuntime) -> dict:
    """从固定知识库检索搭配依据，数值与配方仍使用正式发布版本。"""
    from yuxi.services.health_initial_planner_service import search_initial_nutrition_knowledge

    return await search_initial_nutrition_knowledge(runtime.context, query)


@tool(category="health", display_name="配餐菜谱检索", args_schema=RecipeSearch)
async def search_meal_plan_recipes(query: str = "", runtime: ToolRuntime = None) -> dict:
    """检索已发布菜谱版本，返回实际原料及来源。"""
    from yuxi.services.health_meal_plan_service import meal_plan_recipes_for_run

    return await meal_plan_recipes_for_run(runtime.context, query)


@tool(category="health", display_name="三餐计划营养预览", args_schema=MealPlanToolInput)
async def preview_meal_plan(plan_date, meals, runtime: ToolRuntime) -> dict:
    """按已发布菜谱和计划量重算三餐，返回本运行的预览回执。"""
    from yuxi.services.health_meal_plan_service import create_meal_plan_preview

    spec = MealPlanSpec.model_validate({"plan_date": plan_date, "meals": meals})
    return await create_meal_plan_preview(None, None, spec, context=runtime.context)


@tool(category="health", display_name="家庭餐单当前上下文", args_schema=HealthReadInput)
async def get_family_plan_context(runtime: ToolRuntime) -> dict:
    """读取服务器选定家庭的当前档案、规则和逐人覆盖检查。"""
    from yuxi.services.health_family_planner_service import read_family_context_for_run

    return await read_family_context_for_run(runtime.context)


@tool(category="health", display_name="家庭共同换菜候选", args_schema=FamilySwapToolInput)
async def preview_family_plan_swap(meal_type, dish_index, runtime: ToolRuntime) -> dict:
    """只预览当前共同菜位的逐人合格候选，不保存新版本。"""
    from yuxi.services.health_family_planner_service import preview_family_for_run

    return await preview_family_for_run(runtime.context, "swap", {"meal_type": meal_type, "dish_index": dish_index})


@tool(category="health", display_name="家庭整份安全重算预览", args_schema=HealthReadInput)
async def preview_family_plan_regeneration(runtime: ToolRuntime) -> dict:
    """只读重算共同三餐，未就绪或预算耗尽如实返回。"""
    from yuxi.services.health_family_planner_service import preview_family_for_run

    return await preview_family_for_run(runtime.context, "regeneration", {})


@tool(category="health", display_name="家庭参与者与份量调整预览", args_schema=FamilyParticipationToolInput)
async def preview_family_plan_participation(allocations, runtime: ToolRuntime) -> dict:
    """只预览用户明确选定范围内的三餐分配，不保存或采用。"""
    from yuxi.services.health_family_planner_service import preview_family_for_run

    return await preview_family_for_run(runtime.context, "participation", {"allocations": allocations})
