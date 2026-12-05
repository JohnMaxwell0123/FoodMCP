"""
pgvector 单容器向量存储、工厂切换、增量同步脚本与 MCP 启动独立容错测试

测试中的餐厅与 UP 主均为虚构。
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from scripts.sync_vectors import build_vector_payload, select_pending_reviews, sync_and_search
from src.mcp_server import server as mcp_server
from src.storage.pgvector_store import PgVectorStore
from src.storage.vector_store import VectorStore, create_vector_store


class TestVectorFactoryAndPgVectorStore:
    """向量后端工厂与 PgVectorStore SQL 构造"""

    def test_create_vector_store_switches_backend(self) -> None:
        pgv = create_vector_store("pgvector", dimension=1024)
        assert isinstance(pgv, PgVectorStore)
        assert pgv.dimension == 1024

        milvus = create_vector_store("milvus", dimension=1536)
        assert isinstance(milvus, VectorStore)
        assert milvus.dimension == 1536

        with pytest.raises(ValueError, match="不支持的向量存储后端"):
            create_vector_store("unknown_backend")

    def test_pgvector_init_collection_creates_extension_hnsw_and_checks_dim(self) -> None:
        store = PgVectorStore(table_name="review_embeddings", dimension=3)
        mock_cur = MagicMock()
        mock_cur.fetchone.return_value = None
        mock_conn = MagicMock()
        mock_conn.cursor.return_value.__enter__.return_value = mock_cur
        store._conn = mock_conn

        store.init_collection()
        executed = [c.args[0] for c in mock_cur.execute.call_args_list]
        assert any("CREATE EXTENSION IF NOT EXISTS vector" in sql for sql in executed)
        ddl = executed[-1]
        assert "embedding vector(3) NOT NULL" in ddl
        assert "USING hnsw (embedding vector_cosine_ops)" in ddl

        # 维度不一致时必须抛出明确异常
        mock_cur.fetchone.return_value = ("vector(1536)",)
        with pytest.raises(ValueError, match="维度"):
            store.init_collection()

    def test_pgvector_upsert_and_search_sql(self) -> None:
        store = PgVectorStore(table_name="review_embeddings", dimension=3)
        mock_cur = MagicMock()
        mock_conn = MagicMock()
        mock_conn.cursor.return_value.__enter__.return_value = mock_cur
        store._conn = mock_conn

        store.insert(
            [
                {
                    "id": "rv-1",
                    "review_id": "rv-1",
                    "dish_name": "琥珀脆皮鸭",
                    "restaurant_name": "虚构京菜馆",
                    "city": "北京市",
                    "sentiment": "推荐",
                    "text": "琥珀脆皮鸭: 外皮酥脆",
                    "embedding": [0.1, 0.2, 0.3],
                }
            ]
        )
        upsert_sql, upsert_params = mock_cur.executemany.call_args[0]
        assert "ON CONFLICT (id) DO UPDATE" in upsert_sql
        assert upsert_params[0][4] == "北京"
        assert upsert_params[0][7] == "[0.1,0.2,0.3]"

        mock_cur.fetchall.return_value = [
            {
                "id": "rv-1",
                "score": 0.9321,
                "review_id": "rv-1",
                "dish_name": "琥珀脆皮鸭",
                "restaurant_name": "虚构京菜馆",
                "city": "北京",
                "sentiment": "推荐",
                "text": "琥珀脆皮鸭: 外皮酥脆",
            }
        ]
        hits = store.search(
            query_embedding=[0.1, 0.2, 0.3],
            city="北京市",
            sentiment_filter="avoid",
            top_k=5,
        )
        search_sql, search_params = mock_cur.execute.call_args[0]
        assert "city IN (%s, %s)" in search_sql
        assert "sentiment = %s" in search_sql
        assert "ORDER BY embedding <=> %s::vector" in search_sql
        assert search_params == ("[0.1,0.2,0.3]", "北京", "北京市", "踩雷", "[0.1,0.2,0.3]", 5)
        assert hits[0]["score"] == pytest.approx(0.9321)

        with pytest.raises(ValueError, match="维度不匹配"):
            store.search(query_embedding=[0.1, 0.2], city="北京")


class TestSyncVectorsAndMcpStartup:
    """增量向量同步逻辑与 MCP Server 单容器启动容错"""

    @pytest.mark.asyncio
    async def test_sync_vectors_skips_indexed_and_batches_pending(self) -> None:
        rows = [
            {
                "id": "rv-1",
                "dish_name": "脆皮烤鸡",
                "raw_text": "外皮酥脆",
                "restaurant_name": "星河饭店",
                "city": "北京市",
                "sentiment": "推荐",
            },
            {
                "id": "rv-2",
                "dish_name": "糟溜鱼片",
                "raw_text": "嫩滑不腥",
                "restaurant_name": "星河饭店",
                "city": "北京",
                "sentiment": "推荐",
            },
        ]
        meta, txt = build_vector_payload(rows[0])
        assert meta["city"] == "北京" and txt == "脆皮烤鸡: 外皮酥脆"
        assert len(select_pending_reviews(rows, {"rv-1"}, force=False)) == 1
        assert len(select_pending_reviews(rows, {"rv-1"}, force=True)) == 2

        pg = MagicMock()
        pg.list_reviews_for_vector_sync = AsyncMock(return_value=rows)
        pg.get_reviews_by_ids = AsyncMock(
            return_value=[
                {
                    "id": "rv-2",
                    "up_name": "虚构UP",
                    "quote_verified": True,
                    "timestamp_seconds": 42.0,
                    "video_bvid": "BV1test",
                    "raw_text": "嫩滑不腥",
                }
            ]
        )
        vector = MagicMock()
        vector.list_indexed_review_ids.return_value = {"rv-1"}
        vector.search.return_value = [
            {
                "id": "rv-2",
                "score": 0.95,
                "review_id": "rv-2",
                "dish_name": "糟溜鱼片",
                "restaurant_name": "星河饭店",
                "city": "北京",
                "sentiment": "推荐",
                "text": "糟溜鱼片: 嫩滑不腥",
            }
        ]
        llm = MagicMock()
        llm.embedding_model = "text-embedding-3-small"
        llm.get_embeddings_batch = AsyncMock(return_value=[[0.5, 0.6]])
        llm.get_embedding = AsyncMock(return_value=[0.5, 0.6])

        res = await sync_and_search(
            backend="pgvector",
            test_query="滑嫩鱼片",
            city="北京",
            pg=pg,
            vector=vector,
            llm=llm,
        )
        assert res["already_indexed"] == 1
        assert res["pending"] == 1
        assert res["synced"] == 1
        llm.get_embeddings_batch.assert_called_once_with(["糟溜鱼片: 嫩滑不腥"], batch_size=32)
        vector.insert.assert_called_once()
        assert res["hits"][0]["up_name"] == "虚构UP"
        assert res["hits"][0]["video_url"] == "https://www.bilibili.com/video/BV1test?t=42"

    @pytest.mark.asyncio
    async def test_mcp_startup_initializes_vector_even_when_neo4j_offline(self, monkeypatch) -> None:
        monkeypatch.setenv("MCP_STRICT_STORAGE", "false")
        mock_pg = MagicMock()
        mock_pg.connect = AsyncMock()
        mock_pg.init_tables = AsyncMock()
        mock_neo4j = MagicMock()
        mock_neo4j.connect = AsyncMock(side_effect=ConnectionError("neo4j offline"))
        mock_vec = MagicMock()

        with patch.object(mcp_server, "pg", mock_pg), \
             patch.object(mcp_server, "neo4j_store", mock_neo4j), \
             patch.object(mcp_server, "vector", mock_vec):
            await mcp_server.startup()

        mock_pg.connect.assert_awaited_once()
        mock_pg.init_tables.assert_awaited_once()
        mock_vec.connect.assert_called_once()
        mock_vec.init_collection.assert_called_once()

    def test_mcp_run_sets_selector_event_loop_on_windows(self) -> None:
        with patch.object(mcp_server.sys, "platform", "win32"), \
             patch.object(mcp_server.asyncio, "set_event_loop_policy") as mock_policy, \
             patch.object(mcp_server.asyncio, "WindowsSelectorEventLoopPolicy", create=True) as mock_cls, \
             patch.object(mcp_server.asyncio, "run") as mock_run:
            mcp_server.run()
        mock_cls.assert_called_once()
        mock_policy.assert_called_once()
        mock_run.assert_called_once()
        coro = mock_run.call_args.args[0]
        coro.close()
