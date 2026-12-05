"""
端到端集成测试：
  1. 有状态内存三库全链路 E2E（Pipeline 幂等入库 → MCP 查询/对比/画像 → 餐后反馈回写与个人对齐 → trust_report）
  2. 真实 Docker 三库探针（@pytest.mark.integration，需设置 FOODMCP_RUN_INTEGRATION=1）
"""

from __future__ import annotations

import os
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from scripts.trust_report import build_report, render_report
from src.geocode.amap_client import GeoResult, branches_conflict, extract_branch_name, normalize_city, strip_branch_name
from src.mcp_server import server as mcp_server
from src.models.entities import (
    DiningOutcome,
    Dish,
    ExtractedDish,
    ExtractedRestaurant,
    ExtractionResult,
    Restaurant,
    Review,
    SubtitleSegment,
    TranscriptResult,
    UPMaster,
    VideoInfo,
)
from src.pipeline.runner import PipelineRunner


class InMemoryPostgresStore:
    """有状态的内存 PostgreSQL 模拟器，验证幂等写入、去重、跨店消歧与反馈聚合"""

    def __init__(self) -> None:
        self.restaurants: dict[str, dict] = {}
        self.dishes: dict[str, dict] = {}
        self.up_masters: dict[str, dict] = {}
        self.reviews: dict[str, dict] = {}
        self.outcomes: list[dict] = []

    async def find_up_master_by_uid(self, bilibili_uid: str) -> dict | None:
        for u in self.up_masters.values():
            if u["bilibili_uid"] == str(bilibili_uid):
                return dict(u)
        return None

    async def find_up_master_by_name(self, name: str) -> dict | None:
        for u in self.up_masters.values():
            if name.strip().lower() in u["name"].lower():
                return dict(u)
        return None

    async def upsert_up_master(self, up: UPMaster) -> str:
        existing = await self.find_up_master_by_uid(up.bilibili_uid)
        if existing:
            self.up_masters[existing["id"]]["name"] = up.name
            return existing["id"]
        self.up_masters[up.id] = {
            "id": up.id,
            "bilibili_uid": up.bilibili_uid,
            "name": up.name,
            "follower_count": up.follower_count,
            "style_tags": list(up.style_tags),
            "credibility_score": up.credibility_score,
        }
        return up.id

    async def update_up_credibility(self, up_master_id: str, score: float | None) -> None:
        if up_master_id in self.up_masters:
            self.up_masters[up_master_id]["credibility_score"] = score

    async def find_restaurant_by_name(self, name: str, city: str = "") -> dict | None:
        clean_name = name.strip()
        base = strip_branch_name(clean_name)
        target_branch = extract_branch_name(clean_name)
        norm_city = normalize_city(city)

        candidates = list(self.restaurants.values())
        if norm_city and norm_city != "未知":
            candidates = [r for r in candidates if normalize_city(r["city"]) == norm_city]
        for r in candidates:
            if r["name"] == clean_name:
                return dict(r)
        fuzzy = [
            r for r in candidates
            if base in r["name"] and not branches_conflict(clean_name, r["name"])
        ]
        if not fuzzy:
            return None
        if target_branch:
            for r in fuzzy:
                if extract_branch_name(r["name"]) == target_branch:
                    return dict(r)
        return dict(fuzzy[0])

    async def upsert_restaurant(self, restaurant: Restaurant) -> str:
        if restaurant.id in self.restaurants:
            cur = self.restaurants[restaurant.id]
            cur.update({
                "name": restaurant.name,
                "city": restaurant.city,
                "district": restaurant.district,
                "address": restaurant.address,
                "cuisine_type": restaurant.cuisine_type,
            })
        else:
            self.restaurants[restaurant.id] = restaurant.model_dump()
        return restaurant.id

    async def update_restaurant_geo(
        self, restaurant_id: str, address: str, city: str,
        district: str = "", latitude: float = 0, longitude: float = 0, geo_verified: bool = False,
    ) -> None:
        r = self.restaurants[restaurant_id]
        r.update({
            "address": address,
            "city": city,
            "district": district,
            "latitude": latitude,
            "longitude": longitude,
            "geo_verified": geo_verified,
        })

    async def upsert_dish(self, dish: Dish) -> str:
        for existing in self.dishes.values():
            if existing["restaurant_id"] == dish.restaurant_id and existing["name"] == dish.name:
                if dish.price is not None:
                    existing["price"] = dish.price
                return existing["id"]
        self.dishes[dish.id] = dish.model_dump()
        return dish.id

    async def find_dishes_by_restaurant(self, restaurant_id: str) -> list[dict]:
        return [dict(d) for d in self.dishes.values() if d["restaurant_id"] == restaurant_id]

    async def insert_review(self, review: Review) -> str:
        self.reviews[review.id] = {
            "id": review.id,
            "up_master_id": review.up_master_id,
            "dish_id": review.dish_id,
            "restaurant_id": review.restaurant_id,
            "video_bvid": review.video_bvid,
            "timestamp": review.timestamp,
            "timestamp_seconds": review.timestamp_seconds,
            "quote_verified": review.quote_verified,
            "video_published_at": review.video_published_at,
            "is_sponsored": review.is_sponsored,
            "sponsorship_signal": review.sponsorship_signal,
            "raw_text": review.raw_text,
            "sentiment": review.sentiment.value,
            "sentiment_score": review.sentiment_score,
            "created_at": datetime.now().isoformat(),
        }
        return review.id

    async def refresh_dish_sentiment(self, dish_id: str) -> float:
        scores = [r["sentiment_score"] for r in self.reviews.values() if r["dish_id"] == dish_id]
        avg = round(sum(scores) / len(scores), 2) if scores else 0.0
        self.dishes[dish_id]["avg_sentiment"] = avg
        return avg

    async def get_reviews_for_restaurant(self, restaurant_id: str) -> list[dict]:
        rows = []
        for r in self.reviews.values():
            if r["restaurant_id"] == restaurant_id:
                rows.append({
                    **r,
                    "dish_name": self.dishes[r["dish_id"]]["name"],
                    "up_name": self.up_masters[r["up_master_id"]]["name"],
                })
        return rows

    async def get_reviews_by_ids(self, review_ids: list[str]) -> list[dict]:
        rows = []
        for rid in review_ids:
            r = self.reviews.get(rid)
            if not r:
                continue
            rest = self.restaurants[r["restaurant_id"]]
            rows.append({
                **r,
                "dish_name": self.dishes[r["dish_id"]]["name"],
                "up_name": self.up_masters[r["up_master_id"]]["name"],
                "restaurant_name": rest["name"],
                "restaurant_city": rest["city"],
                "restaurant_cuisine": rest["cuisine_type"],
            })
        return rows

    async def get_reviews_by_up_master(self, up_master_id: str) -> list[dict]:
        rows = []
        for r in self.reviews.values():
            if r["up_master_id"] == up_master_id:
                rest = self.restaurants[r["restaurant_id"]]
                rows.append({
                    **r,
                    "dish_name": self.dishes[r["dish_id"]]["name"],
                    "restaurant_name": rest["name"],
                    "restaurant_city": rest["city"],
                    "restaurant_cuisine": rest["cuisine_type"],
                })
        return rows

    async def insert_dining_outcomes(self, outcomes: list[DiningOutcome]) -> None:
        for o in outcomes:
            if o.reporter_id:
                self.outcomes = [
                    row for row in self.outcomes
                    if not (row["review_id"] == o.review_id and row["reporter_id"] == o.reporter_id)
                ]
            self.outcomes.append({
                "id": o.id,
                "report_id": o.report_id,
                "review_id": o.review_id,
                "diner_verdict": o.diner_verdict.value,
                "note": o.note,
                "reporter_id": o.reporter_id,
            })

    async def get_outcomes_for_reviews(self, review_ids: list[str]) -> list[dict]:
        wanted = set(review_ids)
        return [o for o in self.outcomes if o["review_id"] in wanted]

    async def get_feedback_rows(
        self, up_master_ids: list[str] | None = None, reporter_id: str | None = None
    ) -> list[dict]:
        rows = []
        for o in self.outcomes:
            r = self.reviews[o["review_id"]]
            if up_master_ids and r["up_master_id"] not in up_master_ids:
                continue
            if reporter_id and o["reporter_id"] != reporter_id:
                continue
            rest = self.restaurants[r["restaurant_id"]]
            rows.append({
                "report_id": o["report_id"],
                "reporter_id": o["reporter_id"],
                "diner_verdict": o["diner_verdict"],
                "up_verdict": r["sentiment"],
                "up_master_id": r["up_master_id"],
                "up_name": self.up_masters[r["up_master_id"]]["name"],
                "cuisine": rest["cuisine_type"],
            })
        return rows

    async def get_shared_dish_reviews(self) -> list[dict]:
        by_dish_ups: dict[str, set[str]] = {}
        for r in self.reviews.values():
            if not r["is_sponsored"]:
                by_dish_ups.setdefault(r["dish_id"], set()).add(r["up_master_id"])
        shared_ids = {did for did, ups in by_dish_ups.items() if len(ups) >= 2}
        rows = []
        for r in self.reviews.values():
            if not r["is_sponsored"] and r["dish_id"] in shared_ids:
                rest = self.restaurants[r["restaurant_id"]]
                rows.append({
                    "dish_id": r["dish_id"],
                    "dish_name": self.dishes[r["dish_id"]]["name"],
                    "up_master_id": r["up_master_id"],
                    "up_name": self.up_masters[r["up_master_id"]]["name"],
                    "sentiment": r["sentiment"],
                    "is_sponsored": r["is_sponsored"],
                    "video_published_at": r["video_published_at"],
                    "created_at": r["created_at"],
                    "cuisine": rest["cuisine_type"],
                })
        return rows

    async def get_verification_stats(self) -> dict:
        total = len(self.reviews)
        verified = sum(1 for r in self.reviews.values() if r["quote_verified"])
        sponsored = sum(1 for r in self.reviews.values() if r["is_sponsored"])
        return {"total": total, "verified": verified, "sponsored": sponsored}

    async def list_up_master_review_counts(self) -> list[dict]:
        out = []
        for uid, u in self.up_masters.items():
            revs = [r for r in self.reviews.values() if r["up_master_id"] == uid]
            out.append({
                "id": uid,
                "name": u["name"],
                "total_reviews": len(revs),
                "sponsored_reviews": sum(1 for r in revs if r["is_sponsored"]),
            })
        return out


class InMemoryNeo4jStore:
    """有状态的内存 Neo4j 模拟器"""

    def __init__(self) -> None:
        self.ups: dict[str, dict] = {}
        self.restaurants: dict[str, dict] = {}
        self.dishes: dict[str, dict] = {}
        self.relations: dict[str, dict] = {}

    async def merge_up_master(self, up: UPMaster) -> None:
        self.ups[up.id] = {"id": up.id, "name": up.name}

    async def merge_restaurant(self, restaurant: Restaurant) -> None:
        self.restaurants[restaurant.id] = {"id": restaurant.id, "name": restaurant.name}

    async def merge_dish(self, dish: Dish, restaurant_id: str) -> None:
        self.dishes[dish.id] = {"id": dish.id, "name": dish.name, "avg_sentiment": dish.avg_sentiment}

    async def create_review_relations(self, review: Review, video_bvid: str) -> None:
        self.relations[review.id] = {
            "up_id": review.up_master_id,
            "dish_id": review.dish_id,
            "sentiment": review.sentiment.value,
            "is_sponsored": review.is_sponsored,
        }

    async def get_up_master_graph(self, up_master_id: str) -> dict:
        evals = [rel for rel in self.relations.values() if rel["up_id"] == up_master_id]
        return {"up_name": self.ups.get(up_master_id, {}).get("name", ""), "evaluations": evals}


class InMemoryVectorStore:
    """有状态的内存 Milvus 模拟器（按主键 id 执行 upsert）"""

    def __init__(self) -> None:
        self.records: dict[str, dict] = {}

    def insert(self, data: list[dict]) -> None:
        for row in data:
            self.records[row["id"]] = dict(row)

    upsert = insert


@pytest.mark.asyncio
async def test_full_pipeline_to_mcp_and_trust_report_e2e() -> None:
    """全链路 E2E：Pipeline 幂等入库（含商单/跨城/分店）→ MCP 查询与反馈 → trust_report"""
    mcp_server.feedback_rate_limiter.reset()
    pg = InMemoryPostgresStore()
    neo4j = InMemoryNeo4jStore()
    vector = InMemoryVectorStore()

    runner = PipelineRunner()
    runner.pg = pg
    runner.neo4j = neo4j
    runner.vector = vector
    runner.llm.get_embedding = AsyncMock(return_value=[0.1, 0.2])

    async def fake_resolve(name: str, location_hint: str = "", city: str = "") -> GeoResult:
        return GeoResult(
            name=name,
            address=location_hint or f"{city}示例路1号",
            city=f"{city}市" if city and not city.endswith("市") else city,
            district="西湖区" if city == "杭州" else "东城区",
            latitude=30.25 if city == "杭州" else 39.91,
            longitude=120.15 if city == "杭州" else 116.40,
            source="poi",
            confidence=0.92,
            is_verified=True,
        )

    runner.amap.resolve_address = AsyncMock(side_effect=fake_resolve)

    # 1) UP主甲：杭州探店（即使传入 --city 北京，也应推断为杭州；不含商单）
    v1 = VideoInfo(bvid="BV_E2E_1", title="杭州西湖探店", up_mid="101", up_name="老饕甲", publish_date="1700000000")
    t1 = TranscriptResult(
        video_bvid="BV_E2E_1",
        source="ai",
        segments=[
            SubtitleSegment(start=10.0, end=20.0, text="来到山居满陇（西湖店），东坡肉肥而不腻入口即化。"),
            SubtitleSegment(start=25.0, end=35.0, text="龙井虾仁一般般没有虾味。"),
        ],
    )
    e1 = ExtractionResult(restaurants=[ExtractedRestaurant(
        name="山居满陇（西湖店）",
        location="杭州西湖区满觉陇路",
        cuisine_type="杭帮菜",
        dishes=[
            ExtractedDish(name="东坡肉", verdict="推荐", original_quote="肥而不腻入口即化"),
            ExtractedDish(name="龙井虾仁", verdict="一般", original_quote="没有虾味"),
        ],
    )])

    await runner._store_extraction(v1, e1, city="北京", transcript=t1)
    # 幂等重跑同一支视频，不得产生重复评价或重复向量
    await runner._store_extraction(v1, e1, city="北京", transcript=t1)
    assert len(pg.reviews) == 2
    assert len(vector.records) == 2

    # 2) UP主乙：同店非商单推荐东坡肉（形成共识），另有一道仅商单推荐的菜
    v2 = VideoInfo(
        bvid="BV_E2E_2",
        title="杭州探店山居满陇",
        description="本期视频由某品牌赞助合作",
        up_mid="102",
        up_name="恰饭乙",
        publish_date="1700100000",
    )
    t2 = TranscriptResult(
        video_bvid="BV_E2E_2",
        source="ai",
        segments=[SubtitleSegment(start=12.0, end=18.0, text="招牌烤鸭外酥里嫩必须点。")],
    )
    e2 = ExtractionResult(restaurants=[ExtractedRestaurant(
        name="山居满陇(西湖分店)",  # 全角/分店归一化后应命中同一家西湖店
        location="杭州西湖区",
        cuisine_type="浙菜",
        dishes=[ExtractedDish(name="招牌烤鸭", verdict="推荐", original_quote="外酥里嫩必须点")],
    )])
    await runner._store_extraction(v2, e2, city="", transcript=t2)

    # 3) UP主乙的非商单视频也在西湖店推荐了东坡肉，形成 2 UP 主共识
    v3 = VideoInfo(
        bvid="BV_E2E_3",
        title="自费复盘山居满陇",
        description="纯自费探店，无商业合作",
        up_mid="102",
        up_name="恰饭乙",
        publish_date="1700200000",
    )
    t3 = TranscriptResult(
        video_bvid="BV_E2E_3",
        source="ai",
        segments=[SubtitleSegment(start=8.0, end=14.0, text="东坡肉确实肥而不腻入口即化。")],
    )
    e3 = ExtractionResult(restaurants=[ExtractedRestaurant(
        name="山居满陇（西湖店）",
        location="杭州西湖区",
        cuisine_type="苏菜",
        dishes=[ExtractedDish(name="东坡肉", verdict="推荐", original_quote="肥而不腻入口即化")],
    )])
    await runner._store_extraction(v3, e3, city="", transcript=t3)

    # 验证西湖店没有重复建店，且菜系已归一化为苏菜、城市为杭州
    assert len(pg.restaurants) == 1
    rest = next(iter(pg.restaurants.values()))
    assert rest["city"] == "杭州"
    assert rest["cuisine_type"] == "苏菜"

    # 4) 连接内存三库调用 MCP 查询与回写工具
    with patch.object(mcp_server, "pg", pg), patch.object(mcp_server, "neo4j_store", neo4j):
        detail = await mcp_server._get_restaurant_review({"restaurant_name": "山居满陇（西湖店）", "city": "杭州"})
        dishes_map = {d["dish"]: d for d in detail["dishes"]}
        assert dishes_map["东坡肉"]["evidence_level"] == "共识"
        assert dishes_map["东坡肉"]["up_count"] == 2
        assert dishes_map["招牌烤鸭"]["evidence_level"] == "仅商单"
        assert dishes_map["招牌烤鸭"]["up_count"] == 0
        assert detail["evidence_levels"]["仅商单"] == 1

        # 按菜名+餐厅回写食客反馈（含个人匿名标识），验证个人口味对齐
        fb = await mcp_server._report_dining_outcome({
            "outcome": "liked",
            "restaurant_name": "山居满陇（西湖店）",
            "dish_name": "东坡肉",
            "city": "杭州",
            "reporter_id": "diner-42",
        })
        assert fb["recorded"] == 2

        prof = await mcp_server._get_up_taste_profile({"up_name": "老饕甲", "reporter_id": "diner-42"})
        assert prof["peer_agreement"]["shared_dishes"] == 1
        assert prof["peer_agreement"]["agreement_rate"] == "100.0%"
        assert prof["personal_alignment"]["reports"] == 1
        assert prof["personal_alignment"]["agreement_rate"] == "100.0%"
        assert prof["personal_alignment"]["by_cuisine"][0]["cuisine"] == "苏菜"

    # 5) 跑可信度报告
    report = await build_report(pg)
    assert report["verifiable"] == {"reviews": 4, "verified": 4, "rate": "100.0%", "sponsored": 1}
    assert report["north_star"]["no_regret_rate"] == "100.0%"
    text = render_report(report)
    assert "商业合作/推广声明 1 条" in text
    assert "UP 主综合可信度" in text


@pytest.mark.integration
@pytest.mark.asyncio
async def test_real_three_stores_roundtrip() -> None:
    """真实 Docker 三库连通性与建表探针（需启动 docker compose 并设置 FOODMCP_RUN_INTEGRATION=1）"""
    if os.getenv("FOODMCP_RUN_INTEGRATION") != "1":
        pytest.skip("未设置 FOODMCP_RUN_INTEGRATION=1，跳过真实三库集成测试")

    from src.storage.neo4j_store import Neo4jStore
    from src.storage.pg_store import PostgresStore
    from src.storage.vector_store import VectorStore

    pg = PostgresStore()
    neo4j = Neo4jStore()
    vector = VectorStore()

    await pg.connect()
    try:
        await pg.init_tables()
        stats = await pg.get_verification_stats()
        assert "total" in stats and "verified" in stats
    finally:
        await pg.close()

    await neo4j.connect()
    try:
        await neo4j.init_constraints()
    finally:
        await neo4j.close()

    vector.connect()
    try:
        vector.init_collection()
    finally:
        vector.close()
