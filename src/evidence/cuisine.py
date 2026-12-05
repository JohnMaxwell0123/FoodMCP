"""
菜系归一化

将 LLM 抽取出的非标准菜系名（如"淮扬菜""江浙菜""本帮菜""河鲜"）
映射到标准 CuisineType 枚举，避免 UP 主 × 菜系一致性矩阵被切碎。
"""

from __future__ import annotations

from src.models.entities import CuisineType

VALID_CUISINES: frozenset[str] = frozenset(c.value for c in CuisineType)

# 有序规则：高优先级/特指组合放在通用词之前（如 日式拉面 → 日料、潮汕牛肉火锅 → 火锅、烤鸭 → 京菜）
_CUISINE_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        CuisineType.JAPANESE.value,
        (
            "日本料理", "日料", "日式", "寿司", "刺身", "居酒屋",
            "天妇罗", "鳗鱼饭", "怀石", "烧鸟", "omakase",
        ),
    ),
    (
        CuisineType.KOREAN.value,
        ("韩国料理", "韩餐", "韩式", "韩国菜", "部队锅", "参鸡汤"),
    ),
    (
        CuisineType.HOTPOT.value,
        (
            "火锅", "涮肉", "铜锅涮肉", "清真涮肉", "涮羊肉", "麻辣烫",
            "牛油火锅", "潮汕牛肉火锅", "椰子鸡", "寿喜烧", "锅物",
        ),
    ),
    (
        CuisineType.BEIJING.value,
        ("京菜", "北京菜", "老北京", "烤鸭", "宫廷菜", "官府菜"),
    ),
    (
        CuisineType.NOODLES.value,
        (
            "面食", "面馆", "拉面", "牛肉面", "炸酱面", "热干面", "拌面",
            "刀削面", "米粉", "米线", "螺蛳粉", "粉面", "饺子", "包子",
            "馄饨", "抄手", "生煎", "小笼包",
        ),
    ),
    (
        CuisineType.JIANGSU.value,
        (
            "苏菜", "淮扬菜", "江苏菜", "江浙菜", "浙菜", "杭帮菜", "本帮菜",
            "上海菜", "沪菜", "苏帮菜", "金陵菜", "南京菜", "宁波菜", "扬州菜",
        ),
    ),
    (
        CuisineType.SICHUAN.value,
        ("川菜", "四川菜", "川渝菜", "重庆菜", "江湖菜", "冒菜", "串串", "钵钵鸡", "川味"),
    ),
    (
        CuisineType.CANTONESE.value,
        (
            "粤菜", "广东菜", "广式", "茶餐厅", "早茶", "港式", "顺德菜",
            "潮汕菜", "潮州菜", "客家菜", "烧腊", "烧鹅", "打边炉",
        ),
    ),
    (
        CuisineType.SHANDONG.value,
        ("鲁菜", "山东菜", "胶东菜", "济南菜"),
    ),
    (
        CuisineType.HUNAN.value,
        ("湘菜", "湖南菜", "长沙菜"),
    ),
    (
        CuisineType.BBQ.value,
        ("烧烤", "烤肉", "撸串", "烤串", "炭烤", "烤鱼", "铁板烧", "炙子烤肉"),
    ),
    (
        CuisineType.SEAFOOD.value,
        ("海鲜", "河鲜", "江鲜", "湖鲜", "水产", "鱼馆", "大闸蟹", "小龙虾", "生蚝"),
    ),
    (
        CuisineType.WESTERN.value,
        (
            "西餐", "意餐", "意大利菜", "法餐", "法式", "美式", "牛排",
            "披萨", "汉堡", "西班牙菜", "地中海", "bistro", "brunch",
        ),
    ),
    (
        CuisineType.DESSERT.value,
        ("甜品", "甜点", "烘焙", "面包", "蛋糕", "糖水", "奶茶", "咖啡", "冰淇淋", "下午茶"),
    ),
    (
        CuisineType.SNACK.value,
        ("小吃", "夜市", "街头小吃", "卤味", "卤煮", "煎饼", "凉皮", "肉夹馍", "炸串", "臭豆腐", "肠粉"),
    ),
    (
        CuisineType.NORTHEAST.value,
        ("东北菜", "东北", "铁锅炖", "锅包肉", "延边"),
    ),
    (
        CuisineType.NORTHWEST.value,
        ("西北菜", "西北", "新疆", "陕西", "陕菜", "陕北", "甘肃", "兰州", "清真菜", "羊肉泡馍", "大盘鸡"),
    ),
    (
        CuisineType.YUNGUI.value,
        ("云贵菜", "云南", "贵州", "黔菜", "滇菜", "酸汤"),
    ),
    (
        CuisineType.SOUTHEAST_ASIAN.value,
        ("东南亚菜", "泰餐", "泰国菜", "越南菜", "新加坡", "马来", "南洋", "冬阴功"),
    ),
)


def normalize_cuisine(raw: str | None) -> str:
    """将菜系文本归一化到标准 CuisineType，未命中时归为'其他'"""
    text = (raw or "").strip()
    if not text:
        return CuisineType.OTHER.value
    if text in VALID_CUISINES:
        return text

    lowered = text.lower()
    for standard, keywords in _CUISINE_RULES:
        if any(kw in lowered for kw in keywords):
            return standard
    return CuisineType.OTHER.value
