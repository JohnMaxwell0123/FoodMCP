"""
端到端 Pipeline 编排

完整流程:
  1. 获取UP主视频列表
  2. 筛选探店类视频
  3. 提取/转写字幕
  4. LLM信息抽取
  5. 数据存储（PG + Neo4j + Milvus）
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from loguru import logger

from config.settings import settings
from src.collector.bilibili_client import BilibiliClient
from src.collector.subtitle_extractor import SubtitleExtractor
from src.collector.video_filter import VideoFilter
from src.evidence.cuisine import normalize_cuisine
from src.evidence.quotes import format_timestamp, locate_quote, published_date
from src.evidence.sponsorship import detect_sponsorship
from src.extractor.llm_client import LLMClient
from src.models.entities import (
    Dish, ExtractionResult, PipelineTask, Restaurant,
    Review, Sentiment, TaskStatus, TranscriptResult, UPMaster, VideoInfo, AspectReview,
    make_review_id,
)
from src.storage.pg_store import PostgresStore
from src.storage.neo4j_store import Neo4jStore
from src.storage.vector_store import VectorStore
from src.geocode.amap_client import AmapClient, infer_city, normalize_city


class PipelineRunner:
    """数据处理 Pipeline"""

    def __init__(self) -> None:
        self.bilibili = BilibiliClient()
        self.subtitle_extractor = SubtitleExtractor()
        self.video_filter = VideoFilter()
        self.llm = LLMClient()
        self.pg = PostgresStore()
        self.neo4j = Neo4jStore()
        self.vector = VectorStore()
        self.amap = AmapClient()
        self._audio_downloader = None
        self._whisper = None

    async def _transcribe_with_whisper(self, bvid: str) -> TranscriptResult | None:
        """无字幕视频兜底：下载音频流并用 Whisper 转写"""
        if self._audio_downloader is None:
            from src.collector.audio_downloader import BilibiliAudioDownloader

            self._audio_downloader = BilibiliAudioDownloader()
        if self._whisper is None:
            from src.transcriber.whisper_transcriber import WhisperTranscriber

            self._whisper = WhisperTranscriber()

        audio_path = await self._audio_downloader.download_audio(bvid)
        if not audio_path:
            return None
        transcript = await asyncio.to_thread(self._whisper.transcribe_for_video, bvid, audio_path)
        if not transcript.full_text and not transcript.segments:
            return None
        return transcript

    async def init_stores(self) -> None:
        """初始化所有存储后端"""
        await self.pg.connect()
        await self.pg.init_tables()
        await self.neo4j.connect()
        await self.neo4j.init_constraints()
        self.vector.connect()
        self.vector.init_collection()
        logger.info("所有存储后端初始化完成")

    async def close_stores(self) -> None:
        """关闭所有存储后端"""
        await self.pg.close()
        await self.neo4j.close()
        self.vector.close()

    async def run(
        self,
        up_mid: int,
        city: str = "",
        limit: int = 20,
        skip_store: bool = False,
        resume: bool = True,
        max_retries: int = 3,
        enable_whisper_fallback: bool = False,
    ) -> list[PipelineTask]:
        """
        运行完整 Pipeline

        Args:
            up_mid: UP主MID
            city: 目标城市（用于数据标注）
            limit: 最大处理视频数
            skip_store: 是否跳过数据库存储（调试用）
            resume: 是否启用断点续传（跳过已成功落盘的视频）
            max_retries: 单视频最大重试次数（指数退避）

        Returns:
            处理任务列表
        """
        settings.ensure_data_dirs()
        city = normalize_city(city)

        logger.info(
            f"=== Pipeline 启动: UP主={up_mid}, 城市={city}, 限制={limit}, 续传={resume} ==="
        )

        # Step 1: 获取视频列表
        logger.info("Step 1: 获取视频列表...")
        all_videos = await self.bilibili.get_up_videos(mid=up_mid, max_pages=2)
        logger.info(f"获取到 {len(all_videos)} 个视频")

        # Step 2: 筛选探店视频
        logger.info("Step 2: 筛选探店视频...")
        food_videos = self.video_filter.filter_videos(all_videos)
        food_videos = food_videos[:limit]
        logger.info(f"筛选出 {len(food_videos)} 个探店视频")

        if not food_videos:
            logger.warning("未找到探店视频，Pipeline 结束")
            return []

        # 获取历史已完成任务（断点续传快速判断）
        completed_bvids: set[str] = set()
        if resume and not skip_store:
            try:
                completed_bvids = await self.pg.get_completed_bvids(up_mid=up_mid)
                if completed_bvids:
                    logger.info(f"[RESUME] 发现 {len(completed_bvids)} 个历史已完成视频，将自动跳过")
            except Exception as e:
                logger.warning(f"[RESUME] 获取历史已完成视频列表失败，将正常处理: {e}")

        # Step 3 & 4 & 5: 逐个处理视频
        tasks: list[PipelineTask] = []
        for i, video in enumerate(food_videos):
            logger.info(f"--- 处理视频 [{i+1}/{len(food_videos)}]: {video.title} ({video.bvid}) ---")

            # 1. 检查断点续传跳过
            if resume and video.bvid in completed_bvids:
                logger.info(f"[RESUME] 视频 {video.bvid} 历史已落盘 (STORED)，断点续传跳过")
                skipped_task = PipelineTask(
                    video=video,
                    status=TaskStatus.SKIPPED,
                    stage="resumed",
                )
                tasks.append(skipped_task)
                continue

            task = PipelineTask(video=video, status=TaskStatus.PROCESSING, stage="init")
            if not skip_store:
                try:
                    await self.pg.upsert_pipeline_task(task)
                except Exception as e:
                    logger.warning(f"更新任务初始状态失败: {e}")

            # 2. 带有重试与指数退避的处理循环
            for attempt in range(1, max_retries + 1):
                try:
                    # Step 3: 提取字幕
                    task.stage = "subtitle"
                    transcript = await self.subtitle_extractor.extract(video.bvid)
                    task.transcript = transcript
                    task.transcript_source = transcript.source or ""

                    if not transcript.full_text and not transcript.segments:
                        if enable_whisper_fallback:
                            logger.info(f"视频 {video.bvid} 无可用字幕，启用 Whisper 兜底转写...")
                            whisper_res = await self._transcribe_with_whisper(video.bvid)
                            if whisper_res:
                                transcript = whisper_res
                                task.transcript = transcript
                                task.transcript_source = transcript.source or "whisper"

                    if not transcript.full_text and not transcript.segments:
                        logger.warning(f"视频 {video.bvid} 无可用字幕，跳过")
                        task.status = TaskStatus.FAILED
                        task.stage = "subtitle"
                        task.error_message = "无可用字幕"
                        if not skip_store:
                            await self.pg.upsert_pipeline_task(task)
                        break

                    task.status = TaskStatus.SUBTITLE_EXTRACTED
                    if not skip_store:
                        await self.pg.upsert_pipeline_task(task)

                    # Step 4: LLM 信息抽取
                    task.stage = "llm"
                    text = transcript.to_full_text()
                    extraction = await self.llm.extract_from_transcript(
                        up_name=video.up_name,
                        video_title=video.title,
                        transcript_text=text,
                    )
                    task.extraction = extraction

                    # LLM 客户端内部已带重试；仍失败时标记 FAILED（下次运行会重新处理），
                    # 而不是当作"抽到 0 家餐厅"落盘——否则断点续传会永久跳过这个视频
                    if extraction.error:
                        logger.warning(f"视频 {video.bvid} 信息抽取失败: {extraction.error}")
                        task.status = TaskStatus.FAILED
                        task.error_message = extraction.error
                        if not skip_store:
                            await self.pg.upsert_pipeline_task(task)
                        break

                    task.status = TaskStatus.EXTRACTED
                    if not skip_store:
                        await self.pg.upsert_pipeline_task(task)

                    # Step 5: 存储
                    if not skip_store:
                        task.stage = "storage"
                        if extraction.restaurants:
                            task.verified_quote_count = await self._store_extraction(
                                video=video, extraction=extraction, city=city,
                                transcript=transcript,
                            )
                            task.restaurant_count = len(extraction.restaurants)
                            task.dish_count = sum(len(r.dishes) for r in extraction.restaurants)
                        task.status = TaskStatus.STORED
                        task.stage = "completed"
                        await self.pg.upsert_pipeline_task(task)
                    else:
                        task.status = TaskStatus.STORED
                        task.stage = "completed"

                    break

                except Exception as e:
                    task.retry_count = attempt
                    task.error_message = str(e)
                    logger.error(f"处理视频 {video.bvid} 失败 (尝试 {attempt}/{max_retries}): {e}")

                    if attempt < max_retries:
                        backoff = 2.0 ** attempt
                        logger.info(f"等待 {backoff:.1f}s 后进行指数退避重试...")
                        await asyncio.sleep(backoff)
                    else:
                        task.status = TaskStatus.FAILED
                        if not skip_store:
                            try:
                                await self.pg.upsert_pipeline_task(task)
                            except Exception as store_err:
                                logger.warning(f"写入失败任务记录异常: {store_err}")

            tasks.append(task)
            # 礼貌性延迟防止触发 B 站 412
            await asyncio.sleep(2.0)

        # 汇总统计
        stored_count = sum(1 for t in tasks if t.status == TaskStatus.STORED)
        skipped_count = sum(1 for t in tasks if t.status == TaskStatus.SKIPPED)
        failed_count = sum(1 for t in tasks if t.status == TaskStatus.FAILED)
        total_restaurants = sum(
            len(t.extraction.restaurants) for t in tasks
            if t.extraction and t.extraction.restaurants
        )
        total_dishes = sum(
            sum(len(r.dishes) for r in t.extraction.restaurants)
            for t in tasks if t.extraction and t.extraction.restaurants
        )
        stored = [t for t in tasks if t.status == TaskStatus.STORED]
        stored_dishes = sum(t.dish_count for t in stored)
        verified_quotes = sum(t.verified_quote_count for t in stored)
        verifiable_rate = (
            f"{verified_quotes / stored_dishes * 100:.1f}%" if stored_dishes else "N/A"
        )

        logger.info(
            f"=== Pipeline 完成 ===\n"
            f"  总任务数: {len(tasks)}\n"
            f"  落盘成功: {stored_count}\n"
            f"  断点跳过: {skipped_count}\n"
            f"  处理失败: {failed_count}\n"
            f"  累计提取: {total_restaurants} 个餐厅, {total_dishes} 道菜品\n"
            f"  原话可核对: {verified_quotes}/{stored_dishes} (可核对率 {verifiable_rate})"
        )

        # 保存报告
        self._save_report(tasks)

        return tasks

    async def _store_extraction(
        self,
        video: VideoInfo,
        extraction: ExtractionResult,
        city: str,
        transcript: TranscriptResult | None = None,
    ) -> int:
        """
        将提取结果存储到三个数据库

        每条原话入库前先对回字幕：对上的记为已核验，并以对上的字幕片段起点作为视频内时间点
        （LLM 看不到时间轴，它给的时间不可信）。

        Returns:
            原话能在字幕中找到的菜品数
        """
        verified_count = 0
        video_date = published_date(video.publish_date)
        sponsorship = detect_sponsorship(
            title=video.title,
            description=video.description,
            transcript_text=transcript.to_full_text() if transcript else "",
        )
        if sponsorship.is_sponsored:
            logger.info(
                f"视频 {video.bvid} 检测到合作/推广声明 ({sponsorship.source}): {sponsorship.signal}"
            )

        # 确保UP主存在
        up = UPMaster(bilibili_uid=video.up_mid, name=video.up_name)
        existing = await self.pg.find_up_master_by_uid(video.up_mid)
        if existing:
            up.id = existing["id"]
        await self.pg.upsert_up_master(up)
        await self.neo4j.merge_up_master(up)

        for ext_rest in extraction.restaurants:
            # 按餐厅地址/标题优先推断城市，避免全局 --city 标错跨城探店
            rest_city = self._infer_restaurant_city(ext_rest.location, video.title, city)
            cuisine = normalize_cuisine(ext_rest.cuisine_type)

            # 存储餐厅
            restaurant = Restaurant(
                name=ext_rest.name,
                city=rest_city or "未知",
                address=ext_rest.location,
                cuisine_type=cuisine,
            )
            existing_rest = await self.pg.find_restaurant_by_name(ext_rest.name, rest_city)
            if existing_rest:
                restaurant.id = existing_rest["id"]
            await self.pg.upsert_restaurant(restaurant)

            # 通过高德 API 补全精确地址
            geo = await self.amap.resolve_address(
                name=ext_rest.name,
                location_hint=ext_rest.location,
                city=rest_city,
            )
            if geo:
                geo_city = normalize_city(geo.city)
                await self.pg.update_restaurant_geo(
                    restaurant_id=restaurant.id,
                    address=geo.address,
                    city=geo_city,
                    district=geo.district,
                    latitude=geo.latitude,
                    longitude=geo.longitude,
                    geo_verified=geo.is_verified,
                )
                restaurant.address = geo.address
                restaurant.city = geo_city
                restaurant.latitude = geo.latitude
                restaurant.longitude = geo.longitude
                restaurant.geo_verified = geo.is_verified

            await self.neo4j.merge_restaurant(restaurant)

            dish_names = [d.name for d in ext_rest.dishes]
            for ext_dish in ext_rest.dishes:
                # 存储菜品
                sentiment_map = {"推荐": 0.8, "一般": 0.0, "踩雷": -0.8}
                dish = Dish(
                    name=ext_dish.name,
                    restaurant_id=restaurant.id,
                    price=float(ext_dish.price) if ext_dish.price.replace(".", "").isdigit() else None,
                    avg_sentiment=sentiment_map.get(ext_dish.verdict, 0.0),
                )
                persisted_dish_id = await self.pg.upsert_dish(dish)
                dish.id = persisted_dish_id  # 统一使用已持久化的唯一 ID

                # 存储评价
                sentiment_enum = {
                    "推荐": Sentiment.RECOMMENDED,
                    "一般": Sentiment.AVERAGE,
                    "踩雷": Sentiment.AVOID,
                }.get(ext_dish.verdict, Sentiment.AVERAGE)

                aspects = AspectReview(**{
                    k: v for k, v in ext_dish.aspects.items()
                    if k in ("taste", "texture", "portion", "presentation", "value")
                })

                match = locate_quote(
                    ext_dish.original_quote,
                    transcript,
                    dish_name=ext_dish.name,
                    peer_dish_names=[n for n in dish_names if n != ext_dish.name],
                )
                if match.verified:
                    verified_count += 1
                elif match.dish_attributed is False:
                    logger.info(f"原话疑似串菜归属不符（标记为未核验）: {ext_dish.name}")
                else:
                    logger.info(f"原话未能在字幕中找到（标记为未核验）: {ext_dish.name}")

                review = Review(
                    id=make_review_id(up.id, dish.id, video.bvid),
                    up_master_id=up.id,
                    dish_id=dish.id,
                    restaurant_id=restaurant.id,
                    video_bvid=video.bvid,
                    timestamp=format_timestamp(match.start_seconds),
                    timestamp_seconds=match.start_seconds,
                    quote_verified=match.verified,
                    video_published_at=video_date,
                    is_sponsored=sponsorship.is_sponsored,
                    sponsorship_signal=sponsorship.signal,
                    raw_text=ext_dish.original_quote,
                    sentiment=sentiment_enum,
                    sentiment_score=sentiment_map.get(ext_dish.verdict, 0.0),
                    aspects=aspects,
                )
                await self.pg.insert_review(review)
                # 多UP主评价按真实均值聚合，再同步到图谱节点
                dish.avg_sentiment = await self.pg.refresh_dish_sentiment(dish.id)
                await self.neo4j.merge_dish(dish, restaurant.id)
                await self.neo4j.create_review_relations(review, video.bvid)

                # 存储向量（主键与 review.id 绑定，保证重跑幂等）
                try:
                    embedding_text = f"{ext_dish.name}: {ext_dish.original_quote}"
                    embedding = await self.llm.get_embedding(embedding_text)
                    self.vector.insert([{
                        "id": review.id,
                        "review_id": review.id,
                        "dish_name": ext_dish.name,
                        "restaurant_name": ext_rest.name,
                        # 与 PG 用同一个城市（未传 --city 时取地理编码结果），否则语义检索永远搜不到
                        "city": restaurant.city if restaurant.city != "未知" else "",
                        "sentiment": ext_dish.verdict,
                        "text": embedding_text[:2000],
                        "embedding": embedding,
                    }])
                except Exception as e:
                    logger.warning(f"向量存储失败: {e}")

        return verified_count

    @staticmethod
    def _guess_city_from_location(location: str) -> str:
        """从位置文本中提取城市名"""
        return infer_city(location)

    @staticmethod
    def _infer_restaurant_city(
        ext_location: str,
        video_title: str,
        fallback_city: str,
    ) -> str:
        """按餐厅定位 → 视频标题 → 运行参数兜底的优先级推断城市"""
        return (
            infer_city(ext_location)
            or infer_city(video_title)
            or normalize_city(fallback_city)
            or ""
        )

    def _save_report(self, tasks: list[PipelineTask]) -> None:
        """保存 Pipeline 运行报告"""
        report_dir = settings.data_dir / "extractions"
        report_dir.mkdir(parents=True, exist_ok=True)

        report = []
        for task in tasks:
            status_str = task.status.value if isinstance(task.status, TaskStatus) else str(task.status)
            entry = {
                "bvid": task.bvid or (task.video.bvid if task.video else ""),
                "title": task.title or (task.video.title if task.video else ""),
                "status": status_str,
                "stage": task.stage,
                "retry_count": task.retry_count,
                "error": task.error_message,
                "restaurant_count": task.restaurant_count,
                "dish_count": task.dish_count,
                "verified_quote_count": task.verified_quote_count,
            }
            if task.extraction:
                entry["restaurants"] = [
                    r.model_dump() for r in task.extraction.restaurants
                ]
                entry["confidence"] = task.extraction.confidence
            report.append(entry)

        report_file = report_dir / "pipeline_report.json"
        report_file.write_text(
            json.dumps(report, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        logger.info(f"Pipeline 报告已保存: {report_file}")
