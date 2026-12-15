"""受限配餐师复用Run执行与PG checkpoint，最终结果来自服务器回执。"""

import json
from contextlib import aclosing

from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from pydantic import ValidationError

from yuxi.agents.base import BaseAgent
from yuxi.agents.buildin.health_consultation.graph import HealthAuthorizationMiddleware
from yuxi.agents.middlewares import SteerMiddleware, TokenUsageMiddleware
from yuxi.agents.middlewares.health_memory_context import HealthMemoryContextMiddleware
from yuxi.agents.toolkits.meal_planner import (
    ReferenceMultiSaveToolInput,
    ReferenceReplacementClearToolInput,
    ReferenceReplacementRepairToolInput,
    ReferenceSingleSaveToolInput,
    search_meal_plan_recipes,
    preview_meal_plan,
    get_family_plan_context,
    preview_family_plan_swap,
    preview_family_plan_regeneration,
    preview_family_plan_participation,
    get_initial_plan_context,
    preview_initial_meal_plan,
    query_initial_nutrition_knowledge,
    get_reference_plan_context,
    find_reference_products,
    search_reference_recipes,
    read_reference_recipe,
    save_reference_meal_plan,
    reference_correction_source,
    reference_save_failure_index,
)
from yuxi.agents.toolkits.health import query_family_nutrition_knowledge
from yuxi.services.reference_catalog_recipe import CATALOG_SOURCE
from yuxi.services.reference_menu_candidates import MAX_REFERENCE_SEARCHES
from yuxi.services.health_family_planner_types import FAMILY_PLANNER_TOOLS
from yuxi.services.health_initial_meal_plan_types import INITIAL_PLANNER_TOOLS
from yuxi.services.health_safe_planner_types import SAFE_PLANNER_TOOLS
from yuxi.services.reference_meal_plan_types import REFERENCE_TOOLS
from yuxi.services.health_vision_types import HealthVisionError
from yuxi.services.health_meal_plan_types import PlannerAnswer
from yuxi.agents.toolkits.safe_meal_planner import (
    get_safe_plan_context,
    preview_safe_plan_swap,
    preview_safe_plan_regeneration,
)
from yuxi.models.chat import ChatCompletionsAdapter, load_chat_model
from yuxi.models.providers.cache import model_cache


class ReferenceContextMiddleware(AgentMiddleware):
    """每轮先读取当前授权档案，再按菜谱来源开启检索。"""

    async def awrap_model_call(self, request, handler):
        """前置工具成功后才开放后续配餐工具，服务端仍重新校验来源。"""
        tools = tuple(name for name in request.runtime.context.tools if name != "query_family_nutrition_knowledge")
        if tools == REFERENCE_TOOLS:
            current = request.state.get("messages", [])
            start = next((i for i in range(len(current) - 1, -1, -1) if isinstance(current[i], HumanMessage)), None)
            if (
                start is None
                or current[start].additional_kwargs.get("health_request_id") != request.runtime.context.request_id
            ):
                raise HealthVisionError("reference_request_mismatch", "当前配餐轮次无法核对", 409)
            receipts = [
                m for m in current[start + 1 :] if isinstance(m, ToolMessage) and m.name == "get_reference_plan_context"
            ]
            if not any(m.status == "success" for m in receipts):
                if receipts:
                    raise HealthVisionError("reference_context_unavailable", "当前档案和商城分类读取失败，请重试", 409)
                context_tools = [
                    tool for tool in request.tools if getattr(tool, "name", None) == "get_reference_plan_context"
                ]
                if not context_tools:
                    raise HealthVisionError("reference_context_unavailable", "配餐资料读取工具暂不可用", 503)
                return await handler(
                    request.override(
                        tools=context_tools,
                        tool_choice={"type": "function", "function": {"name": "get_reference_plan_context"}},
                        model_settings={**request.model_settings, "parallel_tool_calls": False},
                    )
                )
            successful = [m for m in current[start + 1 :] if isinstance(m, ToolMessage) and m.status == "success"]
            context = json.loads(next(message.content for message in reversed(receipts) if message.status == "success"))
            participant_ids = context.get("selection", {}).get("participant_ids", [])
            save_schema = ReferenceMultiSaveToolInput if len(participant_ids) > 1 else ReferenceSingleSaveToolInput
            request = request.override(
                tools=[
                    tool.model_copy(update={"args_schema": save_schema})
                    if getattr(tool, "name", None) == "save_reference_meal_plan" else tool
                    for tool in request.tools
                ]
            )
            if context.get("restriction_verification", {}).get("status") == "needs_verification":
                return await handler(request)
            catalog = context.get("sources", {}).get("recipe_source") == CATALOG_SOURCE
            if catalog:
                searches = [m for m in successful if m.name == "search_reference_recipes"]
                if not searches:
                    return await self._catalog_batch_search(request, handler)
                request = request.override(
                    tools=[
                        tool
                        for tool in request.tools
                        if tool.name in {"read_reference_recipe", "save_reference_meal_plan"}
                    ]
                )
                if not json.loads(searches[-1].content).get("items"):
                    original = request.system_message.text if request.system_message else ""
                    instruction = "本轮数据库查菜已结束。没有可用组合，只用 questions 说明 coverage_gaps 中的实际缺口。"
                    return await handler(
                        request.override(
                            tools=[],
                            tool_choice=None,
                            system_message=SystemMessage(content=f"{original}\n\n{instruction}"),
                        )
                    )
            next_tool = None
            if not catalog and not any(m.name == "find_reference_products" for m in successful):
                next_tool = "find_reference_products"
            elif "meal_targets" in context:
                missing, valid_batches = self._reference_menu_missing_options(current[start + 1 :], successful)
                if missing:
                    if MealPlanResultMiddleware._reference_read_not_searched(request.state):
                        return await handler(request)
                    reads = sum(
                        isinstance(message, ToolMessage) and message.name == "read_reference_recipe"
                        for message in current[start + 1 :]
                    )
                    searches = [
                        json.loads(message.content)
                        for message in successful
                        if message.name == "search_reference_recipes"
                    ]
                    read_limit = max(2, (len(searches[-1].get("items", [])) + 2) // 3 + 1)
                    if reads >= read_limit:
                        return await self._reference_read_question(request, handler, None)
                    read_tool = next(tool for tool in request.tools if tool.name == "read_reference_recipe")
                    original = request.system_message.text if request.system_message else ""
                    allow_menu_choice = (
                        len(valid_batches) >= 2
                        and reads == 0
                        and self._user_has_explicit_meal_preference(current[start])
                    )
                    if allow_menu_choice:
                        options_preview = [
                            {"menu_index": idx, "recipes": batch} for idx, batch in enumerate(valid_batches)
                        ]
                        instruction = (
                            f"本轮检索回执已给出 {len(valid_batches)} 套均通过三餐骨架与安全校验的备选菜单。"
                            "请结合用户本轮具体偏好从中选定最贴合的一套，本次只调用 read_reference_recipe，"
                            f"recipes 参数必须恰好等于以下任一备选的首批编号：{json.dumps(options_preview, ensure_ascii=False)}。"
                            "不得改用保存工具或混选不同菜单的编号。"
                        )
                    else:
                        instruction = (
                            "本轮检索回执已给出须打开的菜谱编号。本次只调用read_reference_recipe，"
                            f"recipes参数必须恰好是{json.dumps(missing, ensure_ascii=False)}。"
                            "不得改用保存工具或其他编号。"
                        )
                    allowed_batches = valid_batches if allow_menu_choice else [missing]
                    read_request = request.override(
                        tools=[read_tool],
                        tool_choice={"type": "function", "function": {"name": "read_reference_recipe"}},
                        model_settings={**request.model_settings, "parallel_tool_calls": False},
                        system_message=SystemMessage(content=f"{original}\n\n{instruction}"),
                    )
                    response = await handler(read_request)
                    if any(self._reference_menu_read_matches(response, batch) for batch in allowed_batches):
                        return response

                    from yuxi.services.health_consultation_service import require_consultation_attempt

                    await require_consultation_attempt(request.runtime.context, current)
                    prior_usage = TokenUsageMiddleware().build_snapshot(read_request, response)
                    retry_instruction = (
                        "本轮检索回执已给出须打开的菜谱编号。本次只调用read_reference_recipe，"
                        f"recipes参数必须恰好是{json.dumps(missing, ensure_ascii=False)}。"
                        "不得改用保存工具或其他编号。上次未按编号调用，只有这一次修正机会。"
                    )
                    retry_request = read_request.override(
                        state={**read_request.state, "token_usage": prior_usage},
                        system_message=SystemMessage(content=f"{original}\n\n{retry_instruction}"),
                    )
                    retry = await handler(retry_request)
                    if self._reference_menu_read_matches(retry, missing):
                        return retry
                    second_usage = TokenUsageMiddleware().build_snapshot(retry_request, retry)
                    return await self._reference_read_question(request, handler, second_usage)
                if (
                    missing is None
                    and successful[-1].name == "search_reference_recipes"
                    and json.loads(successful[-1].content).get("items")
                ):
                    next_tool = "read_reference_recipe"
            elif successful[-1].name == "search_reference_recipes" and json.loads(successful[-1].content).get("items"):
                next_tool = "read_reference_recipe"
            if not next_tool and "meal_targets" in context:
                attempts = sum(
                    isinstance(message, ToolMessage) and message.name == "search_reference_recipes"
                    for message in current[start + 1 :]
                )
                if attempts >= MAX_REFERENCE_SEARCHES:
                    request = request.override(
                        tools=[tool for tool in request.tools if tool.name != "search_reference_recipes"]
                    )
            if next_tool:
                request = request.override(
                    tools=[tool for tool in request.tools if getattr(tool, "name", None) == next_tool],
                    tool_choice={"type": "function", "function": {"name": next_tool}},
                    model_settings={**request.model_settings, "parallel_tool_calls": False},
                )
        return await handler(request)

    @staticmethod
    async def _catalog_batch_search(request, handler):
        """数据库流程由一次批量工具调用统一核对菜谱与当前库存。"""
        name = "search_reference_recipes"
        tools = [tool for tool in request.tools if tool.name == name]
        if not tools:
            raise HealthVisionError("reference_search_unavailable", "菜谱检索工具暂不可用", 503)
        original = request.system_message.text if request.system_message else ""
        instruction = (
            "只调用一次 search_reference_recipes，把本餐所有菜名或食材关键词放进同一个 queries 数组，最多四项。"
        )
        response = await handler(
            request.override(
                tools=tools,
                tool_choice={"type": "function", "function": {"name": name}},
                model_settings={**request.model_settings, "parallel_tool_calls": False},
                system_message=SystemMessage(content=f"{original}\n\n{instruction}"),
            )
        )
        message = response.result[-1] if response.result else None
        if (
            not isinstance(message, AIMessage)
            or message.invalid_tool_calls
            or len(message.tool_calls) != 1
            or message.tool_calls[0]["name"] != name
        ):
            raise HealthVisionError("reference_tool_parameters_invalid", "请将菜谱关键词放在一次批量检索中", 422)
        return response

    @staticmethod
    def _user_has_explicit_meal_preference(human_message):
        """识别用户在聊天中是否提出了具体菜品/风格/口味诉求（区别于首页一键自动生成）。"""
        text = (getattr(human_message, "text", None) or str(getattr(human_message, "content", "") or "")).strip()
        if not text:
            return False
        generic = {
            "生成今日餐单",
            "安排今日餐单",
            "帮我安排今日餐单",
            "请生成今日餐单",
            "生成今天餐单",
            "安排今天餐单",
            "重新生成",
            "帮我生成今天三餐",
        }
        if text in generic:
            return False
        return any(
            kw in text
            for kw in (
                "想吃",
                "想喝",
                "不想",
                "不要",
                "别放",
                "少油",
                "清淡",
                "微辣",
                "不吃辣",
                "粥",
                "面",
                "汤",
                "鱼",
                "虾",
                "鸡",
                "牛",
                "猪",
                "蛋",
                "豆腐",
                "蔬菜",
                "快手",
                "简单",
                "粤菜",
                "川菜",
                "湘菜",
                "家常",
                "换",
            )
        )

    @staticmethod
    def _reference_menu_missing_options(messages, successful):
        """若本轮已打开某套备选菜单的菜谱则锁定该套继续读完；否则返回全部合规菜单首批供模型按偏好选定。"""
        saves = [
            message
            for message in messages
            if isinstance(message, ToolMessage) and message.name == "save_reference_meal_plan"
        ]
        if saves:
            return None, []
        searches = [json.loads(message.content) for message in successful if message.name == "search_reference_recipes"]
        if not searches or not isinstance(searches[-1].get("menus"), list):
            return None, []
        hits = {
            (item.get("file_id"), item.get("chunk_id"))
            for item in searches[-1].get("items", [])
            if isinstance(item, dict)
        }
        opened = {
            (item.get("file_id"), item.get("chunk_id"))
            for message in successful
            if message.name == "read_reference_recipe"
            for item in json.loads(message.content).get("items", [json.loads(message.content)])
            if isinstance(item, dict)
        }
        valid_menus = []
        for menu in searches[-1]["menus"]:
            refs = [(dish.get("file_id"), dish.get("chunk_id")) for meal in menu for dish in meal.get("dishes", [])]
            if refs and all(file_id and chunk_id and (file_id, chunk_id) in hits for file_id, chunk_id in refs):
                valid_menus.append(list(dict.fromkeys(refs)))
        if not valid_menus:
            return None, []
        # 只要已有任意一套合法菜单的全部菜谱均已读取，即允许模型直接保存（含读完一套后又多读其他候选菜优化搭配的场景）
        if opened and any(set(refs) <= opened for refs in valid_menus):
            return [], []
        # 若模型已经按某一套合法菜单开始打开原谱，锁定该套并续读其剩余菜谱
        if opened:
            for refs in valid_menus:
                if opened <= set(refs):
                    remaining = [
                        {"file_id": file_id, "chunk_id": chunk_id}
                        for file_id, chunk_id in refs
                        if (file_id, chunk_id) not in opened
                    ][:3]
                    return remaining, [remaining] if remaining else []
        batches = []
        for refs in valid_menus:
            batch = [
                {"file_id": file_id, "chunk_id": chunk_id}
                for file_id, chunk_id in refs
                if (file_id, chunk_id) not in opened
            ][:3]
            if batch and batch not in batches:
                batches.append(batch)
        return (batches[0] if batches else []), batches

    @staticmethod
    def _reference_menu_missing(messages, successful):
        """从当前检索回执选首个可核对菜单，批量打开尚未读取的原谱。"""
        missing, _ = ReferenceContextMiddleware._reference_menu_missing_options(messages, successful)
        return missing

    @staticmethod
    def _reference_menu_read_matches(response, missing):
        """只放行真实模型提交且恰好引用本轮检索编号的读取调用。"""
        message = response.result[-1] if response.result else None
        if not isinstance(message, AIMessage) or message.invalid_tool_calls or len(message.tool_calls) != 1:
            return False
        call = message.tool_calls[0]
        if (
            not isinstance(call.get("id"), str)
            or not call["id"].strip()
            or call["name"] != "read_reference_recipe"
            or not isinstance(call["args"], dict)
        ):
            return False
        args = call["args"]
        if len(missing) == 1 and args == missing[0]:
            return True
        recipes = args.get("recipes")
        if set(args) != {"recipes"} or not isinstance(recipes, list) or len(recipes) != len(missing):
            return False
        return all(isinstance(item, dict) and set(item) == {"file_id", "chunk_id"} for item in recipes) and {
            (item.get("file_id"), item.get("chunk_id")) for item in recipes
        } == {(item["file_id"], item["chunk_id"]) for item in missing}

    @staticmethod
    async def _reference_read_question(request, handler, prior_usage):
        """读取无法完成时由真实模型提出问题，使最终消息保留模型审计身份。"""
        from yuxi.services.health_consultation_service import require_consultation_attempt

        await require_consultation_attempt(request.runtime.context, request.state.get("messages", []))
        original = request.system_message.text if request.system_message else ""
        question_request = request.override(
            state={**request.state, "token_usage": prior_usage} if prior_usage else request.state,
            tools=[],
            tool_choice=None,
            response_format=None,
            system_message=SystemMessage(
                content=f"{original}\n\n菜谱来源读取未能完成。现在不要调用工具，"
                '只输出合法JSON：{"questions":["请重新提交调整，我会重新核对菜谱来源。"]}。'
            ),
        )
        response = await handler(question_request)
        answer = response.result[-1] if response.result else None
        if not isinstance(answer, AIMessage) or answer.tool_calls or answer.invalid_tool_calls:
            raise HealthVisionError("reference_read_recovery_invalid", "菜谱读取仍无效，本轮已停止", 422)
        try:
            if PlannerAnswer.model_validate_json(answer.text).questions:
                return response
        except ValidationError:
            pass
        raise HealthVisionError("reference_read_recovery_invalid", "菜谱读取仍无效，本轮已停止", 422)


class MealPlanResultMiddleware(AgentMiddleware):
    """模型不能自行输出菜谱、营养或审核事实。"""

    async def awrap_model_call(self, request, handler):
        """本轮参考餐单保存成功后，只进行一次真实的无工具最终调用。"""
        from yuxi.services.health_meal_plan_service import planner_final_result

        tools = tuple(name for name in request.runtime.context.tools if name != "query_family_nutrition_knowledge")
        if tools == REFERENCE_TOOLS:
            messages = self._reference_model_messages(request)
            if messages != request.messages:
                request = request.override(messages=messages)
        preview_id = self._saved_reference_preview(request.state, request.runtime.context)
        if preview_id is None:
            if tools == REFERENCE_TOOLS and self._reference_read_not_searched(request.state):
                original = request.system_message.text if request.system_message else ""
                response = await handler(
                    request.override(
                        tools=[],
                        tool_choice=None,
                        response_format=None,
                        system_message=SystemMessage(
                            content=f"{original}\n\n刚才选用的菜谱编号不在本轮检索结果中。"
                            '现在不要调用工具，只输出合法JSON：{"questions":["请重新提交调整，或提供那道菜的做法。"]}。'
                        ),
                    )
                )
                answer = response.result[-1] if response.result else None
                if not isinstance(answer, AIMessage) or answer.tool_calls or answer.invalid_tool_calls:
                    raise HealthVisionError("reference_source_question_invalid", "菜谱来源无法核对，本轮已停止", 422)
                try:
                    if PlannerAnswer.model_validate_json(answer.text).questions:
                        return response
                except ValidationError:
                    pass
                raise HealthVisionError("reference_source_question_invalid", "菜谱来源无法核对，本轮已停止", 422)
            tools = tuple(name for name in request.runtime.context.tools if name != "query_family_nutrition_knowledge")
            save_failure = None
            serving_issues = None
            correction_kind = "save"
            if tools == REFERENCE_TOOLS:
                messages = request.state.get("messages", [])
                save_failure = reference_save_failure_index(messages, request.runtime.context.request_id)
                save_error_code = (
                    json.loads(messages[save_failure].content).get("error_code") if save_failure is not None else None
                )
                if save_failure is not None:
                    if save_error_code == "reference_quote_invalid":
                        correction_kind = "quote"
                    elif save_error_code in {"recipe_translation_missing", "recipe_translation_invalid"}:
                        correction_kind = "translation"
                    if "save_reference_meal_plan" not in {getattr(tool, "name", None) for tool in request.tools}:
                        raise HealthVisionError(
                            f"reference_{correction_kind}_correction_invalid", "餐单保存修正工具当前不可用", 422
                        )
                    if any(isinstance(message, AIMessage) for message in messages[save_failure + 1 :]):
                        raise HealthVisionError(
                            "reference_translation_correction_invalid"
                            if correction_kind == "translation"
                            else f"reference_{correction_kind}_correction_exhausted",
                            "餐单保存修正未完成，本轮已停止，请重新生成",
                            422,
                        )
                    if save_error_code == "reference_amounts_invalid":
                        from yuxi.services.reference_meal_selection_service import serving_correction_issues

                        selection = reference_correction_source(
                            messages, save_failure, request.runtime.context.request_id,
                            "reference_save_correction_exhausted",
                        )
                        serving_issues = serving_correction_issues(
                            selection, json.loads(messages[save_failure].content)["issues"]
                        )
                    save_tool = next(tool for tool in request.tools if tool.name == "save_reference_meal_plan")
                    if save_error_code == "reference_replacement_invalid":
                        repair_schema = (
                            ReferenceReplacementRepairToolInput
                            if save_tool.args_schema is ReferenceMultiSaveToolInput
                            else ReferenceReplacementClearToolInput
                        )
                        save_tool = save_tool.model_copy(update={"args_schema": repair_schema})
                    request = request.override(
                        tools=[save_tool],
                        tool_choice={"type": "function", "function": {"name": "save_reference_meal_plan"}},
                    )

            if tools == REFERENCE_TOOLS and request.tools and isinstance(request.model, ChatCompletionsAdapter):
                # 工具参数接收完整响应后再执行；不改变原模型或无工具最终回复。
                recovery_tool = self._reference_parameter_recovery(request)
                if save_failure is not None:
                    recovery_tool = "save_reference_meal_plan"
                original = request.system_message.text if request.system_message else ""
                request = request.override(
                    model=request.model.model_copy(update={"complete_tool_responses": True}),
                    model_settings={**request.model_settings, "parallel_tool_calls": False},
                    tool_choice=(
                        {"type": "function", "function": {"name": recovery_tool}}
                        if recovery_tool is not None
                        else request.tool_choice
                    ),
                    system_message=SystemMessage(
                        content=f"{original}\n\n每次只调用一个工具，并填写该工具的全部必填参数。"
                        "portion_quote、nutrition_quote只能逐字引用已读取原文；无对应说明时提交null或不填，"
                        "不得估算、拼接、翻译或将个人食用份量冒充原文引句。"
                        + (
                            "上次整批调用缺少必填参数，真实工具反馈已保留；"
                            "本次只纠正指定工具的一个调用，参数必须取自本轮已读取的真实资料，不猜测查询结果或来源标识。"
                            if recovery_tool is not None and save_failure is None
                            else ""
                        )
                        + (
                            "餐单份量校验失败。本次只调用一次save_reference_meal_plan，仅提交serving_correction。"
                            f"按这份完整待修正列表填写，索引从0开始：{json.dumps(serving_issues, ensure_ascii=False)}。"
                            "每道菜只提交报错的members或ingredient_amounts字段及其完整列表；两个字段都报错才同时提交。"
                            "members每人只填member_id和cooked_grams。ingredient_amounts只用有依据的允许单位，"
                            "原谱勺量或无法估算项应留在原文，必要时可提交空列表。"
                            "未报错字段、菜谱、制作时间和商品选择由服务端保留。"
                            if save_error_code == "reference_amounts_invalid"
                            else "餐单替代关系校验失败。本次只调用一次save_reference_meal_plan，"
                            "仅提交replacement_correction。"
                            "按真实工具反馈列出全部待修正菜位，meal_index和dish_index均从0开始。"
                            "本应是共用菜时填replacement=null。多人替代菜使用本餐共用菜的菜位索引和本餐部分成员。"
                            "首次的菜谱、餐次、份量和商品由服务端从原稿保留，不能重新提交。"
                            if save_error_code == "reference_replacement_invalid"
                            else "餐单中文译文校验失败。本次只调用一次save_reference_meal_plan，"
                            "且只提交translation_correction："
                            "列出需修正的首次已选recipe_option和完整display_zh。"
                            "首次保存的餐次、菜谱和商品由服务端保留；不得重新提交read_selection、meals或product_matches。"
                            "按真实错误定位译文，保持原文数量、时间、单位和步骤顺序。"
                            if save_error_code in {"recipe_translation_missing", "recipe_translation_invalid"}
                            else "餐单的菜谱选项无效。本次只调用一次save_reference_meal_plan，"
                            "从本轮read_reference_recipe的成功回执逐字复制recipe_option。"
                            if save_error_code == "reference_recipe_option_invalid"
                            else "所选商品未对应本次原谱食材。本次只调用一次save_reference_meal_plan，"
                            "重新核对已读原谱recipe_check中的candidate_products；product_matches只提交候选product_id和对应candidate_keys。"
                            "不得自行提交ingredient_refs或purchase_gaps；无候选食材由后台保留为自行购买。"
                            if save_error_code == "reference_ingredient_mismatch"
                            else "餐单保存校验失败，按最新真实工具反馈修正；"
                            "原文、采购对应、中文译文各仅有一次修正机会。"
                            "按反馈纠正餐次、规格或食材采购对应，不编造商品或原因；只调用一次保存工具。"
                            if save_failure is not None
                            else ""
                        )
                    ),
                )
            response = await handler(request)
            if (
                tools == REFERENCE_TOOLS
                and save_failure is None
                and self._reference_save_ready(request)
                and response.result
                and isinstance(response.result[-1], AIMessage)
            ):
                answer = response.result[-1]
                if not answer.tool_calls:
                    try:
                        PlannerAnswer.model_validate_json(answer.text)
                    except ValidationError:
                        from yuxi.services.health_consultation_service import require_consultation_attempt

                        await require_consultation_attempt(request.runtime.context, request.state.get("messages", []))
                        prior_update = getattr(getattr(response, "command", None), "update", None)
                        prior_usage = prior_update.get("token_usage") if isinstance(prior_update, dict) else None
                        if prior_usage is None:
                            # 内层 middleware 的 Command 在 handler 边界归一化后不可见；
                            # 用同一套计量逻辑把首次外呼带入重试，避免少记一次调用。
                            from yuxi.agents.middlewares.token_usage import TokenUsageMiddleware

                            prior_usage = TokenUsageMiddleware().build_snapshot(request, response)
                        save_tool = next(tool for tool in request.tools if tool.name == "save_reference_meal_plan")
                        original = request.system_message.text if request.system_message else ""
                        retry = await handler(
                            request.override(
                                state={**request.state, "token_usage": prior_usage} if prior_usage else request.state,
                                tools=[save_tool],
                                tool_choice={"type": "function", "function": {"name": "save_reference_meal_plan"}},
                                model_settings={**request.model_settings, "parallel_tool_calls": False},
                                system_message=SystemMessage(
                                    content=f"{original}\n\n已读取本轮档案、商品和原谱，但上一条回复没有提交餐单回执。"
                                    "现在只调用一次save_reference_meal_plan；餐次、菜谱、原料与商品必须来自本轮真实读取，"
                                    "顶层只提交read_selection；其中use_read_recipes和auto_purchase_matches均为true，"
                                    "meals逐项使用本轮真实recipe_option。缺货和无法证明匹配的食材如实保留缺口。"
                                    "工具参数必须是合法JSON，不要直接输出餐单正文。"
                                ),
                            )
                        )
                        retried = retry.result[-1] if retry.result else None
                        if (
                            not isinstance(retried, AIMessage)
                            or retried.invalid_tool_calls
                            or len(retried.tool_calls) != 1
                            or retried.tool_calls[0]["name"] != "save_reference_meal_plan"
                        ):
                            raise HealthVisionError(
                                "reference_tool_parameters_invalid", "餐单保存参数仍无效，本轮已停止，请重新生成", 422
                            )
                        return retry
            return response

        # 当前 Run 的完成审计、成员权限和菜谱原文仍由原服务重验。
        await planner_final_result(request.runtime.context, json.dumps({"preview_id": preview_id}))
        original = request.system_message.text if request.system_message else ""
        instruction = (
            "本轮所选餐次已通过保存工具完成，资料准备结束。"
            "当前仅生成最终回复，不再检索、调用工具或修改餐单。"
            f'最终仅输出 {{"preview_id":"{preview_id}"}}，服务器将重新核对并装配已保存的真实餐单。'
        )
        return await handler(
            request.override(
                tools=[],
                tool_choice=None,
                response_format=None,
                messages=[next(message for message in reversed(request.messages) if isinstance(message, HumanMessage))],
                system_message=SystemMessage(content=f"{original}\n\n{instruction}"),
            )
        )

    async def aafter_model(self, state, runtime):
        """保持消息身份，将最终回执替换为权威结构化快照。"""
        from yuxi.services.health_meal_plan_service import planner_final_result

        message = state["messages"][-1]
        preview_id = self._saved_reference_preview(state, runtime.context)
        save_failure = None
        if preview_id is None and (
            tuple(name for name in runtime.context.tools if name != "query_family_nutrition_knowledge")
            == REFERENCE_TOOLS
        ):
            save_failure = reference_save_failure_index(state["messages"], runtime.context.request_id)
        if (
            preview_id is None
            and save_failure is not None
            and not self._reference_read_not_searched(state)
            and message.type == "ai"
            and (
                message.invalid_tool_calls
                or len(message.tool_calls) != 1
                or message.tool_calls[0]["name"] != "save_reference_meal_plan"
            )
        ):
            error_code = json.loads(state["messages"][save_failure].content).get("error_code")
            kind = (
                "quote"
                if error_code == "reference_quote_invalid"
                else "translation"
                if error_code in {"recipe_translation_missing", "recipe_translation_invalid"}
                else "save"
            )
            raise HealthVisionError(
                "reference_save_correction_exhausted"
                if error_code == "reference_replacement_invalid"
                else f"reference_{kind}_correction_invalid",
                "餐单保存修正须只提交一个保存调用，本轮已停止", 422,
            )
        if preview_id is not None and message.type == "ai" and (message.tool_calls or message.invalid_tool_calls):
            raise HealthVisionError("planner_finalization_invalid", "餐单保存后的最终回复不允许继续调用工具", 422)
        if message.type == "ai" and not message.tool_calls:
            answer = json.dumps({"preview_id": preview_id}) if preview_id is not None else message.text
            result = await planner_final_result(runtime.context, answer)
            return {"messages": [message.model_copy(update={"content": json.dumps(result, ensure_ascii=False)})]}

    @staticmethod
    def _reference_read_not_searched(state):
        """只识别本轮最近一条已拒绝的原谱读取回执。"""
        for message in reversed(state.get("messages", [])):
            if isinstance(message, HumanMessage):
                return False
            if not isinstance(message, ToolMessage):
                continue
            if message.name != "read_reference_recipe" or message.status != "error":
                return False
            try:
                return json.loads(message.content).get("error_code") == "reference_recipe_not_searched"
            except (TypeError, ValueError):
                return False
        return False

    @staticmethod
    def _reference_model_messages(request):
        """模型不再重复读取旧轮工具流水；原 checkpoint 和当前轮来源回执保持完整。"""
        messages = request.messages
        for index in range(len(messages) - 1, -1, -1):
            if isinstance(messages[index], HumanMessage):
                if messages[index].additional_kwargs.get("health_request_id") != request.runtime.context.request_id:
                    return messages
                current = messages[index:]
                latest_context = next(
                    (
                        item
                        for item in reversed(current)
                        if isinstance(item, ToolMessage)
                        and item.status == "success"
                        and item.name == "get_reference_plan_context"
                    ),
                    None,
                )
                try:
                    sources = json.loads(latest_context.content).get("sources", {}) if latest_context else {}
                    catalog = sources.get("recipe_source") == CATALOG_SOURCE
                except (TypeError, ValueError, AttributeError):
                    catalog = False
                compact = (
                    MealPlanResultMiddleware._compact_catalog_receipt
                    if catalog
                    else MealPlanResultMiddleware._compact_reference_products
                )
                return [
                    message
                    for message in messages[:index]
                    if not isinstance(message, ToolMessage)
                    and not (isinstance(message, AIMessage) and (message.tool_calls or message.invalid_tool_calls))
                ] + [compact(message) for message in current]
        return messages

    @staticmethod
    def _compact_catalog_receipt(message):
        """仅投影模型需要的编号、原谱和采购状态；完整回执留给服务端核验。"""
        if not isinstance(message, ToolMessage) or message.status != "success":
            return message
        if message.name not in {"get_reference_plan_context", "search_reference_recipes", "read_reference_recipe"}:
            return MealPlanResultMiddleware._compact_reference_products(message)
        payload = json.loads(message.content)
        if message.name == "get_reference_plan_context":
            payload["sources"] = {"recipe_source": CATALOG_SOURCE}
            if not (payload.get("current_daily_plan") or {}).get("meals"):
                payload.pop("current_daily_plan", None)
        elif message.name == "search_reference_recipes":
            payload["items"] = [
                {
                    key: item[key]
                    for key in ("file_id", "name", "purchase_status", "dish_role", "heaviness", "cuisine_tags")
                    if key in item
                }
                for item in payload["items"]
            ]
        else:
            items = []
            for item in payload.get("items", [payload]):
                check = item.get("recipe_check", {})
                if check.get("status") == "needs_review":
                    items.append(item)
                    continue
                facts = {key: item[key] for key in ("recipe_option", "file_id", "chunk_id")}
                projection = {
                    key: check[key]
                    for key in (
                        "name", "ingredients", "steps", "status", "food_groups", "display_zh", "translation_status"
                    )
                    if key in check
                }
                groups = []
                for position, group in enumerate(check["ingredient_matches"]):
                    candidates = group.get("candidate_products", [])
                    if group["status"] == "matched" and len(candidates) <= 1:
                        continue
                    output = {"position": position, "status": group["status"]}
                    if len(candidates) > 1:
                        output["candidate_key"] = group["candidate_key"]
                        output["candidate_products"] = [
                            {key: value for key, value in candidate.items() if key in {"product_id", "product_name"}}
                            for candidate in candidates
                        ]
                    groups.append(output)
                projection["ingredient_matches"] = groups
                items.append({**facts, "recipe_check": projection})
            payload = {"items": items} if "items" in payload else items[0]
        return message.model_copy(update={"content": json.dumps(payload, ensure_ascii=False, separators=(",", ":"))})

    @staticmethod
    def _compact_reference_products(message):
        """模型读取完整原谱字段与精简商品候选；审计保留未裁剪回执。"""
        if (
            not isinstance(message, ToolMessage)
            or message.name not in {"find_reference_products", "read_reference_recipe"}
            or message.status != "success"
        ):
            return message
        try:
            payload = json.loads(message.content)
        except (TypeError, ValueError):
            return message
        if not isinstance(payload, dict):
            return message
        if message.name == "read_reference_recipe":
            from copy import deepcopy

            payload = deepcopy(payload)
            for item in payload.get("items", [payload]):
                if not isinstance(item, dict) or not isinstance(item.get("recipe_check"), dict):
                    return message
                check = item["recipe_check"]
                if check.get("status") != "needs_review" and all(
                    key in check for key in ("name", "ingredients", "steps")
                ):
                    item.pop("content", None)
                for group in check.get("ingredient_matches", []):
                    group.pop("candidate_skus", None)
                    group["candidate_products"] = [
                        {key: value for key, value in product.items() if key in {"product_id", "product_name"}}
                        for product in group.get("candidate_products", [])
                    ]
            return message.model_copy(
                update={"content": json.dumps(payload, ensure_ascii=False, separators=(",", ":"))}
            )
        if not isinstance(payload.get("products"), list) or not payload["products"]:
            return message
        if any(not isinstance(product, dict) for product in payload["products"]):
            return message
        compact = {key: value for key, value in payload.items() if key not in {"catalog", "products"}}
        compact["products"] = [
            {
                key: value[:320] if key == "product_description" and isinstance(value, str) else value
                for key, value in product.items()
                if key not in {"skus", "image_url"}
            }
            for product in payload["products"]
        ]
        return message.model_copy(update={"content": json.dumps(compact, ensure_ascii=False, separators=(",", ":"))})

    @staticmethod
    def _reference_parameter_recovery(request):
        """只用当前请求真实缺参反馈选择下一节点工具，单次缺参失败即停止。"""
        messages = request.state.get("messages", [])
        for index in range(len(messages) - 1, -1, -1):
            if isinstance(messages[index], HumanMessage):
                if messages[index].additional_kwargs.get("health_request_id") != request.runtime.context.request_id:
                    return None
                break
        else:
            return None

        current = messages[index + 1 :]
        for index in range(len(current) - 1, -1, -1):
            if isinstance(current[index], AIMessage):
                calls = current[index].tool_calls
                feedback = current[index + 1 :]
                break
        else:
            return None

        required_tools = {
            "find_reference_products",
            "search_reference_recipes",
            "read_reference_recipe",
            "save_reference_meal_plan",
        }
        allowed = {getattr(tool, "name", None) for tool in request.tools} & required_tools
        if not calls or any(call["name"] not in allowed or call["args"] != {} for call in calls):
            return None
        call_ids = {call["id"] for call in calls}
        if None in call_ids or "" in call_ids or len(call_ids) != len(calls):
            return None
        if len(feedback) != len(calls) or any(not isinstance(item, ToolMessage) for item in feedback):
            return None
        results = {item.tool_call_id: item for item in feedback}
        if set(results) != call_ids or any(
            results[call["id"]].status != "error" or results[call["id"]].name != call["name"] for call in calls
        ):
            return None
        if len(calls) == 1:
            raise HealthVisionError(
                "reference_tool_parameters_invalid", "配餐工具缺少必要参数，本轮已停止，请重新生成", 422
            )
        return calls[0]["name"]

    @staticmethod
    def _reference_save_ready(request):
        """仅本轮已成功读取档案、商品和原谱时才补一次遗漏的保存调用。"""
        if "save_reference_meal_plan" not in {getattr(tool, "name", None) for tool in request.tools}:
            return False
        messages = request.state.get("messages", [])
        for index in range(len(messages) - 1, -1, -1):
            if isinstance(messages[index], HumanMessage):
                if messages[index].additional_kwargs.get("health_request_id") != request.runtime.context.request_id:
                    return False
                break
        else:
            return False
        read = {
            message.name: message
            for message in messages[index + 1 :]
            if isinstance(message, ToolMessage) and message.status == "success"
        }
        required = {"get_reference_plan_context", "search_reference_recipes", "read_reference_recipe"}
        if not required <= read.keys():
            return False
        if "find_reference_products" in read:
            return True
        try:
            recipe = json.loads(read["read_reference_recipe"].content)
            items = recipe.get("items", [recipe])
            return bool(items) and all(item.get("catalog_version") for item in items)
        except (TypeError, ValueError, AttributeError):
            return False

    @staticmethod
    def _saved_reference_preview(state, context):
        """仅选择当前请求消息之后唯一的成功保存回执，不沿用旧轮次。"""
        tools = tuple(name for name in context.tools if name != "query_family_nutrition_knowledge")
        if tools != REFERENCE_TOOLS:
            return None

        messages = state.get("messages", [])
        for index in range(len(messages) - 1, -1, -1):
            human = messages[index]
            if isinstance(human, HumanMessage):
                if human.additional_kwargs.get("health_request_id") != context.request_id:
                    return None
                break
        else:
            return None

        previews = set()
        for message in messages[index + 1 :]:
            if not (
                isinstance(message, ToolMessage)
                and message.name == "save_reference_meal_plan"
                and message.status == "success"
            ):
                continue
            try:
                payload = json.loads(message.content)
                preview_id = payload.get("preview_id") if isinstance(payload, dict) else None
                if not isinstance(preview_id, str) or not preview_id:
                    raise ValueError("缺少参考餐单回执")
            except (TypeError, ValueError):
                raise HealthVisionError("reference_receipt_invalid", "参考餐单保存回执无法核对", 409) from None
            previews.add(preview_id)
        if len(previews) > 1:
            raise HealthVisionError("reference_receipt_invalid", "本轮存在多个不同参考餐单，请重新生成", 409)
        return next(iter(previews), None)


class HealthMealPlannerAgent(BaseAgent):
    """初始配餐、单成员草稿或已选餐单的只读预览，由服务器装配资源。"""

    name = "基础配餐师"
    description = "知识库日常参考餐单，以及正式个人/家庭餐单的换菜和重算预览；营养缺项明确展示，专业审核独立处理。"

    async def _stream_input_with_state(self, graph_input, *, context, **kwargs):
        """保留工具审计和核验后的checkpoint；消息正文在发布端过滤。"""
        async with aclosing(super()._stream_input_with_state(graph_input, context=context, **kwargs)) as stream:
            async for mode, payload in stream:
                if mode in {"messages", "checkpoint"} or (mode == "stream_event" and payload.get("method") == "tools"):
                    yield mode, payload

    async def get_graph(self, *, context, **kwargs):
        """固定工具与发布Skill，不加载个人扩展或默认模型。"""
        from yuxi.services.health_consultation_service import require_consultation_attempt

        if not getattr(context, "_runtime_prepared", False):
            raise ValueError("构图需要已准备的 Context")
        await require_consultation_attempt(context)
        planner_tools = [name for name in context.tools if name != "query_family_nutrition_knowledge"]
        if tuple(planner_tools) == REFERENCE_TOOLS:
            tools = [
                get_reference_plan_context,
                find_reference_products,
                search_reference_recipes,
                read_reference_recipe,
                save_reference_meal_plan,
            ]
        elif tuple(planner_tools) == SAFE_PLANNER_TOOLS:
            tools = [get_safe_plan_context, preview_safe_plan_swap, preview_safe_plan_regeneration]
        elif tuple(planner_tools) == INITIAL_PLANNER_TOOLS:
            tools = [get_initial_plan_context, preview_initial_meal_plan, query_initial_nutrition_knowledge]
        elif tuple(planner_tools) == FAMILY_PLANNER_TOOLS:
            tools = [
                get_family_plan_context,
                preview_family_plan_swap,
                preview_family_plan_regeneration,
                preview_family_plan_participation,
            ]
        elif planner_tools == ["search_meal_plan_recipes", "preview_meal_plan"]:
            tools = [search_meal_plan_recipes, preview_meal_plan]
        else:
            raise ValueError("配餐工具必须是服务器固定模式")
        if "query_family_nutrition_knowledge" in context.tools:
            tools.append(query_family_nutrition_knowledge)
        return create_agent(
            model=load_chat_model(fully_specified_name=context.model, session_id=context.thread_id),
            tools=tools,
            system_prompt=context.system_prompt,
            middleware=[
                SteerMiddleware(),
                HealthAuthorizationMiddleware(model_cache.get_model_info(context.model)),
                *([HealthMemoryContextMiddleware(planner=True)] if tuple(planner_tools) == REFERENCE_TOOLS else []),
                ReferenceContextMiddleware(),
                MealPlanResultMiddleware(),
                TokenUsageMiddleware(),
            ],
            context_schema=self.context_schema,
            checkpointer=await self._get_checkpointer(),
        )
