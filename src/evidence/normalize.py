"""
实体归一化与别名匹配工具（菜品名 / 餐厅名 / 分店后缀）

用于在 Pipeline 入库与存量数据清洗阶段安全归并同店同菜的异体字、
营销前缀及规格备注变体，并支持餐厅前缀别名的双向匹配与防误合并护栏。
"""

from __future__ import annotations

import re
from typing import Any

from rapidfuzz import fuzz
from rapidfuzz.distance import Levenshtein

KNOWN_CITIES: tuple[str, ...] = (
    "北京", "上海", "广州", "深圳", "杭州", "成都", "重庆",
    "南京", "武汉", "西安", "长沙", "天津", "苏州", "厦门",
    "青岛", "大连", "昆明", "贵阳", "南宁", "哈尔滨", "沈阳",
    "郑州", "济南", "福州", "合肥", "南昌", "太原", "石家庄",
    "长春", "兰州", "银川", "西宁", "海口", "乌鲁木齐",
    "伊宁", "阿勒泰", "喀什", "吐鲁番", "洛阳", "烟台", "承德", "丹东", "延吉",
    "西双版纳", "衡阳", "巴中", "拉萨", "绍兴", "嘉兴", "三亚", "大理", "丽江",
    "钦州", "柳州", "桂林", "北海", "佛山", "潮州", "汕头", "顺德",
    "宁波", "无锡", "温州", "泉州", "珠海", "东莞", "扬州", "淮安", "徐州",
    "澳门", "香港", "台北",
)

_TRAD_TRANS = str.maketrans({
    "熘": "溜",
    "粘": "沾",
    "鳜": "桂",
    "記": "记",
    "館": "馆",
    "樓": "楼",
    "軒": "轩",
    "飯": "饭",
    "麵": "面",
    "鵝": "鹅",
    "鴨": "鸭",
    "雞": "鸡",
    "魚": "鱼",
    "湯": "汤",
    "燒": "烧",
    "滷": "卤",
    "醬": "酱",
    "鮮": "鲜",
    "餅": "饼",
    "鍋": "锅",
})

_PAREN_BRANCH_RE = re.compile(r"[（(]\s*([^()（）]+?)\s*[）)]\s*$")
_SEP_BRANCH_RE = re.compile(r"[\s\-—·]+([^\s\-—·()（）]{1,12}?(?:分店|总店|店))\s*$")

_SPEC_PAREN_RE = re.compile(
    r"[（(]\s*(?:小份|大份|中份|半份|整份|例份|例|位|按位|半只|整只|一只|"
    r"微辣|中辣|特辣|麻辣|不辣|免辣|少辣|原味|双人|单人|两人份|三人份|四人份)\s*[）)]\s*$"
)
_STRIP_PUNCT_CHARS = "。，、！？!?,.;:：\"'“”‘’·—-"

DISH_MARKETING_PREFIXES: tuple[str, ...] = tuple(
    sorted(
        (
            "现点现炸的",
            "现点现烤的",
            "老味道",
            "老北京",
            "现烙",
            "现炸",
            "现烤",
            "现切",
            "鲜切",
            "精品",
            "招牌",
            "金牌",
            "金奖",
            "金酱",
            "精选",
            "特选",
            "正宗",
            "秘制",
            "传统",
            "特色",
            "经典",
            "手打",
            "手工",
            "活",
        ),
        key=len,
        reverse=True,
    )
)

# 主料动物蛋白（区分羊油等油脂用词，避免误伤"羊油麻豆腐" vs "酱油麻豆腐"）
_PROTEIN_PATTERNS: tuple[tuple[str, str], ...] = (
    ("牛", "牛"),
    ("羊", "羊"),
    ("猪", "猪"),
    ("鸡", "鸡"),
    ("鸭", "鸭"),
    ("鹅", "鹅"),
    ("兔", "兔"),
    ("桂鱼", "鱼"),
    ("鳜鱼", "鱼"),
    ("鲤", "鱼"),
    ("鳝", "鱼"),
    ("鳗", "鱼"),
    ("鱼", "鱼"),
    ("虾", "虾"),
    ("蟹", "蟹"),
)

# 广义主料/核心品类互斥标签
_INGREDIENT_PATTERNS: tuple[tuple[str, str], ...] = (
    *_PROTEIN_PATTERNS,
    ("肥肠", "肠"),
    ("大肠", "肠"),
    ("腰花", "腰"),
    ("羊腰", "腰"),
    ("猪肝", "肝"),
    ("鸭肝", "肝"),
    ("鸭心", "心"),
    ("鸭掌", "掌"),
    ("肘子", "肘子"),
    ("排骨", "排骨"),
    ("豆腐", "豆腐"),
    ("白菜", "白菜"),
    ("萝卜", "萝卜"),
    ("里脊", "里脊"),
    ("百叶", "百叶"),
    ("丸子", "丸子"),
    ("吊子", "吊子"),
    ("白肉", "白肉"),
    ("肉饼", "肉饼"),
    ("烧饼", "烧饼"),
    ("糖饼", "糖饼"),
)

# 烹法/切法互斥组（保留关键切法如冻切/手切）
_METHOD_TAGS: tuple[str, ...] = (
    "红烧",
    "清炖",
    "干炸",
    "焦溜",
    "糖醋",
    "砂锅",
    "爆炒",
    "水煮",
    "清蒸",
    "冻切",
    "手切",
    "炸烹",
    "油焖",
    "葱烧",
    "糟溜",
    "芫爆",
    "烤",
    "涮",
)

_CUT_METHODS: tuple[str, ...] = ("冻切", "手切")

KNOWN_RESTAURANT_PREFIXES: tuple[str, ...] = tuple(
    sorted(
        {
            "中华老字号",
            "百年老字号",
            "老字号",
            "百年",
            "老北京",
            "北京",
            "牛街",
            "清真",
            "正宗",
            "地道",
            "京城",
            "传统",
            "老牌",
            "御膳",
            "宫廷",
            *KNOWN_CITIES,
        },
        key=len,
        reverse=True,
    )
)

GENERIC_RESTAURANT_TERMS: frozenset[str] = frozenset(
    {
        "饭店",
        "餐厅",
        "餐馆",
        "酒楼",
        "酒家",
        "茶楼",
        "火锅",
        "烤鸭",
        "烤鸭店",
        "小吃",
        "面馆",
        "肉饼",
        "泡馍",
        "烧烤",
        "大盘鸡",
        "小馆",
        "食堂",
        "老店",
        "总店",
        "分店",
    }
)


def normalize_traditional(text: str) -> str:
    """轻量简繁与餐饮异体字归一化"""
    return (text or "").translate(_TRAD_TRANS)


def _normalize_branch_label(branch: str) -> str:
    clean = re.sub(r"\s+", "", branch)
    if clean.endswith("分店") and len(clean) > 2:
        clean = clean[:-2] + "店"
    return clean


def extract_branch_name(name: str) -> str:
    """从餐厅名称中提取明确的门店后缀（括号或空格/连字符分隔），无则返回空字符串"""
    text = (name or "").strip()
    if not text:
        return ""
    m = _PAREN_BRANCH_RE.search(text)
    if m:
        return _normalize_branch_label(m.group(1))
    m = _SEP_BRANCH_RE.search(text)
    if m:
        return _normalize_branch_label(m.group(1))
    return ""


def strip_branch_name(name: str) -> str:
    """去除餐厅名末尾的门店后缀，返回品牌主名（若去空则保留原名）"""
    text = (name or "").strip()
    if not text:
        return ""
    for pattern in (_PAREN_BRANCH_RE, _SEP_BRANCH_RE):
        stripped = pattern.sub("", text).strip()
        if stripped and stripped != text:
            return stripped
    return text


def branches_conflict(name_a: str, name_b: str) -> bool:
    """判断两家餐厅是否明确指向同一品牌下的不同分店"""
    b_a = extract_branch_name(name_a)
    b_b = extract_branch_name(name_b)
    if not b_a or not b_b:
        return False
    return b_a != b_b and b_a not in b_b and b_b not in b_a


def canonical_dish_key(name: str) -> str:
    """生成用于同店菜品变体匹配的规范化键（不修改原始展示名称）"""
    text = normalize_traditional((name or "").strip())
    text = re.sub(r"\s+", "", text).strip(_STRIP_PUNCT_CHARS)
    if not text:
        return ""

    stripped_spec = _SPEC_PAREN_RE.sub("", text).strip(_STRIP_PUNCT_CHARS)
    if len(stripped_spec) >= 2:
        text = stripped_spec

    text = text.replace("芝麻酱", "麻酱").replace("肉肉饼", "肉饼")
    if len(text) >= 4 and text.endswith("小丸子"):
        text = text[:-3] + "丸子"

    changed = True
    while changed:
        changed = False
        for prefix in DISH_MARKETING_PREFIXES:
            if text.startswith(prefix) and len(text) - len(prefix) >= 2:
                text = text[len(prefix) :]
                changed = True
                break

    if len(text) >= 5 and text[-1] in ("煲", "王"):
        text = text[:-1]

    return text


def _extract_proteins(text: str) -> set[str]:
    cleaned = text.replace("羊油", "").replace("牛油", "").replace("猪油", "")
    return {tag for pat, tag in _PROTEIN_PATTERNS if pat in cleaned}


def _extract_ingredients(text: str) -> set[str]:
    cleaned = text.replace("羊油", "").replace("牛油", "").replace("猪油", "")
    return {tag for pat, tag in _INGREDIENT_PATTERNS if pat in cleaned}


def _extract_methods(text: str) -> set[str]:
    return {tag for tag in _METHOD_TAGS if tag in text}


def _extract_cuts(text: str) -> set[str]:
    return {tag for tag in _CUT_METHODS if tag in text}


def dishes_conflict(name_a: str, name_b: str) -> bool:
    """判断两道菜名是否包含互斥的主料、烹法或关键切法标签"""
    a = normalize_traditional((name_a or "").strip())
    b = normalize_traditional((name_b or "").strip())
    if not a or not b:
        return False

    prot_a, prot_b = _extract_proteins(a), _extract_proteins(b)
    if prot_a and prot_b and prot_a.isdisjoint(prot_b):
        return True

    ing_a, ing_b = _extract_ingredients(a), _extract_ingredients(b)
    if ing_a and ing_b and ing_a.isdisjoint(ing_b):
        return True

    meth_a, meth_b = _extract_methods(a), _extract_methods(b)
    if meth_a and meth_b and meth_a.isdisjoint(meth_b):
        return True

    cut_a, cut_b = _extract_cuts(a), _extract_cuts(b)
    if cut_a != cut_b:
        return True

    return False


def _candidate_preference_key(cand: dict[str, Any]) -> tuple[int, int, int, str]:
    name = str(cand.get("name", "")).strip()
    has_parens = 1 if ("(" in name or "（" in name) else 0
    rev_count = int(cand.get("review_count") or 0)
    return (-rev_count, has_parens, len(name), name)


def match_dish_in_restaurant(
    target_name: str,
    candidates: list[dict[str, Any]],
    *,
    exclude_ids: set[str] | None = None,
    allow_tier1_excluded: bool = False,
) -> tuple[dict[str, Any] | None, str]:
    """
    在同餐厅已有菜品候选中匹配变体。

    返回 (命中的候选记录, 匹配类型: "exact" | "canonical" | "fuzzy" | "")。
    Tier 1 允许同视频内消除重复别名；Tier 2 仅跨视频/未占用菜品归并并施加互斥护栏。
    """
    clean_target = (target_name or "").strip()
    if not clean_target or not candidates:
        return None, ""

    excluded = exclude_ids or set()
    target_key = canonical_dish_key(clean_target)

    # 1. 精确匹配
    for cand in candidates:
        cid = str(cand.get("id", ""))
        if str(cand.get("name", "")).strip() == clean_target:
            if allow_tier1_excluded or cid not in excluded:
                return cand, "exact"

    # 2. Tier 1: 规范化键一致（异体字/规格括号/营销前缀变体）
    if len(target_key) >= 2:
        tier1_hits = [
            cand
            for cand in candidates
            if (allow_tier1_excluded or str(cand.get("id", "")) not in excluded)
            and canonical_dish_key(str(cand.get("name", ""))) == target_key
        ]
        if tier1_hits:
            best = min(
                tier1_hits,
                key=lambda c: (
                    1 if str(c.get("id", "")) in excluded else 0,
                    _candidate_preference_key(c),
                ),
            )
            return best, "canonical"

    # 3. Tier 2: 同店高相似度归并（严格禁止同视频互斥菜误并 + 食材/烹法冲突拦截）
    if len(target_key) >= 3:
        tier2_hits: list[tuple[tuple[float, int, tuple[int, int, int, str]], dict[str, Any]]] = []
        for cand in candidates:
            cid = str(cand.get("id", ""))
            if cid in excluded:
                continue
            cand_name = str(cand.get("name", "")).strip()
            if not cand_name or dishes_conflict(clean_target, cand_name):
                continue
            cand_key = canonical_dish_key(cand_name)
            if len(cand_key) < 3:
                continue
            dist = Levenshtein.distance(target_key, cand_key)
            ratio = fuzz.ratio(target_key, cand_key)
            if dist == 1 or (min(len(target_key), len(cand_key)) >= 4 and ratio >= 82.0):
                score_key = (-ratio, dist, _candidate_preference_key(cand))
                tier2_hits.append((score_key, cand))
        if tier2_hits:
            tier2_hits.sort(key=lambda item: item[0])
            return tier2_hits[0][1], "fuzzy"

    return None, ""


def strip_restaurant_prefixes(name: str) -> str:
    """循环剥离已知地域/菜系/老字号前缀，保证剩余核心词至少 2 字"""
    text = normalize_traditional(strip_branch_name(name))
    text = re.sub(r"\s+", "", text)
    if not text:
        return ""
    changed = True
    while changed:
        changed = False
        for prefix in KNOWN_RESTAURANT_PREFIXES:
            if text.startswith(prefix) and len(text) - len(prefix) >= 2:
                text = text[len(prefix) :]
                changed = True
                break
    return text


def restaurant_core_name(name: str) -> str:
    """提取餐厅核心品牌名（先去分店与异体字，再剥离已知修饰前缀）"""
    return strip_restaurant_prefixes(name)


def is_valid_restaurant_alias(query_name: str, candidate_name: str) -> bool:
    """判断两家同城餐厅名是否构成合法别名（双向前缀匹配 + 泛化词/短名/分店冲突护栏）"""
    if branches_conflict(query_name, candidate_name):
        return False

    q_base = normalize_traditional(strip_branch_name(query_name))
    c_base = normalize_traditional(strip_branch_name(candidate_name))
    q_core = restaurant_core_name(query_name)
    c_core = restaurant_core_name(candidate_name)

    if not q_base or not c_base or not q_core or not c_core:
        return False

    if q_base == c_base:
        return True

    if q_core == c_core and len(q_core) >= 2 and q_core not in GENERIC_RESTAURANT_TERMS:
        return True

    if q_base in c_base or c_base in q_base or q_core in c_core or c_core in q_core:
        # 优先按核心名长度比较；若 core 一致则在上方已判定
        pairs = (
            (q_base, c_base),
            (q_core, c_core),
        )
        matched_short = ""
        for a, b in pairs:
            if a in b or b in a:
                matched_short = a if len(a) <= len(b) else b
                break
        if len(matched_short) < 2 or matched_short in GENERIC_RESTAURANT_TERMS:
            return False
        if len(matched_short) == 2:
            longer_core = c_core if len(q_core) <= len(c_core) else q_core
            return longer_core == matched_short or fuzz.ratio(q_core, c_core) >= 65.0
        return True

    return False
