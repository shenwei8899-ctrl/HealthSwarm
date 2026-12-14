"""健康数据工具只接受服务端运行上下文，不接受对象选择参数。"""

from typing import Annotated, Any
from typing import Literal

from langchain_core.tools import InjectedToolArg
from langgraph.prebuilt.tool_node import ToolRuntime
from pydantic import Field, field_validator

from yuxi.agents.toolkits.registry import tool
from yuxi.services.health_vision_types import HealthDTO
from yuxi.services.health_memory_types import MemoryKind
from yuxi.services.health_chat_meal_types import ChatMealFood, ChatMealStatement


class HealthReadInput(HealthDTO):
    """读取当前已绑定成员，拒绝额外身份或查询参数。"""

    runtime: Annotated[Any, InjectedToolArg]

    @field_validator("runtime")
    @classmethod
    def injected_runtime(cls, value):
        """只接受 ToolNode 注入的运行对象，JSON 不能伪造它。"""
        if not isinstance(value, ToolRuntime):
            raise ValueError("健康工具需要服务端运行上下文")
        return value


@tool(category="health", display_name="已确认健康指标", args_schema=HealthReadInput)
async def get_confirmed_profile(runtime: ToolRuntime) -> dict:
    """读取本会话绑定成员的已确认健康指标；完整病史和过敏档案尚不可用。"""
    from yuxi.services.health_consultation_service import confirmed_consultation_records

    return await confirmed_consultation_records(runtime.context, "report")


@tool(category="health", display_name="已确认饮食日记", args_schema=HealthReadInput)
async def get_confirmed_diet(runtime: ToolRuntime) -> dict:
    """读取本会话绑定成员的已确认饮食与营养快照；缺失数据保持未知。"""
    from yuxi.services.health_consultation_service import confirmed_consultation_records

    return await confirmed_consultation_records(runtime.context, "meal")


class DailyMealPlanInput(HealthReadInput):
    """只允许指定查询日期，身份与家庭由服务端运行上下文决定。"""

    plan_date: str = Field(
        default="",
        max_length=10,
        description="要查询的北京时间日期YYYY-MM-DD（如昨天或今天）；留空默认今天，可查过去30天至未来7天",
    )


@tool(category="health", display_name="已安排家庭餐单", args_schema=DailyMealPlanInput)
async def get_daily_meal_plan(runtime: ToolRuntime, plan_date: str = "") -> dict:
    """只读查询当前家庭某天（昨天/今天/明天等）已安排的餐单；与已确认实际饮食日记分开，缺失不代表未进食。"""
    from yuxi.services.health_consultation_service import daily_meal_plan_for_run

    return await daily_meal_plan_for_run(runtime.context, plan_date)


@tool(category="health", display_name="本人确认家庭档案", args_schema=HealthReadInput)
async def get_complete_health_profile(runtime: ToolRuntime) -> dict:
    """读取固定成员已关联的本人确认档案；自由文本不替代批准安全规则。"""
    from yuxi.services.health_family_profile_service import family_profile_for_run

    return await family_profile_for_run(runtime.context)


@tool(category="health", display_name="本人体重实测记录", args_schema=HealthReadInput)
async def get_member_weight_records(runtime: ToolRuntime) -> dict:
    """读取固定本人近30日实测体重，保留独立来源与版本；缺失保持未知。"""
    from yuxi.services.health_weight_service import weight_records_for_run

    return await weight_records_for_run(runtime.context)


@tool(category="health", display_name="本人血压实测记录", args_schema=HealthReadInput)
async def get_member_blood_pressure_records(runtime: ToolRuntime) -> dict:
    """读取本人当前线程固定范围的血压及版本，未选时近30日；缺失保持未知，不作医学判断。"""
    from yuxi.services.health_blood_pressure_service import blood_pressure_records_for_run

    return await blood_pressure_records_for_run(runtime.context)


@tool(category="health", display_name="本人血糖实测记录", args_schema=HealthReadInput)
async def get_member_blood_glucose_records(runtime: ToolRuntime) -> dict:
    """读取本人当前线程固定范围的血糖原值、条件及版本，未选时近30日；不作医学判断。"""
    from yuxi.services.health_blood_glucose_service import blood_glucose_records_for_run

    return await blood_glucose_records_for_run(runtime.context)


@tool(category="health", display_name="本人血脂四项实测记录", args_schema=HealthReadInput)
async def get_member_blood_lipids_records(runtime: ToolRuntime) -> dict:
    """读取本人当前线程固定范围的同条血脂四项及版本，未选时近30日；不补项或作医学判断。"""
    from yuxi.services.health_blood_lipids_service import blood_lipids_records_for_run

    return await blood_lipids_records_for_run(runtime.context)


class HealthKnowledgeInput(HealthReadInput):
    """模型只选择短关键词，知识范围与成员由后端决定。"""

    query: str = Field(min_length=1, max_length=120, description="营养科普短关键词，不传入成员身份或病历正文")


class ConsultationKnowledgeInput(HealthKnowledgeInput):
    """普通营养咨询可在单次科普检索成功后直接生成正文。"""

    ready_to_answer: bool = Field(
        default=False,
        strict=True,
        description="仅当本轮是通用科普且只需本次检索即可回答时传true，仍需资料或业务工具时传false",
    )


class HealthChatMealInput(HealthReadInput, ChatMealStatement):
    """只允许原文事实；身份、时间与写入权限在服务端核对。"""


@tool(category="health", display_name="记录实际吃过的一餐", args_schema=HealthChatMealInput)
async def record_actual_meal(
    source_quotes: list[str],
    meal_type: str,
    items: list[ChatMealFood],
    runtime: ToolRuntime,
    subject: str = "我",
    day_text: str = "",
    intake_quote: str = "",
) -> dict:
    """已吃事实及成员明确时自动保存；无需再次确认。未说餐次填unknown，份量可未知，不为这些缺项追问。计划/推荐/问句不保存。"""
    from yuxi.services.health_chat_meal_service import record_chat_meal

    statement = ChatMealStatement.model_validate(
        {
            "source_quotes": source_quotes,
            "meal_type": meal_type,
            "items": items,
            "subject": subject,
            "day_text": day_text,
            "intake_quote": intake_quote,
        }
    )
    return await record_chat_meal(runtime.context, statement)


@tool(category="health", display_name="读取本人饮食事实与商城分类", args_schema=HealthReadInput)
async def get_food_categories(runtime: ToolRuntime) -> dict:
    """仅返回本人已确认饮食事实和商城有货分类，不展开商品。"""
    from yuxi.services.conversation_purchase_service import get_conversation_categories

    return await get_conversation_categories(runtime.context)


class FoodPackageQuery(HealthReadInput):
    """只查询已读取的商城分类；身份与健康资料不作为检索参数。"""

    category_codes: list[str] = Field(
        min_length=1, max_length=4, description="本轮分类工具返回的真实分类编码，最多四个"
    )
    query: str = Field(default="", max_length=80, description="单个商品或食材名称；空字符串浏览所选分类")
    offset: int = Field(default=0, ge=0, le=10000, description="分页偏移，下一页使用工具返回的next_offset")


@tool(category="health", display_name="查询商城商品及营养原文", args_schema=FoodPackageQuery)
async def find_food_packages(runtime: ToolRuntime, category_codes: list[str], query: str = "", offset: int = 0) -> dict:
    """按已核对分类查在售商品原文；不读取订单或自动下单。"""
    from yuxi.services.conversation_purchase_service import find_conversation_packages

    return await find_conversation_packages(runtime.context, query, offset, category_codes)


class FoodProductSelection(HealthDTO):
    """选择本轮已查询的真实规格，不接受模型生成商品。"""

    sku_id: str = Field(min_length=1, max_length=64)
    reason: str = Field(
        min_length=1, max_length=500, description="根据本轮需求、已确认饮食事实和商品原文说明理由及不确定性"
    )


class FoodProductSelections(HealthReadInput):
    """无合适候选时保留原因，不编造商品。"""

    items: list[FoodProductSelection] = Field(max_length=3)
    empty_reason: str = Field(default="", max_length=500)
    ready_to_answer: bool = Field(
        default=False,
        strict=True,
        description="本轮所有必要资料已取得时传true，选择成功后直接生成最终回复；还需其他工具时传false",
    )


@tool(category="health", display_name="选择本轮商城推荐商品", args_schema=FoodProductSelections)
async def select_food_products(
    runtime: ToolRuntime, items: list[FoodProductSelection], empty_reason: str = "", ready_to_answer: bool = False
) -> dict:
    """查询商城后提交最多3个已读取详情的SKU及理由，生成现有商品卡片；不加购或下单。无候选传空items及原因。"""
    from yuxi.services.conversation_purchase_service import select_conversation_products

    return await select_conversation_products(
        runtime.context, [item.model_dump() for item in items], empty_reason, ready_to_answer=ready_to_answer
    )


@tool(category="health", display_name="审核营养科普检索", args_schema=HealthKnowledgeInput)
async def query_reviewed_nutrition_knowledge(query: str, runtime: ToolRuntime) -> dict:
    """检索已发布且有效的通用科普片段，返回本次运行引用；不适用于个人方案。"""
    from yuxi.services.health_evidence_service import search_nutrition_evidence

    return await search_nutrition_evidence(runtime.context, query)


@tool(category="health", display_name="授权营养科普检索", args_schema=HealthKnowledgeInput)
async def query_family_nutrition_knowledge(query: str, runtime: ToolRuntime, ready_to_answer: bool = False) -> dict:
    """检索当前角色固定资料；配餐只取菜谱参考，不替代批准目录或计算。"""
    from yuxi.services.health_family_kb_service import search_family_nutrition_knowledge

    return await search_family_nutrition_knowledge(runtime.context, query)


@tool(category="health", display_name="成员有效记忆", args_schema=HealthReadInput)
async def get_member_memories(runtime: ToolRuntime) -> dict:
    """读取当前绑定成员的账号私有自述，不能当作确诊或正式档案。"""
    from yuxi.services.health_memory_service import member_memory_for_run

    return await member_memory_for_run(runtime.context)


class HealthMemoryInput(HealthReadInput):
    """只选择当前原文及语义槽位，成员和来源消息由服务器固定。"""

    fact_key: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$", description="稳定语义键；修改已有事实时复用读取到的键")
    kind: MemoryKind
    subject: str = Field(min_length=1, max_length=80, description="原文中明确的当前成员称呼；本人会话可填我")
    quote: str = Field(
        min_length=1, max_length=500, description="当前用户消息中的完整连续原文，包含主体；不能改写或推断"
    )
    persistence: Literal["ongoing"]


@tool(category="health", display_name="保存成员长期自述", args_schema=HealthMemoryInput)
async def remember_member_fact(
    fact_key: str, kind: MemoryKind, subject: str, quote: str, persistence: Literal["ongoing"], runtime: ToolRuntime
) -> dict:
    """明确主体和长期自述可自动保存；临时体验、歧义和推断先澄清。"""
    from yuxi.services.health_memory_service import member_memory_for_run

    return await member_memory_for_run(
        runtime.context, {"fact_key": fact_key, "kind": kind, "subject": subject, "quote": quote}
    )


@tool(category="health", display_name="有效餐后反馈", args_schema=HealthReadInput)
async def get_meal_feedback(runtime: ToolRuntime) -> dict:
    """读取当前绑定成员、账号私有的单餐自述，保持原营养快照。"""
    from yuxi.services.health_meal_feedback_service import meal_feedback_for_run

    return await meal_feedback_for_run(runtime.context)
