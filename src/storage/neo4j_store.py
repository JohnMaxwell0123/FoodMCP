"""
Neo4j 图数据库存储

维护实体关系网络:
  - (UP主)-[:探访]->(餐厅)
  - (餐厅)-[:提供]->(菜品)
  - (UP主)-[:评价]->(菜品)
  - (餐厅)-[:位于]->(城市)
"""

from __future__ import annotations

from loguru import logger
from neo4j import AsyncGraphDatabase, AsyncDriver

from config.settings import settings
from src.models.entities import Dish, Restaurant, Review, UPMaster


class Neo4jStore:
    """Neo4j 图数据库管理"""

    def __init__(self) -> None:
        self._driver: AsyncDriver | None = None

    async def connect(self) -> None:
        self._driver = AsyncGraphDatabase.driver(
            settings.neo4j.uri,
            auth=(settings.neo4j.user, settings.neo4j.password),
        )
        async with self._driver.session() as session:
            await session.run("RETURN 1")
        logger.info("Neo4j 连接已建立")

    async def close(self) -> None:
        if self._driver:
            await self._driver.close()

    async def init_constraints(self) -> None:
        constraints = [
            "CREATE CONSTRAINT IF NOT EXISTS FOR (r:Restaurant) REQUIRE r.id IS UNIQUE",
            "CREATE CONSTRAINT IF NOT EXISTS FOR (d:Dish) REQUIRE d.id IS UNIQUE",
            "CREATE CONSTRAINT IF NOT EXISTS FOR (u:UPMaster) REQUIRE u.id IS UNIQUE",
            "CREATE CONSTRAINT IF NOT EXISTS FOR (c:City) REQUIRE c.name IS UNIQUE",
        ]
        async with self._driver.session() as session:
            for c in constraints:
                await session.run(c)
        logger.info("Neo4j 约束初始化完成")

    async def merge_restaurant(self, restaurant: Restaurant) -> None:
        query = """
            MERGE (r:Restaurant {id: $id})
            SET r.name=$name, r.city=$city, r.district=$district,
                r.address=$address, r.cuisine_type=$cuisine_type,
                r.price_range=$price_range, r.tags=$tags,
                r.geo_verified=$geo_verified
            WITH r
            MERGE (c:City {name: $city})
            MERGE (r)-[:位于]->(c)
        """
        async with self._driver.session() as session:
            await session.run(query, id=restaurant.id, name=restaurant.name,
                city=restaurant.city, district=restaurant.district,
                address=restaurant.address, cuisine_type=restaurant.cuisine_type,
                price_range=restaurant.price_range, tags=restaurant.tags,
                geo_verified=restaurant.geo_verified)

    async def merge_dish(self, dish: Dish, restaurant_id: str) -> None:
        query = """
            MERGE (d:Dish {id: $id})
            SET d.name=$name, d.category=$category, d.price=$price,
                d.avg_sentiment=$avg_sentiment
            WITH d
            MATCH (r:Restaurant {id: $restaurant_id})
            MERGE (r)-[:提供]->(d)
        """
        async with self._driver.session() as session:
            await session.run(query, id=dish.id, name=dish.name,
                category=dish.category, price=dish.price,
                avg_sentiment=dish.avg_sentiment, restaurant_id=restaurant_id)

    async def merge_up_master(self, up: UPMaster) -> None:
        # 粉丝数与风格标签只在创建时写入，避免管线用默认值反复覆盖
        query = """
            MERGE (u:UPMaster {id: $id})
            ON CREATE SET u.follower_count=$follower_count, u.style_tags=$style_tags
            SET u.bilibili_uid=$bilibili_uid, u.name=$name
        """
        async with self._driver.session() as session:
            await session.run(query, id=up.id, bilibili_uid=up.bilibili_uid,
                name=up.name, follower_count=up.follower_count,
                style_tags=up.style_tags)

    async def create_review_relations(self, review: Review, video_bvid: str) -> None:
        query = """
            MATCH (u:UPMaster {id: $up_id})
            MATCH (r:Restaurant {id: $rest_id})
            MATCH (d:Dish {id: $dish_id})
            MERGE (u)-[:探访 {video_bvid: $bvid}]->(r)
            MERGE (u)-[rev:评价 {review_id: $rev_id}]->(d)
            SET rev.sentiment=$sentiment, rev.raw_text=$raw_text,
                rev.sentiment_score=$score, rev.video_bvid=$bvid,
                rev.is_sponsored=$is_sponsored, rev.sponsorship_signal=$sponsorship_signal
        """
        async with self._driver.session() as session:
            await session.run(query, up_id=review.up_master_id,
                rest_id=review.restaurant_id, dish_id=review.dish_id,
                rev_id=review.id, bvid=video_bvid,
                sentiment=review.sentiment.value, raw_text=review.raw_text,
                score=review.sentiment_score,
                is_sponsored=review.is_sponsored,
                sponsorship_signal=review.sponsorship_signal)

    async def find_highly_recommended(self, city: str, min_ups: int = 2, limit: int = 10) -> list[dict]:
        query = """
            MATCH (u:UPMaster)-[rev:评价]->(d:Dish)<-[:提供]-(r:Restaurant)
            WHERE r.city=$city AND rev.sentiment='推荐'
            WITH r, COUNT(DISTINCT u) AS cnt, COLLECT(DISTINCT u.name) AS ups
            WHERE cnt >= $min_ups
            RETURN r.name AS name, r.cuisine_type AS cuisine, cnt, ups
            ORDER BY cnt DESC LIMIT $limit
        """
        async with self._driver.session() as session:
            result = await session.run(query, city=city, min_ups=min_ups, limit=limit)
            return await result.data()

    async def get_restaurant_graph(self, restaurant_id: str) -> dict:
        query = """
            MATCH (r:Restaurant {id: $rid})-[:提供]->(d:Dish)
            OPTIONAL MATCH (u:UPMaster)-[rev:评价]->(d)
            RETURN r.name AS rest, d.name AS dish, d.avg_sentiment AS score,
                   u.name AS up_name, rev.sentiment AS verdict, rev.raw_text AS quote
            ORDER BY d.name
        """
        async with self._driver.session() as session:
            result = await session.run(query, rid=restaurant_id)
            records = await result.data()
        dishes: dict[str, dict] = {}
        for rec in records:
            dn = rec["dish"]
            if dn not in dishes:
                dishes[dn] = {"name": dn, "avg_sentiment": rec["score"], "reviews": []}
            if rec.get("up_name"):
                dishes[dn]["reviews"].append({"up": rec["up_name"], "verdict": rec["verdict"], "quote": rec["quote"]})
        return {"restaurant": records[0]["rest"] if records else "", "dishes": list(dishes.values())}

    async def get_up_master_graph(self, up_master_id: str) -> dict:
        """从图数据库获取 UP主的探店关系与菜品评价图谱"""
        query = """
            MATCH (u:UPMaster {id: $uid})-[rev:评价]->(d:Dish)<-[:提供]-(r:Restaurant)
            RETURN u.name AS up_name, r.name AS restaurant, r.city AS city,
                   r.cuisine_type AS cuisine, d.name AS dish,
                   rev.sentiment AS verdict, rev.raw_text AS quote
            ORDER BY r.name, d.name
        """
        async with self._driver.session() as session:
            result = await session.run(query, uid=up_master_id)
            records = await result.data()
        return {
            "up_name": records[0]["up_name"] if records else "",
            "evaluations": records,
        }

    async def get_up_pairwise_agreement(
        self, up_master_id: str, min_shared: int = 3
    ) -> list[dict]:
        """查询指定 UP 主与其他 UP 主的两两共同评价菜品数与一致率（剔除商单）"""
        query = """
            MATCH (a:UPMaster {id: $uid})-[ra:评价]->(d:Dish)<-[rb:评价]-(b:UPMaster)
            WHERE a.id <> b.id
              AND COALESCE(ra.is_sponsored, false) = false
              AND COALESCE(rb.is_sponsored, false) = false
            WITH b, count(DISTINCT d) AS shared,
                 sum(CASE WHEN ra.sentiment = rb.sentiment THEN 1 ELSE 0 END) AS agreed
            WHERE shared >= $min_shared
            RETURN b.id AS peer_id, b.name AS peer_name, shared,
                   toFloat(agreed) / shared AS agreement
            ORDER BY agreement DESC, shared DESC
        """
        async with self._driver.session() as session:
            result = await session.run(query, uid=up_master_id, min_shared=min_shared)
            return await result.data()
