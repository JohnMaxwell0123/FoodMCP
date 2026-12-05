"""
高德地图 POI 搜索 & 地理编码

通过餐厅名 + 城市搜索高德 POI，补全精确地址和经纬度。
引入 RapidFuzz 字符串相似度核验与三级置信度门禁，防止误匹配脏数据。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import re
from typing import Any

import httpx
from loguru import logger
from rapidfuzz import fuzz

from config.settings import settings
from src.evidence.normalize import (
    KNOWN_CITIES,
    KNOWN_RESTAURANT_PREFIXES,
    branches_conflict,
    extract_branch_name,
    normalize_traditional,
    strip_branch_name,
)


def normalize_city(city: str) -> str:
    """统一城市写法：高德返回"北京市"，命令行与用户通常写"北京"，统一为不带"市"的形式"""
    city = (city or "").strip()
    if len(city) > 2 and city.endswith("市"):
        return city[:-1]
    return city

KNOWN_REGIONS: tuple[str, ...] = (
    "新疆", "西藏", "内蒙古", "青海", "宁夏", "甘肃", "陕西", "山西",
    "河北", "河南", "山东", "江苏", "浙江", "安徽", "福建", "江西",
    "湖北", "湖南", "广东", "广西", "海南", "四川", "贵州", "云南",
    "辽宁", "吉林", "黑龙江", "东北", "台湾", "潮汕",
)

_REGION_ALT = "|".join(KNOWN_REGIONS)
_TITLE_REGION_RE = re.compile(
    rf"(?:[—\-|｜]\s*({_REGION_ALT}))"
    rf"|(?:(?:^|\s)({_REGION_ALT})(?=[.·\s—\-]|$))"
)


def infer_city(text: str) -> str:
    """从位置文本或视频标题中推断城市名"""
    if not text:
        return ""
    for c in KNOWN_CITIES:
        if c in text:
            return c
    return ""


def infer_region(text: str, *, explicit_prefix_only: bool = False) -> str:
    """从位置文本或视频标题中推断省/自治区级地域（用于跨省探店防误落入默认兜底城市）"""
    if not text:
        return ""
    if explicit_prefix_only:
        # 仅匹配标题前导或分隔符后的地域标识（如 "—新疆马俩哈大盘鸡"、"新疆.伊犁..."），
        # 避免把北京视频标题里的菜系修饰词（如"新疆大盘鸡"）误当成所在地
        m = _TITLE_REGION_RE.search(text)
        if m:
            return m.group(1) or m.group(2) or ""
        return ""
    for r in KNOWN_REGIONS:
        if r in text:
            return r
    return ""


def _as_str(value: Any) -> str:
    """将高德返回字段安全转为字符串（过滤空数组 [] / dict / None，避免落库成 '{}'）"""
    if value is None or isinstance(value, (list, dict)):
        return ""
    return str(value).strip()


_GENERIC_POI_SUBTYPES = ("中餐厅", "火锅", "烧烤", "小吃", "快餐", "菜", "面", "甜品", "西餐", "日料", "韩", "海鲜", "自助", "火锅店", "北京菜", "鲁菜", "川菜")

_GENERIC_CATEGORY_SUFFIXES: tuple[str, ...] = tuple(
    sorted(
        {
            "牛羊肉泡馍",
            "羊肉泡馍",
            "红焖羊肉",
            "大盘鸡炒米粉",
            "北京烤鸭",
            "铜锅涮肉",
            "清真烧饼店",
            "清真小吃",
            "清真烧饼",
            "清真饭店",
            "胡辣汤",
            "大盘鸡",
            "炒米粉",
            "烤鸭店",
            "涮羊肉",
            "炸酱面",
            "牛肉面",
            "羊肉汤",
            "火锅店",
            "烧烤店",
            "烤肉店",
            "饺子馆",
            "私房菜",
            "大饭店",
            "大酒店",
            "家常菜",
            "烤鸭",
            "泡馍",
            "肉饼",
            "火锅",
            "烧烤",
            "小吃",
            "烧饼",
            "拉面",
            "面馆",
            "饭店",
            "饭庄",
            "酒楼",
            "酒家",
            "菜馆",
            "餐馆",
            "餐厅",
            "食府",
            "小馆",
            "老店",
        },
        key=len,
        reverse=True,
    )
)


def _strip_category_suffix(base_name: str) -> tuple[str, str]:
    """剥离泛化餐饮品类尾缀，返回 (品牌词干, 尾缀)；剩余词干须至少 2 字"""
    for suf in _GENERIC_CATEGORY_SUFFIXES:
        if base_name.endswith(suf) and len(base_name) - len(suf) >= 2:
            return base_name[: -len(suf)], suf
    return base_name, ""


def _is_generic_dining_type(poi_type: str) -> bool:
    if not poi_type:
        return True
    if "餐饮相关" in poi_type and not any(k in poi_type for k in _GENERIC_POI_SUBTYPES):
        return True
    return False


def _strip_known_leading_prefixes(leading: str, target_city: str = "") -> str:
    """剥离 POI 品牌前的已知地域/清真/老字号前缀，用于辨别是否为陌生异品牌后缀店"""
    rest = re.sub(r"\s+", "", normalize_traditional(leading))
    prefixes = list(KNOWN_RESTAURANT_PREFIXES)
    norm_city = normalize_city(target_city)
    if norm_city and norm_city != "未知":
        prefixes = [f"{norm_city}市", norm_city, *prefixes]
    prefixes.sort(key=len, reverse=True)
    changed = True
    while changed and rest:
        changed = False
        for p in prefixes:
            if rest.startswith(p):
                rest = rest[len(p):]
                changed = True
                break
    return rest


def _extract_location_tokens(location_hint: str, target_city: str = "") -> list[str]:
    if not location_hint:
        return []
    norm_city = normalize_city(target_city)
    stop = {"附近", "旁边", "对面", "里面", "中国", "城区", "市中心", *(KNOWN_CITIES)}
    if norm_city:
        stop.update({norm_city, f"{norm_city}市"})
    tokens: list[str] = []
    for tok in re.split(r"[\s,，。；;、()（）\-—/]+", normalize_traditional(location_hint)):
        tok = tok.strip()
        if len(tok) >= 2 and tok not in stop and tok not in tokens:
            tokens.append(tok)
    return tokens


@dataclass
class GeoResult:
    """地理编码/POI搜索结果"""

    name: str  # 标准化名称
    address: str  # 完整地址
    city: str  # 城市
    district: str  # 区县
    latitude: float  # 纬度
    longitude: float  # 经度
    source: str = ""  # 数据来源: poi / geocode / city_fallback
    confidence: float = 0.0  # 匹配置信度 (0.0 ~ 1.0)
    is_verified: bool = False  # 是否为高置信度核验通过


class AmapClient:
    """高德地图 API 客户端"""

    BASE_URL = "https://restapi.amap.com/v3"

    # 置信度阈值门禁
    CONFIDENCE_HIGH: float = 0.70  # 高置信度：采纳精确 POI 与经纬度
    CONFIDENCE_LOW: float = 0.45  # 低于此阈值坚决拒绝采纳，转入降级

    def __init__(self, api_key: str | None = None) -> None:
        self.api_key = api_key or settings.amap.api_key
        if not self.api_key:
            logger.warning("高德 API Key 未配置，地址补全将跳过")

    @staticmethod
    def calculate_confidence(
        query_name: str,
        poi_name: str,
        target_city: str = "",
        poi_city: str = "",
        poi_type: str = "",
        *,
        location_hint: str = "",
        poi_address: str = "",
        poi_district: str = "",
    ) -> float:
        """
        计算高德 POI 匹配的置信度得分 (0.0 ~ 1.0)

        维度：
          1. 去分店与简繁归一后的品牌主名相似度
          2. 品牌一致/前缀加成 vs 陌生前缀同后缀（如短名老字号误匹配）惩罚
          3. 城市强约束校验（跨城施加重罚）
          4. 餐饮细分类别与地址线索加权
        """
        if not query_name or not poi_name:
            return 0.0

        q_norm = normalize_traditional(query_name.strip())
        p_norm = normalize_traditional(poi_name.strip())
        q_base = strip_branch_name(q_norm) or q_norm
        p_base = strip_branch_name(p_norm) or p_norm

        # 1. 去分店后品牌主名基础相似度
        token_score = fuzz.token_set_ratio(q_base, p_base) / 100.0
        partial_score = fuzz.partial_ratio(q_base, p_base) / 100.0
        ratio_score = fuzz.ratio(q_base, p_base) / 100.0

        base_score = 0.45 * token_score + 0.25 * partial_score + 0.30 * ratio_score

        bonus = 0.0
        penalty = 0.0

        if branches_conflict(q_norm, p_norm):
            penalty -= 0.25

        # 2. 品牌关系、泛化品类后缀核验与短名老字号防同后缀偏匹配
        q_stem, q_suf = _strip_category_suffix(q_base)
        p_stem, p_suf = _strip_category_suffix(p_base)
        stem_mismatch = False
        if q_suf and p_suf:
            if set(q_stem).isdisjoint(set(p_stem)):
                # 仅共享泛化品类后缀（如 "唐窑羊肉泡馍" vs "西安牛羊肉泡馍"），品牌词干零重合
                penalty -= 0.45
                stem_mismatch = True
            elif (
                q_stem not in p_stem
                and p_stem not in q_stem
                and fuzz.ratio(q_stem, p_stem) < 50.0
            ):
                penalty -= 0.20

        if not stem_mismatch:
            if q_base == p_base:
                bonus += 0.20
            elif p_base.startswith(q_base) or q_base.startswith(p_base):
                bonus += 0.15
            elif p_base.endswith(q_base) and p_base != q_base:
                leading = p_base[: len(p_base) - len(q_base)]
                if not _strip_known_leading_prefixes(leading, target_city):
                    bonus += 0.15
                else:
                    # 陌生品牌前缀+相同短后缀（如 "祥顺砂锅居" 冒充 "砂锅居"）
                    penalty -= 0.25 if len(q_base) <= 4 else 0.10
            elif q_base in p_base or p_base in q_base:
                bonus += 0.08

        # 3. 城市一致性约束
        norm_target = normalize_city(target_city)
        norm_poi_city = normalize_city(poi_city)
        if norm_target and norm_target not in ("未知", ""):
            if norm_poi_city:
                if norm_target in norm_poi_city or norm_poi_city in norm_target:
                    bonus += 0.10
                else:
                    penalty -= 0.50
            else:
                penalty -= 0.10

        # 4. POI 餐饮类型加成 (05xxxx 为高德餐饮类分类代码)
        if "餐饮" in poi_type or "美食" in poi_type or poi_type.startswith("05"):
            bonus += 0.01 if _is_generic_dining_type(poi_type) else 0.05

        # 5. 地址/商圈线索命中加成
        if location_hint:
            haystack = normalize_traditional(f"{p_norm} {poi_district} {poi_address}")
            if any(tok in haystack for tok in _extract_location_tokens(location_hint, target_city)):
                bonus += 0.08

        final_score = base_score + bonus + penalty
        return round(min(1.0, max(0.0, final_score)), 3)

    @staticmethod
    def _candidate_rank_score(
        conf: float,
        query_name: str,
        poi_name: str,
        poi_type: str = "",
        rank_index: int = 0,
    ) -> float:
        """多候选排序决胜分（区分均达 1.0 上限的总店/细分类别/高德原生排序）"""
        rank_bonus = max(0.0, 0.04 - rank_index * 0.005)
        subtype_bonus = 0.0 if _is_generic_dining_type(poi_type) else 0.02
        q_branch = extract_branch_name(query_name)
        p_branch = extract_branch_name(poi_name)
        branch_bonus = 0.0
        if q_branch and p_branch and (q_branch == p_branch or q_branch in p_branch):
            branch_bonus = 0.05
        elif not q_branch and "总店" in poi_name:
            branch_bonus = 0.01
        return conf + rank_bonus + subtype_bonus + branch_bonus

    async def search_poi_candidates(
        self,
        keyword: str,
        city: str = "",
        city_limit: bool = True,
        recall_size: int = 10,
        *,
        location_hint: str = "",
    ) -> list[dict[str, Any]]:
        """召回并评分排序后的高德 POI 候选列表（含 QPS 限流单次退避重试）"""
        if not self.api_key or not keyword.strip():
            return []

        clean_keyword = keyword.strip()
        params: dict[str, str | int] = {
            "key": self.api_key,
            "keywords": clean_keyword,
            "types": "050000",  # 餐饮类 POI
            "offset": recall_size,
            "page": 1,
            "extensions": "base",
        }
        if city and city != "未知":
            params["city"] = city
            if city_limit:
                params["citylimit"] = "true"

        try:
            async with httpx.AsyncClient(timeout=10) as client:
                data: dict[str, Any] = {}
                for attempt in range(2):
                    resp = await client.get(f"{self.BASE_URL}/place/text", params=params)
                    resp.raise_for_status()
                    data = resp.json()
                    if (
                        data.get("status") != "1"
                        and "CUQPS_HAS_EXCEEDED_THE_LIMIT" in str(data.get("info") or "")
                        and attempt == 0
                    ):
                        await asyncio.sleep(0.8)
                        continue
                    break

            if data.get("status") != "1":
                logger.warning(f"高德 POI 搜索失败 [{clean_keyword}]: {data.get('info')}")
                return []

            pois = data.get("pois", [])
            if not pois:
                logger.info(f"高德 POI 未找到: {clean_keyword} in {city}")
                return []

            candidates: list[dict[str, Any]] = []
            for idx, poi in enumerate(pois):
                p_name = _as_str(poi.get("name"))
                p_city = _as_str(poi.get("cityname"))
                p_type = _as_str(poi.get("type"))
                p_addr = _as_str(poi.get("address"))
                p_district = _as_str(poi.get("adname"))

                conf = self.calculate_confidence(
                    query_name=clean_keyword,
                    poi_name=p_name,
                    target_city=city,
                    poi_city=p_city,
                    poi_type=p_type,
                    location_hint=location_hint,
                    poi_address=p_addr,
                    poi_district=p_district,
                )
                rank_score = self._candidate_rank_score(
                    conf, clean_keyword, p_name, p_type, rank_index=idx
                )
                location = _as_str(poi.get("location")) or "0,0"
                parts = location.split(",", 1)
                try:
                    lng_val = float(parts[0])
                    lat_val = float(parts[1]) if len(parts) > 1 else 0.0
                except ValueError:
                    lng_val, lat_val = 0.0, 0.0

                geo = GeoResult(
                    name=p_name or clean_keyword,
                    address=p_addr,
                    city=p_city or city,
                    district=p_district,
                    latitude=lat_val,
                    longitude=lng_val,
                    source="poi",
                    confidence=conf,
                    is_verified=conf >= self.CONFIDENCE_HIGH,
                )
                candidates.append(
                    {
                        "geo": geo,
                        "confidence": conf,
                        "rank_score": rank_score,
                        "is_generic_type": _is_generic_dining_type(p_type),
                    }
                )

            candidates.sort(key=lambda item: item["rank_score"], reverse=True)
            return candidates

        except Exception as e:
            logger.error(f"高德 API 请求异常 [{clean_keyword}]: {e}")
            return []

    async def search_poi(
        self,
        keyword: str,
        city: str = "",
        city_limit: bool = True,
        recall_size: int = 10,
        *,
        location_hint: str = "",
    ) -> GeoResult | None:
        """
        通过关键字搜索 POI，召回多条候选并按置信度与排序决胜分择优
        """
        clean_keyword = keyword.strip()
        candidates = await self.search_poi_candidates(
            keyword=clean_keyword,
            city=city,
            city_limit=city_limit,
            recall_size=recall_size,
            location_hint=location_hint,
        )
        if not candidates:
            return None

        top = candidates[0]
        best_confidence = top["confidence"]
        result: GeoResult = top["geo"]

        if best_confidence < self.CONFIDENCE_LOW:
            logger.warning(
                f"高德 POI 拒绝采纳 (置信度过低 {best_confidence:.2f} < {self.CONFIDENCE_LOW}): "
                f"{clean_keyword} (Top Candidate: {result.name})"
            )
            return None

        logger.info(
            f"高德 POI 匹配成功 (conf={result.confidence:.2f}, verified={result.is_verified}): "
            f"{clean_keyword} → {result.name} ({result.address})"
        )
        return result

    async def geocode(self, address: str, city: str = "") -> GeoResult | None:
        """
        地理编码：地址文本 → 经纬度

        Args:
            address: 地址文本
            city: 城市（可选）

        Returns:
            GeoResult 或 None
        """
        if not self.api_key or not address.strip():
            return None

        params: dict[str, str] = {
            "key": self.api_key,
            "address": address.strip(),
        }
        if city and city != "未知":
            params["city"] = city

        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.get(f"{self.BASE_URL}/geocode/geo", params=params)
                resp.raise_for_status()
                data = resp.json()

            if data.get("status") != "1":
                return None

            geocodes = data.get("geocodes")
            if not geocodes:
                return None

            geo = geocodes[0]
            location = _as_str(geo.get("location")) or "0,0"
            lng_str, lat_str = location.split(",")
            level = _as_str(geo.get("level"))

            # 城市级降级还是具体门牌
            is_city_level = level in ("市", "城市", "省", "区县")
            source = "city_fallback" if is_city_level else "geocode"

            return GeoResult(
                name="",
                address=_as_str(geo.get("formatted_address")) or address,
                city=_as_str(geo.get("city")) or city,
                district=_as_str(geo.get("district")),
                latitude=float(lat_str),
                longitude=float(lng_str),
                source=source,
                confidence=0.5 if not is_city_level else 0.3,
                is_verified=False,
            )

        except Exception as e:
            logger.error(f"高德地理编码异常 [{address}]: {e}")
            return None

    async def resolve_address(
        self,
        name: str,
        location_hint: str = "",
        city: str = "",
    ) -> GeoResult | None:
        """
        综合解析地址：优先带置信度的 POI 搜索，失败则尝试地址编码或城市中心降级

        Args:
            name: 餐厅名称
            location_hint: 从字幕中提取的地址线索
            city: 城市名

        Returns:
            GeoResult 或 None
        """
        # 从 location_hint 尝试推断城市
        if not city and location_hint:
            city = self._guess_city(location_hint)

        # 1. 优先 POI 搜索（带置信度门禁）
        result = await self.search_poi(name, city=city, location_hint=location_hint)
        if result and result.is_verified:
            return result

        # 2. 若 POI 搜索仅有中等置信度，但有详细地址线索，尝试地址编码辅助
        if location_hint:
            full_address = f"{city} {location_hint} {name}" if city else f"{location_hint} {name}"
            geo_res = await self.geocode(full_address, city=city)
            if geo_res and geo_res.source != "city_fallback":
                return geo_res

        # 3. 若 POI 具备中置信度，且无更优地理编码，采纳为未核验结果
        if result:
            return result

        # 4. 彻底未匹配时：若已知目标城市，优雅降级为城市中心坐标，绝不采纳假 POI
        if city and city != "未知":
            city_geo = await self.geocode(city, city=city)
            if city_geo:
                city_geo.name = name
                city_geo.source = "city_fallback"
                city_geo.is_verified = False
                logger.info(f"高德地址解析降级为城市中心坐标: {name} in {city}")
                return city_geo

        return None

    @staticmethod
    def _guess_city(text: str) -> str:
        """从文本中推断城市"""
        return infer_city(text)
