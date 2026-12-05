"""
Phase 2.0 测试：菜系归一化、商单识别、留一法同行一致率、存储幂等与按餐厅推断城市
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from scripts.trust_report import build_report, render_report
from src.collector.audio_downloader import _select_audio_url
from src.eval.evaluator import ExtractionEvaluator
from src.evidence.consensus import classify_dish, summarize_dishes
from src.evidence.credibility import (
    compute_up_credibility,
    leave_one_out_agreement,
    leave_one_out_for_up,
)
from src.evidence.cuisine import normalize_cuisine
from src.evidence.feedback import summarize_personal_alignment
from src.evidence.quotes import check_dish_attribution, locate_quote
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
    SubtitleSegment,
    TranscriptResult,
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

    def test_rhetorical_self_deprecating_joke_not_flagged_in_transcript(self):
        assert not detect_sponsorship(
            transcript_text="太香了，今天已经变成一期恰饭视频了，因为我觉得每道菜都好吃"
        ).is_sponsored
        assert not detect_sponsorship(
            transcript_text="夸了这么多感觉像恰饭视频，其实全程自费"
        ).is_sponsored
        # 标题或简介出现仍正常识别；字幕中非比喻自嘲的明确商单声明仍识别
        assert detect_sponsorship(title="本期是恰饭视频").is_sponsored
        assert detect_sponsorship(transcript_text="先声明今天这期确实是恰饭视频").is_sponsored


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
        # 跨省地域（如"新疆"无具体城市时）不得误回退为 --city 北京；而菜系修饰词不拦截北京兜底
        assert PipelineRunner._infer_restaurant_city("", "老饕探店 | 草原美食—新疆风味大盘鸡", "北京") == "新疆"
        assert PipelineRunner._infer_restaurant_city("新疆伊犁", "美食探店", "北京") == "伊宁" or PipelineRunner._infer_restaurant_city("新疆草原", "美食探店", "北京") == "新疆"
        assert PipelineRunner._infer_restaurant_city("", "正宗新疆大盘鸡探店", "北京") == "北京"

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

    def test_attribution_handles_asr_typo_and_shared_suffix(self):
        # 1) 原话直接点名了当前菜品，即使字幕写成了同音错字也不误杀
        asr_text = "点了一个炸肉壳，炸肉壳十块钱，酥脆香。"
        res_asr = check_dish_attribution("炸肉盒", "炸肉盒十块钱，酥脆香", asr_text, ["炸肉盒", "油馍头"])
        assert res_asr.verified and res_asr.dish_attributed is True

        # 2) 同店菜品共享后缀（焦溜肥肠 vs 腊八蒜烧肥肠）时，另一道菜不得借共享后缀"肥肠"抢占归属
        shared_text = "先尝焦溜肥肠，肥肠很焦酥，咸鲜香，特别下饭。"
        res_shared = check_dish_attribution(
            "焦溜肥肠", "肥肠很焦酥，咸鲜香", shared_text, ["焦溜肥肠", "腊八蒜烧肥肠"]
        )
        assert res_shared.verified and res_shared.dish_attributed is True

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


class TestPhase22GateAndCredibility:
    """Phase 2.2：线上归属闸门、可信度合成、Eval 别名对齐与多 UP 主 CLI"""

    def test_locate_quote_rejects_swapped_attribution_and_clears_timestamp(self):
        transcript = TranscriptResult(
            video_bvid="BV1swap",
            source="ai",
            segments=[
                SubtitleSegment(start=10.0, end=15.0, text="先吃九转大肠，外焦里嫩非常推荐。"),
                SubtitleSegment(start=35.0, end=40.0, text="再吃糟熘三白，鱼片太腥千万别点。"),
            ],
        )
        peers = ["九转大肠", "糟熘三白"]
        ok = locate_quote("外焦里嫩非常推荐", transcript, dish_name="九转大肠", peer_dish_names=peers)
        assert ok.verified is True
        assert ok.start_seconds == 10.0
        assert ok.dish_attributed is True

        swapped = locate_quote("鱼片太腥千万别点", transcript, dish_name="九转大肠", peer_dish_names=peers)
        assert swapped.verified is False
        assert swapped.start_seconds is None
        assert swapped.dish_attributed is False

    @pytest.mark.asyncio
    async def test_pipeline_store_marks_swapped_quotes_unverified(self):
        runner = PipelineRunner()
        runner.pg = MagicMock()
        runner.pg.find_up_master_by_uid = AsyncMock(return_value={"id": "up-1"})
        runner.pg.upsert_up_master = AsyncMock()
        runner.pg.find_restaurant_by_name = AsyncMock(return_value={"id": "rest-1"})
        runner.pg.upsert_restaurant = AsyncMock()
        runner.pg.update_restaurant_geo = AsyncMock()
        runner.pg.upsert_dish = AsyncMock(side_effect=["d1", "d2"])
        runner.pg.insert_review = AsyncMock()
        runner.pg.refresh_dish_sentiment = AsyncMock(return_value=0.0)
        runner.neo4j = MagicMock()
        runner.neo4j.merge_up_master = AsyncMock()
        runner.neo4j.merge_restaurant = AsyncMock()
        runner.neo4j.merge_dish = AsyncMock()
        runner.neo4j.create_review_relations = AsyncMock()
        runner.amap.resolve_address = AsyncMock(return_value=None)
        runner.llm.get_embedding = AsyncMock(return_value=[0.0])
        runner.vector = MagicMock()

        transcript = TranscriptResult(
            video_bvid="BV1swap",
            source="ai",
            segments=[
                SubtitleSegment(start=10.0, end=15.0, text="先吃九转大肠，外焦里嫩非常推荐。"),
                SubtitleSegment(start=35.0, end=40.0, text="再吃糟熘三白，鱼片太腥千万别点。"),
            ],
        )
        extraction = ExtractionResult(restaurants=[ExtractedRestaurant(
            name="示例鲁菜馆",
            location="北京",
            dishes=[
                ExtractedDish(name="九转大肠", verdict="推荐", original_quote="鱼片太腥千万别点"),
                ExtractedDish(name="糟熘三白", verdict="踩雷", original_quote="外焦里嫩非常推荐"),
            ],
        )])
        video = VideoInfo(bvid="BV1swap", title="北京探店", up_mid="100", up_name="老饕")

        verified = await runner._store_extraction(video=video, extraction=extraction, city="北京", transcript=transcript)
        assert verified == 0
        saved = [c.args[0] for c in runner.pg.insert_review.call_args_list]
        assert all(r.quote_verified is False and r.timestamp_seconds is None for r in saved)

    def test_compute_up_credibility_synthesis_thresholds_and_cuisine_matrix(self):
        # 样本不足返回 None
        insufficient = compute_up_credibility(
            [{"up_master_id": "u1", "up_verdict": "推荐", "diner_verdict": "推荐", "cuisine": "川菜"}],
            [],
            "u1",
            total_reviews=4,
            sponsored_reviews=1,
        )
        assert insufficient["score"] is None
        assert insufficient["basis"] == "insufficient"
        assert insufficient["sponsored_rate"] == 0.25

        # 食客(3条, 2/3) + 同行(3道, 3/3) -> 0.7*(2/3) + 0.3*1.0 = 0.767
        diner_rows = [
            {"up_master_id": "u1", "up_verdict": "推荐", "diner_verdict": "推荐", "cuisine": "淮扬菜"},
            {"up_master_id": "u1", "up_verdict": "推荐", "diner_verdict": "推荐", "cuisine": "江浙菜"},
            {"up_master_id": "u1", "up_verdict": "推荐", "diner_verdict": "踩雷", "cuisine": "川菜"},
        ]
        shared_rows = [
            {"dish_id": "d1", "up_master_id": "u1", "up_name": "甲", "sentiment": "推荐", "cuisine": "淮扬菜"},
            {"dish_id": "d1", "up_master_id": "u2", "up_name": "乙", "sentiment": "推荐", "cuisine": "苏菜"},
            {"dish_id": "d2", "up_master_id": "u1", "up_name": "甲", "sentiment": "推荐", "cuisine": "苏菜"},
            {"dish_id": "d2", "up_master_id": "u2", "up_name": "乙", "sentiment": "推荐", "cuisine": "苏菜"},
            {"dish_id": "d3", "up_master_id": "u1", "up_name": "甲", "sentiment": "踩雷", "cuisine": "苏菜"},
            {"dish_id": "d3", "up_master_id": "u2", "up_name": "乙", "sentiment": "踩雷", "cuisine": "苏菜"},
        ]
        mixed = compute_up_credibility(diner_rows, shared_rows, "u1", total_reviews=10, sponsored_reviews=2)
        assert mixed["basis"] == "diner_and_peer"
        assert mixed["score"] == pytest.approx(round(0.7 * (2 / 3) + 0.3 * 1.0, 3))
        assert mixed["sponsored_rate"] == 0.2
        cuisines = {c["cuisine"]: c for c in mixed["by_cuisine"]}
        assert cuisines["苏菜"]["score"] == 1.0
        assert cuisines["川菜"]["score"] is None

        # 仅同行校准 (>= 5 道)
        more_shared = list(shared_rows) + [
            {"dish_id": "d4", "up_master_id": "u1", "up_name": "甲", "sentiment": "推荐", "cuisine": "苏菜"},
            {"dish_id": "d4", "up_master_id": "u2", "up_name": "乙", "sentiment": "推荐", "cuisine": "苏菜"},
            {"dish_id": "d5", "up_master_id": "u1", "up_name": "甲", "sentiment": "推荐", "cuisine": "苏菜"},
            {"dish_id": "d5", "up_master_id": "u2", "up_name": "乙", "sentiment": "踩雷", "cuisine": "苏菜"},
        ]
        peer_only = compute_up_credibility([], more_shared, "u1")
        assert peer_only["basis"] == "peer_calibration_only"
        assert peer_only["score"] == 0.8

    @pytest.mark.asyncio
    async def test_mcp_profile_surfaces_synthesized_credibility_when_qualified(self):
        from unittest.mock import patch
        from src.mcp_server.server import _get_up_taste_profile

        mock_up = {"id": "u1", "name": "老饕甲", "bilibili_uid": "1001", "style_tags": []}
        reviews = [
            {"dish_id": f"d{i}", "dish_name": f"菜{i}", "restaurant_name": "示例苏菜馆",
             "restaurant_city": "南京", "restaurant_cuisine": "淮扬菜", "sentiment": "推荐",
             "raw_text": "不错", "video_bvid": "BV1", "created_at": "2025-05-01",
             "quote_verified": True, "timestamp_seconds": 10.0, "is_sponsored": False}
            for i in range(5)
        ]
        feedback_rows = [
            {"report_id": f"m{i}", "up_master_id": "u1", "up_name": "老饕甲", "cuisine": "淮扬菜",
             "up_verdict": "推荐", "diner_verdict": "推荐"}
            for i in range(5)
        ]
        with patch("src.mcp_server.server.pg.find_up_master_by_name", new_callable=AsyncMock, return_value=mock_up), \
             patch("src.mcp_server.server.pg.get_reviews_by_up_master", new_callable=AsyncMock, return_value=reviews), \
             patch("src.mcp_server.server.pg.get_feedback_rows", new_callable=AsyncMock, return_value=feedback_rows), \
             patch("src.mcp_server.server.pg.get_shared_dish_reviews", new_callable=AsyncMock, return_value=[]), \
             patch("src.mcp_server.server.neo4j_store.get_up_master_graph", new_callable=AsyncMock, return_value={"evaluations": []}):
            res = await _get_up_taste_profile({"up_name": "老饕甲"})

        cred = res["up_master"]["credibility"]
        assert isinstance(cred, dict)
        assert cred["score"] == 1.0
        assert cred["basis"] == "diner_feedback"
        assert cred["by_cuisine"][0]["cuisine"] == "苏菜"

    def test_evaluator_matches_asr_corrected_names_via_aliases(self):
        samples = [{
            "id": "alias_01",
            "transcript_text": "无锡肉骨肚二十九一根 甜咸香很舒服 崔灿八十八 很酥很舒服",
            "ground_truth": {"restaurants": [{"name": "二泉园老菜馆", "dishes": [
                {"name": "无锡肉骨肚", "aliases": ["无锡肉骨头"], "verdict": "推荐"},
                {"name": "崔灿", "aliases": ["脆鳝"], "verdict": "推荐"},
            ]}]},
        }]
        preds = [ExtractionResult(restaurants=[ExtractedRestaurant(
            name="二泉园老菜馆",
            dishes=[
                ExtractedDish(name="无锡肉骨头", verdict="推荐", original_quote="甜咸香很舒服"),
                ExtractedDish(name="脆鳝", verdict="推荐", original_quote="很酥很舒服"),
            ],
        )], confidence=1.0)]

        report = ExtractionEvaluator.evaluate_batch("mock", samples, preds)
        assert report.dish_f1 == 1.0
        assert report.sentiment_accuracy == 1.0

    @pytest.mark.asyncio
    async def test_pg_update_up_credibility_sql(self):
        store = PostgresStore()
        mock_cursor = AsyncMock()
        mock_conn = MagicMock()
        mock_cursor_ctx = MagicMock()
        mock_cursor_ctx.__aenter__ = AsyncMock(return_value=mock_cursor)
        mock_cursor_ctx.__aexit__ = AsyncMock(return_value=None)
        mock_conn.cursor = MagicMock(return_value=mock_cursor_ctx)
        store._conn = mock_conn

        await store.update_up_credibility("u1", 0.85)
        sql, params = mock_cursor.execute.call_args[0]
        assert "UPDATE up_masters SET credibility_score = %s WHERE id = %s" in sql
        assert params == (0.85, "u1")

    def test_run_pipeline_cli_accepts_multiple_up_mids(self):
        from unittest.mock import patch
        from click.testing import CliRunner
        from scripts.run_pipeline import main as pipeline_main

        captured = {}

        async def fake_run(
            up_mids, city, limit, skip_store, resume, max_retries, whisper_fallback=False
        ):
            captured["up_mids"] = up_mids
            captured["whisper_fallback"] = whisper_fallback

        with patch("scripts.run_pipeline._run", side_effect=fake_run):
            res = CliRunner().invoke(
                pipeline_main,
                ["--up-mid", "111", "--up-mid", "222", "--skip-store", "--whisper-fallback"],
            )
        assert res.exit_code == 0
        assert captured["up_mids"] == (111, 222)
        assert captured["whisper_fallback"] is True


class TestPhase23GuardsAndWhisperFallback:
    """Phase 2.3：餐后反馈防护、个人口味对齐与 Whisper 无字幕兜底"""

    @pytest.mark.asyncio
    async def test_feedback_guards_auth_reporter_rate_limit_and_note_truncation(self, monkeypatch):
        from unittest.mock import patch
        from src.mcp_server import server as mcp_server

        mcp_server.feedback_rate_limiter.reset()
        monkeypatch.setenv("MCP_FEEDBACK_TOKEN", "secret-token")
        monkeypatch.setenv("MCP_FEEDBACK_REQUIRE_REPORTER_ID", "true")
        monkeypatch.setenv("MCP_FEEDBACK_MAX_PER_HOUR", "1")

        bad_token = await mcp_server._report_dining_outcome({
            "outcome": "liked", "review_ids": ["rv-1"], "reporter_id": "u1", "auth_token": "wrong",
        })
        assert "鉴权失败" in bad_token["error"]

        missing_reporter = await mcp_server._report_dining_outcome({
            "outcome": "liked", "review_ids": ["rv-1"], "auth_token": "secret-token",
        })
        assert "reporter_id" in missing_reporter["error"]

        claim = {
            "id": "rv-1", "up_master_id": "up-1", "up_name": "老饕甲", "sentiment": "推荐",
            "dish_name": "红烧肉", "restaurant_name": "测试馆", "restaurant_city": "北京",
            "restaurant_cuisine": "苏菜",
        }
        with patch.object(mcp_server.pg, "get_reviews_by_ids", new_callable=AsyncMock, return_value=[claim]), \
             patch.object(mcp_server.pg, "insert_dining_outcomes", new_callable=AsyncMock) as mock_insert, \
             patch.object(mcp_server.pg, "get_feedback_rows", new_callable=AsyncMock, return_value=[]):
            first = await mcp_server._report_dining_outcome({
                "outcome": "liked",
                "review_ids": ["rv-1"],
                "reporter_id": "diner-1",
                "auth_token": "secret-token",
                "note": "好吃" * 300,
            })
            assert first["recorded"] == 1
            assert len(mock_insert.call_args.args[0][0].note) == 500

            limited = await mcp_server._report_dining_outcome({
                "outcome": "liked",
                "review_ids": ["rv-1"],
                "reporter_id": "diner-1",
                "auth_token": "secret-token",
            })
            assert "频繁" in limited["error"]

        mcp_server.feedback_rate_limiter.reset()

    def test_summarize_personal_alignment_filters_reporter(self):
        rows = [
            {"reporter_id": "me", "up_master_id": "u1", "up_name": "甲",
             "cuisine": "淮扬菜", "up_verdict": "推荐", "diner_verdict": "推荐"},
            {"reporter_id": "other", "up_master_id": "u1", "up_name": "甲",
             "cuisine": "淮扬菜", "up_verdict": "推荐", "diner_verdict": "踩雷"},
        ]
        res = summarize_personal_alignment(rows, "me", min_reports=2)
        assert len(res) == 1
        assert res[0]["reports"] == 1
        assert res[0]["agreement_rate"] == "100.0%"
        assert res[0]["by_cuisine"][0]["cuisine"] == "苏菜"

    def test_select_audio_url_picks_lowest_bandwidth(self):
        play_info = {
            "dash": {
                "audio": [
                    {"bandwidth": 320000, "baseUrl": "https://cdn/high.m4a"},
                    {"bandwidth": 64000, "baseUrl": "https://cdn/low.m4a"},
                ]
            }
        }
        assert _select_audio_url(play_info) == "https://cdn/low.m4a"
        assert _select_audio_url({"durl": [{"url": "https://cdn/fallback.mp4"}]}) == "https://cdn/fallback.mp4"

    @pytest.mark.asyncio
    async def test_pipeline_whisper_fallback_recovers_no_subtitle_video(self):
        from unittest.mock import patch

        runner = PipelineRunner()
        video = VideoInfo(bvid="BV_WHISPER", title="北京探店烤鸭", up_mid="100", up_name="老饕")
        runner.bilibili.get_up_videos = AsyncMock(return_value=[video])
        runner.video_filter.filter_videos = MagicMock(return_value=[video])
        runner.pg.get_completed_bvids = AsyncMock(return_value=set())
        runner.pg.upsert_pipeline_task = AsyncMock()
        runner.subtitle_extractor.extract = AsyncMock(
            return_value=TranscriptResult(video_bvid="BV_WHISPER", source="none", full_text="")
        )
        whisper_transcript = TranscriptResult(
            video_bvid="BV_WHISPER",
            source="whisper",
            segments=[SubtitleSegment(start=5.0, end=9.0, text="北京烤鸭外皮酥脆非常推荐")],
            full_text="北京烤鸭外皮酥脆非常推荐",
        )
        runner._transcribe_with_whisper = AsyncMock(return_value=whisper_transcript)
        runner.llm.extract_from_transcript = AsyncMock(
            return_value=ExtractionResult(restaurants=[], confidence=0.9)
        )

        with patch("asyncio.sleep", new_callable=AsyncMock):
            tasks = await runner.run(
                up_mid=100, skip_store=False, resume=True, enable_whisper_fallback=True,
            )

        assert len(tasks) == 1
        assert tasks[0].status.value == "STORED"
        assert tasks[0].transcript_source == "whisper"
        runner._transcribe_with_whisper.assert_called_once_with("BV_WHISPER")

    def test_whisper_transcriber_auto_device_download_root_and_api_provider(self, tmp_path):
        from types import SimpleNamespace
        from unittest.mock import patch
        from src.transcriber.whisper_transcriber import WhisperTranscriber

        audio_file = tmp_path / "BV_AUDIO_TEST.m4a"
        audio_file.write_bytes(b"fake-m4a")
        cache_dir = tmp_path / "transcripts"
        weights_dir = tmp_path / "weights"

        # 1) auto / cuda 在无 GPU 环境下安全降级为 cpu，并传递 download_root
        local_tr = WhisperTranscriber(
            model_name="small",
            device="cuda",
            cache_dir=cache_dir,
            provider="local",
            download_root=weights_dir,
        )
        fake_whisper = MagicMock()
        fake_whisper.load_model.return_value = MagicMock()
        with patch("torch.cuda.is_available", return_value=False), \
             patch.dict("sys.modules", {"whisper": fake_whisper}):
            assert local_tr._resolve_device() == "cpu"
            local_tr._load_model()
        fake_whisper.load_model.assert_called_once_with(
            "small", device="cpu", download_root=str(weights_dir)
        )
        assert weights_dir.exists()

        # 2) provider="api" 解析 verbose_json 分段并写入本地缓存
        api_tr = WhisperTranscriber(
            model_name="FunAudioLLM/SenseVoiceSmall",
            cache_dir=cache_dir,
            provider="api",
            api_key="test-asr-key",
            api_base_url="https://api.example.com/v1",
        )
        fake_resp = SimpleNamespace(
            text="虚构脆皮烤鸡外皮酥脆",
            segments=[SimpleNamespace(start=1.5, end=5.0, text="虚构脆皮烤鸡外皮酥脆")],
        )
        fake_client = MagicMock()
        fake_client.audio.transcriptions.create.return_value = fake_resp
        with patch("openai.OpenAI", return_value=fake_client) as mock_openai:
            tr = api_tr.transcribe(audio_file)
        assert tr.source == "asr_api"
        assert len(tr.segments) == 1
        assert tr.segments[0].start == 1.5
        assert (cache_dir / "BV_AUDIO_TEST.json").exists()
        assert mock_openai.call_args.kwargs["base_url"] == "https://api.example.com/v1"

    def test_refresh_bilibili_cookie_updates_env_in_place(self, tmp_path):
        from scripts.refresh_bilibili_cookie import update_env_credentials

        env_file = tmp_path / ".env"
        env_file.write_text(
            "# B站凭据\nBILIBILI_SESSDATA=old_sess\nBILIBILI_BILI_JCT=old_jct\nLLM_MODEL=deepseek-chat\n",
            encoding="utf-8",
        )
        update_env_credentials(
            env_file,
            {
                "BILIBILI_SESSDATA": "new_sess",
                "BILIBILI_BILI_JCT": "new_jct",
                "BILIBILI_BUVID3": "new_buvid",
            },
        )
        updated = env_file.read_text(encoding="utf-8")
        assert "# B站凭据" in updated
        assert "BILIBILI_SESSDATA=new_sess" in updated
        assert "BILIBILI_BILI_JCT=new_jct" in updated
        assert "BILIBILI_BUVID3=new_buvid" in updated
        assert "LLM_MODEL=deepseek-chat" in updated
        assert "old_sess" not in updated

    @pytest.mark.asyncio
    async def test_pipeline_batch_embeddings_single_vector_insert(self):
        runner = PipelineRunner()
        runner.pg = MagicMock()
        runner.pg.find_up_master_by_uid = AsyncMock(return_value={"id": "up-batch"})
        runner.pg.upsert_up_master = AsyncMock()
        runner.pg.find_restaurant_by_name = AsyncMock(return_value=None)
        runner.pg.upsert_restaurant = AsyncMock()
        runner.pg.update_restaurant_geo = AsyncMock()
        runner.pg.upsert_dish = AsyncMock(side_effect=["d-b1", "d-b2"])
        runner.pg.insert_review = AsyncMock()
        runner.pg.refresh_dish_sentiment = AsyncMock(return_value=0.8)

        runner.neo4j = MagicMock()
        runner.neo4j.merge_up_master = AsyncMock()
        runner.neo4j.merge_restaurant = AsyncMock()
        runner.neo4j.merge_dish = AsyncMock()
        runner.neo4j.create_review_relations = AsyncMock()
        runner.amap.resolve_address = AsyncMock(return_value=None)
        runner.llm.get_embeddings_batch = AsyncMock(return_value=[[0.1, 0.2], [0.3, 0.4]])
        runner.vector = MagicMock()

        transcript = TranscriptResult(
            video_bvid="BV_BATCH",
            source="ai",
            segments=[
                SubtitleSegment(start=3.0, end=7.0, text="琥珀烧鸡外酥里嫩"),
                SubtitleSegment(start=10.0, end=14.0, text="松子鱼酸甜可口"),
            ],
        )
        extraction = ExtractionResult(restaurants=[
            ExtractedRestaurant(
                name="星河小厨",
                location="北京海淀",
                dishes=[
                    ExtractedDish(name="琥珀烧鸡", verdict="推荐", original_quote="外酥里嫩"),
                    ExtractedDish(name="松子鱼", verdict="推荐", original_quote="酸甜可口"),
                ],
            )
        ])
        video = VideoInfo(bvid="BV_BATCH", title="北京探店", up_mid="100", up_name="虚构食客")

        verified = await runner._store_extraction(
            video=video, extraction=extraction, city="北京", transcript=transcript
        )
        assert verified == 2
        runner.llm.get_embeddings_batch.assert_called_once()
        assert len(runner.llm.get_embeddings_batch.call_args.args[0]) == 2
        runner.vector.insert.assert_called_once()
        inserted_rows = runner.vector.insert.call_args.args[0]
        assert len(inserted_rows) == 2
        assert inserted_rows[0]["embedding"] == [0.1, 0.2]
        assert inserted_rows[1]["embedding"] == [0.3, 0.4]
