"""
PostgreSQL + pgvector 向量存储后端

在单容器 PostgreSQL 内直接存储评价向量与 HNSW 索引，与 Milvus VectorStore 保持同构接口。
"""

from __future__ import annotations

import math
import re
from typing import Any

import psycopg
from loguru import logger
from psycopg.rows import dict_row

from config.settings import settings
from src.geocode.amap_client import normalize_city

_VALID_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class PgVectorStore:
    """基于 PostgreSQL + pgvector 扩展的向量存储"""

    def __init__(
        self,
        table_name: str | None = None,
        dimension: int | None = None,
        dsn: str | None = None,
    ) -> None:
        raw_table = table_name or settings.vector.table or "review_embeddings"
        if not _VALID_IDENT.fullmatch(raw_table):
            raise ValueError(f"非法的向量表名: {raw_table}")
        self.table_name = raw_table
        self.dimension = int(dimension or settings.embedding.dimension)
        self._explicit_dsn = dsn
        self._conn: psycopg.Connection | None = None

    @property
    def _dsn(self) -> str:
        if self._explicit_dsn:
            return self._explicit_dsn
        return (
            f"host={settings.postgres.host} "
            f"port={settings.postgres.port} "
            f"dbname={settings.postgres.db} "
            f"user={settings.postgres.user} "
            f"password={settings.postgres.password}"
        )

    def connect(self) -> None:
        self._conn = psycopg.connect(self._dsn, autocommit=True)
        logger.info("pgvector 连接已建立")

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def init_collection(self) -> None:
        """启用 pgvector 扩展并初始化评价向量表与 HNSW 余弦索引"""
        if self._conn is None:
            raise RuntimeError("PgVectorStore 尚未连接，请先调用 connect()")

        with self._conn.cursor() as cur:
            cur.execute("CREATE EXTENSION IF NOT EXISTS vector;")
            cur.execute(
                """
                SELECT format_type(a.atttypid, a.atttypmod)
                FROM pg_attribute a
                JOIN pg_class c ON a.attrelid = c.oid
                JOIN pg_namespace n ON c.relnamespace = n.oid
                WHERE n.nspname = current_schema()
                  AND c.relname = %s
                  AND a.attname = 'embedding'
                  AND a.attnum > 0
                  AND NOT a.attisdropped
                """,
                (self.table_name,),
            )
            existing = cur.fetchone()
            if existing and existing[0]:
                m = re.fullmatch(r"vector\((\d+)\)", str(existing[0]).strip())
                if m and int(m.group(1)) != self.dimension:
                    existing_dim = int(m.group(1))
                    raise ValueError(
                        f"pgvector 表 '{self.table_name}' 维度 ({existing_dim}) 与当前 "
                        f"EMBEDDING_DIMENSION={self.dimension} 不一致，请先迁移或重建该表"
                    )

            cur.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {self.table_name} (
                    id VARCHAR(36) PRIMARY KEY,
                    review_id VARCHAR(36) NOT NULL REFERENCES reviews(id) ON DELETE CASCADE,
                    dish_name VARCHAR(255) NOT NULL DEFAULT '',
                    restaurant_name VARCHAR(255) NOT NULL DEFAULT '',
                    city VARCHAR(100) NOT NULL DEFAULT '',
                    sentiment VARCHAR(20) NOT NULL DEFAULT '',
                    text TEXT NOT NULL DEFAULT '',
                    embedding vector({self.dimension}) NOT NULL,
                    updated_at TIMESTAMP DEFAULT NOW()
                );
                CREATE INDEX IF NOT EXISTS idx_{self.table_name}_city_sentiment
                    ON {self.table_name} (city, sentiment);
                CREATE INDEX IF NOT EXISTS idx_{self.table_name}_hnsw
                    ON {self.table_name} USING hnsw (embedding vector_cosine_ops);
                """
            )
        logger.info(f"pgvector 表 '{self.table_name}' (dim={self.dimension}) 已就绪")

    def _format_vector(self, vec: list[float] | tuple[float, ...]) -> str:
        if len(vec) != self.dimension:
            raise ValueError(f"向量维度不匹配: 期望 {self.dimension}，实际 {len(vec)}")
        values: list[str] = []
        for x in vec:
            val = float(x)
            if not math.isfinite(val):
                raise ValueError("向量包含 NaN 或无穷大")
            values.append(repr(val))
        return "[" + ",".join(values) + "]"

    def insert(self, data: list[dict[str, Any]]) -> None:
        """幂等写入评价向量（按主键 id 执行 ON CONFLICT DO UPDATE）"""
        if not data:
            return
        if self._conn is None:
            raise RuntimeError("PgVectorStore 尚未连接，请先调用 connect()")

        sql = f"""
            INSERT INTO {self.table_name} (
                id, review_id, dish_name, restaurant_name, city, sentiment, text, embedding, updated_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s::vector, NOW())
            ON CONFLICT (id) DO UPDATE SET
                review_id = EXCLUDED.review_id,
                dish_name = EXCLUDED.dish_name,
                restaurant_name = EXCLUDED.restaurant_name,
                city = EXCLUDED.city,
                sentiment = EXCLUDED.sentiment,
                text = EXCLUDED.text,
                embedding = EXCLUDED.embedding,
                updated_at = NOW()
        """
        params = [
            (
                str(d["id"]),
                str(d["review_id"]),
                str(d.get("dish_name") or ""),
                str(d.get("restaurant_name") or ""),
                normalize_city(str(d.get("city") or "")),
                str(d.get("sentiment") or ""),
                str(d.get("text") or ""),
                self._format_vector(d["embedding"]),
            )
            for d in data
        ]
        with self._conn.cursor() as cur:
            cur.executemany(sql, params)
        logger.info(f"pgvector upsert {len(data)} 条记录")

    upsert = insert

    def search(
        self,
        query_embedding: list[float],
        city: str = "",
        sentiment_filter: str = "",
        top_k: int = 10,
    ) -> list[dict[str, Any]]:
        """基于余弦相似度的语义检索（兼容 '北京'/'北京市' 与情感过滤）"""
        if self._conn is None:
            raise RuntimeError("PgVectorStore 尚未连接，请先调用 connect()")

        vec_lit = self._format_vector(query_embedding)
        conditions: list[str] = []
        where_params: list[Any] = []

        norm_city = normalize_city(city)
        if norm_city and norm_city != "未知":
            conditions.append("city IN (%s, %s)")
            where_params.extend([norm_city, f"{norm_city}市"])

        if sentiment_filter and sentiment_filter != "all":
            sentiment_map = {"recommended": "推荐", "average": "一般", "avoid": "踩雷"}
            sv = sentiment_map.get(sentiment_filter, sentiment_filter)
            conditions.append("sentiment = %s")
            where_params.append(sv)

        where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        sql = f"""
            SELECT id, review_id, dish_name, restaurant_name, city, sentiment, text,
                   (1 - (embedding <=> %s::vector))::float AS score
            FROM {self.table_name}
            {where_sql}
            ORDER BY embedding <=> %s::vector
            LIMIT %s
        """
        params = [vec_lit, *where_params, vec_lit, int(top_k)]

        with self._conn.cursor(row_factory=dict_row) as cur:
            cur.execute(sql, tuple(params))
            rows = cur.fetchall()

        hits: list[dict[str, Any]] = []
        for row in rows:
            hits.append(
                {
                    "id": row["id"],
                    "score": float(row["score"]),
                    "review_id": row["review_id"],
                    "dish_name": row["dish_name"],
                    "restaurant_name": row["restaurant_name"],
                    "city": row["city"],
                    "sentiment": row["sentiment"],
                    "text": row["text"],
                }
            )
        return hits

    def list_indexed_review_ids(self) -> set[str]:
        """返回当前已建立向量的 review_id 集合"""
        if self._conn is None:
            raise RuntimeError("PgVectorStore 尚未连接，请先调用 connect()")
        with self._conn.cursor() as cur:
            cur.execute(f"SELECT review_id FROM {self.table_name}")
            return {str(r[0]) for r in cur.fetchall()}

    def count(self) -> int:
        """返回当前已存储向量总条数"""
        if self._conn is None:
            raise RuntimeError("PgVectorStore 尚未连接，请先调用 connect()")
        with self._conn.cursor() as cur:
            cur.execute(f"SELECT COUNT(*) FROM {self.table_name}")
            row = cur.fetchone()
            return int(row[0]) if row else 0
