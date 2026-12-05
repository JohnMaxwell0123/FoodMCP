"""
PostgreSQL 存储

负责存储结构化元数据：餐厅、菜品、UP主、评价等核心实体。
提供基础 CRUD 操作和查询接口。
"""

from __future__ import annotations

import json
from typing import Any

from loguru import logger
from psycopg import AsyncConnection
from psycopg.rows import dict_row
from rapidfuzz import fuzz

from config.settings import settings
from src.evidence.normalize import (
    is_valid_restaurant_alias,
    normalize_traditional,
    restaurant_core_name,
)
from src.geocode.amap_client import (
    branches_conflict,
    extract_branch_name,
    normalize_city,
    strip_branch_name,
)
from src.models.entities import (
    DiningOutcome, Dish, PipelineTask, Restaurant, Review, TaskStatus, UPMaster,
    make_review_id,
)

# 数据库初始化 DDL
INIT_SQL = """
-- 餐厅表
CREATE TABLE IF NOT EXISTS restaurants (
    id VARCHAR(36) PRIMARY KEY,
    name VARCHAR(255) NOT NULL,
    city VARCHAR(100) NOT NULL,
    district VARCHAR(100) DEFAULT '',
    address TEXT DEFAULT '',
    cuisine_type VARCHAR(100) DEFAULT '其他',
    price_range VARCHAR(50) DEFAULT '',
    tags JSONB DEFAULT '[]',
    latitude DOUBLE PRECISION,
    longitude DOUBLE PRECISION,
    geo_verified BOOLEAN DEFAULT FALSE,
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW()
);

-- 菜品表
CREATE TABLE IF NOT EXISTS dishes (
    id VARCHAR(36) PRIMARY KEY,
    name VARCHAR(255) NOT NULL,
    category VARCHAR(100) DEFAULT '',
    price DOUBLE PRECISION,
    restaurant_id VARCHAR(36) REFERENCES restaurants(id),
    avg_sentiment DOUBLE PRECISION DEFAULT 0.0,
    created_at TIMESTAMP DEFAULT NOW(),
    CONSTRAINT uq_dishes_restaurant_name UNIQUE (restaurant_id, name)
);

-- UP主表
CREATE TABLE IF NOT EXISTS up_masters (
    id VARCHAR(36) PRIMARY KEY,
    bilibili_uid VARCHAR(50) UNIQUE NOT NULL,
    name VARCHAR(255) NOT NULL,
    follower_count INTEGER DEFAULT 0,
    style_tags JSONB DEFAULT '[]',
    credibility_score DOUBLE PRECISION,
    created_at TIMESTAMP DEFAULT NOW()
);

-- 评价表
CREATE TABLE IF NOT EXISTS reviews (
    id VARCHAR(36) PRIMARY KEY,
    up_master_id VARCHAR(36) REFERENCES up_masters(id),
    dish_id VARCHAR(36) REFERENCES dishes(id),
    restaurant_id VARCHAR(36) REFERENCES restaurants(id),
    video_bvid VARCHAR(50) NOT NULL,
    timestamp VARCHAR(50) DEFAULT '',
    timestamp_seconds DOUBLE PRECISION,
    quote_verified BOOLEAN DEFAULT FALSE,
    video_published_at VARCHAR(20) DEFAULT '',
    is_sponsored BOOLEAN DEFAULT FALSE,
    sponsorship_signal TEXT DEFAULT '',
    raw_text TEXT NOT NULL,
    sentiment VARCHAR(20) NOT NULL,
    sentiment_score DOUBLE PRECISION DEFAULT 0.0,
    aspects JSONB DEFAULT '{}',
    created_at TIMESTAMP DEFAULT NOW()
);

-- Pipeline 任务状态追踪表
CREATE TABLE IF NOT EXISTS pipeline_tasks (
    bvid VARCHAR(50) PRIMARY KEY,
    up_mid BIGINT NOT NULL,
    title TEXT NOT NULL,
    status VARCHAR(30) NOT NULL DEFAULT 'PENDING',
    stage VARCHAR(30) DEFAULT '',
    retry_count INTEGER DEFAULT 0,
    error_message TEXT DEFAULT '',
    transcript_source VARCHAR(20) DEFAULT '',
    restaurant_count INTEGER DEFAULT 0,
    dish_count INTEGER DEFAULT 0,
    verified_quote_count INTEGER DEFAULT 0,
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW()
);

-- 餐后反馈：食客对某条 UP 主说法的验证（由 Agent 代收）
CREATE TABLE IF NOT EXISTS dining_outcomes (
    id VARCHAR(36) PRIMARY KEY,
    report_id VARCHAR(36) NOT NULL,
    review_id VARCHAR(36) REFERENCES reviews(id),
    diner_verdict VARCHAR(20) NOT NULL,
    note TEXT DEFAULT '',
    reporter_id VARCHAR(100) DEFAULT '',
    reported_at TIMESTAMP DEFAULT NOW()
);

-- 索引
CREATE INDEX IF NOT EXISTS idx_restaurants_city ON restaurants(city);
CREATE INDEX IF NOT EXISTS idx_restaurants_name ON restaurants(name);
CREATE INDEX IF NOT EXISTS idx_dishes_restaurant ON dishes(restaurant_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_dishes_restaurant_name ON dishes(restaurant_id, name);
CREATE INDEX IF NOT EXISTS idx_reviews_restaurant ON reviews(restaurant_id);
CREATE INDEX IF NOT EXISTS idx_reviews_dish ON reviews(dish_id);
CREATE INDEX IF NOT EXISTS idx_reviews_up_master ON reviews(up_master_id);
CREATE INDEX IF NOT EXISTS idx_reviews_sentiment ON reviews(sentiment);
CREATE INDEX IF NOT EXISTS idx_pipeline_tasks_up_mid ON pipeline_tasks(up_mid);
CREATE INDEX IF NOT EXISTS idx_pipeline_tasks_status ON pipeline_tasks(status);
CREATE INDEX IF NOT EXISTS idx_dining_outcomes_review ON dining_outcomes(review_id);
-- 同一匿名反馈者对同一条评价只保留最新一次反馈
CREATE UNIQUE INDEX IF NOT EXISTS uq_dining_outcomes_reporter
    ON dining_outcomes(review_id, reporter_id) WHERE reporter_id <> '';
"""


class PostgresStore:
    """PostgreSQL 存储管理"""

    def __init__(self) -> None:
        self._conn: AsyncConnection | None = None

    @property
    def _dsn(self) -> str:
        return (
            f"host={settings.postgres.host} "
            f"port={settings.postgres.port} "
            f"dbname={settings.postgres.db} "
            f"user={settings.postgres.user} "
            f"password={settings.postgres.password}"
        )

    async def connect(self) -> None:
        """建立数据库连接"""
        try:
            self._conn = await AsyncConnection.connect(self._dsn)
            await self._conn.set_autocommit(True)
            logger.info("PostgreSQL 连接已建立")
        except Exception as e:
            logger.error(f"PostgreSQL 连接失败: {e}")
            raise

    async def close(self) -> None:
        """关闭连接"""
        if self._conn:
            try:
                await self._conn.close()
            except Exception:
                pass
            logger.info("PostgreSQL 连接已关闭")

    async def init_tables(self) -> None:
        """初始化数据表"""
        async with self._conn.cursor() as cur:
            await cur.execute(INIT_SQL)
            # 兼容已有库的增量 DDL 迁移
            await cur.execute(
                "ALTER TABLE restaurants ADD COLUMN IF NOT EXISTS geo_verified BOOLEAN DEFAULT FALSE;"
            )
            await cur.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_dishes_restaurant_name ON dishes(restaurant_id, name);"
            )
            await cur.execute(
                """
                CREATE TABLE IF NOT EXISTS pipeline_tasks (
                    bvid VARCHAR(50) PRIMARY KEY,
                    up_mid BIGINT NOT NULL,
                    title TEXT NOT NULL,
                    status VARCHAR(30) NOT NULL DEFAULT 'PENDING',
                    stage VARCHAR(30) DEFAULT '',
                    retry_count INTEGER DEFAULT 0,
                    error_message TEXT DEFAULT '',
                    transcript_source VARCHAR(20) DEFAULT '',
                    restaurant_count INTEGER DEFAULT 0,
                    dish_count INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT NOW(),
                    updated_at TIMESTAMP DEFAULT NOW()
                );
                CREATE INDEX IF NOT EXISTS idx_pipeline_tasks_up_mid ON pipeline_tasks(up_mid);
                CREATE INDEX IF NOT EXISTS idx_pipeline_tasks_status ON pipeline_tasks(status);
                """
            )
            # 证据字段：原话核验结果、视频内时间点、视频发布日期
            await cur.execute(
                """
                ALTER TABLE reviews ADD COLUMN IF NOT EXISTS timestamp_seconds DOUBLE PRECISION;
                ALTER TABLE reviews ADD COLUMN IF NOT EXISTS quote_verified BOOLEAN DEFAULT FALSE;
                ALTER TABLE reviews
                    ADD COLUMN IF NOT EXISTS video_published_at VARCHAR(20) DEFAULT '';
                ALTER TABLE reviews
                    ADD COLUMN IF NOT EXISTS is_sponsored BOOLEAN DEFAULT FALSE;
                ALTER TABLE reviews
                    ADD COLUMN IF NOT EXISTS sponsorship_signal TEXT DEFAULT '';
                ALTER TABLE pipeline_tasks
                    ADD COLUMN IF NOT EXISTS verified_quote_count INTEGER DEFAULT 0;
                """
            )
        logger.info("PostgreSQL 数据表初始化完成")

    # =========================================================
    # 餐厅 CRUD
    # =========================================================

    async def upsert_restaurant(self, restaurant: Restaurant) -> str:
        """插入或更新餐厅"""
        sql = """
            INSERT INTO restaurants (id, name, city, district, address, cuisine_type,
                                     price_range, tags, latitude, longitude, geo_verified)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s)
            ON CONFLICT (id) DO UPDATE SET
                name = EXCLUDED.name,
                city = EXCLUDED.city,
                district = EXCLUDED.district,
                address = EXCLUDED.address,
                cuisine_type = EXCLUDED.cuisine_type,
                price_range = EXCLUDED.price_range,
                tags = EXCLUDED.tags,
                latitude = COALESCE(EXCLUDED.latitude, restaurants.latitude),
                longitude = COALESCE(EXCLUDED.longitude, restaurants.longitude),
                geo_verified = EXCLUDED.geo_verified OR restaurants.geo_verified,
                updated_at = NOW()
            RETURNING id
        """
        async with self._conn.cursor() as cur:
            await cur.execute(
                sql,
                (
                    restaurant.id, restaurant.name, restaurant.city,
                    restaurant.district, restaurant.address, restaurant.cuisine_type,
                    restaurant.price_range,
                    json.dumps(restaurant.tags, ensure_ascii=False),
                    restaurant.latitude, restaurant.longitude,
                    restaurant.geo_verified,
                ),
            )
            row = await cur.fetchone()
        return row[0]

    async def update_restaurant_geo(
        self,
        restaurant_id: str,
        address: str,
        city: str,
        district: str = "",
        latitude: float = 0,
        longitude: float = 0,
        geo_verified: bool = False,
        *,
        force: bool = False,
    ) -> None:
        """更新餐厅的地理信息（不允许未核验的低置信度结果覆盖已核验记录，显式 force 时允许高置信重核验覆盖）"""
        sql = """
            UPDATE restaurants
            SET address = %s, city = %s, district = %s,
                latitude = %s, longitude = %s, geo_verified = %s, updated_at = NOW()
            WHERE id = %s AND (NOT COALESCE(geo_verified, FALSE) OR %s)
        """
        allow_override = True if force else geo_verified
        async with self._conn.cursor() as cur:
            await cur.execute(
                sql,
                (
                    address, city, district, latitude, longitude,
                    geo_verified, restaurant_id, allow_override,
                ),
            )

    async def find_restaurant_by_name(self, name: str, city: str = "") -> dict | None:
        """按名称查找餐厅（已知城市时严格同城消歧，支持前缀别名双向匹配且不合并冲突分店）"""
        clean_name = name.strip()
        base_name = strip_branch_name(clean_name) or clean_name
        core_name = restaurant_core_name(clean_name) or base_name
        target_branch = extract_branch_name(clean_name)
        norm_city = normalize_city(city)

        def _pick_non_conflicting(rows: Any) -> dict | None:
            if not isinstance(rows, (list, tuple)):
                return None
            candidates = [
                r for r in rows
                if isinstance(r, dict)
                and not branches_conflict(clean_name, str(r.get("name", "")))
                and is_valid_restaurant_alias(clean_name, str(r.get("name", "")))
            ]
            if not candidates:
                return None

            def _rank(r: dict[str, Any]) -> tuple[int, int, float, int]:
                r_name = str(r.get("name", ""))
                r_branch = extract_branch_name(r_name)
                branch_rank = 0 if (target_branch and r_branch == target_branch) else 1
                core_rank = 0 if restaurant_core_name(r_name) == core_name else 1
                sim = fuzz.ratio(
                    normalize_traditional(base_name),
                    normalize_traditional(strip_branch_name(r_name) or r_name),
                )
                geo_rank = 0 if r.get("geo_verified") else 1
                return (branch_rank, core_rank, -sim, geo_rank)

            return min(candidates, key=_rank)

        async with self._conn.cursor(row_factory=dict_row) as cur:
            if norm_city and norm_city != "未知":
                # 1. 同城精确匹配
                await cur.execute(
                    "SELECT * FROM restaurants WHERE name = %s AND city = %s LIMIT 1",
                    (clean_name, norm_city),
                )
                row = await cur.fetchone()
                if row:
                    return row

                # 2. 兼容高德"XX市"或早期"未知"城市记录的精确匹配
                await cur.execute(
                    "SELECT * FROM restaurants WHERE name = %s AND city IN (%s, '未知', '') LIMIT 1",
                    (clean_name, f"{norm_city}市"),
                )
                row = await cur.fetchone()
                if row:
                    return row

                # 3. 同城双向子串与核心名模糊召回（严格携带城市约束，绝不降级到跨城）
                await cur.execute(
                    """
                    SELECT * FROM restaurants
                    WHERE city IN (%s, %s)
                      AND (
                        name ILIKE %s
                        OR name ILIKE %s
                        OR (char_length(name) >= 2 AND %s ILIKE ('%%' || name || '%%'))
                      )
                    LIMIT 20
                    """,
                    (norm_city, f"{norm_city}市", f"%{base_name}%", f"%{core_name}%", base_name),
                )
                return _pick_non_conflicting(await cur.fetchall())

            # 未指定城市时才做全局匹配
            await cur.execute(
                "SELECT * FROM restaurants WHERE name = %s LIMIT 1",
                (clean_name,),
            )
            row = await cur.fetchone()
            if row:
                return row

            await cur.execute(
                """
                SELECT * FROM restaurants
                WHERE name ILIKE %s
                   OR name ILIKE %s
                   OR (char_length(name) >= 2 AND %s ILIKE ('%%' || name || '%%'))
                LIMIT 20
                """,
                (f"%{base_name}%", f"%{core_name}%", base_name),
            )
            return _pick_non_conflicting(await cur.fetchall())

    async def list_restaurants(self, city: str = "", limit: int = 50) -> list[dict]:
        """列出餐厅（"北京"与高德返回的"北京市"视为同一城市）"""
        async with self._conn.cursor(row_factory=dict_row) as cur:
            if city:
                city = normalize_city(city)
                await cur.execute(
                    "SELECT * FROM restaurants WHERE city IN (%s, %s) "
                    "ORDER BY updated_at DESC LIMIT %s",
                    (city, f"{city}市", limit),
                )
            else:
                await cur.execute(
                    "SELECT * FROM restaurants ORDER BY updated_at DESC LIMIT %s",
                    (limit,),
                )
            return await cur.fetchall()

    # =========================================================
    # 菜品 CRUD
    # =========================================================

    async def upsert_dish(self, dish: Dish) -> str:
        """插入或更新菜品（按餐厅ID + 菜名联合唯一去重；情感分由 refresh_dish_sentiment 聚合）"""
        sql = """
            INSERT INTO dishes (id, name, category, price, restaurant_id, avg_sentiment)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (restaurant_id, name) DO UPDATE SET
                category = CASE WHEN EXCLUDED.category != '' THEN EXCLUDED.category ELSE dishes.category END,
                price = COALESCE(EXCLUDED.price, dishes.price)
            RETURNING id
        """
        async with self._conn.cursor() as cur:
            await cur.execute(
                sql,
                (dish.id, dish.name, dish.category, dish.price,
                 dish.restaurant_id, dish.avg_sentiment),
            )
            row = await cur.fetchone()
        return row[0]

    async def refresh_dish_sentiment(self, dish_id: str) -> float:
        """按该菜品全部评价重算平均情感分（与写入顺序无关），返回最新值"""
        sql = """
            UPDATE dishes SET avg_sentiment = COALESCE(
                (SELECT ROUND(AVG(sentiment_score)::numeric, 2) FROM reviews WHERE dish_id = %s),
                avg_sentiment
            )
            WHERE id = %s
            RETURNING avg_sentiment
        """
        async with self._conn.cursor() as cur:
            await cur.execute(sql, (dish_id, dish_id))
            row = await cur.fetchone()
        return float(row[0]) if row else 0.0

    async def find_dish_by_name(self, restaurant_id: str, name: str) -> dict | None:
        """查找指定餐厅下的菜品"""
        async with self._conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT * FROM dishes WHERE restaurant_id = %s AND name = %s LIMIT 1",
                (restaurant_id, name.strip()),
            )
            return await cur.fetchone()

    async def find_dishes_by_restaurant(self, restaurant_id: str) -> list[dict]:
        """查找餐厅的所有菜品"""
        async with self._conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT * FROM dishes WHERE restaurant_id = %s ORDER BY name",
                (restaurant_id,),
            )
            return await cur.fetchall()

    # =========================================================
    # UP主 CRUD
    # =========================================================

    async def upsert_up_master(self, up: UPMaster) -> str:
        """
        插入或更新UP主

        冲突时只更新名称：管线每次都用默认值构造 UPMaster，
        若连粉丝数、风格标签、可信度一起覆盖，离线计算好的值会被重置。
        """
        sql = """
            INSERT INTO up_masters (id, bilibili_uid, name, follower_count,
                                    style_tags, credibility_score)
            VALUES (%s, %s, %s, %s, %s::jsonb, %s)
            ON CONFLICT (bilibili_uid) DO UPDATE SET
                name = EXCLUDED.name
            RETURNING id
        """
        async with self._conn.cursor() as cur:
                await cur.execute(
                    sql,
                    (
                        up.id, up.bilibili_uid, up.name, up.follower_count,
                        json.dumps(up.style_tags, ensure_ascii=False),
                        up.credibility_score,
                    ),
                )
                row = await cur.fetchone()
        return row[0]

    async def find_up_master_by_uid(self, bilibili_uid: str) -> dict | None:
        """按B站UID查找UP主"""
        async with self._conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT * FROM up_masters WHERE bilibili_uid = %s",
                (bilibili_uid,),
            )
            return await cur.fetchone()

    async def find_up_master_by_name(self, name: str) -> dict | None:
        """按 UP主姓名模糊查找"""
        async with self._conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT * FROM up_masters WHERE name ILIKE %s LIMIT 1",
                (f"%{name.strip()}%",),
            )
            return await cur.fetchone()

    async def update_up_credibility(self, up_master_id: str, score: float | None) -> None:
        """写回离线计算出的 UP 主综合可信度分"""
        async with self._conn.cursor() as cur:
            await cur.execute(
                "UPDATE up_masters SET credibility_score = %s WHERE id = %s",
                (score, up_master_id),
            )

    async def list_up_master_review_counts(self) -> list[dict]:
        """列出全部 UP 主及其总评价数、商单评价数"""
        sql = """
            SELECT u.id, u.name,
                   COUNT(r.id) AS total_reviews,
                   COUNT(r.id) FILTER (WHERE COALESCE(r.is_sponsored, FALSE)) AS sponsored_reviews
            FROM up_masters u
            LEFT JOIN reviews r ON r.up_master_id = u.id
            GROUP BY u.id, u.name
            ORDER BY total_reviews DESC, u.name
        """
        async with self._conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql)
            return await cur.fetchall()

    # =========================================================
    # 评价 CRUD
    # =========================================================

    async def insert_review(self, review: Review) -> str:
        """幂等写入评价（按确定性主键冲突更新）"""
        sql = """
            INSERT INTO reviews (id, up_master_id, dish_id, restaurant_id,
                                 video_bvid, timestamp, timestamp_seconds, quote_verified,
                                 video_published_at, is_sponsored, sponsorship_signal,
                                 raw_text, sentiment, sentiment_score, aspects)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
            ON CONFLICT (id) DO UPDATE SET
                timestamp = EXCLUDED.timestamp,
                timestamp_seconds = EXCLUDED.timestamp_seconds,
                quote_verified = EXCLUDED.quote_verified,
                video_published_at = COALESCE(
                    NULLIF(EXCLUDED.video_published_at, ''), reviews.video_published_at
                ),
                is_sponsored = EXCLUDED.is_sponsored,
                sponsorship_signal = EXCLUDED.sponsorship_signal,
                raw_text = EXCLUDED.raw_text,
                sentiment = EXCLUDED.sentiment,
                sentiment_score = EXCLUDED.sentiment_score,
                aspects = EXCLUDED.aspects
            RETURNING id
        """
        async with self._conn.cursor() as cur:
                await cur.execute(
                    sql,
                    (
                        review.id, review.up_master_id, review.dish_id,
                        review.restaurant_id, review.video_bvid, review.timestamp,
                        review.timestamp_seconds, review.quote_verified,
                        review.video_published_at, review.is_sponsored,
                        review.sponsorship_signal,
                        review.raw_text, review.sentiment.value, review.sentiment_score,
                        review.aspects.model_dump_json(),
                    ),
                )
                row = await cur.fetchone()
        return row[0]

    async def get_reviews_by_ids(self, review_ids: list[str]) -> list[dict]:
        """按评价 ID 回查出处（UP主、视频、时间点、核验结果），供检索结果附带证据"""
        if not review_ids:
            return []
        sql = """
            SELECT r.id, r.raw_text, r.sentiment, r.video_bvid, r.timestamp,
                   r.timestamp_seconds, r.quote_verified, r.video_published_at,
                   r.is_sponsored, r.sponsorship_signal,
                   r.up_master_id, d.name AS dish_name, u.name AS up_name,
                   rest.name AS restaurant_name, rest.city AS restaurant_city,
                   rest.cuisine_type AS restaurant_cuisine
            FROM reviews r
            JOIN dishes d ON r.dish_id = d.id
            JOIN up_masters u ON r.up_master_id = u.id
            JOIN restaurants rest ON r.restaurant_id = rest.id
            WHERE r.id = ANY(%s)
        """
        async with self._conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, (list(review_ids),))
            return await cur.fetchall()

    async def list_reviews_for_backfill(self) -> list[dict]:
        """列出全部评价的出处字段，供原话核验与时间点回填"""
        sql = """
            SELECT id, video_bvid, raw_text, timestamp, timestamp_seconds,
                   quote_verified, video_published_at
            FROM reviews
            ORDER BY video_bvid
        """
        async with self._conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql)
            return await cur.fetchall()

    async def list_reviews_for_vector_sync(self) -> list[dict]:
        """列出全部评价的向量化元数据，供增量同步至 pgvector / Milvus"""
        sql = """
            SELECT r.id, r.raw_text, r.sentiment,
                   d.name AS dish_name,
                   rest.name AS restaurant_name,
                   rest.city AS city
            FROM reviews r
            JOIN dishes d ON r.dish_id = d.id
            JOIN restaurants rest ON r.restaurant_id = rest.id
            ORDER BY rest.name, d.name, r.created_at
        """
        async with self._conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql)
            return await cur.fetchall()

    async def update_review_evidence(
        self,
        review_id: str,
        timestamp: str,
        timestamp_seconds: float | None,
        quote_verified: bool,
        video_published_at: str | None = None,
    ) -> None:
        """回写一条评价的核验结果与时间点（发布日期为空时保留原值）"""
        sql = """
            UPDATE reviews
            SET timestamp = %s, timestamp_seconds = %s, quote_verified = %s,
                video_published_at = COALESCE(NULLIF(%s, ''), video_published_at)
            WHERE id = %s
        """
        async with self._conn.cursor() as cur:
            await cur.execute(
                sql,
                (timestamp, timestamp_seconds, quote_verified, video_published_at or "", review_id),
            )

    async def get_reviews_for_restaurant(self, restaurant_id: str) -> list[dict]:
        """获取餐厅的所有评价"""
        sql = """
            SELECT r.*, d.name as dish_name, u.name as up_name
            FROM reviews r
            JOIN dishes d ON r.dish_id = d.id
            JOIN up_masters u ON r.up_master_id = u.id
            WHERE r.restaurant_id = %s
            ORDER BY r.created_at DESC
        """
        async with self._conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(sql, (restaurant_id,))
                return await cur.fetchall()

    async def get_reviews_for_dish(self, dish_id: str) -> list[dict]:
        """获取菜品的所有评价"""
        sql = """
            SELECT r.*, u.name as up_name
            FROM reviews r
            JOIN up_masters u ON r.up_master_id = u.id
            WHERE r.dish_id = %s
            ORDER BY r.created_at DESC
        """
        async with self._conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(sql, (dish_id,))
                return await cur.fetchall()

    async def get_reviews_by_up_master(self, up_master_id: str) -> list[dict]:
        """获取指定 UP 主的所有评价详情（联表查询餐厅与菜品信息）"""
        sql = """
            SELECT r.*, d.name as dish_name, d.category as dish_category,
                   rest.name as restaurant_name, rest.city as restaurant_city,
                   rest.cuisine_type as restaurant_cuisine
            FROM reviews r
            JOIN dishes d ON r.dish_id = d.id
            JOIN restaurants rest ON r.restaurant_id = rest.id
            WHERE r.up_master_id = %s
            ORDER BY r.created_at DESC
        """
        async with self._conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, (up_master_id,))
            return await cur.fetchall()

    async def get_verification_stats(self) -> dict:
        """全部评价中原话已核验及商业合作的数量，用于计算可核对率"""
        sql = """
            SELECT COUNT(*) AS total,
                   COUNT(*) FILTER (WHERE quote_verified) AS verified,
                   COUNT(*) FILTER (WHERE is_sponsored) AS sponsored
            FROM reviews
        """
        async with self._conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql)
            return await cur.fetchone()

    async def get_shared_dish_reviews(self) -> list[dict]:
        """获取被至少两位非商单 UP 主共同评价过的菜品评价，用于留一法同行一致率"""
        sql = """
            SELECT r.dish_id, d.name AS dish_name, r.up_master_id, u.name AS up_name,
                   r.sentiment, r.is_sponsored, r.video_published_at, r.created_at,
                   rest.cuisine_type AS cuisine
            FROM reviews r
            JOIN dishes d ON r.dish_id = d.id
            JOIN up_masters u ON r.up_master_id = u.id
            JOIN restaurants rest ON r.restaurant_id = rest.id
            WHERE COALESCE(r.is_sponsored, FALSE) = FALSE
              AND r.dish_id IN (
                  SELECT dish_id FROM reviews
                  WHERE COALESCE(is_sponsored, FALSE) = FALSE
                  GROUP BY dish_id
                  HAVING COUNT(DISTINCT up_master_id) >= 2
              )
        """
        async with self._conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql)
            return await cur.fetchall()

    # =========================================================
    # 餐后反馈
    # =========================================================

    async def insert_dining_outcomes(self, outcomes: list[DiningOutcome]) -> None:
        """写入一次餐后反馈（可能对应多条 UP 主评价）；同一匿名反馈者对同一条评价只保留最新一次"""
        if not outcomes:
            return
        sql = """
            INSERT INTO dining_outcomes (id, report_id, review_id, diner_verdict, note, reporter_id)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (review_id, reporter_id) WHERE reporter_id <> '' DO UPDATE SET
                report_id = EXCLUDED.report_id,
                diner_verdict = EXCLUDED.diner_verdict,
                note = EXCLUDED.note,
                reported_at = NOW()
        """
        async with self._conn.cursor() as cur:
            await cur.executemany(
                sql,
                [
                    (o.id, o.report_id, o.review_id, o.diner_verdict.value, o.note, o.reporter_id)
                    for o in outcomes
                ],
            )

    async def get_outcomes_for_reviews(self, review_ids: list[str]) -> list[dict]:
        """一批 UP 主评价收到的餐后反馈"""
        if not review_ids:
            return []
        async with self._conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT review_id, diner_verdict FROM dining_outcomes WHERE review_id = ANY(%s)",
                (list(review_ids),),
            )
            return await cur.fetchall()

    async def get_feedback_rows(
        self,
        up_master_ids: list[str] | None = None,
        reporter_id: str | None = None,
    ) -> list[dict]:
        """餐后反馈与被验证的 UP 主说法联表，供计算一致率、北极星与个人口味对齐"""
        sql = """
            SELECT o.report_id, o.reporter_id, o.diner_verdict, r.sentiment AS up_verdict,
                   r.up_master_id, u.name AS up_name, rest.cuisine_type AS cuisine
            FROM dining_outcomes o
            JOIN reviews r ON o.review_id = r.id
            JOIN up_masters u ON r.up_master_id = u.id
            JOIN restaurants rest ON r.restaurant_id = rest.id
        """
        conditions: list[str] = []
        params: list[Any] = []
        if up_master_ids:
            conditions.append("r.up_master_id = ANY(%s)")
            params.append(list(up_master_ids))
        if reporter_id:
            conditions.append("o.reporter_id = %s")
            params.append(reporter_id)
        if conditions:
            sql += " WHERE " + " AND ".join(conditions)
        async with self._conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, tuple(params))
            return await cur.fetchall()

    # =========================================================
    # Pipeline 任务状态机 CRUD
    # =========================================================

    async def upsert_pipeline_task(self, task: PipelineTask) -> None:
        """插入或更新 Pipeline 任务状态"""
        sql = """
            INSERT INTO pipeline_tasks (
                bvid, up_mid, title, status, stage, retry_count,
                error_message, transcript_source, restaurant_count, dish_count,
                verified_quote_count, updated_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
            ON CONFLICT (bvid) DO UPDATE SET
                status = EXCLUDED.status,
                stage = EXCLUDED.stage,
                retry_count = EXCLUDED.retry_count,
                error_message = EXCLUDED.error_message,
                transcript_source = CASE
                    WHEN EXCLUDED.transcript_source != '' THEN EXCLUDED.transcript_source
                    ELSE pipeline_tasks.transcript_source
                END,
                restaurant_count = EXCLUDED.restaurant_count,
                dish_count = EXCLUDED.dish_count,
                verified_quote_count = EXCLUDED.verified_quote_count,
                updated_at = NOW()
        """
        status_val = task.status.value if isinstance(task.status, TaskStatus) else str(task.status)
        async with self._conn.cursor() as cur:
            await cur.execute(
                sql,
                (
                    task.bvid,
                    task.up_mid,
                    task.title,
                    status_val,
                    task.stage,
                    task.retry_count,
                    task.error_message,
                    task.transcript_source,
                    task.restaurant_count,
                    task.dish_count,
                    task.verified_quote_count,
                ),
            )

    async def get_pipeline_task(self, bvid: str) -> dict | None:
        """按 BVID 查询任务记录"""
        async with self._conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT * FROM pipeline_tasks WHERE bvid = %s",
                (bvid,),
            )
            return await cur.fetchone()

    async def get_completed_bvids(self, up_mid: int | None = None) -> set[str]:
        """获取已成功完成（STORED）的视频 BVID 集合，供断点续传快速筛选"""
        sql = "SELECT bvid FROM pipeline_tasks WHERE status IN ('STORED', 'done')"
        params: list[Any] = []
        if up_mid is not None and up_mid > 0:
            sql += " AND up_mid = %s"
            params.append(up_mid)
        async with self._conn.cursor() as cur:
            await cur.execute(sql, tuple(params))
            rows = await cur.fetchall()
            return {r[0] for r in rows}

    async def list_pipeline_tasks(
        self, up_mid: int | None = None, status: str | None = None, limit: int = 100
    ) -> list[dict]:
        """查询任务列表，支持按 UP主 MID 或状态筛选"""
        sql = "SELECT * FROM pipeline_tasks WHERE 1=1"
        params: list[Any] = []
        if up_mid is not None and up_mid > 0:
            sql += " AND up_mid = %s"
            params.append(up_mid)
        if status:
            status_val = status.value if isinstance(status, TaskStatus) else str(status)
            sql += " AND status = %s"
            params.append(status_val)
        sql += " ORDER BY updated_at DESC LIMIT %s"
        params.append(limit)

        async with self._conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, tuple(params))
            return await cur.fetchall()

    # =========================================================
    # 实体清洗与归并事务工具
    # =========================================================

    async def list_all_restaurants_with_stats(self) -> list[dict]:
        """列出全部餐厅及其菜品数、评价数、去重 UP 主数"""
        sql = """
            SELECT r.*,
                   COUNT(DISTINCT d.id) AS dish_count,
                   COUNT(DISTINCT rv.id) AS review_count,
                   COUNT(DISTINCT rv.up_master_id) AS up_count
            FROM restaurants r
            LEFT JOIN dishes d ON d.restaurant_id = r.id
            LEFT JOIN reviews rv ON rv.restaurant_id = r.id
            GROUP BY r.id
            ORDER BY r.city, r.name
        """
        async with self._conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql)
            return await cur.fetchall()

    async def list_all_dishes_with_reviews(self) -> list[dict]:
        """列出全部菜品及其所属餐厅和评价视频列表（供同店变体安全合并分析）"""
        sql = """
            SELECT d.id, d.name, d.restaurant_id, d.category, d.price, d.avg_sentiment,
                   r.name AS restaurant_name, r.city AS restaurant_city,
                   COUNT(DISTINCT rv.id) AS review_count,
                   COUNT(DISTINCT rv.up_master_id) AS up_count,
                   COALESCE(
                       ARRAY_AGG(DISTINCT rv.video_bvid) FILTER (WHERE rv.video_bvid IS NOT NULL),
                       ARRAY[]::varchar[]
                   ) AS video_bvids
            FROM dishes d
            JOIN restaurants r ON r.id = d.restaurant_id
            LEFT JOIN reviews rv ON rv.dish_id = d.id
            GROUP BY d.id, d.name, d.restaurant_id, d.category, d.price, d.avg_sentiment,
                     r.name, r.city
            ORDER BY r.name, d.name
        """
        async with self._conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql)
            return await cur.fetchall()

    async def _merge_dishes_with_cursor(
        self,
        cur: Any,
        keep_dish_id: str,
        drop_dish_ids: list[str],
        target_restaurant_id: str | None = None,
    ) -> dict[str, int]:
        """在已有事务游标中把 drop_dish_ids 合并至 keep_dish_id 并幂等重算 review.id"""
        drops = [did for did in drop_dish_ids if did and did != keep_dish_id]
        if not drops:
            return {"migrated_reviews": 0, "dedup_dropped_reviews": 0, "dropped_dishes": 0}

        if target_restaurant_id is None:
            await cur.execute("SELECT restaurant_id FROM dishes WHERE id = %s", (keep_dish_id,))
            keep_row = await cur.fetchone()
            target_restaurant_id = keep_row["restaurant_id"] if keep_row else ""

        await cur.execute(
            "SELECT * FROM reviews WHERE dish_id = ANY(%s) ORDER BY created_at ASC",
            (drops,),
        )
        drop_reviews = await cur.fetchall()

        migrated = 0
        dedup_dropped = 0
        for rev in drop_reviews:
            old_id = rev["id"]
            new_id = make_review_id(rev["up_master_id"], keep_dish_id, rev["video_bvid"])

            await cur.execute(
                "SELECT id, quote_verified, raw_text FROM reviews WHERE id = %s",
                (new_id,),
            )
            existing = await cur.fetchone()
            if existing:
                old_score = (bool(rev.get("quote_verified")), len(rev.get("raw_text") or ""))
                cur_score = (bool(existing.get("quote_verified")), len(existing.get("raw_text") or ""))
                if old_score > cur_score:
                    await cur.execute(
                        """
                        UPDATE reviews
                        SET timestamp = %s, timestamp_seconds = %s, quote_verified = %s,
                            video_published_at = COALESCE(NULLIF(%s, ''), video_published_at),
                            is_sponsored = %s, sponsorship_signal = %s,
                            raw_text = %s, sentiment = %s, sentiment_score = %s, aspects = %s::jsonb
                        WHERE id = %s
                        """,
                        (
                            rev["timestamp"], rev["timestamp_seconds"], rev["quote_verified"],
                            rev["video_published_at"], rev["is_sponsored"], rev["sponsorship_signal"],
                            rev["raw_text"], rev["sentiment"], rev["sentiment_score"],
                            json.dumps(rev["aspects"], ensure_ascii=False)
                            if isinstance(rev["aspects"], dict) else rev["aspects"],
                            new_id,
                        ),
                    )
                await self._repoint_dining_outcomes(cur, old_id, new_id)
                await cur.execute("DELETE FROM reviews WHERE id = %s", (old_id,))
                dedup_dropped += 1
            else:
                await cur.execute(
                    """
                    INSERT INTO reviews (
                        id, up_master_id, dish_id, restaurant_id, video_bvid,
                        timestamp, timestamp_seconds, quote_verified, video_published_at,
                        is_sponsored, sponsorship_signal, raw_text, sentiment,
                        sentiment_score, aspects, created_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s)
                    """,
                    (
                        new_id, rev["up_master_id"], keep_dish_id,
                        target_restaurant_id or rev["restaurant_id"], rev["video_bvid"],
                        rev["timestamp"], rev["timestamp_seconds"], rev["quote_verified"],
                        rev["video_published_at"], rev["is_sponsored"], rev["sponsorship_signal"],
                        rev["raw_text"], rev["sentiment"], rev["sentiment_score"],
                        json.dumps(rev["aspects"], ensure_ascii=False)
                        if isinstance(rev["aspects"], dict) else rev["aspects"],
                        rev["created_at"],
                    ),
                )
                await self._repoint_dining_outcomes(cur, old_id, new_id)
                await cur.execute("DELETE FROM reviews WHERE id = %s", (old_id,))
                migrated += 1

        await cur.execute("DELETE FROM dishes WHERE id = ANY(%s)", (drops,))
        await cur.execute(
            """
            UPDATE dishes SET avg_sentiment = COALESCE(
                (SELECT ROUND(AVG(sentiment_score)::numeric, 2) FROM reviews WHERE dish_id = %s),
                avg_sentiment
            )
            WHERE id = %s
            """,
            (keep_dish_id, keep_dish_id),
        )
        return {
            "migrated_reviews": migrated,
            "dedup_dropped_reviews": dedup_dropped,
            "dropped_dishes": len(drops),
        }

    @staticmethod
    async def _repoint_dining_outcomes(cur: Any, old_review_id: str, new_review_id: str) -> None:
        await cur.execute(
            "SELECT id, reporter_id FROM dining_outcomes WHERE review_id = %s",
            (old_review_id,),
        )
        outcomes = await cur.fetchall()
        for out in outcomes:
            rep = out.get("reporter_id") or ""
            if rep:
                await cur.execute(
                    "SELECT 1 FROM dining_outcomes WHERE review_id = %s AND reporter_id = %s",
                    (new_review_id, rep),
                )
                if await cur.fetchone():
                    await cur.execute("DELETE FROM dining_outcomes WHERE id = %s", (out["id"],))
                    continue
            await cur.execute(
                "UPDATE dining_outcomes SET review_id = %s WHERE id = %s",
                (new_review_id, out["id"]),
            )

    async def merge_dishes(self, keep_dish_id: str, drop_dish_ids: list[str]) -> dict[str, int]:
        """事务性合并同店菜品变体：迁移评价、按确定性主键去重并重算菜品情感分"""
        async with self._conn.transaction():
            async with self._conn.cursor(row_factory=dict_row) as cur:
                return await self._merge_dishes_with_cursor(cur, keep_dish_id, drop_dish_ids)

    async def merge_restaurants(
        self, keep_restaurant_id: str, drop_restaurant_ids: list[str]
    ) -> dict[str, int]:
        """事务性合并重复餐厅（同名或规范名碰撞菜品自动归并，删除冗余餐厅）"""
        drops = [rid for rid in drop_restaurant_ids if rid and rid != keep_restaurant_id]
        if not drops:
            return {"merged_restaurants": 0, "merged_dishes": 0, "migrated_reviews": 0}

        stats = {"merged_restaurants": 0, "merged_dishes": 0, "migrated_reviews": 0}
        async with self._conn.transaction():
            async with self._conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT id, name FROM dishes WHERE restaurant_id = %s",
                    (keep_restaurant_id,),
                )
                keep_by_name = {r["name"]: r["id"] for r in await cur.fetchall()}

                for drop_rid in drops:
                    await cur.execute(
                        "SELECT id, name FROM dishes WHERE restaurant_id = %s",
                        (drop_rid,),
                    )
                    for d_row in await cur.fetchall():
                        if d_row["name"] in keep_by_name:
                            res = await self._merge_dishes_with_cursor(
                                cur,
                                keep_by_name[d_row["name"]],
                                [d_row["id"]],
                                target_restaurant_id=keep_restaurant_id,
                            )
                            stats["merged_dishes"] += res["dropped_dishes"]
                            stats["migrated_reviews"] += res["migrated_reviews"]
                        else:
                            await cur.execute(
                                "UPDATE dishes SET restaurant_id = %s WHERE id = %s",
                                (keep_restaurant_id, d_row["id"]),
                            )
                            await cur.execute(
                                "UPDATE reviews SET restaurant_id = %s WHERE dish_id = %s",
                                (keep_restaurant_id, d_row["id"]),
                            )
                            keep_by_name[d_row["name"]] = d_row["id"]

                    await cur.execute(
                        "UPDATE reviews SET restaurant_id = %s WHERE restaurant_id = %s",
                        (keep_restaurant_id, drop_rid),
                    )
                    await cur.execute("DELETE FROM restaurants WHERE id = %s", (drop_rid,))
                    stats["merged_restaurants"] += 1
        return stats

    async def delete_restaurant(self, restaurant_id: str) -> dict[str, int]:
        """事务性删除指定餐厅及其下属菜品、评价与餐后反馈（用于清理历史遗留错误样本）"""
        async with self._conn.transaction():
            async with self._conn.cursor() as cur:
                await cur.execute(
                    """
                    DELETE FROM dining_outcomes
                    WHERE review_id IN (SELECT id FROM reviews WHERE restaurant_id = %s)
                    """,
                    (restaurant_id,),
                )
                deleted_outcomes = cur.rowcount
                await cur.execute("DELETE FROM reviews WHERE restaurant_id = %s", (restaurant_id,))
                deleted_reviews = cur.rowcount
                await cur.execute("DELETE FROM dishes WHERE restaurant_id = %s", (restaurant_id,))
                deleted_dishes = cur.rowcount
                await cur.execute("DELETE FROM restaurants WHERE id = %s", (restaurant_id,))
                deleted_restaurants = cur.rowcount
        return {
            "restaurants": deleted_restaurants,
            "dishes": deleted_dishes,
            "reviews": deleted_reviews,
            "dining_outcomes": deleted_outcomes,
        }

    async def fix_malformed_geo_fields(self) -> int:
        """清理高德空数组曾序列化落库的 '{}' / '[]' 脏地理字段"""
        async with self._conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE restaurants
                SET district = CASE WHEN district IN ('{}', '[]') THEN '' ELSE district END,
                    address = CASE WHEN address IN ('{}', '[]') THEN '' ELSE address END,
                    updated_at = NOW()
                WHERE district IN ('{}', '[]') OR address IN ('{}', '[]')
                """
            )
            return cur.rowcount
