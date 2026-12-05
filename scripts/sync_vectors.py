"""
向量检索增量同步与实测脚本

从 PostgreSQL 读取评价记录，使用配置中的 Embedding 模型批量生成向量并幂等写入
pgvector（单容器默认）或 Milvus，支持增量跳过已索引记录及真实语义检索验证。

用法:
  python -m scripts.sync_vectors --dry-run
  python -m scripts.sync_vectors
  python -m scripts.sync_vectors --test-query "麻酱糖饼外酥里嫩" --city 北京
"""

from __future__ import annotations

import asyncio
import sys
from typing import Any

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

import click

from config.settings import settings
from src.evidence.quotes import format_timestamp, video_url
from src.extractor.llm_client import LLMClient
from src.geocode.amap_client import normalize_city
from src.storage.pg_store import PostgresStore
from src.storage.vector_store import create_vector_store


def build_vector_payload(row: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """构造与 PipelineRunner 一致的向量载荷与待编码文本"""
    dish_name = str(row.get("dish_name") or "").strip()
    raw_text = str(row.get("raw_text") or "").strip()
    embedding_text = f"{dish_name}: {raw_text}" if dish_name else raw_text
    raw_city = str(row.get("city") or "").strip()
    city = "" if raw_city in ("", "未知") else normalize_city(raw_city)
    rid = str(row["id"])
    meta = {
        "id": rid,
        "review_id": rid,
        "dish_name": dish_name,
        "restaurant_name": str(row.get("restaurant_name") or "").strip(),
        "city": city,
        "sentiment": str(row.get("sentiment") or "").strip(),
        "text": embedding_text[:2000],
    }
    return meta, embedding_text


def select_pending_reviews(
    rows: list[dict[str, Any]],
    indexed_ids: set[str],
    *,
    force: bool = False,
) -> list[dict[str, Any]]:
    """筛选尚未建立向量的评价记录；force=True 时全部重算"""
    pending: list[dict[str, Any]] = []
    for row in rows:
        _, text = build_vector_payload(row)
        if not text.strip():
            continue
        if not force and str(row["id"]) in indexed_ids:
            continue
        pending.append(row)
    return pending


async def sync_and_search(
    *,
    backend: str | None = None,
    batch_size: int = 32,
    force: bool = False,
    dry_run: bool = False,
    test_query: str = "",
    city: str = "",
    sentiment: str = "all",
    top_k: int = 5,
    pg: PostgresStore | None = None,
    vector: Any = None,
    llm: LLMClient | None = None,
) -> dict[str, Any]:
    """执行增量向量同步与可选的语义检索验证"""
    own_pg = pg is None
    own_vector = vector is None
    pg = pg or PostgresStore()
    vector = vector or create_vector_store(backend)
    llm = llm or LLMClient()

    summary: dict[str, Any] = {
        "backend": backend or settings.vector.backend,
        "embedding_model": llm.embedding_model,
        "total_reviews": 0,
        "already_indexed": 0,
        "pending": 0,
        "synced": 0,
        "dry_run": dry_run,
        "hits": [],
    }

    if own_pg:
        await pg.connect()
        await pg.init_tables()
    if own_vector:
        vector.connect()
        vector.init_collection()

    try:
        rows = await pg.list_reviews_for_vector_sync()
        summary["total_reviews"] = len(rows)

        indexed_ids: set[str] = set()
        lister = getattr(vector, "list_indexed_review_ids", None)
        if callable(lister):
            indexed_ids = lister()
        summary["already_indexed"] = len(indexed_ids)

        pending = select_pending_reviews(rows, indexed_ids, force=force)
        summary["pending"] = len(pending)

        if not dry_run and pending:
            payloads = [build_vector_payload(r) for r in pending]
            for start in range(0, len(payloads), batch_size):
                chunk = payloads[start : start + batch_size]
                embeddings = await llm.get_embeddings_batch(
                    [txt for _, txt in chunk], batch_size=batch_size
                )
                vector_rows = [{**meta, "embedding": emb} for (meta, _), emb in zip(chunk, embeddings)]
                vector.insert(vector_rows)
                summary["synced"] += len(vector_rows)

        if test_query.strip():
            query_emb = await llm.get_embedding(test_query.strip())
            raw_hits = vector.search(
                query_embedding=query_emb,
                city=normalize_city(city),
                sentiment_filter=sentiment,
                top_k=top_k,
            )
            review_ids = [h["review_id"] for h in raw_hits if h.get("review_id")]
            sources = (
                {row["id"]: row for row in await pg.get_reviews_by_ids(review_ids)}
                if review_ids
                else {}
            )
            enriched: list[dict[str, Any]] = []
            for h in raw_hits:
                src = sources.get(h.get("review_id"), {})
                sec = src.get("timestamp_seconds")
                enriched.append(
                    {
                        "score": round(float(h.get("score") or 0.0), 4),
                        "dish_name": h.get("dish_name", ""),
                        "restaurant_name": h.get("restaurant_name", ""),
                        "city": h.get("city", ""),
                        "sentiment": h.get("sentiment", ""),
                        "up_name": src.get("up_name", ""),
                        "quote_verified": bool(src.get("quote_verified")),
                        "timestamp": format_timestamp(sec),
                        "video_url": video_url(src.get("video_bvid", ""), sec),
                        "quote": src.get("raw_text") or h.get("text", ""),
                        "review_id": h.get("review_id", ""),
                    }
                )
            summary["hits"] = enriched
    finally:
        if own_vector:
            vector.close()
        if own_pg:
            await pg.close()

    return summary


def _render_summary(summary: dict[str, Any], test_query: str = "") -> str:
    lines = [
        "=" * 64,
        f"FoodMCP 向量同步报告 [backend={summary['backend']}, model={summary['embedding_model']}]",
        "=" * 64,
        f"PG 评价总数: {summary['total_reviews']} | 已索引: {summary['already_indexed']} | "
        f"待同步: {summary['pending']} | 本次写入: {summary['synced']}"
        + (" [DRY-RUN]" if summary["dry_run"] else ""),
    ]
    if test_query.strip():
        lines.append("-" * 64)
        lines.append(f"语义检索实测: '{test_query.strip()}' (命中 {len(summary['hits'])} 条)")
        for idx, h in enumerate(summary["hits"], start=1):
            verified = "已核验" if h["quote_verified"] else "未核验"
            lines.append(
                f"  {idx}. [{h['score']:.4f}] {h['restaurant_name']} · {h['dish_name']} "
                f"({h['sentiment']} | UP:{h['up_name']} | {verified} {h['timestamp']})"
            )
            lines.append(f"     原话: {h['quote']}")
            if h["video_url"]:
                lines.append(f"     出处: {h['video_url']}")
    lines.append("=" * 64)
    return "\n".join(lines)


@click.command()
@click.option("--backend", type=click.Choice(["pgvector", "milvus"]), default=None, help="目标向量后端")
@click.option("--batch-size", default=32, type=int, help="批量调用 Embedding API 的每批大小")
@click.option("--force", is_flag=True, help="忽略已存在索引，全量重算并覆盖写入")
@click.option("--dry-run", is_flag=True, help="仅统计待同步数量，不调用 Embedding API")
@click.option("--test-query", default="", help="同步后立即执行一次自然语言语义检索实测")
@click.option("--city", default="", help="--test-query 的城市过滤")
@click.option(
    "--sentiment",
    type=click.Choice(["all", "recommended", "average", "avoid"]),
    default="all",
    help="--test-query 的情感倾向过滤",
)
@click.option("--top-k", default=5, type=int, help="--test-query 返回条数")
def main(
    backend: str | None,
    batch_size: int,
    force: bool,
    dry_run: bool,
    test_query: str,
    city: str,
    sentiment: str,
    top_k: int,
) -> None:
    """将 PostgreSQL 中的评价同步至向量库，并支持自然语言检索实测"""
    summary = asyncio.run(
        sync_and_search(
            backend=backend,
            batch_size=batch_size,
            force=force,
            dry_run=dry_run,
            test_query=test_query,
            city=city,
            sentiment=sentiment,
            top_k=top_k,
        )
    )
    click.echo(_render_summary(summary, test_query=test_query))


if __name__ == "__main__":
    main()
