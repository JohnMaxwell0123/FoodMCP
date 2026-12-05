"""
高德地图 POI 置信度与地理消歧模块测试
"""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from src.geocode.amap_client import AmapClient


class TestAmapConfidence:
    """高德 POI 匹配置信度算法测试"""

    def test_high_confidence_match(self):
        """完全匹配或分店匹配应判定为高置信度"""
        score = AmapClient.calculate_confidence(
            query_name="四季民福烤鸭店",
            poi_name="四季民福烤鸭店(故宫店)",
            target_city="北京",
            poi_city="北京市",
            poi_type="餐饮服务;中餐厅;北京菜",
        )
        assert score >= 0.85

    def test_cross_city_misalignment_penalty(self):
        """跨城误匹配应受到严厉惩罚 (如山居满陇在杭州，误搜到北京农家院)"""
        score = AmapClient.calculate_confidence(
            query_name="山居满陇",
            poi_name="北京绿岗山居农家院",
            target_city="杭州",
            poi_city="北京市",
            poi_type="餐饮服务;农家院",
        )
        # 相似度低且跨城惩罚，得分必定低于拒绝阈值 0.45
        assert score < 0.35

    def test_weak_name_similarity_rejected(self):
        """字面重合极低的误匹配应低于门禁阈值"""
        score = AmapClient.calculate_confidence(
            query_name="大祥哥海鲜排档",
            poi_name="祥哥烧烤小吃",
            target_city="上海",
            poi_city="上海市",
            poi_type="餐饮服务",
        )
        assert score < 0.70

    def test_city_bonus_and_penalty(self):
        """同城加成与跨城扣分机制生效"""
        score_same_city = AmapClient.calculate_confidence(
            query_name="陈光记烧鹅",
            poi_name="陈光记烧鹅饭店",
            target_city="广州",
            poi_city="广州市",
        )
        score_diff_city = AmapClient.calculate_confidence(
            query_name="陈光记烧鹅",
            poi_name="陈光记烧鹅饭店",
            target_city="广州",
            poi_city="沈阳市",
        )
        assert score_same_city > score_diff_city + 0.4


class TestAmapSearchFlow:
    """测试带有 Mock 的高德多候选与降级流程"""

    @pytest.mark.asyncio
    async def test_search_poi_filters_low_confidence(self):
        """低置信度候选应被拒绝，返回 None"""
        client = AmapClient(api_key="mock_key")

        mock_resp = {
            "status": "1",
            "pois": [
                {
                    "name": "北京绿岗山居农家院",
                    "cityname": "北京市",
                    "type": "餐饮服务",
                    "address": "黄松峪乡",
                    "location": "117.123,40.123",
                }
            ],
        }

        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_response = MagicMock()
            mock_response.raise_for_status = MagicMock()
            mock_response.json = MagicMock(return_value=mock_resp)
            mock_get.return_value = mock_response

            # 目标城市是杭州，但返回北京农家院
            res = await client.search_poi(keyword="山居满陇", city="杭州")
            assert res is None

    @pytest.mark.asyncio
    async def test_search_poi_accepts_high_confidence(self):
        """高置信度候选应被采纳并标记 verified"""
        client = AmapClient(api_key="mock_key")

        mock_resp = {
            "status": "1",
            "pois": [
                {
                    "name": "四季民福烤鸭店(故宫店)",
                    "cityname": "北京市",
                    "adname": "东城区",
                    "type": "餐饮服务;北京菜",
                    "address": "南池子大街11号",
                    "location": "116.403,39.915",
                }
            ],
        }

        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_response = MagicMock()
            mock_response.raise_for_status = MagicMock()
            mock_response.json = MagicMock(return_value=mock_resp)
            mock_get.return_value = mock_response

            res = await client.search_poi(keyword="四季民福烤鸭店", city="北京")
            assert res is not None
            assert res.name == "四季民福烤鸭店(故宫店)"
            assert res.is_verified is True
            assert res.confidence >= 0.70

    @pytest.mark.asyncio
    async def test_short_old_brand_prefers_canonical_over_stranger_prefix_and_generic_type(self):
        """短名老字号不被陌生前缀同后缀顶替，且细分类别总店优于泛化餐饮场所"""
        client = AmapClient(api_key="mock_key")

        # 1) 陌生前缀同后缀（王记老陶居）必须低于老字号本身（老陶居(中心店)）
        mock_resp_brand = {
            "status": "1",
            "pois": [
                {
                    "name": "老陶居(中心店)",
                    "cityname": "北京市",
                    "adname": "西城区",
                    "type": "餐饮服务;中餐厅;北京菜",
                    "address": "中心大街60号",
                    "location": "116.373,39.923",
                },
                {
                    "name": "王记老陶居",
                    "cityname": "北京市",
                    "adname": "东城区",
                    "type": "餐饮服务;中餐厅;中餐厅",
                    "address": "南城路20号",
                    "location": "116.388,39.870",
                },
            ],
        }
        # 2) 泛化餐饮场所 vs 具体菜系门店：均达 1.0 上限时细分类别/原生排序领先
        mock_resp_subtype = {
            "status": "1",
            "pois": [
                {
                    "name": "星月楼(东街总店)",
                    "cityname": "北京市",
                    "adname": "东城区",
                    "type": "餐饮服务;中餐厅;山东菜(鲁菜)",
                    "address": "东街5号",
                    "location": "116.434,39.941",
                },
                {
                    "name": "星月楼(郊区店)",
                    "cityname": "北京市",
                    "adname": "通州区",
                    "type": "餐饮服务;餐饮相关场所;餐饮相关",
                    "address": "郊区大街25号",
                    "location": "116.685,39.913",
                },
            ],
        }

        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            r1 = MagicMock()
            r1.raise_for_status = MagicMock()
            r1.json = MagicMock(return_value=mock_resp_brand)
            r2 = MagicMock()
            r2.raise_for_status = MagicMock()
            r2.json = MagicMock(return_value=mock_resp_subtype)
            mock_get.side_effect = [r1, r2]

            res1 = await client.search_poi(keyword="老陶居", city="北京")
            res2 = await client.search_poi(keyword="星月楼", city="北京")

        assert res1 is not None and res1.name == "老陶居(中心店)"
        assert res2 is not None and res2.name == "星月楼(东街总店)"

    def test_generic_category_suffix_brand_mismatch_rejected(self):
        """仅共享泛化品类名但核心品牌零重合时应受到重罚并拒绝"""
        score = AmapClient.calculate_confidence(
            query_name="星辰羊肉泡馍",
            poi_name="江南牛羊肉泡馍(远郊店)",
            target_city="北京",
            poi_city="北京市",
            poi_type="餐饮服务;中餐厅;中餐厅",
        )
        assert score < AmapClient.CONFIDENCE_LOW

    @pytest.mark.asyncio
    async def test_amap_empty_list_fields_sanitized_and_location_hint_boosts(self):
        """高德返回空数组 [] 的字段不得序列化成 '{}'；location_hint 命中地址应加分"""
        client = AmapClient(api_key="mock_key")
        mock_resp = {
            "status": "1",
            "pois": [
                {
                    "name": "清真星辰居(西城店)",
                    "cityname": "北京市",
                    "adname": [],
                    "type": "餐饮服务;中餐厅;火锅店",
                    "address": [],
                    "location": "116.367,39.932",
                }
            ],
        }
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            resp.json = MagicMock(return_value=mock_resp)
            mock_get.return_value = resp

            res = await client.search_poi(keyword="星辰居", city="北京", location_hint="西城")

        assert res is not None
        assert res.district == ""
        assert res.address == ""
        assert res.is_verified is True

        base = AmapClient.calculate_confidence("星辰居", "清真星辰居(西城店)", "北京", "北京市")
        boosted = AmapClient.calculate_confidence(
            "星辰居",
            "清真星辰居(西城店)",
            "北京",
            "北京市",
            location_hint="平安西街",
            poi_address="平安西街14号",
        )
        assert boosted >= base
