"""
Pipeline CLI 入口

用法:
  python -m scripts.run_pipeline --up-mid 12345 --city 北京 --limit 10
  python -m scripts.run_pipeline --up-mid 12345 --city 上海 --skip-store
"""

from __future__ import annotations

import asyncio
import sys

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

import click
from loguru import logger

from config.settings import settings


if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass


def setup_logging() -> None:
    """配置日志"""
    logger.remove()
    logger.add(
        sys.stderr,
        level=settings.log_level,
        format=(
            "<green>{time:HH:mm:ss}</green> | "
            "<level>{level: <8}</level> | "
            "<cyan>{name}</cyan>:<cyan>{function}</cyan> | "
            "<level>{message}</level>"
        ),
    )
    log_file = settings.data_dir / "pipeline.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    logger.add(str(log_file), rotation="10 MB", level="DEBUG")


@click.command()
@click.option("--up-mid", required=False, type=int, multiple=True, help="UP主的B站MID（可多次传入以批量采集）")
@click.option("--bvid", multiple=True, help="直接指定一个或多个 BV 号采集（可替代 --up-mid）")
@click.option("--city", default="", help="目标城市（用于数据标注）")
@click.option("--limit", default=20, type=int, help="最大处理视频数")
@click.option("--max-pages", default=2, type=int, help="拉取 UP 主视频列表的最大翻页数")
@click.option("--keyword", default="", help="按标题/简介关键词进一步筛选探店视频（如 北京）")
@click.option("--skip-store", is_flag=True, help="跳过数据库存储（调试模式）")
@click.option("--pg-only", is_flag=True, help="仅写入 PostgreSQL（跳过 Neo4j、Milvus 与 Embedding）")
@click.option("--resume/--no-resume", default=True, help="是否启用断点续传跳过已完成视频（默认启用）")
@click.option("--max-retries", default=3, type=int, help="单视频最大重试次数")
@click.option("--whisper-fallback", is_flag=True, help="无字幕视频启用音频下载 + Whisper 转写兜底")
@click.option("--status", is_flag=True, help="仅查询指定 UP主的历史任务处理状态统计")
def main(
    up_mid: tuple[int, ...],
    bvid: tuple[str, ...],
    city: str,
    limit: int,
    max_pages: int,
    keyword: str,
    skip_store: bool,
    pg_only: bool,
    resume: bool,
    max_retries: int,
    whisper_fallback: bool,
    status: bool,
) -> None:
    """B站探店视频数据 Pipeline"""
    setup_logging()

    if status:
        if not up_mid:
            raise click.UsageError("查询任务状态（--status）需要至少传入一个 --up-mid")
        asyncio.run(_show_status(up_mid, limit))
        return

    if not up_mid and not bvid:
        raise click.UsageError("请至少传入 --up-mid 或 --bvid")

    mids_str = ", ".join(str(m) for m in up_mid) if up_mid else "按指定 BV 号"
    logger.info("=" * 60)
    logger.info("B站探店视频 Pipeline")
    logger.info(f"  UP主MID: {mids_str}")
    if bvid:
        logger.info(f"  指定BV号: {', '.join(bvid)}")
    logger.info(f"  目标城市: {city or '自动识别（按餐厅推断）'}")
    if keyword:
        logger.info(f"  关键词过滤: {keyword}")
    logger.info(f"  最大视频数: {limit} (翻页上限: {max_pages})")
    logger.info(f"  存储模式: {'跳过存储' if skip_store else ('仅 PostgreSQL (--pg-only)' if pg_only else '三库全写')}")
    logger.info(f"  断点续传: {resume}")
    logger.info(f"  最大重试: {max_retries}")
    logger.info(f"  Whisper 兜底: {whisper_fallback}")
    logger.info("=" * 60)

    extra_kwargs: dict[str, object] = {}
    if pg_only:
        extra_kwargs["pg_only"] = pg_only
    if max_pages != 2:
        extra_kwargs["max_pages"] = max_pages
    if keyword:
        extra_kwargs["keyword"] = keyword
    if bvid:
        extra_kwargs["bvids"] = list(bvid)

    asyncio.run(
        _run(
            up_mid,
            city,
            limit,
            skip_store,
            resume,
            max_retries,
            whisper_fallback,
            **extra_kwargs,
        )
    )


async def _show_status(up_mids: tuple[int, ...], limit: int) -> None:
    """查询并展示指定 UP 主的历史任务状态"""
    from src.storage.pg_store import PostgresStore

    pg = PostgresStore()
    try:
        await pg.connect()
        for mid in up_mids:
            tasks = await pg.list_pipeline_tasks(up_mid=mid, limit=limit)

            click.echo("\n" + "=" * 80)
            click.echo(f"[UP主任务状态监控] MID: {mid} (共查询到 {len(tasks)} 条任务)")
            click.echo("=" * 80)

            if not tasks:
                click.echo("  暂无历史任务记录")
            else:
                for t in tasks:
                    st = t["status"]
                    icon = "[STORED]" if st in ("STORED", "done") else f"[{st}]"
                    err_info = f" (错误: {t['error_message']})" if t.get("error_message") else ""
                    click.echo(
                        f"  {icon:<10} [{t['bvid']}] {t['title'][:32]:<32} "
                        f"| 阶段: {t['stage']:<10} | 重试: {t['retry_count']} | "
                        f"餐厅: {t['restaurant_count']} | 菜品: {t['dish_count']} | "
                        f"原话可核对: {t.get('verified_quote_count') or 0}{err_info}"
                    )

            click.echo("=" * 80)
    finally:
        await pg.close()


async def _run(
    up_mids: tuple[int, ...],
    city: str,
    limit: int,
    skip_store: bool,
    resume: bool,
    max_retries: int,
    whisper_fallback: bool = False,
    *,
    pg_only: bool = False,
    max_pages: int = 2,
    keyword: str = "",
    bvids: list[str] | None = None,
) -> None:
    """异步运行 Pipeline"""
    from src.models.entities import TaskStatus
    from src.pipeline.runner import PipelineRunner

    runner = PipelineRunner(pg_only=pg_only)

    try:
        if not await runner.bilibili.check_credential():
            logger.warning(
                "B 站登录 Cookie 已失效，AI 字幕接口可能返回空列表；"
                "可运行 python -m scripts.refresh_bilibili_cookie 扫码刷新 .env"
            )
        if not skip_store:
            await runner.init_stores()

        all_tasks = []
        if bvids:
            all_tasks.extend(
                await runner.run(
                    up_mid=0,
                    city=city,
                    limit=limit,
                    skip_store=skip_store,
                    resume=resume,
                    max_retries=max_retries,
                    enable_whisper_fallback=whisper_fallback,
                    max_pages=max_pages,
                    keyword=keyword,
                    bvids=bvids,
                )
            )
        else:
            for idx, mid in enumerate(up_mids):
                tasks = await runner.run(
                    up_mid=mid,
                    city=city,
                    limit=limit,
                    skip_store=skip_store,
                    resume=resume,
                    max_retries=max_retries,
                    enable_whisper_fallback=whisper_fallback,
                    max_pages=max_pages,
                    keyword=keyword,
                )
                all_tasks.extend(tasks)
                if idx + 1 < len(up_mids):
                    await asyncio.sleep(2.0)

        # 打印汇总
        click.echo("\n" + "=" * 70)
        click.echo("[Pipeline Summary]")
        click.echo("=" * 70)

        for task in all_tasks:
            if task.status == TaskStatus.STORED:
                icon = "[STORED]"
            elif task.status == TaskStatus.SKIPPED:
                icon = "[SKIPPED]"
            elif task.status == TaskStatus.FAILED:
                icon = "[FAILED]"
            else:
                icon = f"[{task.status.value}]"

            rest_count = len(task.extraction.restaurants) if task.extraction else task.restaurant_count
            dish_count = (
                sum(len(r.dishes) for r in task.extraction.restaurants)
                if task.extraction
                else task.dish_count
            )
            extra = f" (错误: {task.error_message})" if task.error_message else ""
            click.echo(
                f"  {icon:<10} [{task.bvid}] {task.title[:30]:<30}"
                f" -> {rest_count} restaurants, {dish_count} dishes, "
                f"{task.verified_quote_count} verified quotes{extra}"
            )

        click.echo("=" * 70)

    finally:
        if not skip_store:
            await runner.close_stores()


if __name__ == "__main__":
    main()
