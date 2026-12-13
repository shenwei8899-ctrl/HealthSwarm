"""离线为 recipe_catalog.recipes（1,020 道）生成结构化菜谱画像清单与幂等 SQL 迁移脚本。

默认从本地 source-linked-recipes.json（1,005 道）和 active_catalog_readonly.json（补齐 15 道 WebP 元信息）
生成画像种子 JSON 与 SQL；也支持传入 --pg-dsn 从在线数据库读取全部 1,020 道最新原文做全量同步与哈希核验。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections import Counter
from pathlib import Path

# 13 个标准地域菜系（对应小程序前端菜系偏好，不含“快手菜”“不限菜系”）
CANONICAL_REGIONAL_CUISINES = (
    "家常菜",
    "粤菜",
    "川菜",
    "湘菜",
    "鲁菜",
    "苏菜",
    "浙菜",
    "徽菜",
    "东北菜",
    "闽菜",
    "云南菜",
    "新疆菜",
    "陕西/西北菜",
)

# 明确归属浙菜的苏浙菜条目（其余归苏菜；江南共有的同时标苏菜+浙菜）
_ZHE_RECIPES = {
    "west-lake-beef-soup",
    "xi-hu-cu-yu",
    "dried-bamboo-duck-soup",
    "suo-zi-xie-chao-nian-gao",
    "stir-fried-rice-cakes",
    "cong-you-yu",
    "soy-glazed-duck",
    "drunken-chicken",
    "xuecai-pork-noodles",
    "snack-18",
    "snack-22",
    "fermented-rice-egg-soup",
}
_SUZHE_BOTH = {
    "scallion-oil-noodles",
    "shaomai",
    "glutinous-rice-ball",
    "lxj-home-3",
    "lxj-home-4",
    "lxj-home-6",
}
_LU_FROM_BEI = {
    "炸酱面",
    "京酱肉丝",
    "木须肉",
    "葱爆羊肉",
    "葱烧海参",
    "九转大肠",
    "糖醋鲤鱼",
    "油焖大虾",
    "四喜丸子",
    "宫保鸡丁",
    "拔丝地瓜",
    "锅塌豆腐",
    "醋溜白菜",
    "醋溜土豆丝",
    "酱爆鸡丁",
    "老北京炸酱面",
    "炒肝",
    "爆肚",
}
_NORTHWEST_FROM_BEI = {
    "兰州拉面",
    "牛肉拉面",
    "羊肉泡馍",
    "手抓羊肉",
    "大盘鸡",
    "烤馕",
    "羊肉串",
}

# 明确需要隔离出正餐的非正餐条目（保留在库中，标 is_meal_dish=False）
_EXPLICIT_NON_MEAL_CATEGORY: dict[str, str] = {
    # 烘焙/中式糕点
    "bakery-9": "bakery",
    "bakery-16": "bakery",
    "bakery-25": "bakery",
    "bakery-34": "bakery",
    "bakery-35": "bakery",
    "bakery-36": "bakery",
    "bakery-38": "bakery",
    "bakery-39": "bakery",
    "bakery-40": "bakery",
    "bakery-49": "bakery",
    # 纯茶饮 / 奶茶 / 酒饮 / 特调
    "therapy-13": "tea_drink",
    "therapy-17": "tea_drink",
    "therapy-18": "tea_drink",
    "therapy-27": "tea_drink",
    "therapy-32": "tea_drink",
    "therapy-34": "tea_drink",
    "therapy-35": "tea_drink",
    "therapy-36": "tea_drink",
    "therapy-37": "tea_drink",
    "therapy-42": "tea_drink",
    "therapy-45": "tea_drink",
    "therapy-46": "tea_drink",
    "lxj-therapy-1": "tea_drink",
    "lxj-snack-3": "tea_drink",
    "lxj-snack-4": "tea_drink",
    "snack-39": "tea_drink",
    "kb-file_add5de633f5c4b4097a23dfbea248098": "tea_drink",  # 猕猴桃菠菜特调
    # 高糖甜品 / 糖水 / 甜糕点
    "therapy-1": "dessert_sweet",
    "therapy-2": "dessert_sweet",
    "therapy-3": "dessert_sweet",
    "therapy-4": "dessert_sweet",
    "therapy-15": "dessert_sweet",
    "therapy-16": "dessert_sweet",
    "therapy-19": "dessert_sweet",
    "therapy-22": "dessert_sweet",
    "therapy-25": "dessert_sweet",
    "therapy-26": "dessert_sweet",
    "therapy-31": "dessert_sweet",
    "therapy-38": "dessert_sweet",
    "therapy-40": "dessert_sweet",
    "therapy-44": "dessert_sweet",
    "therapy-47": "dessert_sweet",
    "snack-4": "dessert_sweet",
    "snack-5": "dessert_sweet",
    "snack-8": "dessert_sweet",
    "snack-13": "dessert_sweet",
    "snack-14": "dessert_sweet",
    "snack-18": "dessert_sweet",
    "snack-19": "dessert_sweet",
    "snack-22": "dessert_sweet",
    "snack-23": "dessert_sweet",
    "snack-27": "dessert_sweet",
    "snack-28": "dessert_sweet",
    "snack-29": "dessert_sweet",
    "snack-30": "dessert_sweet",
    "snack-32": "dessert_sweet",
    "snack-33": "dessert_sweet",
    "snack-34": "dessert_sweet",
    "snack-36": "dessert_sweet",
    "snack-42": "dessert_sweet",
    "snack-43": "dessert_sweet",
    "lxj-snack-1": "dessert_sweet",
    "lxj-home-5": "dessert_sweet",
    "lxj-home-6": "dessert_sweet",
    "kb-file_073246c8d77946aabdbdbe2ca83f5443": "dessert_sweet",  # 清甜红薯糖水
    "brown-sugar-ciba": "dessert_sweet",
    "dian-37": "dessert_sweet",  # 鲜花饼
    "shan-27": "tea_drink",      # 黄桂稠酒
    "shan-37": "dessert_sweet",  # 甑糕
    "min-31": "dessert_sweet",   # 泉州花生汤
    "white-fungus-lotus-soup": "dessert_sweet",
    "rock-sugar-pear-soup": "dessert_sweet",
    "purple-potato-fungus-soup": "dessert_sweet",
    "red-date-longan-soup": "dessert_sweet",
    "tremella-lily-soup": "dessert_sweet",
    "white-fungus-lotus-seed-soup": "dessert_sweet",
    "fermented-rice-egg-soup": "dessert_sweet",
    # 街头油炸零嘴 / 炸物小吃 / 调料
    "snack-11": "snack",
    "snack-20": "snack",
    "snack-21": "snack",
    "snack-35": "snack",
    "snack-38": "snack",
    "snack-44": "snack",
    "snack-50": "snack",
    "lxj-snack-6": "snack",
    "lxj-snack-7": "snack",
    "lxj-snack-9": "snack",
    "lxj-snack-10": "snack",
    "lxj-snack-11": "snack",
    "lxj-snack-12": "snack",
    "lxj-snack-13": "snack",
    "lxj-snack-14": "snack",
    "lxj-snack-15": "snack",
    "lxj-snack-16": "snack",
    "lxj-snack-17": "snack",
    "lxj-snack-18": "snack",
    "lxj-snack-5": "snack",        # 凤凰蛋（活珠子）
    "xj-38": "dessert_sweet",      # 酸奶粽子
    "kb-file_ca87ab07a52e48d1b5864fe708c4cfa3": "seasoning",  # 炸干辣椒
}

# 明确不进入早餐的菜谱（仍保留在午晚餐）
_NO_BREAKFAST_IDS = frozenset({
    "dian-35",  # 香煎乳饼
    "dian-38",  # 烤乳扇
    "kb-file_c24326fa68d84096a2c7da036d78a8f8",  # 香蕉紫茄佐菠萝酱沙拉
    "lxj-home-117",  # 蜜汁南瓜
})

# 早餐允许的清淡蒸菜/配粥小菜白名单（避免蒜蓉/清炒/蚝油等午晚餐热炒青菜混入早餐）
_BREAKFAST_VEG_WHITELIST = frozenset({
    "steamed-pumpkin",  # 蒸南瓜
    "lxj-home-93",      # 香脆木耳
    "lxj-home-94",      # 西芹花生米
    "lxj-home-95",      # 菠菜蛋皮丝
})

_NON_MEAL_NAME_RE = re.compile(
    r"(?:月饼|老婆饼|蛋黄酥|叉烧酥|桃酥|雪花酥|枣糕|绿豆糕|桂花糕|梅花糕|定胜糕|马蹄糕|钵仔糕|白糖糕|"
    r"山楂糕|阿胶.*糕|糖油粑粑|糖葫芦|糖炒栗子|驴打滚|双皮奶|姜撞奶|杨枝甘露|炸鲜奶|凉糕|芋圆|"
    r"泡泡油糕|油条|油墩子|蟹壳黄|面窝|蛋烘糕|酒酿圆子|赤豆糊|糖水|甜汤|奶昔|特调|奶茶|果茶|柠檬茶|"
    r"花茶|凉茶|姜茶|红茶|麦芽茶|安神茶|陈皮茶|枸杞茶|菊花茶|鸡蛋茶|米酒|炸物桶|鸡米花|洋葱圈|薯饼|炸鸡排|炸干辣椒|"
    r"泡鲁达|镜糕|玛仁糖|柿子饼|燕麦露|鲜花饼|黄桂稠酒|红糖糍粑|甑糕|银耳.*羹|冰糖雪梨|红枣桂圆汤|花生汤)"
)

# 明确含中药材的滋补/药膳词（排除烹饪香料紫苏和食用菌鹿茸菇）
_HERBAL_RE = re.compile(
    r"当归|黄芪|党参|沙参|玉竹|川贝|茯苓|酸枣仁|决明子|阿胶|熟地|生地|麦冬|益母草|天麻|杜仲|肉苁蓉|"
    r"鹿茸(?!菇)|人参|西洋参|藏红花|艾草|炒麦芽|胎菊"
)

_SPICY_FLAVORS = {"辣", "麻辣", "香辣", "酸辣"}
_SPICY_ING_RE = re.compile(
    r"小米椒|朝天椒|干辣椒|泡椒|剁椒|红尖椒|青尖椒|线椒|杭椒|野山椒|二荆条|郫县豆瓣|豆瓣酱|"
    r"辣椒油|辣油|辣椒粉|辣椒面|花椒油|藤椒|火锅底料|红油|油泼辣子|辣酱|泡山椒|辣椒(?!酱?甜)"
)
_SPICY_NAME_RE = re.compile(r"麻辣|香辣|水煮|毛血旺|酸辣|剁椒|泡椒|干锅|口水鸡|夫妻肺片|辣子|泼辣|虎皮青椒|擂椒|小炒肉")

_HIGH_SUGAR_NAME_RE = re.compile(r"糖醋|拔丝|蜜汁|糖油|冰糖|红糖|甜汤|糖水|甜品|奶黄|豆沙|莲蓉|流沙|糖糕|蜜枣")
_SUGAR_GRAMS_RE = re.compile(r"(?:冰糖|白砂糖|白糖|红糖|绵白糖|细砂糖|蜂蜜|炼乳|糖浆|麦芽糖)\s*(\d+(?:\.\d+)?)\s*(?:克|g|毫升|ml)", re.I)

_HIGH_SODIUM_RE = re.compile(
    r"腊肉|咸肉|腊肠|香肠|培根|火腿|午餐肉|咸菜|榨菜|酸菜|泡菜|梅干菜|雪菜|芽菜|腐乳|豆瓣酱|咸鸭蛋|咸蛋|皮蛋|"
    r"卤味|卤鸡|卤鸭|卤牛肉|卤猪|酱鸭|酱牛肉|盐水鸭|盐焗|酱爆|豆豉|虾酱|鱼露|腌黄瓜|糟卤"
)
_HIGH_PURINE_RE = re.compile(
    r"猪肝|鸡肝|鸭肝|鹅肝|腰花|猪腰|肥肠|猪大肠|猪肚|毛肚|黄喉|鸭肠|鸭血|猪血|鸡胗|鸭胗|内脏|"
    r"蛤蜊|花甲|生蚝|牡蛎|扇贝|青口|贻贝|海螺|田螺|鲍鱼|海参|沙丁鱼|秋刀鱼|"
    r"排骨汤|猪骨|老鸭汤|猪尾汤|筒骨|牛骨汤|羊汤|羊肉汤|老母鸡汤|鸡汤|浓汤"
)

_HEAVY_NAME_RE = re.compile(
    r"红烧肉|东坡肉|扣肉|梅菜扣肉|回锅肉|把子肉|炖爌肉|爌肉|猪蹄|猪脚|肘子|红烧排骨|糖醋排骨|糖醋里脊|"
    r"锅包肉|咕噜肉|小酥肉|干煸|干锅|毛血旺|水煮牛肉|水煮肉片|水煮鱼|烤鱼|酸菜鱼|烤鸭|冒烤鸭|大盘鸡|"
    r"地锅鸡|黄焖鸡|啤酒鸭|红烧牛腩|炖牛腩|炖牛肉|炖羊肉|烤羊排|羊蝎子|肥肠|溜肥肠|九转大肠|炸酱面|"
    r"油焖大虾|椒盐|酥炸|干炸|脆皮|香酥|软炸|拔丝|腊肉|煲仔饭|卤肉饭|火锅"
)
_HEAVY_ING_RE = re.compile(r"五花肉|猪蹄|猪脚|肘子|猪尾|肥肠|猪大肠|牛腩|羊排|烤鸭|腊肉|咸肉|肥牛|排骨|猪骨|猪油渣|油渣")

_SOUP_NAME_RE = re.compile(r"(?:汤|(?<!蛋)羹|煲)$")
_SOUP_EXCLUDE_RE = re.compile(r"汤面|汤粉|汤包|汤圆|汤饺|鸡蛋羹|蒸蛋羹|豆腐脑|高汤炖")
_SALAD_NAME_RE = re.compile(r"凉拌|沙拉|沙律|拍黄瓜|拌黄瓜|拌三丝|拌木耳|手撕|口水|白切|白斩|凉粉|凉面|凉皮|皮蛋豆腐|小葱拌豆腐|炝拌|拌")
_STAPLE_LIGHT_RE = re.compile(
    r"粥|稀饭|燕麦|麦片|吐司|三明治|面包(?!屑)|馒头|花卷|包子|菜包|肉包|菜肉包|鲜肉包|鸡包|小笼包|生煎|汤包|灌汤包|"
    r"蒸饺|水饺|煎饺|饺子|锅贴|米饺|馄饨|云吞|抄手|扁食|扁肉|肉燕|烧麦|烧卖|肠粉|虾饺|萝卜糕|发糕|窝窝头|"
    r"粘豆包|贴饼子|油塔子|揪片子|曲曲|烤包子|糊塌子|鸡蛋灌饼|灌饼|韭菜盒子|饭包|烧饵块|稀豆粉|"
    r"^(?:烤|蒸|煮)?(?:红薯|紫薯|甜玉米|玉米)$|玉米饼|鸡蛋饼|蛋饼|葱油饼|煎饼|手抓饼|光饼|烧饼|南瓜饼|石子馍|"
    r"薄饼|卷饼|发面饼|烙饼|馅饼|饭团|粢饭|阳春面|清汤面|青菜面|鸡蛋面|素面|西红柿鸡蛋面|番茄鸡蛋面|汤面|热干面|"
    r"线面|面线糊|鼎边糊|虾籽面|米线|米粉|河粉|三鲜豆皮|肉夹馍|烤馕"
)
_STAPLE_MAIN_RE = re.compile(
    r"炒饭|焖饭|盖饭|盖浇饭|煲仔饭|卤肉饭|烩饭|石锅拌饭|拌饭|红藜饭|手抓饭|抓饭|滑蛋.*饭|^(?:木耳山药炒时蔬配)?杂粮饭$|"
    r"炒面|拌面|凉面|焖面|炸酱面|担担面|油泼面|打卤面|刀削面|牛肉面|排骨面|大排面|臊子面|酸辣粉|炒粉|炒河粉|炒年糕|炒饼|意面|意大利面|披萨|汉堡|大救驾"
)
_MEAT_NAME_RE = re.compile(
    r"鸡|鸭|鹅|牛|羊|猪|排骨|肋排|猪蹄|猪脚|肘子|五花肉|里脊|肉丝|肉片|肉末|肉丁|肉丸|狮子头|肉饼|"
    r"培根|火腿|红肠|腊肉|香肠|腊肠|午餐肉|猪肝|猪肚|肥肠|腰花|鸡翅|鸡腿|鸡胸|鸭血|叉烧|扣肉|红烧肉|回锅肉|"
    r"小炒肉|松坂肉|爌肉|烤鸭|蛋饺|鱼|鲫鱼|鲈鱼|鳕鱼|三文鱼|带鱼|黄鱼|草鱼|黑鱼|鲤鱼|鲷鱼|鳝|虾|蟹|贝|蛤蜊|花甲|生蚝|扇贝|香螺|田螺|海螺|螺片|螺肉|鱿鱼|墨鱼|章鱼|海参|鲍鱼|牛肉|羊肉|猪肉"
)
_MEAT_SCRUB_RE = re.compile(
    r"蚝油|鱼露|鱼香|鸡精|鸡粉|鸡汁|鸡腿菇|海鲜菇|蟹味菇|素鸡|猪油|高汤|浓汤宝|肉桂|牛油果|牛奶|奶油|黄油|"
    r"桂圆肉|龙眼肉|果肉|鸡蛋|鸭蛋|鹅蛋|鹌鹑蛋|咸鸭蛋|皮蛋|蛋黄|蛋白|蛋液|素肉"
)
# 主食材识别用清洗表：保留鸡蛋/鸭蛋/皮蛋以便归入“鸡蛋”主食材，仅剔除调味料与伪肉词
_MAIN_ING_SCRUB_RE = re.compile(
    r"蚝油|鱼露|鱼香|鸡精|鸡粉|鸡汁|鸡腿菇|海鲜菇|蟹味菇|素鸡|猪油|高汤|浓汤宝|肉桂|牛油果|牛奶|奶油|黄油|"
    r"桂圆肉|龙眼肉|果肉|素肉"
)
_EGG_NAME_RE = re.compile(r"鸡蛋|蒸蛋|蒸水蛋|蛋羹|炒蛋|煎蛋|煮蛋|水煮蛋|水波蛋|荷包蛋|茶叶蛋|卤蛋|厚蛋烧|玉子烧|滑蛋|烘蛋|蛋卷|摊蛋")
_TOFU_NAME_RE = re.compile(r"豆腐|豆干|香干|豆皮|千张|腐竹|百叶|素鸡|豆花|豆腐脑|豆浆|毛豆")

# 主食材归一化词典（用于同餐防撞车）
_MAIN_INGREDIENT_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("鸡肉", re.compile(r"鸡胸|鸡腿|鸡翅|鸡肉|三黄鸡|乌鸡(?!蛋)|老母鸡|童子鸡|土鸡(?!蛋)|鸡丁|鸡丝|鸡片|鸡块|小公鸡|走地鸡|仔鸡|鸡半只|半只鸡")),
    ("鸭肉", re.compile(r"老鸭|鸭腿|鸭胸|鸭肉|烤鸭|鸭半只|鸭块|仔鸭|麻鸭|鸭掌")),
    ("猪肉", re.compile(r"五花肉|猪里脊|里脊肉|猪瘦肉|瘦肉|猪肉|排骨|猪骨|肋排|小排|猪蹄|猪脚|肘子|梅花肉|前腿肉|后腿肉|肉末|肉丝|肉片|肉馅|猪尾|松坂肉|猪大肠|肥肠|猪肚|猪肝|腊肉|培根|火腿|香肠|腊肠|午餐肉")),
    ("牛肉", re.compile(r"牛肉|牛腩|牛柳|牛里脊|肥牛|牛腱|牛排|牛尾|牛百叶|牛肚|牛肉末|牛肉片")),
    ("羊肉", re.compile(r"羊肉|羊排|羊腿|羊蝎子|肥羊|羊腩")),
    ("鱼", re.compile(r"三文鱼|鳕鱼|鲈鱼|鲫鱼|草鱼|黑鱼|带鱼|黄鱼|鲤鱼|鲷鱼|巴沙鱼|龙利鱼|多宝鱼|鲳鱼|秋刀鱼|沙丁鱼|罗非鱼|桂鱼|鳜鱼|鳗鱼|银鱼|鱼片|鱼块|鱼头|鳝鱼|黄鳝|泥鳅")),
    ("虾", re.compile(r"大虾|基围虾|明虾|白虾|对虾|青虾|虾仁|海虾|河虾|皮皮虾|小龙虾|龙虾")),
    ("蟹", re.compile(r"大闸蟹|梭子蟹|青蟹|螃蟹|蟹肉|蟹黄")),
    ("贝类海鲜", re.compile(r"蛤蜊|花甲|花蛤|蛏子|生蚝|牡蛎|扇贝|青口|贻贝|香螺|田螺|海螺|螺片|螺肉|鱿鱼|墨鱼|章鱼|鲍鱼|海参|海蜇")),
    ("鸡蛋", re.compile(r"鸡蛋|土鸡蛋|鸭蛋|咸鸭蛋|皮蛋|鹌鹑蛋|蛋液|蒸蛋|蒸水蛋|蛋羹|炒蛋|煎蛋|水煮蛋|荷包蛋|茶叶蛋|卧鸡蛋|滑蛋|烘蛋|蛋皮")),
    ("豆腐豆制品", re.compile(r"嫩豆腐|老豆腐|北豆腐|南豆腐|内酯豆腐|日本豆腐|玉子豆腐|豆腐|豆干|香干|方干|千张|百叶|腐竹|豆皮|素鸡|冻豆腐|豆浆")),
    ("土豆", re.compile(r"土豆|马铃薯|洋芋")),
    ("番茄", re.compile(r"番茄|西红柿|圣女果")),
    ("茄子", re.compile(r"茄子|紫茄|长茄|圆茄")),
    ("白菜", re.compile(r"大白菜|小白菜|娃娃菜|白菜|奶白菜")),
    ("菠菜", re.compile(r"菠菜")),
    ("西兰花", re.compile(r"西兰花")),
    ("花菜", re.compile(r"花菜|菜花|有机花菜")),
    ("包菜", re.compile(r"包菜|圆白菜|卷心菜|手撕包菜|甘蓝")),
    ("青菜油菜", re.compile(r"上海青|小青菜|青菜|油菜|菜心|春菜|芥兰|芥蓝|生菜|油麦菜|空心菜|茼蒿|苋菜|木耳菜|豌豆尖|西洋菜")),
    ("黄瓜", re.compile(r"黄瓜|青瓜|水果黄瓜")),
    ("西葫芦", re.compile(r"西葫芦|角瓜")),
    ("冬瓜", re.compile(r"冬瓜")),
    ("丝瓜", re.compile(r"丝瓜")),
    ("苦瓜", re.compile(r"苦瓜")),
    ("南瓜", re.compile(r"南瓜|贝贝南瓜")),
    ("胡萝卜", re.compile(r"胡萝卜")),
    ("萝卜", re.compile(r"白萝卜|青萝卜|水萝卜|萝卜(?!干)|菜头")),
    ("山药", re.compile(r"山药|铁棍山药")),
    ("莲藕", re.compile(r"莲藕|藕片|脆藕|粉藕")),
    ("红薯", re.compile(r"红薯|地瓜|紫薯")),
    ("玉米", re.compile(r"玉米|甜玉米|玉米粒")),
    ("菌菇", re.compile(r"香菇|平菇|金针菇|杏鲍菇|口蘑|茶树菇|鸡腿菇|海鲜菇|蟹味菇|白玉菇|滑子菇|草菇|猴头菇|松茸|牛肝菌|菌菇|蘑菇")),
    ("木耳", re.compile(r"黑木耳|木耳")),
    ("芹菜", re.compile(r"芹菜|西芹")),
    ("豆角", re.compile(r"豆角|四季豆|豇豆|扁豆|荷兰豆|甜豆|豌豆|毛豆")),
    ("青椒彩椒", re.compile(r"青椒|红椒|彩椒|甜椒|尖椒|线椒|杭椒|螺丝椒")),
    ("韭菜蒜苔", re.compile(r"韭菜|韭黄|蒜苔|蒜薹|蒜苗")),
    ("笋", re.compile(r"春笋|冬笋|竹笋|笋干|莴笋|茭白")),
    ("海带紫菜", re.compile(r"海带|紫菜|裙带菜")),
    ("豆芽", re.compile(r"黄豆芽|绿豆芽|豆芽")),
    ("秋葵芦笋", re.compile(r"秋葵|芦笋")),
]


def _content_hash(recipe_id: str, name: str, ingredients: list[str], steps: list[str]) -> str:
    payload = json.dumps([recipe_id, name, ingredients, steps], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _infer_cuisine_tags(rec: dict) -> list[str]:
    rid = rec["id"]
    name = rec["name"]
    raw_cuisine = rec.get("cuisine") or "generic"
    group = rec.get("document_group") or ""
    tags: list[str] = []

    if raw_cuisine == "yue":
        tags.append("粤菜")
    elif raw_cuisine == "chuan":
        tags.append("川菜")
    elif raw_cuisine == "xiang":
        tags.append("湘菜")
    elif raw_cuisine == "lu":
        tags.append("鲁菜")
    elif raw_cuisine == "hui":
        tags.append("徽菜")
    elif raw_cuisine == "dongbei":
        tags.append("东北菜")
    elif raw_cuisine == "min":
        tags.append("闽菜")
    elif raw_cuisine == "dian":
        tags.append("云南菜")
    elif raw_cuisine == "xinjiang":
        tags.append("新疆菜")
    elif raw_cuisine == "shan":
        tags.append("陕西/西北菜")
    elif raw_cuisine == "suzhe":
        if rid in _SUZHE_BOTH:
            tags.extend(["苏菜", "浙菜"])
        elif rid in _ZHE_RECIPES:
            tags.append("浙菜")
        else:
            tags.append("苏菜")
    elif raw_cuisine == "bei":
        if name in _NORTHWEST_FROM_BEI:
            tags.append("陕西/西北菜")
        elif name in _LU_FROM_BEI:
            tags.append("鲁菜")
        tags.append("家常菜")
    elif raw_cuisine == "e":
        tags.append("家常菜")
    else:
        tags.append("家常菜")

    # 通用家常汤粥/菜品补家常菜标签（非特定重地域菜）
    if not tags:
        tags.append("家常菜")
    if group.startswith("家常菜") and "家常菜" not in tags:
        tags.append("家常菜")
    return [t for t in dict.fromkeys(tags) if t in CANONICAL_REGIONAL_CUISINES]


def _estimate_step_minutes(steps: list[str], methods: list[str], name: str) -> int:
    total = 0
    passive_re = re.compile(r"浸泡|泡发|泡一|提前泡|隔夜|醒面|醒发|发酵|冷藏|静置|腌制")
    for step in steps:
        if passive_re.search(step):
            continue
        for h in re.findall(r"(\d+(?:\.\d+)?)\s*(?:个)?小时", step):
            total += int(float(h) * 60)
        for m in re.findall(r"(\d+)\s*(?:[-–~至]\s*(\d+)\s*)?分钟", step):
            hi = int(m[1]) if m[1] else int(m[0])
            total += hi
    if total > 0:
        return total
    mset = set(methods)
    if mset & {"煲汤", "炖", "卤", "红烧", "焖", "烤"} or re.search(r"炖|煲|红烧|卤|焖|烤鸭|烤羊", name):
        return 50
    if "熬粥" in mset or "粥" in name:
        return 30
    if mset & {"凉拌", "白灼", "拌", "涮"} or re.search(r"凉拌|白灼|拍黄瓜|炒蛋|蒸蛋|水煮蛋|煎蛋|吐司|三明治", name):
        return 12
    if mset & {"炒", "煎", "蒸", "煮"} and len(steps) <= 4:
        return 18
    return 25


def _infer_prep_time_band(steps: list[str], methods: list[str], name: str, dish_role: str) -> str:
    mins = _estimate_step_minutes(steps, methods, name)
    mset = set(methods)
    # 日常早餐主食/点心/豆浆（如熬粥/蒸馒头包子/烧卖）不归入耗时大菜 slow
    if dish_role == "staple_light" and not (mset & {"炖", "红烧", "卤", "炸"}):
        return "quick" if mins <= 20 else "normal"
    if re.search(r"豆浆|蒸蛋|鸡蛋羹|紫菜汤|鸡蛋汤|疙瘩汤", name):
        return "quick"
    # 明确慢炖/煲汤/卤制归 slow；快炒/凉拌/蒸蛋/白灼/简面归 quick
    if mins >= 45 or (mset & {"煲汤", "卤"} and mins >= 35):
        return "slow"
    if mins <= 20 and not (mset & {"炖", "煲汤", "卤", "红烧", "焖", "熬粥"}):
        return "quick"
    if dish_role in {"cold_side"} and mins <= 25:
        return "quick"
    return "normal"


def _infer_main_ingredients(name: str, ingredients: list[str]) -> list[str]:
    found: list[str] = []
    scrubbed_name = _MAIN_ING_SCRUB_RE.sub(" ", name)
    for canonical, pat in _MAIN_INGREDIENT_RULES:
        if pat.search(scrubbed_name):
            found.append(canonical)
    # 再从前 4 条非调料原料补充
    for line in ingredients[:5]:
        cleaned = _MAIN_ING_SCRUB_RE.sub(" ", line)
        for canonical, pat in _MAIN_INGREDIENT_RULES:
            if canonical not in found and pat.search(cleaned):
                found.append(canonical)
        if len(found) >= 3:
            break
    return found[:3]


def _infer_non_meal(rid: str, name: str, ingredients: list[str], methods: list[str]) -> tuple[bool, str | None]:
    if rid in _EXPLICIT_NON_MEAL_CATEGORY:
        return False, _EXPLICIT_NON_MEAL_CATEGORY[rid]
    if _NON_MEAL_NAME_RE.search(name):
        if re.search(r"茶|奶昔|特调|酒", name):
            return False, "tea_drink"
        if re.search(r"月饼|酥|桃酥|枣糕|菠萝包|老婆饼", name):
            return False, "bakery"
        if re.search(r"炸|鸡米花|洋葱圈|薯饼|烤肠|油墩子|面窝|臭豆腐|狼牙土豆", name):
            return False, "snack"
        return False, "dessert_sweet"
    if rid.startswith("bakery-") and name not in {"发糕", "馒头", "花卷", "全麦面包", "吐司"}:
        return False, "bakery"
    return True, None


def _infer_dish_role(name: str, ingredients: list[str], methods: list[str], is_meal_dish: bool) -> str:
    if not is_meal_dish:
        return "non_meal"
    scrubbed_name = _MEAT_SCRUB_RE.sub(" ", name)
    ing_text = " ".join(_MEAT_SCRUB_RE.sub(" ", line) for line in ingredients[:6])
    has_meat_name = bool(_MEAT_NAME_RE.search(scrubbed_name))
    has_meat_ing = bool(_MEAT_NAME_RE.search(ing_text))

    if (_SOUP_NAME_RE.search(name) or "煲汤" in methods) and not _SOUP_EXCLUDE_RE.search(name):
        return "soup"
    if _STAPLE_MAIN_RE.search(name):
        return "staple_main"
    if _STAPLE_LIGHT_RE.search(name):
        return "staple_light"
    if (_SALAD_NAME_RE.search(name) or "凉拌" in methods) and not has_meat_name:
        return "cold_side"
    if _EGG_NAME_RE.search(name):
        # 虾仁/三文鱼/蛤蜊配蒸蛋或滑蛋属轻蛋白，其余配红肉才归 protein_main
        if re.search(r"虾仁|鲜虾|三文鱼|蛤蜊|秋葵|丝瓜|番茄|西红柿|韭菜|蒜黄|葱花|青椒|菠菜|鸡蛋羹|蒸蛋|蒸水蛋|水煮蛋|茶叶蛋|荷包蛋|卧鸡蛋", name):
            return "protein_light"
        return "protein_main" if has_meat_name else "protein_light"
    if has_meat_name:
        # 轻蛋白鱼虾/鸡胸肉清蒸白灼类标 protein_light，其余肉类标 protein_main
        if re.search(r"清蒸.*鱼|白灼虾|蒸虾|虾仁|鸡胸|水煮鸡|白切鸡|白斩鸡", name) and not _HEAVY_NAME_RE.search(name):
            return "protein_light"
        return "protein_main"
    if _TOFU_NAME_RE.search(name):
        return "protein_main" if has_meat_ing else "protein_light"
    if has_meat_ing:
        return "protein_main"
    return "vegetable"


def _infer_heaviness(
    name: str,
    ingredients: list[str],
    methods: list[str],
    flavors: list[str],
    dish_role: str,
    is_spicy: bool,
) -> str:
    mset = set(methods)
    fset = set(flavors)
    ing_joined = " ".join(ingredients)
    if (
        _HEAVY_NAME_RE.search(name)
        or (mset & {"炸", "干锅", "火锅"})
        or ({"麻辣", "香辣"} & fset and dish_role in {"protein_main", "staple_main"})
        or (_HEAVY_ING_RE.search(ing_joined) and (mset & {"红烧", "炖", "焖", "烤", "炸", "卤"}))
    ):
        return "heavy"
    if (
        dish_role in {"staple_light", "cold_side"}
        and not is_spicy
        and not (mset & {"炸", "烤", "红烧", "干锅"})
    ):
        return "light"
    if (
        (mset & {"蒸", "煮", "白灼", "凉拌", "熬粥", "煲汤"} or "清淡" in fset)
        and not (mset & {"炸", "红烧", "干锅", "烤"})
        and not is_spicy
        and not _HEAVY_ING_RE.search(ing_joined)
    ):
        return "light"
    if dish_role == "vegetable" and not (mset & {"炸", "干锅"}) and not is_spicy and not _HEAVY_ING_RE.search(f"{name} {ing_joined}"):
        return "light"
    return "medium"


def _infer_flags(name: str, ingredients: list[str], flavors: list[str], methods: list[str], is_meal_dish: bool) -> dict:
    ing_joined = " ".join(ingredients)
    full_text = f"{name} {ing_joined}"
    is_herbal = bool(_HERBAL_RE.search(full_text))

    is_spicy = bool(set(flavors) & _SPICY_FLAVORS) or bool(_SPICY_NAME_RE.search(name)) or bool(_SPICY_ING_RE.search(ing_joined))

    sugar_grams = sum(float(m) for m in _SUGAR_GRAMS_RE.findall(ing_joined))
    has_added_sugar = bool(re.search(r"冰糖|白砂糖|白糖|红糖|绵白糖|细砂糖|蜂蜜|炼乳|糖浆|麦芽糖", ing_joined))
    is_high_sugar = (
        bool(_HIGH_SUGAR_NAME_RE.search(name))
        or sugar_grams >= 8.0
        or ("甜" in flavors and has_added_sugar)
        or (not is_meal_dish and "甜" in flavors)
    )

    is_high_sodium = bool(_HIGH_SODIUM_RE.search(full_text)) or ("腌" in methods) or ("卤" in methods and "茶叶蛋" not in name)
    is_high_purine = bool(_HIGH_PURINE_RE.search(full_text))
    return {
        "is_herbal_therapy": is_herbal,
        "is_spicy": is_spicy,
        "is_high_sugar": is_high_sugar,
        "is_high_sodium": is_high_sodium,
        "is_high_purine": is_high_purine,
    }


def _infer_meal_slots(
    rec: dict,
    *,
    is_meal_dish: bool,
    dish_role: str,
    heaviness: str,
    prep_time_band: str,
    is_spicy: bool,
    is_herbal: bool,
) -> list[str]:
    if not is_meal_dish:
        return []
    rid = rec["id"]
    name = rec["name"]
    raw_slots = list(rec.get("meal_types") or [])
    slots: set[str] = set()

    # 早餐判定：清淡/适中、非耗时、非大荤、非重辣、非排除项
    breakfast_ok = (
        rid not in _NO_BREAKFAST_IDS
        and heaviness != "heavy"
        and prep_time_band != "slow"
        and dish_role != "protein_main"
        and not is_spicy
        and not is_herbal
    )
    is_classic_breakfast = bool(
        not _STAPLE_MAIN_RE.search(name)
        and re.search(
            r"粥|燕麦|三明治|吐司|馒头|花卷|包子|菜肉包|鲜肉包|鸡包|小笼包|生煎|汤包|灌汤包|蒸饺|水饺|饺子|锅贴|"
            r"馄饨|云吞|抄手|扁食|扁肉|肉燕|烧麦|烧卖|肠粉|虾饺|萝卜糕|发糕|窝窝头|粘豆包|贴饼子|油塔子|"
            r"^(?:烤|蒸|煮)?(?:红薯|紫薯|甜玉米|玉米)$|鸡蛋饼|葱油饼|煎饼|手抓饼|鸡蛋灌饼|韭菜盒子|发面饼|光饼|烧饼|南瓜饼|石子馍|饭团|阳春面|清汤面|鸡蛋面|热干面|"
            r"线面|面线糊|虾籽面|蒸蛋|蒸水蛋|鸡蛋羹|水煮蛋|茶叶蛋|荷包蛋|卧鸡蛋|葱花炒蛋|番茄炒蛋|西红柿炒蛋|滑蛋|蛋卷|烘蛋|豆浆|豆腐脑|三鲜豆皮|"
            r"疙瘩汤|西红柿鸡蛋汤|虾皮紫菜汤",
            name,
        )
    )
    is_breakfast_light_side = (
        (dish_role == "cold_side" or rid in _BREAKFAST_VEG_WHITELIST)
        and heaviness == "light"
        and prep_time_band == "quick"
        and not is_spicy
        and "锅" not in name
    )

    if breakfast_ok and (
        ("breakfast" in raw_slots and (dish_role in {"staple_light", "protein_light", "cold_side"} or rid in _BREAKFAST_VEG_WHITELIST or is_classic_breakfast))
        or is_classic_breakfast
        or is_breakfast_light_side
    ):
        slots.add("breakfast")

    # 午晚餐判定：除纯早餐点心/粥外，其余正餐均可上桌
    breakfast_only_name = bool(
        re.search(
            r"粥|燕麦|三明治|吐司|馒头|花卷|发糕|水煮蛋|茶叶蛋|荷包蛋|牛奶|豆浆|豆腐脑|肠粉|虾饺|烧麦|烧卖|小笼包|煎饼果子|手抓饼|油条|饭团|粢饭|鸡蛋饼|葱油饼|萝卜糕|奶黄鸡包",
            name,
        )
    )
    if not breakfast_only_name:
        if "lunch" in raw_slots or "dinner" in raw_slots or not raw_slots:
            slots.add("lunch")
            slots.add("dinner")
        else:
            slots.add("lunch")
            slots.add("dinner")
    elif "lunch" in raw_slots and dish_role in {"staple_main", "soup", "protein_light", "protein_main"}:
        slots.add("lunch")
        slots.add("dinner")

    # 保证任何 is_meal_dish=True 的菜至少落入一个餐次
    if not slots:
        slots.update(["lunch", "dinner"])

    return [m for m in ("breakfast", "lunch", "dinner") if m in slots]


def build_profile_for_recipe(rec: dict) -> dict:
    rid = rec["id"]
    name = rec["name"]
    ingredients = list(rec.get("ingredients") or [])
    steps = list(rec.get("steps") or [])
    methods = list(rec.get("methods") or [])
    flavors = list(rec.get("flavors") or [])

    # 对缺少 methods/flavors（如 15 道 WebP）从菜名与原料兜底推断
    if not methods:
        for m in ("蒸", "煮", "炖", "红烧", "炒", "煎", "炸", "烤", "凉拌", "卤", "焖", "熬粥"):
            if m in name:
                methods.append(m)
    if not flavors:
        if _SPICY_NAME_RE.search(name):
            flavors.append("香辣")
        elif "甜" in name or "糖水" in name:
            flavors.append("甜")
        elif re.search(r"清蒸|白灼|清炒|沙拉|汤|粥", name):
            flavors.append("清淡")
        else:
            flavors.append("咸鲜")

    is_meal_dish, non_meal_category = _infer_non_meal(rid, name, ingredients, methods)
    flags = _infer_flags(name, ingredients, flavors, methods, is_meal_dish)
    dish_role = _infer_dish_role(name, ingredients, methods, is_meal_dish)
    heaviness = _infer_heaviness(name, ingredients, methods, flavors, dish_role, flags["is_spicy"])
    prep_time_band = _infer_prep_time_band(steps, methods, name, dish_role)
    cuisine_tags = _infer_cuisine_tags(rec)
    main_ingredients = _infer_main_ingredients(name, ingredients)
    meal_slots = _infer_meal_slots(
        rec,
        is_meal_dish=is_meal_dish,
        dish_role=dish_role,
        heaviness=heaviness,
        prep_time_band=prep_time_band,
        is_spicy=flags["is_spicy"],
        is_herbal=flags["is_herbal_therapy"],
    )

    content_hash = (
        _content_hash(rid, name, ingredients, steps)
        if ingredients and steps
        else "pending_pg_sync"
    )
    return {
        "recipe_id": rid,
        "name": name,
        "content_hash": content_hash,
        "is_meal_dish": is_meal_dish,
        "non_meal_category": non_meal_category,
        "is_herbal_therapy": flags["is_herbal_therapy"],
        "meal_slots": meal_slots,
        "dish_role": dish_role,
        "heaviness": heaviness,
        "prep_time_band": prep_time_band,
        "cuisine_tags": cuisine_tags,
        "flavor_tags": list(dict.fromkeys(flavors)),
        "cooking_methods": list(dict.fromkeys(methods)),
        "main_ingredients": main_ingredients,
        "is_high_sugar": flags["is_high_sugar"],
        "is_high_sodium": flags["is_high_sodium"],
        "is_high_purine": flags["is_high_purine"],
        "is_spicy": flags["is_spicy"],
        "profile_version": 2,
    }


def _sql_str(value: str | None) -> str:
    if value is None:
        return "NULL"
    return "'" + value.replace("'", "''") + "'"


def _sql_arr(values: list[str]) -> str:
    if not values:
        return "ARRAY[]::TEXT[]"
    return "ARRAY[" + ", ".join(_sql_str(v) for v in values) + "]::TEXT[]"


def _sql_bool(value: bool) -> str:
    return "TRUE" if value else "FALSE"


def render_migration_sql(profiles: list[dict]) -> str:
    lines = [
        "-- recipe_catalog.recipe_profiles DDL 与 1,020 道菜谱画像幂等入库脚本",
        "-- 不修改 health schema version，不删除 recipe_catalog.recipes 原记录。",
        "BEGIN;",
        "",
        "CREATE TABLE IF NOT EXISTS recipe_catalog.recipe_profiles (",
        "    recipe_id          TEXT PRIMARY KEY REFERENCES recipe_catalog.recipes(id) ON DELETE CASCADE,",
        "    content_hash       TEXT NOT NULL,",
        "    is_meal_dish       BOOLEAN NOT NULL DEFAULT TRUE,",
        "    non_meal_category  TEXT,",
        "    is_herbal_therapy  BOOLEAN NOT NULL DEFAULT FALSE,",
        "    meal_slots         TEXT[] NOT NULL,",
        "    dish_role          TEXT NOT NULL,",
        "    heaviness          TEXT NOT NULL,",
        "    prep_time_band     TEXT NOT NULL,",
        "    cuisine_tags       TEXT[] NOT NULL DEFAULT '{}',",
        "    flavor_tags        TEXT[] NOT NULL DEFAULT '{}',",
        "    cooking_methods    TEXT[] NOT NULL DEFAULT '{}',",
        "    main_ingredients   TEXT[] NOT NULL DEFAULT '{}',",
        "    is_high_sugar      BOOLEAN NOT NULL DEFAULT FALSE,",
        "    is_high_sodium     BOOLEAN NOT NULL DEFAULT FALSE,",
        "    is_high_purine     BOOLEAN NOT NULL DEFAULT FALSE,",
        "    is_spicy           BOOLEAN NOT NULL DEFAULT FALSE,",
        "    profile_version    INTEGER NOT NULL DEFAULT 2,",
        "    updated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW()",
        ");",
        "CREATE INDEX IF NOT EXISTS idx_recipe_profiles_meal_slots ON recipe_catalog.recipe_profiles USING GIN (meal_slots);",
        "CREATE INDEX IF NOT EXISTS idx_recipe_profiles_cuisine ON recipe_catalog.recipe_profiles USING GIN (cuisine_tags);",
        "CREATE INDEX IF NOT EXISTS idx_recipe_profiles_meal_dish ON recipe_catalog.recipe_profiles (is_meal_dish, is_herbal_therapy);",
        "",
        "INSERT INTO recipe_catalog.recipe_profiles (",
        "    recipe_id, content_hash, is_meal_dish, non_meal_category, is_herbal_therapy,",
        "    meal_slots, dish_role, heaviness, prep_time_band, cuisine_tags, flavor_tags,",
        "    cooking_methods, main_ingredients, is_high_sugar, is_high_sodium, is_high_purine,",
        "    is_spicy, profile_version",
        ") VALUES",
    ]
    rows_sql = []
    for p in profiles:
        rows_sql.append(
            "  ("
            + ", ".join(
                [
                    _sql_str(p["recipe_id"]),
                    _sql_str(p["content_hash"]),
                    _sql_bool(p["is_meal_dish"]),
                    _sql_str(p["non_meal_category"]),
                    _sql_bool(p["is_herbal_therapy"]),
                    _sql_arr(p["meal_slots"]),
                    _sql_str(p["dish_role"]),
                    _sql_str(p["heaviness"]),
                    _sql_str(p["prep_time_band"]),
                    _sql_arr(p["cuisine_tags"]),
                    _sql_arr(p["flavor_tags"]),
                    _sql_arr(p["cooking_methods"]),
                    _sql_arr(p["main_ingredients"]),
                    _sql_bool(p["is_high_sugar"]),
                    _sql_bool(p["is_high_sodium"]),
                    _sql_bool(p["is_high_purine"]),
                    _sql_bool(p["is_spicy"]),
                    str(p["profile_version"]),
                ]
            )
            + ")"
        )
    lines.append(",\n".join(rows_sql))
    lines.extend(
        [
            "ON CONFLICT (recipe_id) DO UPDATE SET",
            "    content_hash      = EXCLUDED.content_hash,",
            "    is_meal_dish      = EXCLUDED.is_meal_dish,",
            "    non_meal_category = EXCLUDED.non_meal_category,",
            "    is_herbal_therapy = EXCLUDED.is_herbal_therapy,",
            "    meal_slots        = EXCLUDED.meal_slots,",
            "    dish_role         = EXCLUDED.dish_role,",
            "    heaviness         = EXCLUDED.heaviness,",
            "    prep_time_band    = EXCLUDED.prep_time_band,",
            "    cuisine_tags      = EXCLUDED.cuisine_tags,",
            "    flavor_tags       = EXCLUDED.flavor_tags,",
            "    cooking_methods   = EXCLUDED.cooking_methods,",
            "    main_ingredients  = EXCLUDED.main_ingredients,",
            "    is_high_sugar     = EXCLUDED.is_high_sugar,",
            "    is_high_sodium    = EXCLUDED.is_high_sodium,",
            "    is_high_purine    = EXCLUDED.is_high_purine,",
            "    is_spicy          = EXCLUDED.is_spicy,",
            "    profile_version   = EXCLUDED.profile_version,",
            "    updated_at        = NOW();",
            "",
            "COMMIT;",
            "",
        ]
    )
    return "\n".join(lines)


def load_local_recipes(
    source_linked: Path,
    active_catalog: Path,
    extra_recipes_json: Path | None = None,
) -> list[dict]:
    src = json.loads(source_linked.read_text(encoding="utf-8"))
    by_id: dict[str, dict] = {}
    for r in src:
        rid = r["source_record_id"]
        by_id[rid] = {
            "id": rid,
            "name": r["name"],
            "ingredients": r.get("ingredients_original") or [],
            "steps": r.get("steps_original") or [],
            "methods": r.get("methods") or [],
            "flavors": r.get("flavors") or [],
            "cuisine": r.get("cuisine") or "generic",
            "meal_types": r.get("meal_types") or [],
            "document_group": r.get("document_group") or "",
        }
    if active_catalog.exists():
        cat = json.loads(active_catalog.read_text(encoding="utf-8"))
        for r in cat.get("recipes", []):
            rid = r["id"]
            if rid not in by_id:
                by_id[rid] = {
                    "id": rid,
                    "name": r["name"],
                    "ingredients": [],
                    "steps": [],
                    "methods": [],
                    "flavors": [],
                    "cuisine": "generic",
                    "meal_types": [],
                    "document_group": "kb_webp",
                }
    if extra_recipes_json and extra_recipes_json.exists():
        extra_rows = json.loads(extra_recipes_json.read_text(encoding="utf-8"))
        for r in extra_rows:
            rid = r.get("id")
            if not rid:
                continue
            existing = by_id.get(rid)
            if existing is None:
                by_id[rid] = {
                    "id": rid,
                    "name": r.get("name") or "",
                    "ingredients": list(r.get("ingredients") or []),
                    "steps": list(r.get("steps") or []),
                    "methods": [],
                    "flavors": [],
                    "cuisine": "generic",
                    "meal_types": [],
                    "document_group": "kb_webp" if rid.startswith("kb-file_") else "",
                }
            else:
                if r.get("name"):
                    existing["name"] = r["name"]
                if r.get("ingredients") and not existing["ingredients"]:
                    existing["ingredients"] = list(r["ingredients"])
                if r.get("steps") and not existing["steps"]:
                    existing["steps"] = list(r["steps"])
    return [by_id[k] for k in sorted(by_id)]


def main():
    parser = argparse.ArgumentParser(description="生成 1,020 道参考菜谱画像种子与 SQL 迁移文件")
    parser.add_argument("--source-linked", required=True, type=Path)
    parser.add_argument("--active-catalog", required=True, type=Path)
    parser.add_argument("--extra-recipes-json", required=False, type=Path, default=None)
    parser.add_argument("--out-json", required=True, type=Path)
    parser.add_argument("--out-sql", required=True, type=Path)
    args = parser.parse_args()

    recipes = load_local_recipes(args.source_linked, args.active_catalog, args.extra_recipes_json)
    profiles = [build_profile_for_recipe(r) for r in recipes]

    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    args.out_json.write_text(json.dumps(profiles, ensure_ascii=False, indent=2), encoding="utf-8")
    args.out_sql.write_text(render_migration_sql(profiles), encoding="utf-8")

    meal_dishes = [p for p in profiles if p["is_meal_dish"]]
    non_meals = [p for p in profiles if not p["is_meal_dish"]]
    herbal = [p for p in profiles if p["is_herbal_therapy"]]
    breakfast_ok = [p for p in meal_dishes if "breakfast" in p["meal_slots"] and not p["is_herbal_therapy"]]
    print(f"Total profiles: {len(profiles)}")
    print(f"  is_meal_dish=True : {len(meal_dishes)}")
    print(f"  is_meal_dish=False: {len(non_meals)} -> {Counter(p['non_meal_category'] for p in non_meals)}")
    print(f"  is_herbal_therapy : {len(herbal)}")
    print(f"  breakfast usable  : {len(breakfast_ok)} (roles: {Counter(p['dish_role'] for p in breakfast_ok)})")
    print(f"  lunch usable      : {sum(1 for p in meal_dishes if 'lunch' in p['meal_slots'] and not p['is_herbal_therapy'])}")
    print(f"  dinner usable     : {sum(1 for p in meal_dishes if 'dinner' in p['meal_slots'] and not p['is_herbal_therapy'])}")
    print(f"  dish_role (meals) : {Counter(p['dish_role'] for p in meal_dishes)}")
    print(f"  heaviness (meals) : {Counter(p['heaviness'] for p in meal_dishes)}")
    print(f"  prep_time (meals) : {Counter(p['prep_time_band'] for p in meal_dishes)}")
    print(f"  flags (meals)     : spicy={sum(p['is_spicy'] for p in meal_dishes)}, high_sugar={sum(p['is_high_sugar'] for p in meal_dishes)}, high_sodium={sum(p['is_high_sodium'] for p in meal_dishes)}, high_purine={sum(p['is_high_purine'] for p in meal_dishes)}")
    cuisine_counts = Counter(c for p in meal_dishes if not p["is_herbal_therapy"] for c in p["cuisine_tags"])
    print(f"  cuisine_tags      : {dict(cuisine_counts.most_common())}")


if __name__ == "__main__":
    main()
