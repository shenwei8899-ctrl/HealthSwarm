"""参考菜谱与实际商品规格共用商城双层分类/单品编码与内置中英文大类展开规则。"""

import re

from yuxi.repositories.shop_catalog_repository import lookup_restriction_ingredients
from yuxi.services.health_vision_types import HealthVisionError
from yuxi.services.reference_recipe_matching import ingredient_food

UNVERIFIED_REFERENCE_SKU_DETAIL = "暂无已核对该饮食限制的商城规格，请核对配料资料后再准备。"

GROUP_RESTRICTION_MAP = {
    "seafood": {
        "triggers": ("海鲜", "水产", "水产海鲜", "鱼虾蟹", "鱼虾", "seafood"),
        "shop_categories": ("水产海鲜",),
        "zh": (
            "海鲜",
            "鱼",
            "三文鱼",
            "鳕鱼",
            "鲈鱼",
            "带鱼",
            "黄鱼",
            "金枪鱼",
            "鲫鱼",
            "鲤鱼",
            "鳗鱼",
            "鲳鱼",
            "比目鱼",
            "沙丁鱼",
            "秋刀鱼",
            "罗非鱼",
            "巴沙鱼",
            "多宝鱼",
            "虾",
            "虾仁",
            "虾皮",
            "龙虾",
            "小龙虾",
            "蟹",
            "螃蟹",
            "贝",
            "蛤蜊",
            "花甲",
            "生蚝",
            "牡蛎",
            "扇贝",
            "青口",
            "贻贝",
            "鲍鱼",
            "鱿鱼",
            "墨鱼",
            "章鱼",
            "海参",
            "海带",
            "紫菜",
        ),
        "allergy_extra_zh": (),
        "en": (
            r"\b(?:fish|salmon|cod|tilapia|trout|tuna|halibut|sardines?|anchov(?:y|ies)|mackerel|eel|"
            r"shrimps?|prawns?|crabs?|lobsters?|crawfish|crayfish|clams?|mussels?|oysters?|scallops?|"
            r"squids?|calamari|octopus|abalone|seafood|shellfish|crustaceans?|seaweed|kelp|nori)\b"
        ),
        "allergy_extra_en": None,
        "scrub_zh": ("鱼香肉丝", "鱼香茄子", "鱼香汁", "鱼香酱", "鱼香"),
        "scrub_en": None,
    },
    "fish": {
        "triggers": ("鱼类", "含鱼类", "鱼", "fish"),
        "shop_categories": (),
        "zh": (
            "鱼",
            "三文鱼",
            "鳕鱼",
            "鲈鱼",
            "带鱼",
            "黄鱼",
            "鲫鱼",
            "鲤鱼",
            "金枪鱼",
            "鳗鱼",
            "鲳鱼",
            "比目鱼",
            "沙丁鱼",
            "秋刀鱼",
            "罗非鱼",
            "巴沙鱼",
            "多宝鱼",
            "草鱼",
            "黑鱼",
            "鳜鱼",
        ),
        "allergy_extra_zh": (),
        "en": r"\b(?:fish|salmon|cod|tilapia|trout|tuna|halibut|sardines?|anchov(?:y|ies)|mackerel|eel|snapper|bass)\b",
        "allergy_extra_en": None,
        "scrub_zh": ("鱼香肉丝", "鱼香茄子", "鱼香汁", "鱼香酱", "鱼香", "鱿鱼", "墨鱼", "章鱼", "鲍鱼"),
        "scrub_en": r"\b(?:jellyfish|starfish|cuttlefish|crayfish|crawfish|shellfish)\b",
    },
    "shellfish": {
        "triggers": ("含甲壳类", "甲壳类", "虾蟹", "shellfish", "crustacean", "crustaceans"),
        "shop_categories": (),
        "zh": (
            "虾",
            "虾仁",
            "虾皮",
            "虾米",
            "基围虾",
            "明虾",
            "龙虾",
            "小龙虾",
            "蟹",
            "螃蟹",
            "大闸蟹",
            "梭子蟹",
            "蟹肉",
        ),
        "allergy_extra_zh": (),
        "en": r"\b(?:shrimps?|prawns?|crabs?|lobsters?|crawfish|crayfish|crustaceans?|shellfish)\b",
        "allergy_extra_en": None,
        "scrub_zh": (),
        "scrub_en": None,
    },
    "egg": {
        "triggers": ("含蛋", "蛋", "蛋类", "鸡蛋", "鸡蛋不耐受", "egg", "eggs"),
        "shop_categories": (),
        "zh": (
            "鸡蛋",
            "鸭蛋",
            "鹅蛋",
            "鹌鹑蛋",
            "蛋黄",
            "蛋清",
            "蛋白液",
            "全蛋液",
            "蛋液",
            "炒蛋",
            "煮蛋",
            "水煮蛋",
            "荷包蛋",
            "蒸蛋",
            "蛋羹",
            "皮蛋",
            "咸蛋",
            "咸鸭蛋",
            "卤蛋",
            "茶叶蛋",
            "蛋黄酱",
            "蛋皮",
            "蛋花",
        ),
        "allergy_extra_zh": (),
        "en": r"\b(?:eggs?|yolks?|albumen|egg\s+whites?|mayo|mayonnaise|omelets?|omelettes?|frittatas?|meringue)\b",
        "allergy_extra_en": None,
        "scrub_zh": ("茄子", "脸蛋"),
        "scrub_en": r"\beggplants?\b",
    },
    "dairy": {
        "triggers": (
            "含乳",
            "乳",
            "奶",
            "牛奶",
            "鲜奶",
            "乳制品",
            "奶制品",
            "乳糖",
            "乳糖不耐受",
            "dairy",
            "milk",
            "lactose",
        ),
        "shop_categories": ("牛奶乳品",),
        "zh": (
            "牛奶",
            "鲜奶",
            "纯牛奶",
            "脱脂奶",
            "低脂奶",
            "奶粉",
            "酸奶",
            "奶酪",
            "芝士",
            "马苏里拉",
            "车达",
            "帕玛森",
            "黄油",
            "奶油",
            "淡奶油",
            "稀奶油",
            "炼乳",
            "乳清",
            "羊奶",
        ),
        "allergy_extra_zh": (),
        "en": (
            r"\b(?:milk|dairy|yogurt|yoghurt|cheese|butter|cream|whey|casein|lactose|"
            r"cheddar|mozzarella|parmesan|ricotta|feta|ghee|buttermilk|sour\s+cream)\b"
        ),
        "allergy_extra_en": None,
        "scrub_zh": (
            "椰奶",
            "椰浆",
            "豆浆",
            "豆奶",
            "花生奶",
            "杏仁奶",
            "燕麦奶",
            "核桃奶",
            "米奶",
            "奶白菜",
            "奶油生菜",
        ),
        "scrub_en": (
            r"\b(?:coconut\s+milk|soy\s+milk|soymilk|almond\s+milk|oat\s+milk|rice\s+milk|"
            r"peanut\s+butter|almond\s+butter|cashew\s+butter|sunflower\s+butter|cocoa\s+butter|"
            r"shea\s+butter|apple\s+butter|butternut|cream\s+of\s+tartar|coconut\s+cream)\b"
        ),
    },
    "soy": {
        "triggers": ("含大豆", "大豆", "黄豆", "豆制品", "大豆不耐受", "soy", "soya", "soybean", "soybeans"),
        "shop_categories": ("豆制品",),
        "zh": (
            "大豆",
            "黄豆",
            "黑豆",
            "毛豆",
            "豆腐",
            "豆干",
            "香干",
            "豆皮",
            "油豆皮",
            "腐竹",
            "千张",
            "百叶",
            "豆浆",
            "豆奶",
            "纳豆",
            "素鸡",
            "腐乳",
            "豆豉",
            "豆泡",
            "豆腐泡",
        ),
        "allergy_extra_zh": ("豆瓣酱", "酱油", "生抽", "老抽", "味噌", "黄豆酱", "甜面酱"),
        "en": r"\b(?:soy|soya|soybeans?|edamame|tofu|tempeh|natto|soy\s+milk|soymilk)\b",
        "allergy_extra_en": r"\b(?:miso|soy\s+sauce|tamari)\b",
        "scrub_zh": (
            "土豆",
            "豇豆",
            "四季豆",
            "扁豆",
            "芸豆",
            "荷兰豆",
            "甜豆",
            "豌豆",
            "绿豆",
            "红豆",
            "蚕豆",
            "肉豆蔻",
            "豆芽",
        ),
        "scrub_en": None,
    },
    "peanut": {
        "triggers": ("含花生", "花生", "peanut", "peanuts", "groundnut", "groundnuts"),
        "shop_categories": (),
        "zh": ("花生", "花生米", "花生仁", "花生酱", "花生油", "花生碎", "落花生"),
        "allergy_extra_zh": (),
        "en": r"\b(?:peanuts?|groundnuts?|peanut\s+butter|peanut\s+oil)\b",
        "allergy_extra_en": None,
        "scrub_zh": (),
        "scrub_en": None,
    },
    "nuts": {
        "triggers": ("含坚果", "坚果", "树坚果", "nut", "nuts", "tree nut", "tree nuts"),
        "shop_categories": (),
        "zh": (
            "坚果",
            "核桃",
            "核桃仁",
            "杏仁",
            "巴旦木",
            "扁桃仁",
            "腰果",
            "开心果",
            "榛子",
            "松子",
            "松仁",
            "夏威夷果",
            "澳洲坚果",
            "碧根果",
            "山核桃",
            "板栗",
            "栗子",
        ),
        "allergy_extra_zh": (),
        "en": (
            r"\b(?:nuts?|tree\s+nuts?|walnuts?|almonds?|cashews?|pistachios?|"
            r"hazelnuts?|pecans?|macadamias?|pine\s+nuts?|chestnuts?|brazil\s+nuts?)\b"
        ),
        "allergy_extra_en": None,
        "scrub_zh": ("肉豆蔻", "荸荠"),
        "scrub_en": r"\b(?:nutmeg|butternut|water\s+chestnuts?|doughnuts?|donuts?|coconuts?)\b",
    },
    "gluten": {
        "triggers": (
            "麸质",
            "面筋",
            "麸质谷物",
            "含麸质谷物",
            "麸质不耐受",
            "小麦",
            "麦麸",
            "gluten",
            "wheat",
        ),
        "shop_categories": (),
        "zh": (
            "小麦",
            "面粉",
            "高筋面粉",
            "中筋面粉",
            "低筋面粉",
            "全麦",
            "面条",
            "挂面",
            "拉面",
            "乌冬面",
            "乌龙面",
            "意面",
            "意大利面",
            "通心粉",
            "面包",
            "吐司",
            "馒头",
            "包子",
            "花卷",
            "大饼",
            "烙饼",
            "饺子皮",
            "馄饨皮",
            "云吞皮",
            "春卷皮",
            "面筋",
            "烤麸",
            "大麦",
            "黑麦",
            "面包糠",
        ),
        "allergy_extra_zh": ("燕麦", "燕麦片"),
        "en": (
            r"\b(?:wheat|flour|all[- ]purpose\s+flour|bread\s+flour|whole\s+wheat|gluten|bread|toast|"
            r"pasta|spaghetti|macaroni|penne|fettuccine|lasagna|noodles?|udon|ramen|couscous|bulgur|"
            r"barley|rye|seitan|breadcrumbs?|panko|tortillas?|dumpling\s+wrappers?|wonton\s+wrappers?)\b"
        ),
        "allergy_extra_en": r"\b(?:oats?|oatmeal|rolled\s+oats?)\b",
        "scrub_zh": (
            "荞麦面",
            "荞麦粉",
            "纯荞麦",
            "米粉",
            "米线",
            "河粉",
            "肠粉",
            "粉丝",
            "粉条",
            "红薯粉",
            "土豆粉",
            "玉米淀粉",
            "生粉",
            "红薯淀粉",
            "木薯粉",
            "豌豆淀粉",
            "藕粉",
            "玉米面",
        ),
        "scrub_en": (
            r"\b(?:buckwheat(?:\s+(?:noodles?|flour))?|rice\s+(?:flour|noodles?|paper|vermicelli)|"
            r"glass\s+noodles?|cellophane\s+noodles?|bean\s+thread\s+noodles?|corn\s*starch|"
            r"corn\s+flour|cornmeal|potato\s+(?:starch|flour)|tapioca(?:\s+(?:starch|flour))?|"
            r"almond\s+flour|coconut\s+flour|chickpea\s+flour|gluten[- ]free)\b"
        ),
    },
    "beef_mutton": {
        "triggers": ("牛羊肉",),
        "shop_categories": (),
        "zh": (
            "牛肉",
            "牛腩",
            "牛里脊",
            "牛腱",
            "牛排",
            "肥牛",
            "牛肉末",
            "小牛肉",
            "羊肉",
            "羊排",
            "羊腿",
            "羊肉片",
            "羔羊",
        ),
        "allergy_extra_zh": (),
        "en": r"\b(?:beef|veal|steak|sirloin|brisket|lamb|mutton|goat\s+meat)\b",
        "allergy_extra_en": None,
        "scrub_zh": ("牛奶", "黄油", "奶酪", "牛油果", "牛蒡", "蜗牛"),
        "scrub_en": r"\bbeefsteak(?:\s+tomato(?:es)?)?\b",
    },
    "beef": {
        "triggers": ("牛肉", "beef", "veal"),
        "shop_categories": (),
        "zh": ("牛肉", "牛腩", "牛里脊", "牛腱", "牛排", "肥牛", "牛肉末", "小牛肉"),
        "allergy_extra_zh": (),
        "en": r"\b(?:beef|veal|sirloin|brisket)\b",
        "allergy_extra_en": None,
        "scrub_zh": ("牛奶", "黄油", "奶酪", "牛油果", "牛蒡", "蜗牛"),
        "scrub_en": r"\bbeefsteak(?:\s+tomato(?:es)?)?\b",
    },
    "mutton": {
        "triggers": ("羊肉", "lamb", "mutton", "goat meat"),
        "shop_categories": (),
        "zh": ("羊肉", "羊排", "羊腿", "羊肉片", "羔羊", "羊蝎子"),
        "allergy_extra_zh": (),
        "en": r"\b(?:lamb|mutton|goat\s+meat)\b",
        "allergy_extra_en": None,
        "scrub_zh": ("羊奶", "羊肚菌"),
        "scrub_en": None,
    },
    "allium": {
        "triggers": ("葱蒜", "五辛"),
        "shop_categories": (),
        "zh": (
            "葱",
            "小葱",
            "香葱",
            "大葱",
            "京葱",
            "洋葱",
            "红葱头",
            "干葱",
            "大蒜",
            "蒜",
            "蒜末",
            "蒜蓉",
            "蒜瓣",
            "蒜苗",
            "青蒜",
            "韭菜",
            "韭黄",
            "韭菜花",
            "薤",
        ),
        "allergy_extra_zh": (),
        "en": r"\b(?:onions?|scallions?|green\s+onions?|spring\s+onions?|shallots?|leeks?|chives?|garlic)\b",
        "allergy_extra_en": None,
        "scrub_zh": (),
        "scrub_en": None,
    },
    "scallion": {
        "triggers": ("葱", "小葱", "香葱", "大葱", "洋葱", "scallion", "onion"),
        "shop_categories": (),
        "zh": ("葱", "小葱", "香葱", "大葱", "京葱", "洋葱", "红葱头", "干葱"),
        "allergy_extra_zh": (),
        "en": r"\b(?:onions?|scallions?|green\s+onions?|spring\s+onions?|shallots?|leeks?|chives?)\b",
        "allergy_extra_en": None,
        "scrub_zh": (),
        "scrub_en": None,
    },
    "garlic": {
        "triggers": ("蒜", "大蒜", "蒜头", "garlic"),
        "shop_categories": (),
        "zh": ("大蒜", "蒜", "蒜末", "蒜蓉", "蒜瓣", "蒜片", "蒜泥", "蒜苗", "青蒜", "独头蒜"),
        "allergy_extra_zh": (),
        "en": r"\bgarlic\b",
        "allergy_extra_en": None,
        "scrub_zh": (),
        "scrub_en": None,
    },
    "cilantro": {
        "triggers": ("香菜", "芫荽", "cilantro", "coriander"),
        "shop_categories": (),
        "zh": ("香菜", "芫荽"),
        "allergy_extra_zh": (),
        "en": r"\b(?:cilantro|coriander(?:\s+leaves)?)\b",
        "allergy_extra_en": None,
        "scrub_zh": (),
        "scrub_en": None,
    },
    "spicy": {
        "triggers": ("辛辣", "辣", "辣椒", "不吃辣", "忌辣", "免辣", "spicy", "chili", "chilli"),
        "shop_categories": (),
        "zh": (
            "辣椒",
            "青椒",
            "红椒",
            "尖椒",
            "线椒",
            "小米椒",
            "小米辣",
            "朝天椒",
            "干辣椒",
            "二荆条",
            "泡椒",
            "剁椒",
            "辣椒粉",
            "辣椒面",
            "辣椒油",
            "红油",
            "辣酱",
            "辣椒酱",
            "豆瓣酱",
            "老干妈",
            "花椒",
            "麻椒",
            "藤椒",
            "芥末",
            "辣根",
            "山葵",
            "辣咖喱",
            "麻辣",
            "香辣",
            "酸辣",
        ),
        "allergy_extra_zh": (),
        "en": (
            r"\b(?:chili|chilli|chilies|chillies|cayenne|jalape[nñ]os?|habaneros?|serranos?|"
            r"hot\s+peppers?|red\s+pepper\s+flakes|crushed\s+red\s+pepper|hot\s+sauce|sriracha|"
            r"tabasco|gochujang|harissa|wasabi|horseradish|spicy|sichuan\s+pepper(?:corns?)?)\b"
        ),
        "allergy_extra_en": None,
        "scrub_zh": ("甜椒", "彩椒", "柿子椒", "菜椒", "圆椒", "灯笼椒", "红甜椒", "黄甜椒", "青圆椒"),
        "scrub_en": r"\b(?:bell|sweet)\s+peppers?\b",
    },
}

_TRIGGER_TO_GROUP: dict[str, str] = {}
for _gkey, _gspec in GROUP_RESTRICTION_MAP.items():
    for _trig in _gspec["triggers"]:
        _TRIGGER_TO_GROUP[" ".join(_trig.casefold().split())] = _gkey

_COMPILED_GROUPS = {
    key: {
        "en": re.compile(spec["en"], re.I | re.ASCII) if spec["en"] else None,
        "allergy_extra_en": re.compile(spec["allergy_extra_en"], re.I | re.ASCII) if spec["allergy_extra_en"] else None,
        "scrub_en": re.compile(spec["scrub_en"], re.I | re.ASCII) if spec["scrub_en"] else None,
    }
    for key, spec in GROUP_RESTRICTION_MAP.items()
}

_SPLIT_RE = re.compile(r"[，,、；;/\n]+|(?:\s*(?:以及|并且|而且|且|和|及|与)\s*)|\s+\band\b\s+", re.I)
_SUBJECT_PREFIX_RE = re.compile(
    r"^(?:我(?:们|家)?|本人|妈妈|母亲|妈|爸爸|父亲|爸|孩子|宝宝|小朋友|儿子|女儿|老人|"
    r"爷爷|祖父|奶奶|祖母|外公|外祖父|外婆|外祖母|老公|丈夫|老婆|妻子|家人|家里人)"
    r"(?:的)?(?:一直|平时|长期|从小|都|也|目前|现在)?\s*"
)
_ACTION_PREFIX_RE = re.compile(
    r"^(?:请记住|记住|注意|医生建议|医生要求|医嘱要求|医嘱)?\s*"
    r"(?:不吃|不食用|避免食用|避免吃|避免摄入|避免|忌食|忌口|忌吃|忌用|忌|"
    r"禁食|禁止食用|禁吃|禁用|禁|少吃|少食用|少放|不能吃|不能食用|不可食用|"
    r"不要放|不要加|不要吃|不要有|不要用|不要|不放|不加|不能有|不能放|不含|拒绝|对)\s*"
)
_SUFFIX_RE = re.compile(r"\s*(?:严重过敏|过敏反应|过敏|不耐受|忌口|食物|食材|制品|类食物)$")
_DOCTOR_PROHIBIT_RE = re.compile(
    r"(?:不吃|不食用|避免食用|避免吃|避免摄入|避免|忌食|忌口|忌吃|忌|"
    r"禁食|禁止食用|禁吃|禁|不能吃|不能食用|不可食用|不要吃|少吃)\s*([^。；;！!\n，,]+)"
)
_BEHAVIORAL_PHRASES = {
    "生食",
    "生冷",
    "生冷食物",
    "生冷硬食",
    "冰冷",
    "寒凉",
    "油腻",
    "油炸",
    "油炸食品",
    "煎炸",
    "高盐",
    "高钠",
    "高油",
    "高糖",
    "高脂",
    "高脂肪",
    "高嘌呤",
    "高胆固醇",
    "高钾",
    "高磷",
    "重口味",
    "重油重盐",
    "重盐",
    "重油",
    "暴饮暴食",
    "过饱",
    "空腹",
    "熬夜",
    "饮酒",
    "喝酒",
    "酒精",
    "浓茶",
    "规律进餐",
    "规律三餐",
    "按时吃饭",
    "控制盐摄入",
    "控制总热量",
    "控制热量",
    "控制体重",
    "少油少盐",
    "低盐低脂",
    "低盐",
    "低脂",
    "低糖",
    "低嘌呤",
    "低蛋白",
    "优质低蛋白",
    "清淡",
    "清淡饮食",
    "细嚼慢咽",
    "腌制",
    "腌制品",
    "加工肉",
    "剩菜",
}


def _normalize_multiline_english(text: str) -> str:
    """保留换行分隔的中文列表，同时合并跨行断开的英文双词短语（如 goat\\nmeat）。"""
    return re.sub(r"(?<=[A-Za-z])[ \t]*\r?\n[ \t]*(?=[A-Za-z])", " ", text or "")


def _clean_single_term(piece: str, field: str = "avoidances") -> str | None:
    """剥离主语、动作前后缀与标点，过滤纯饮食行为描述。"""
    value = piece.strip().strip("。！!？?；;，,、（）()[]【】\"'“”‘’").strip()
    if not value:
        return None
    for _ in range(2):
        value = _SUBJECT_PREFIX_RE.sub("", value).strip()
        value = _ACTION_PREFIX_RE.sub("", value).strip()
    if re.search(r"(?:过敏|不耐受)$", value):
        value = re.sub(r"^对\s*", "", value).strip()
        # 若原词本身就是 GROUP_RESTRICTION_MAP 的触发词（如 乳糖不耐受/鸡蛋不耐受），可直接命中，否则剥离后缀
        norm_before = " ".join(value.casefold().split())
        if norm_before not in _TRIGGER_TO_GROUP:
            value = re.sub(r"\s*(?:严重过敏|过敏反应|过敏|不耐受)$", "", value).strip()
    elif field in {"allergens", "intolerances"}:
        value = re.sub(r"^对\s*", "", value).strip()
    value = value.strip("。！!？?；;，,、").strip()
    if not value:
        return None
    normalized = " ".join(value.casefold().split())
    if normalized in _TRIGGER_TO_GROUP:
        return normalized
    # 尝试去掉尾部“类”如“海鲜类” -> “海鲜”
    without_kind = re.sub(r"类$", "", normalized).strip()
    if without_kind in _TRIGGER_TO_GROUP:
        return without_kind
    if normalized in _BEHAVIORAL_PHRASES or len(normalized) > 30:
        return None
    if any(phrase in normalized for phrase in ("控制", "规律", "保持", "注意", "适量", "均衡", "每日", "每天")):
        return None
    return normalized


def split_restriction_terms(raw: str, field: str = "avoidances") -> list[str]:
    """拆分复合过敏/不耐受/忌口/记忆短语，不再因标点或连词放弃解析。"""
    if not raw or not str(raw).strip():
        return []
    text = _normalize_multiline_english(str(raw).strip())
    if field == "doctor_instructions":
        return extract_doctor_restriction_terms(text)
    # 处理外层包裹：如“对花生、牛奶过敏”或“不吃牛肉、羊肉”
    outer = text.strip().rstrip("。！!？?").strip()
    outer = _SUBJECT_PREFIX_RE.sub("", outer).strip()
    if re.search(r"(?:过敏|不耐受)$", outer):
        outer = re.sub(r"^对\s*", "", outer).strip()
        if " ".join(outer.casefold().split()) not in _TRIGGER_TO_GROUP:
            outer = re.sub(r"\s*(?:严重过敏|过敏反应|过敏|不耐受)$", "", outer).strip()
    outer = _ACTION_PREFIX_RE.sub("", outer).strip()
    terms: list[str] = []
    for piece in _SPLIT_RE.split(outer):
        cleaned = _clean_single_term(piece, field=field)
        if cleaned and cleaned not in terms:
            terms.append(cleaned)
    return terms


def extract_doctor_restriction_terms(text: str) -> list[str]:
    """从医嘱自由文本中仅提取明确禁/忌/避免/不吃的具体食材或大类词。"""
    if not text or not str(text).strip():
        return []
    normalized_text = _normalize_multiline_english(str(text))
    terms: list[str] = []
    for match in _DOCTOR_PROHIBIT_RE.finditer(normalized_text):
        segment = match.group(1)
        for piece in _SPLIT_RE.split(segment):
            cleaned = _clean_single_term(piece, field="doctor_instructions")
            if cleaned and cleaned not in terms:
                terms.append(cleaned)
    return terms


def extract_descriptive_guidance(members, memory_restrictions=()) -> list[str]:
    """提取医嘱描述性要求与无具体食材的宽泛聊天记忆，供大模型编排参考。"""
    notes: list[str] = []
    for member in members or ():
        name = member.get("name") or "成员"
        doc = str(member.get("doctor_instructions") or "").strip()
        if doc:
            label = f"{name}医嘱：{doc}"
            if label not in notes:
                notes.append(label)
    for item in memory_restrictions or ():
        raw = item.get("restriction") if isinstance(item, dict) else str(item or "")
        raw = raw.strip()
        if not raw:
            continue
        if not split_restriction_terms(raw, field="memory") or len(raw) > 6:
            label = f"饮食记忆：{raw}"
            if label not in notes:
                notes.append(label)
    return notes


def _lookup_term_for_shop(term: str) -> str:
    """将含前缀触发词规范为商城可查的食材名（如 含花生 -> 花生）。"""
    if term in {"含花生", "含大豆", "含坚果"}:
        return term[1:]
    if term in {"鸡蛋不耐受", "大豆不耐受", "乳糖不耐受", "麸质不耐受"}:
        return term.removesuffix("不耐受")
    if term in {"含蛋"}:
        return "鸡蛋"
    if term in {"含乳"}:
        return "牛奶"
    return term.replace(" ", "") if not term.isascii() else term


async def resolve_reference_food_restrictions(members, memory_restrictions=()):
    """拆分档案/医嘱/记忆限制，联查商城分类+单品编码并与内置中英文词表取并集。"""
    entries = []
    seen_entries = set()
    for member in members or ():
        mid = member.get("id")
        for field in ("allergens", "intolerances", "avoidances", "doctor_instructions"):
            raw_values = member.get(field) or ()
            for value in (raw_values,) if isinstance(raw_values, str) else raw_values:
                raw = str(value).strip()
                if not raw:
                    continue
                for term in split_restriction_terms(raw, field=field):
                    key = (mid, field, term)
                    if key in seen_entries:
                        continue
                    seen_entries.add(key)
                    group_key = _TRIGGER_TO_GROUP.get(term)
                    entries.append(
                        {
                            "member_id": mid,
                            "field": field,
                            "raw": raw,
                            "term": term,
                            "lookup_name": _lookup_term_for_shop(term),
                            "group_key": group_key,
                        }
                    )
    for item in memory_restrictions or ():
        raw = str(item.get("restriction") if isinstance(item, dict) else item or "").strip()
        mid = item.get("member_id") if isinstance(item, dict) else None
        if not raw:
            continue
        for term in split_restriction_terms(raw, field="memory"):
            key = (mid, "memory", term)
            if key in seen_entries:
                continue
            seen_entries.add(key)
            group_key = _TRIGGER_TO_GROUP.get(term)
            entries.append(
                {
                    "member_id": mid,
                    "field": "avoidances",
                    "raw": raw,
                    "term": term,
                    "lookup_name": _lookup_term_for_shop(term),
                    "group_key": group_key,
                }
            )
    if not entries:
        return []

    lookup_names = sorted({e["lookup_name"].casefold().replace(" ", "") for e in entries if e["lookup_name"]})
    category_keywords = sorted(
        {cat for e in entries if e["group_key"] for cat in GROUP_RESTRICTION_MAP[e["group_key"]]["shop_categories"]}
    )
    matches = {}
    try:
        if category_keywords:
            try:
                matches = await lookup_restriction_ingredients(
                    lookup_names, include_aliases=True, category_keywords=category_keywords
                )
            except TypeError:
                matches = await lookup_restriction_ingredients(lookup_names, include_aliases=True)
        elif lookup_names:
            matches = await lookup_restriction_ingredients(lookup_names, include_aliases=True)
    except HealthVisionError as error:
        if error.code not in {"commerce_not_configured", "commerce_unavailable"}:
            raise
        matches = {}

    resolved = []
    for entry in entries:
        group_key = entry["group_key"]
        spec = GROUP_RESTRICTION_MAP.get(group_key) if group_key else None
        shop_key = entry["lookup_name"].casefold().replace(" ", "")
        direct_match = matches.get(shop_key) or matches.get(entry["lookup_name"])
        codes_set: set[str] = set()
        aliases_set: set[str] = {entry["term"]}
        if entry["lookup_name"]:
            aliases_set.add(entry["lookup_name"])
        if direct_match:
            if direct_match.get("codes"):
                codes_set.update(str(c) for c in direct_match["codes"] if c)
            elif direct_match.get("code"):
                codes_set.add(str(direct_match["code"]))
            aliases_set.update(a.strip() for a in (direct_match.get("aliases") or ()) if a and a.strip())
        if spec:
            aliases_set.update(spec["zh"])
            if entry["field"] == "allergens":
                aliases_set.update(spec["allergy_extra_zh"])
            for cat in spec["shop_categories"]:
                cat_match = matches.get(f"category:{cat.casefold()}")
                if cat_match:
                    if cat_match.get("codes"):
                        codes_set.update(str(c) for c in cat_match["codes"] if c)
                    elif cat_match.get("code"):
                        codes_set.add(str(cat_match["code"]))
                    aliases_set.update(a.strip() for a in (cat_match.get("aliases") or ()) if a and a.strip())
        sorted_codes = sorted(codes_set)
        resolved.append(
            {
                "member_id": entry["member_id"],
                "field": entry["field"],
                "raw": entry["raw"],
                "term": entry["term"],
                "group_key": group_key,
                "code": sorted_codes[0] if sorted_codes else None,
                "codes": sorted_codes,
                "aliases": sorted(aliases_set),
            }
        )
    return resolved


def rule_conflicts_text(content: str, rule: dict) -> bool:
    """结合大类防误杀规则、英文整词边界及中文/商城同义词判断文本冲突。"""
    if not content or not content.strip():
        return False
    text = content.casefold()
    group_key = rule.get("group_key") or _TRIGGER_TO_GROUP.get(" ".join(str(rule.get("term") or "").casefold().split()))
    compiled = _COMPILED_GROUPS.get(group_key) if group_key else None
    spec = GROUP_RESTRICTION_MAP.get(group_key) if group_key else None
    if spec:
        for exc in spec["scrub_zh"]:
            text = text.replace(exc.casefold(), " ")
        if compiled and compiled["scrub_en"]:
            text = compiled["scrub_en"].sub(" ", text)
        if compiled and compiled["en"] and compiled["en"].search(text):
            return True
        if rule.get("field") == "allergens" and compiled and compiled["allergy_extra_en"]:
            if compiled["allergy_extra_en"].search(text):
                return True
    compact_lines = [re.sub(r"\s+", "", line) for line in text.splitlines() if line.strip()]
    for alias in rule.get("aliases") or (rule.get("term"),):
        if not alias:
            continue
        norm_alias = " ".join(str(alias).casefold().split())
        if not norm_alias:
            continue
        if norm_alias.isascii():
            # 英文别名采用 ASCII 词边界匹配，既防 egg->eggplant / beef->beefsteak，又兼容中英混排“拌入cilantro”
            pattern = r"\b" + r"\s+".join(re.escape(part) for part in norm_alias.split()) + r"\b"
            if re.search(pattern, text, re.I | re.ASCII):
                return True
        else:
            compact_alias = re.sub(r"\s+", "", norm_alias)
            if compact_alias and any(compact_alias in line for line in compact_lines):
                return True
    return False


def text_restriction_conflict(content: str, restrictions, *, field: str = "avoidances") -> bool:
    """对原始限制列表拆分并匹配大类与原文词条；未识别生僻/宽泛描述放行不抛 422。"""
    if not content or not content.strip() or not restrictions:
        return False
    for raw in restrictions:
        raw_str = str(raw.get("restriction") if isinstance(raw, dict) else raw or "").strip()
        if not raw_str:
            continue
        terms = split_restriction_terms(raw_str, field=field)
        for term in terms:
            group_key = _TRIGGER_TO_GROUP.get(term)
            spec = GROUP_RESTRICTION_MAP.get(group_key) if group_key else None
            aliases = list(spec["zh"]) if spec else [term]
            if spec and field == "allergens":
                aliases.extend(spec["allergy_extra_zh"])
            if term not in aliases:
                aliases.append(term)
            rule = {"field": field, "term": term, "group_key": group_key, "aliases": aliases}
            if rule_conflicts_text(content, rule):
                return True
    return False


def coded_recipe_issue(content, parsed, rules):
    """按商城编码同义名与内置中英文规则核对菜谱；未知调料或未受限豆腐直接放行。"""
    if not rules:
        return None
    if any(rule_conflicts_text(content or "", rule) for rule in rules):
        return "conflict"
    if parsed is not None:
        identities = " ".join(food for line in parsed.ingredients if (food := ingredient_food(line)))
        if identities and any(rule_conflicts_text(identities, rule) for rule in rules):
            return "conflict"
    return None


def coded_sku_issue(sku, rules):
    """按商品成分编码、过敏原编码及标题/配料说明核对冲突，不再因未复核元数据整店拦截。"""
    if not rules:
        return None
    ingredients = sku.get("ingredients") or []
    sku_codes = {
        str(row.get("ingredient_code")) for row in ingredients if isinstance(row, dict) and row.get("ingredient_code")
    }
    sku_codes.update(str(code) for code in (sku.get("allergen_codes") or []) if code)
    rule_codes = {
        str(code)
        for rule in rules
        for code in (rule.get("codes") or ([rule["code"]] if rule.get("code") else ()))
        if code
    }
    if sku_codes & rule_codes:
        return "conflict"
    ing_names = " ".join(str(row.get("name") or "") for row in ingredients if isinstance(row, dict))
    sku_text = " ".join(
        [*(str(sku.get(key) or "") for key in ("product_name", "sku_name", "product_description")), ing_names]
    )
    if any(rule_conflicts_text(sku_text, rule) for rule in rules):
        return "conflict"
    return None
