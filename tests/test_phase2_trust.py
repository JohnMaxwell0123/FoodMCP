"""
Phase 2.0 测试：菜系归一化、商单识别、留一法同行一致率、存储幂等与按餐厅推断城市
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from scripts.trust_report import build_report, render_report
from src.eval.evaluator import ExtractionEvaluator
from src.evidence.consensus import classify_dish, summarize_dishes
from src.evidence.credibility import leave_one_out_agreement, leave_one_out_for_up
from src.evidence.cuisine import normalize_cuisine
from src.evidence.quotes import check_dish_attribution
from src.evidence.sponsorship import detect_sponsorship
from src.extractor.schema_validator import SchemaValidator
from src.geocode.amap_client import (
    GeoResult,
    branches_conflict,
    extract_branch_name,
    infer_city,
    strip_branch_name,
)
from src.models.entities import (
    ExtractedDish,
    ExtractedRestaurant,
    ExtractionResult,
    Review,
    Sentiment,
    VideoInfo,
    make_review_id,
)
from src.pipeline.runner import PipelineRunner
from src.storage.neo4j_store import Neo4jStore
from src.storage.pg_store import PostgresStore
from src.storage.vector_store import VectorStore


class TestCuisineNormalization:
    """菜系归一化与 SchemaValidator 接入"""

    def test_aliases_map_to_standard_cuisine(self):
        assert normalize_cuisine("淮扬菜") == "苏菜"
        assert normalize_cuisine("江浙菜") == "苏菜"
        assert normalize_cuisine("本帮菜") == "苏菜"
        assert normalize_cuisine("河鲜") == "海鲜"
        assert normalize_cuisine("潮汕牛肉火锅") == "火锅"
        assert normalize_cuisine("日式拉面") == "日料"
        assert normalize_cuisine("兰州拉面") == "面食"
        assert normalize_cuisine("老北京烤鸭") == "京菜"
        assert normalize_cuisine("创意菜/融合菜") == "其他"
        assert normalize_cuisine("") == "其他"
        assert normalize_cuisine(None) == "其他"

    def test_schema_validator_normalizes_non_empty_cuisine_only(self):
        validator = SchemaValidator()
        raw = '''{"restaurants": [
            {"name": "示例菜馆", "cuisine_type": "淮扬菜", "dishes": []},
            {"name": "未知菜系店", "cuisine_type": "", "dishes": []}
        ]}'''
        res = validator.validate_extraction(raw)
        assert res.restaurants[0].cuisine_type == "苏菜"
        assert res.restaurants[1].cuisine_type == ""


class TestSponsorshipDetection:
    """合作声明识别与否定词防误判"""

    def test_detects_sponsored_in_title_description_or_transcript(self):
        t = detect_sponsorship(title="【商业合作】探店北京老字号")
        assert t.is_sponsored and t.source == "title"

        d = detect_sponsorship(
            title="北京胡同探店",
            description="本期视频由XX品牌独家冠名赞助，感谢商家邀请！",
        )
        assert d.is_sponsored and d.source == "description"

        s = detect_sponsorship(
            title="日常探店",
            description="好吃不贵",
            transcript_text="今天受邀体验他们家的新菜单，先尝一下招牌菜",
        )
        assert s.is_sponsored and s.source == "transcript"

    def test_negation_markers_prevent_false_positives(self):
        assert not detect_sponsorship(title="无广纯自费探店！北京小吃合集").is_sponsored
        assert not detect_sponsorship(description="声明：非广告合作，绝非商单，自费买单").is_sponsored
        assert not detect_sponsorship(transcript_text="先说好今天不是恰饭，没有接广，全额自费").is_sponsored
        assert not detect_sponsorship(description="纯自费探店非受邀体验").is_sponsored
        assert not detect_sponsorship(transcript_text="由于大家一直支持我们，今天多点两道菜").is_sponsored


class TestConsensusWithSponsorship:
    """商单不计入共识与红黑榜，但透明披露"""

    def _row(self, dish, up, verdict, *, sponsored=False, signal="", created="2025-01-01"):
        return {
            "id": f"rv-{up}-{dish}",
            "dish_id": f"d-{dish}",
            "dish_name": dish,
            "up_master_id": f"u-{up}",
            "up_name": up,
            "sentiment": verdict,
            "raw_text": f"{up}评价{dish}",
            "video_bvid": "BV1test",
            "timestamp_seconds": 15.0,
            "quote_verified": True,
            "video_published_at": "2025-01-01",
            "created_at": created,
            "is_sponsored": sponsored,
            "sponsorship_signal": signal,
        }

    def test_sponsored_only_dish_excluded_from_rankings(self):
        summary = summarize_dishes([
            self._row("招牌烤鱼", "恰饭UP", "推荐", sponsored=True, signal="本期合作"),
        ])[0]
        assert summary["up_count"] == 0
        assert summary["evidence_level"] == "仅商单"
        assert summary["verdict_counts"] == {"推荐": 0, "一般": 0, "踩雷": 0}
        assert summary["evidence"] == []
        assert summary["sponsored_evidence"][0]["sponsorship_signal"] == "本期合作"
        assert classify_dish(summary) == "sponsored_only"

    def test_mixed_organic_and_sponsored_keeps_organic_consensus(self):
        summary = summarize_dishes([
            self._row("红烧肉", "老饕甲", "推荐"),
            self._row("红烧肉", "老饕乙", "推荐"),
            self._row("红烧肉", "恰饭UP", "推荐", sponsored=True, signal="商业合作"),
        ])[0]
        assert summary["up_count"] == 2
        assert summary["evidence_level"] == "共识"
        assert len(summary["sponsored_evidence"]) == 1
        assert classify_dish(summary) == "recommended"


class TestLeaveOneOutCredibility:
    """留一法同行一致率：严格多数、平票跳过、商单剔除、菜系归一化"""

    def test_leave_one_out_agreement_and_tie_skip(self):
        rows = [
            # d1: 甲/乙推荐、丙踩雷 -> 对甲(同行乙推vs丙踩平票跳过? 不，乙推丙踩是1:1平票!
            # Wait: 3人中甲看同行{乙,丙}是1推荐1踩雷平票；而乙看{甲,丙}也是平票；
            # 4人场景更容易验证：d1 上 甲/乙/丁 推荐，丙踩雷
            {"dish_id": "d1", "up_master_id": "u1", "up_name": "甲", "sentiment": "推荐", "cuisine": "淮扬菜"},
            {"dish_id": "d1", "up_master_id": "u2", "up_name": "乙", "sentiment": "推荐", "cuisine": "江浙菜"},
            {"dish_id": "d1", "up_master_id": "u4", "up_name": "丁", "sentiment": "推荐", "cuisine": "苏菜"},
            {"dish_id": "d1", "up_master_id": "u3", "up_name": "丙", "sentiment": "踩雷", "cuisine": "苏菜"},
            # d2: 两人平票场景（甲推荐 vs 丙踩雷）：同行各1票对1票，但这里只有2人，甲的同行是{丙}(1票踩雷，严格多数!)
            # 若要测试同行平票跳过，需3人中另两人1推荐1一般：d3 上 甲推荐、乙推荐、丙一般 -> 丙看{甲,乙}是推荐; 甲看{乙,丙}平票跳过
            {"dish_id": "d3", "up_master_id": "u1", "up_name": "甲", "sentiment": "推荐", "cuisine": "川菜"},
            {"dish_id": "d3", "up_master_id": "u2", "up_name": "乙", "sentiment": "推荐", "cuisine": "川菜"},
            {"dish_id": "d3", "up_master_id": "u3", "up_name": "丙", "sentiment": "一般", "cuisine": "川菜"},
            # 商单评价应被完全忽略
            {"dish_id": "d4", "up_master_id": "u1", "up_name": "甲", "sentiment": "推荐", "cuisine": "粤菜", "is_sponsored": True},
            {"dish_id": "d4", "up_master_id": "u2", "up_name": "乙", "sentiment": "踩雷", "cuisine": "粤菜"},
        ]
        results = {r["up"]: r for r in leave_one_out_agreement(rows, min_shared=2)}

        # 甲：d1(同行乙/丁推荐, 丙踩雷 -> 2:1 推荐, 一致), d3(同行乙推/丙一般 -> 平票跳过), d4(商单跳过)
        assert results["甲"]["shared_dishes"] == 1
        assert results["甲"]["agreed"] == 1
        assert results["甲"]["agreement_rate"] == "100.0%"
        assert results["甲"]["by_cuisine"][0]["cuisine"] == "苏菜"
        assert "仅供参考" in results["甲"]["note"]

        # 丙：d1(同行3推荐 -> 0), d3(同行甲/乙推荐 -> 0)
        assert results["丙"]["shared_dishes"] == 2
        assert results["丙"]["agreed"] == 0
        assert results["丙"]["agreement_rate"] == "0.0%"
        assert "note" not in results["丙"]

        for_u1 = leave_one_out_for_up(rows, "u1", min_shared=2)
        assert for_u1["agreement_rate"] == "100.0%"
        assert leave_one_out_for_up(rows, "u-missing")["shared_dishes"] == 0


class TestIdempotencyAndCityInference:
    """确定性 Review ID、存储幂等、跨城防误合并与按餐厅推断城市"""

    def test_make_review_id_is_deterministic_uuid(self):
        id1 = make_review_id("up-1", "dish-1", "BV1abc")
        id2 = make_review_id("up-1", "dish-1", "BV1abc")
        id3 = make_review_id("up-1", "dish-2", "BV1abc")
        assert id1 == id2
        assert len(id1) == 36
        assert id1 != id3

    @pytest.mark.asyncio
    async def test_pg_insert_review_is_idempotent_upsert(self):
        store = PostgresStore()
        mock_cursor = AsyncMock()
        mock_cursor.fetchone = AsyncMock(return_value=["fixed-id"])
        mock_conn = MagicMock()
        mock_cursor_ctx = MagicMock()
        mock_cursor_ctx.__aenter__ = AsyncMock(return_value=mock_cursor)
        mock_cursor_ctx.__aexit__ = AsyncMock(return_value=None)
        mock_conn.cursor = MagicMock(return_value=mock_cursor_ctx)
        store._conn = mock_conn

        review = Review(
            id=make_review_id("u1", "d1", "BV1"),
            up_master_id="u1",
            dish_id="d1",
            restaurant_id="r1",
            video_bvid="BV1",
            raw_text="太香了",
            sentiment=Sentiment.RECOMMENDED,
            is_sponsored=True,
            sponsorship_signal="商业合作",
        )
        rid = await store.insert_review(review)
        assert rid == review.id or rid == "fixed-id"
        sql, params = mock_cursor.execute.call_args[0]
        assert "ON CONFLICT (id) DO UPDATE" in sql
        assert "is_sponsored = EXCLUDED.is_sponsored" in sql
        assert True in params and "商业合作" in params

    @pytest.mark.asyncio
    async def test_find_restaurant_never_matches_across_cities(self):
        store = PostgresStore()
        mock_cursor = AsyncMock()
        mock_cursor.fetchone = AsyncMock(return_value=None)
        mock_conn = MagicMock()
        mock_cursor_ctx = MagicMock()
        mock_cursor_ctx.__aenter__ = AsyncMock(return_value=mock_cursor)
        mock_cursor_ctx.__aexit__ = AsyncMock(return_value=None)
        mock_conn.cursor = MagicMock(return_value=mock_cursor_ctx)
        store._conn = mock_conn

        res = await store.find_restaurant_by_name("山居满陇", "杭州")
        assert res is None
        # 三次查询均必须携带城市限制，绝不做无城市过滤的全局查询
        assert len(mock_cursor.execute.call_args_list) == 3
        for call in mock_cursor.execute.call_args_list:
            sql_text = call.args[0]
            assert "city" in sql_text

    def test_vector_store_insert_uses_upsert(self):
        vs = VectorStore(collection_name="test_col", dimension=2)
        vs._collection = MagicMock()
        vs.insert([{
            "id": "rv-1",
            "review_id": "rv-1",
            "dish_name": "红烧肉",
            "restaurant_name": "测试馆",
            "city": "北京",
            "sentiment": "推荐",
            "text": "红烧肉: 好吃",
            "embedding": [0.1, 0.2],
        }])
        assert vs._collection.upsert.called
        assert not vs._collection.insert.called

    @pytest.mark.asyncio
    async def test_neo4j_pairwise_agreement_filters_sponsored(self):
        neo = Neo4jStore()
        mock_result = MagicMock()
        mock_result.data = AsyncMock(return_value=[{"peer_name": "乙", "shared": 3, "agreement": 1.0}])
        mock_session = AsyncMock()
        mock_session.run = AsyncMock(return_value=mock_result)
        mock_session_ctx = MagicMock()
        mock_session_ctx.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session_ctx.__aexit__ = AsyncMock(return_value=None)
        neo._driver = MagicMock()
        neo._driver.session = MagicMock(return_value=mock_session_ctx)

        rows = await neo.get_up_pairwise_agreement("u1", min_shared=3)
        assert rows[0]["peer_name"] == "乙"
        cypher = mock_session.run.call_args.args[0]
        assert "is_sponsored" in cypher

    def test_infer_city_and_restaurant_priority(self):
        assert infer_city("杭州西湖区满觉陇") == "杭州"
        assert PipelineRunner._infer_restaurant_city("杭州西湖区", "北京探店", "北京") == "杭州"
        assert PipelineRunner._infer_restaurant_city("某商圈", "成都必吃榜探店", "北京") == "成都"
        assert PipelineRunner._infer_restaurant_city("某商圈", "探店vlog", "北京市") == "北京"

    @pytest.mark.asyncio
    async def test_pipeline_store_uses_inferred_city_deterministic_id_and_sponsorship(self):
        runner = PipelineRunner()
        runner.pg = MagicMock()
        runner.pg.find_up_master_by_uid = AsyncMock(return_value={"id": "up-fixed"})
        runner.pg.upsert_up_master = AsyncMock()
        runner.pg.find_restaurant_by_name = AsyncMock(return_value=None)
        runner.pg.upsert_restaurant = AsyncMock()
        runner.pg.update_restaurant_geo = AsyncMock()
        runner.pg.upsert_dish = AsyncMock(return_value="dish-fixed")
        runner.pg.insert_review = AsyncMock()
        runner.pg.refresh_dish_sentiment = AsyncMock(return_value=0.8)

        runner.neo4j = MagicMock()
        runner.neo4j.merge_up_master = AsyncMock()
        runner.neo4j.merge_restaurant = AsyncMock()
        runner.neo4j.merge_dish = AsyncMock()
        runner.neo4j.create_review_relations = AsyncMock()

        runner.amap.resolve_address = AsyncMock(return_value=GeoResult(
            name="山居满陇", address="满觉陇路1号", city="杭州市", district="西湖区",
            latitude=30.2, longitude=120.1, source="poi", confidence=0.9, is_verified=True,
        ))
        runner.llm.get_embedding = AsyncMock(return_value=[0.1, 0.2])
        runner.vector = MagicMock()

        extraction = ExtractionResult(restaurants=[
            ExtractedRestaurant(
                name="山居满陇",
                location="杭州西湖区",
                cuisine_type="杭帮菜",
                dishes=[ExtractedDish(name="宝塔肉", verdict="推荐", original_quote="肥而不腻")],
            )
        ])
        video = VideoInfo(
            bvid="BV_HZ",
            title="杭州探店山居满陇",
            description="本期视频由某品牌赞助播出",
            up_mid="100",
            up_name="特厨",
        )

        # 即使命令行传了 --city 北京，也应按餐厅位置推断为杭州，并生成确定性主键
        await runner._store_extraction(video=video, extraction=extraction, city="北京")

        assert runner.pg.find_restaurant_by_name.call_args.args == ("山居满陇", "杭州")
        assert runner.amap.resolve_address.call_args.kwargs["city"] == "杭州"
        saved_rest = runner.pg.upsert_restaurant.call_args.args[0]
        assert saved_rest.cuisine_type == "苏菜"

        saved_review = runner.pg.insert_review.call_args.args[0]
        assert saved_review.id == make_review_id("up-fixed", "dish-fixed", "BV_HZ")
        assert saved_review.is_sponsored is True
        assert "赞助" in saved_review.sponsorship_signal

        vec_row = runner.vector.insert.call_args.args[0][0]
        assert vec_row["id"] == saved_review.id
        assert vec_row["city"] == "杭州"


@pytest.mark.asyncio
async def test_trust_report_renders_peer_agreement_and_sponsored_count():
    pg = MagicMock()
    pg.get_verification_stats = AsyncMock(return_value={"total": 10, "verified": 9, "sponsored": 2})
    pg.get_feedback_rows = AsyncMock(return_value=[])
    pg.get_shared_dish_reviews = AsyncMock(return_value=[
        {"dish_id": "d1", "up_master_id": "u1", "up_name": "甲", "sentiment": "推荐", "cuisine": "淮扬菜"},
        {"dish_id": "d1", "up_master_id": "u2", "up_name": "乙", "sentiment": "推荐", "cuisine": "江浙菜"},
    ])

    report = await build_report(pg)
    assert report["verifiable"]["sponsored"] == 2
    assert report["peer_agreement"][0]["agreement_rate"] == "100.0%"

    text = render_report(report)
    assert "商业合作/推广声明 2 条" in text
    assert "UP 主留一法同行一致率" in text
    assert "苏菜: 100.0%" in text


class TestBranchDisambiguation:
    """同城同名分店消歧"""

    def test_extract_strip_and_conflict(self):
        assert extract_branch_name("四季民福(故宫店)") == "故宫店"
        assert extract_branch_name("四季民福（王府井分店）") == "王府井店"
        assert extract_branch_name("海底捞 国贸店") == "国贸店"
        assert extract_branch_name("全聚德-前门店") == "前门店"
        assert extract_branch_name("四季民福烤鸭店") == ""

        assert strip_branch_name("四季民福(故宫店)") == "四季民福"
        assert strip_branch_name("海底捞 国贸店") == "海底捞"
        assert strip_branch_name("四季民福烤鸭店") == "四季民福烤鸭店"

        assert branches_conflict("四季民福(故宫店)", "四季民福（王府井店）") is True
        assert branches_conflict("四季民福(故宫店)", "四季民福（故宫分店）") is False
        assert branches_conflict("四季民福(故宫店)", "四季民福") is False

    @pytest.mark.asyncio
    async def test_pg_find_restaurant_rejects_different_branch_merges_same_branch(self):
        store = PostgresStore()
        mock_cursor = AsyncMock()
        mock_cursor.fetchone = AsyncMock(return_value=None)
        mock_conn = MagicMock()
        mock_cursor_ctx = MagicMock()
        mock_cursor_ctx.__aenter__ = AsyncMock(return_value=mock_cursor)
        mock_cursor_ctx.__aexit__ = AsyncMock(return_value=None)
        mock_conn.cursor = MagicMock(return_value=mock_cursor_ctx)
        store._conn = mock_conn

        # 库里只有王府井店，查询故宫店不得误合并
        mock_cursor.fetchall = AsyncMock(return_value=[
            {"id": "r-wfj", "name": "四季民福（王府井店）", "city": "北京"},
        ])
        res_diff = await store.find_restaurant_by_name("四季民福(故宫店)", "北京")
        assert res_diff is None

        # 库里有故宫分店和王府井店，查询故宫店命中故宫分店
        mock_cursor.fetchall = AsyncMock(return_value=[
            {"id": "r-wfj", "name": "四季民福（王府井店）", "city": "北京"},
            {"id": "r-gg", "name": "四季民福（故宫分店）", "city": "北京"},
        ])
        res_same = await store.find_restaurant_by_name("四季民福(故宫店)", "北京")
        assert res_same is not None
        assert res_same["id"] == "r-gg"


class TestDishQuoteAttribution:
    """菜品-原话归属核验：防两道菜原话对调"""

    def test_attribution_normal_swapped_and_asr_garbled(self):
        transcript = "先吃九转大肠，外焦里嫩非常推荐。再吃糟熘三白，鱼片太腥千万别点。"
        peers = ["九转大肠", "糟熘三白"]

        ok = check_dish_attribution("九转大肠", "外焦里嫩非常推荐", transcript, peers)
        assert ok.verified and ok.dish_attributed is True

        swapped_a = check_dish_attribution("九转大肠", "鱼片太腥千万别点", transcript, peers)
        swapped_b = check_dish_attribution("糟熘三白", "外焦里嫩非常推荐", transcript, peers)
        assert swapped_a.verified and swapped_a.dish_attributed is False
        assert swapped_b.verified and swapped_b.dish_attributed is False

        garbled = check_dish_attribution("完全乱码菜名", "鱼片太腥千万别点", transcript, peers)
        assert garbled.verified and garbled.dish_attributed is None

    def test_evaluator_reports_misattributed_swapped_quotes(self):
        transcript = "先吃九转大肠，外焦里嫩非常推荐。再吃糟熘三白，鱼片太腥千万别点。"
        samples = [{
            "id": "swap_01",
            "transcript_text": transcript,
            "ground_truth": {"restaurants": [{"name": "示例鲁菜馆", "dishes": [
                {"name": "九转大肠", "verdict": "推荐"},
                {"name": "糟熘三白", "verdict": "踩雷"},
            ]}]},
        }]
        preds = [ExtractionResult(restaurants=[ExtractedRestaurant(
            name="示例鲁菜馆",
            dishes=[
                ExtractedDish(name="九转大肠", verdict="推荐", original_quote="鱼片太腥千万别点"),
                ExtractedDish(name="糟熘三白", verdict="踩雷", original_quote="外焦里嫩非常推荐"),
            ],
        )], confidence=1.0)]

        report = ExtractionEvaluator.evaluate_batch("mock", samples, preds)
        assert report.faithfulness_rate == 1.0
        assert report.sample_results[0].faithfulness.misattributed_quotes == 2
        assert report.dish_attribution_rate == 0.0
        assert "菜品-原话归属准确率" in report.to_markdown()
