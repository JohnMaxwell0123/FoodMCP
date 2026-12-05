"""
B站音频流下载器

用于无字幕视频的 Whisper ASR 兜底转写：
只拉取最低带宽的纯音频流（m4a），减少带宽与磁盘占用。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
from bilibili_api import Credential, video
from loguru import logger

from config.settings import settings

_DEFAULT_HEADERS = {
    "Referer": "https://www.bilibili.com",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
}


def _select_audio_url(play_info: dict[str, Any]) -> str:
    """从 B 站 playurl 返回中提取音频流 URL（优先最低带宽 dash.audio）"""
    dash = play_info.get("dash") or {}
    audios = dash.get("audio") or []
    if audios:
        best = min(audios, key=lambda a: int(a.get("bandwidth") or 10**12))
        url = best.get("baseUrl") or best.get("base_url") or ""
        if url:
            return str(url)

    durls = play_info.get("durl") or []
    if durls and isinstance(durls[0], dict):
        return str(durls[0].get("url") or "")
    return ""


class BilibiliAudioDownloader:
    """B站视频音频流下载器"""

    def __init__(self, output_dir: Path | None = None) -> None:
        self.credential = Credential(
            sessdata=settings.bilibili.sessdata,
            bili_jct=settings.bilibili.bili_jct,
            buvid3=settings.bilibili.buvid3,
        )
        self.output_dir = output_dir or (settings.data_dir / "videos")
        self.output_dir.mkdir(parents=True, exist_ok=True)

    async def download_audio(self, bvid: str) -> Path | None:
        """下载指定视频的纯音频流至 {bvid}.m4a；失败返回 None"""
        target = self.output_dir / f"{bvid}.m4a"
        if target.exists() and target.stat().st_size > 0:
            logger.info(f"复用已缓存音频: {target}")
            return target

        tmp = self.output_dir / f"{bvid}.m4a.part"
        try:
            v = video.Video(bvid=bvid, credential=self.credential)
            play_info = await v.get_download_url(page_index=0)
            audio_url = _select_audio_url(play_info)
            if not audio_url:
                logger.warning(f"视频 {bvid} 未获取到音频流地址")
                return None

            async with httpx.AsyncClient(
                timeout=60.0, follow_redirects=True, headers=_DEFAULT_HEADERS
            ) as client:
                async with client.stream("GET", audio_url) as resp:
                    resp.raise_for_status()
                    with tmp.open("wb") as fh:
                        async for chunk in resp.aiter_bytes(chunk_size=65536):
                            if chunk:
                                fh.write(chunk)

            if not tmp.exists() or tmp.stat().st_size == 0:
                tmp.unlink(missing_ok=True)
                return None

            tmp.replace(target)
            logger.info(f"音频下载完成: {target}")
            return target
        except Exception as e:
            logger.warning(f"下载视频 {bvid} 音频失败: {e}")
            tmp.unlink(missing_ok=True)
            return None
