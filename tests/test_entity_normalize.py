"""
实体归一化、同店菜品变体合并、餐厅前缀别名与清洗规划单元测试

测试中的餐厅、菜品（冲突用例除外）与 UP 主均为虚构。
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from scripts.cleanup_entities import plan_dish_merges, plan_restaurant_merges
from src.evidence.normalize import (
    canonical_dish_key,
    dishes_conflict,
    is_valid_restaurant_alias,
    match_dish_in_restaurant,
    normalize_traditional,
    restaurant_core_name,
    strip_restaurant_prefixes,
)
from src.models.entities import (
    ExtractedDish,
    ExtractedRestaurant,
    ExtractionResult,
    SubtitleSegment,
    TranscriptResult,
    VideoInfo,
)
from src.pipeline.runner import PipelineRunner
from src.storage.pg_store import PostgresStore


class TestDishNormalization:
    """菜品规范键、冲突护栏与同店匹配"""

    def test_canonical_dish_key_normalizes_variants_and_keeps_core_methods(self) -> None:
        assert normalize_traditional("糟熘桂魚記") == "糟溜桂鱼记"
        assert canonical_dish_key("精品砂锅白玉（小份）") == "砂锅白玉"
        assert canonical_dish_key("糟熘银鳕鱼") == canonical_dish_key("糟溜银鳕鱼")
        assert canonical_dish_key("三不粘") == canonical_dish_key("三不沾")
        assert canonical_dish_key("现烙金奖芝麻酱蜜饼") == canonical_dish_key("金牌麻酱蜜饼")
        assert canonical_dish_key("脆皮乳鸽王") == canonical_dish_key("脆皮乳鸽")
        assert canonical_dish_key("鲍汁玉笋煲") == canonical_dish_key("鲍汁玉笋")
        assert canonical_dish_key("羊肉肉饼") == canonical_dish_key("羊肉饼")
        assert canonical_dish_key("干炸小丸子") == canonical_dish_key("干炸丸子")

        # 关键切法/烹法/油脂不得被当作营销前缀剥离
        assert canonical_dish_key("冻切雪花肥羊") == "冻切雪花肥羊"
        assert canonical_dish_key("红烧狮子头") == "红烧狮子头"
        assert canonical_dish_key("羊油麻豆腐") == "羊油麻豆腐"

    def test_dishes_conflict_blocks_different_ingredients_methods_or_cuts(self) -> None:
        assert dishes_conflict("羊肉串", "鸡肉串") is True
        assert dishes_conflict("牛肉饼", "羊肉饼") is True
        assert dishes_conflict("抓炒里脊", "抓炒鲤") is True
        assert dishes_conflict("砂锅白肉", "砂锅丸子") is True
        assert dishes_conflict("猪肝", "鸭肝") is True
        assert dishes_conflict("红烧狮子头", "清炖狮子头") is True
        assert dishes_conflict("干炸丸子", "砂锅丸子") is True
        assert dishes_conflict("冻切苏尼特肥瘦", "手切苏尼特肥瘦") is True
        assert dishes_conflict("冻切苏尼特肥瘦", "苏尼特肥瘦") is True

        # ASR 同音错字或油脂差异不误判冲突
        assert dishes_conflict("羊油麻豆腐", "酱油麻豆腐") is False
        assert dishes_conflict("原爆百叶", "芫爆百叶") is False
        assert dishes_conflict("酱肘子", "降肘子") is False
        assert dishes_conflict("交流丸子", "交肉丸子") is False
        assert dishes_conflict("糟溜桂鱼", "糟溜活鳜鱼") is False

    def test_match_dish_in_restaurant_tiers_and_mutex(self) -> None:
        candidates = [
            {"id": "d-1", "name": "芫爆百叶", "review_count": 2},
            {"id": "d-2", "name": "羊肉饼", "review_count": 1},
            {"id": "d-3", "name": "冻切雪花肥瘦", "review_count": 1},
            {"id": "d-4", "name": "百叶", "review_count": 1},
            {"id": "d-5", "name": "金牌麻酱糖饼", "review_count": 1},
        ]

        # Tier 1 允许同视频内消除营销/异体字别名重复
        hit_t1, kind_t1 = match_dish_in_restaurant(
            "现烙金奖芝麻酱糖饼",
            candidates,
            exclude_ids={"d-5"},
            allow_tier1_excluded=True,
        )
        assert hit_t1 is not None and hit_t1["id"] == "d-5" and kind_t1 == "canonical"

        # Tier 2 跨视频可命中编辑距离 1 的 ASR 错字
        hit_t2, kind_t2 = match_dish_in_restaurant("原爆百叶", candidates, exclude_ids=set())
        assert hit_t2 is not None and hit_t2["id"] == "d-1" and kind_t2 == "fuzzy"

        # 同视频已占用菜品（exclude_ids）严禁跨 Tier 2 误合并
        blocked_same_video, _ = match_dish_in_restaurant("原爆百叶", candidates, exclude_ids={"d-1"})
        assert blocked_same_video is None

        # 食材冲突（牛肉饼 vs 羊肉饼）与切法冲突（雪花肥瘦 vs 冻切雪花肥瘦）不合并
        assert match_dish_in_restaurant("牛肉饼", candidates)[0] is None
        assert match_dish_in_restaurant("雪花肥瘦", candidates)[0] is None

        # 短菜名（2字）不做 Tier 2 模糊合并
        assert match_dish_in_restaurant("牛百叶", candidates)[0] is None


class TestRestaurantAliasAndLookup:
    """餐厅前缀别名双向匹配与防误合并护栏"""

    def test_prefix_stripping_and_alias_validation(self) -> None:
        assert strip_restaurant_prefixes("牛街清真星辰记（西城店）") == "星辰记"
        assert restaurant_core_name("老北京星辰居") == "星辰居"

        assert is_valid_restaurant_alias("牛街清真星辰记", "星辰记") is True
        assert is_valid_restaurant_alias("星辰记", "牛街清真星辰记") is True
        assert is_valid_restaurant_alias("星辰居烤鸭店", "星辰居") is True
        assert is_valid_restaurant_alias("星辰记（东城店）", "星辰记（西城店）") is False

        # 泛化品类名与无前缀修饰的 2 字短名必须拦截
        assert is_valid_restaurant_alias("烤鸭", "星辰烤鸭店") is False
        assert is_valid_restaurant_alias("面馆", "老北京面馆") is False
        assert is_valid_restaurant_alias("星辰", "江南星辰大酒店") is False
        assert is_valid_restaurant_alias("星辰", "北京星辰") is True

    @pytest.mark.asyncio
    async def test_pg_find_restaurant_supports_reverse_prefix_alias(self) -> None:
        store = PostgresStore()
        mock_cursor = AsyncMock()
        mock_cursor.fetchone = AsyncMock(return_value=None)
        mock_cursor.fetchall = AsyncMock(
            return_value=[{"id": "rest-xcj", "name": "星辰记", "city": "北京", "geo_verified": True}]
        )
        mock_conn = MagicMock()
        mock_cursor_ctx = MagicMock()
        mock_cursor_ctx.__aenter__ = AsyncMock(return_value=mock_cursor)
        mock_cursor_ctx.__aexit__ = AsyncMock(return_value=None)
        mock_conn.cursor = MagicMock(return_value=mock_cursor_ctx)
        store._conn = mock_conn

        found = await store.find_restaurant_by_name("牛街清真星辰记", "北京")
        assert found is not None and found["id"] == "rest-xcj"
        fuzzy_sql, fuzzy_params = mock_cursor.execute.call_args_list[2][0]
        assert "city IN (%s, %s)" in fuzzy_sql
        assert "ILIKE" in fuzzy_sql
        assert fuzzy_params[3] == "%星辰记%"


class TestPipelineAndCleanupIntegration:
    """Pipeline 实时归并 & cleanup_entities 规划逻辑"""

    @pytest.mark.asyncio
    async def test_pipeline_aligns_variant_and_deduplicates_same_video_alias(self) -> None:
        runner = PipelineRunner(pg_only=True)
        runner.pg = MagicMock()
        runner.pg.find_up_master_by_uid = AsyncMock(return_value={"id": "up-1"})
        runner.pg.upsert_up_master = AsyncMock()
        runner.pg.find_restaurant_by_name = AsyncMock(
            return_value={"id": "rest-1", "name": "星辰小馆", "geo_verified": True}
        )
        runner.pg.upsert_restaurant = AsyncMock()
        runner.pg.find_dishes_by_restaurant = AsyncMock(
            return_value=[{"id": "dish-existing", "name": "糟溜鱼片"}]
        )
        runner.pg.upsert_dish = AsyncMock(side_effect=["dish-existing", "dish-cake", "dish-cake"])
        runner.pg.insert_review = AsyncMock()
        runner.pg.refresh_dish_sentiment = AsyncMock(return_value=0.8)
        runner.amap.resolve_address = AsyncMock(return_value=None)

        transcript = TranscriptResult(
            video_bvid="BV_NORM",
            source="ai",
            segments=[
                SubtitleSegment(start=10.0, end=15.0, text="糟熘鱼片非常滑嫩爽口。"),
                SubtitleSegment(start=25.0, end=32.0, text="金牌麻酱糖饼外酥里甜特别香。"),
            ],
        )
        extraction = ExtractionResult(
            restaurants=[
                ExtractedRestaurant(
                    name="星辰小馆",
                    location="北京",
                    dishes=[
                        ExtractedDish(name="糟熘鱼片", verdict="推荐", original_quote="非常滑嫩爽口"),
                        # 同一视频内抽出两种营销前缀变体，后一条较短无核验优势应被去重跳过
                        ExtractedDish(
                            name="金牌麻酱糖饼",
                            verdict="推荐",
                            original_quote="金牌麻酱糖饼外酥里甜特别香",
                        ),
                        ExtractedDish(
                            name="现烙金奖芝麻酱糖饼",
                            verdict="推荐",
                            original_quote="特别香",
                        ),
                    ],
                )
            ]
        )
        video = VideoInfo(bvid="BV_NORM", title="北京虚构探店", up_mid="101", up_name="虚构老饕")

        verified = await runner._store_extraction(
            video=video, extraction=extraction, city="北京", transcript=transcript
        )
        assert verified == 2
        upserted_names = [call.args[0].name for call in runner.pg.upsert_dish.call_args_list]
        assert upserted_names[0] == "糟溜鱼片"
        # 只应写入 2 条有效评价（糖饼重复变体被去重）
        assert runner.pg.insert_review.call_count == 2

    def test_cleanup_plans_respect_same_video_mutex_and_city_isolation(self) -> None:
        dishes = [
            {
                "id": "d1", "name": "糟溜鱼片", "restaurant_id": "r1", "restaurant_name": "星辰楼",
                "up_count": 2, "review_count": 2, "video_bvids": ["BV1", "BV2"],
            },
            {
                "id": "d2", "name": "糟熘鱼片", "restaurant_id": "r1", "restaurant_name": "星辰楼",
                "up_count": 1, "review_count": 1, "video_bvids": ["BV3"],
            },
            {
                "id": "d3", "name": "冻切雪花肥瘦", "restaurant_id": "r1", "restaurant_name": "星辰楼",
                "up_count": 1, "review_count": 1, "video_bvids": ["BV1"],
            },
            {
                "id": "d4", "name": "雪花肥瘦", "restaurant_id": "r1", "restaurant_name": "星辰楼",
                "up_count": 1, "review_count": 1, "video_bvids": ["BV1"],
            },
            {
                "id": "d5", "name": "原爆百叶", "restaurant_id": "r1", "restaurant_name": "星辰楼",
                "up_count": 1, "review_count": 1, "video_bvids": ["BV2"],
            },
            {
                "id": "d6", "name": "芫爆百叶", "restaurant_id": "r1", "restaurant_name": "星辰楼",
                "up_count": 1, "review_count": 1, "video_bvids": ["BV3"],
            },
        ]
        dish_plans = plan_dish_merges(dishes)
        merged_pairs = {(p["keep"]["name"], tuple(d["name"] for d in p["drops"])) for p in dish_plans}
        assert ("糟溜鱼片", ("糟熘鱼片",)) in merged_pairs
        assert len(dish_plans) == 2  # d1<-d2 与 d5/d6；冻切雪花肥瘦 vs 雪花肥瘦不得合并

        rests = [
            {"id": "ra", "name": "星辰记", "city": "北京", "up_count": 3, "review_count": 10, "geo_verified": True},
            {"id": "rb", "name": "牛街清真星辰记", "city": "北京市", "up_count": 1, "review_count": 4, "geo_verified": False},
            {"id": "rc", "name": "星辰记", "city": "上海", "up_count": 1, "review_count": 5, "geo_verified": True},
        ]
        rest_plans = plan_restaurant_merges(rests)
        assert len(rest_plans) == 1
        assert rest_plans[0]["keep"]["id"] == "ra"
        assert [d["id"] for d in rest_plans[0]["drops"]] == ["rb"]
