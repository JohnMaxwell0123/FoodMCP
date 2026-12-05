"""
Whisper ASR 语音转写

功能：
  - 使用 OpenAI Whisper 模型对无字幕视频进行语音转写
  - 支持本地 GPU 推理或远程 API 调用
  - 输出带时间戳的字幕片段
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from loguru import logger

from config.settings import settings
from src.models.entities import SubtitleSegment, TranscriptResult


class WhisperTranscriber:
    """Whisper 语音转写器"""

    def __init__(
        self,
        model_name: str | None = None,
        device: str | None = None,
        cache_dir: Path | None = None,
        *,
        provider: Literal["local", "api"] | None = None,
        download_root: str | Path | None = None,
        api_key: str | None = None,
        api_base_url: str | None = None,
    ) -> None:
        """
        Args:
            model_name: Whisper 模型名称 (tiny/base/small/medium/large-v3/large-v3-turbo 或云端 ASR 模型名)
            device: 推理设备 (auto/cuda/cpu)
            cache_dir: 转写结果缓存目录
            provider: 转写后端 ("local"=本地 Whisper，"api"=OpenAI 兼容音频转写接口)
            download_root: 本地模型权重下载缓存目录（留空使用 Whisper 默认目录）
            api_key: provider="api" 时的 API Key（留空回退 OPENAI_API_KEY）
            api_base_url: provider="api" 时的 Base URL
        """
        self.provider: str = provider or settings.whisper.provider
        self.model_name = model_name or settings.whisper.model
        self.device = device or settings.whisper.device
        raw_root = download_root if download_root is not None else settings.whisper.download_root
        self.download_root = str(raw_root).strip() if raw_root else ""
        self.api_key = api_key if api_key is not None else settings.whisper.api_key
        self.api_base_url = (
            api_base_url if api_base_url is not None else settings.whisper.api_base_url
        )
        self.cache_dir = cache_dir or (settings.data_dir / "transcripts")
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._model = None

    def _resolve_device(self) -> str:
        """探测可用推理设备；CUDA 不可用时自动降级为 cpu 避免本地兜底崩溃"""
        req = (self.device or "auto").strip().lower()
        cuda_ok = False
        try:
            import torch

            cuda_ok = bool(torch.cuda.is_available())
        except Exception:
            cuda_ok = False

        if req == "auto":
            return "cuda" if cuda_ok else "cpu"
        if req.startswith("cuda") and not cuda_ok:
            logger.warning("配置要求 cuda 但当前环境无可用 GPU，自动降级为 cpu 推理")
            return "cpu"
        return self.device

    def _load_model(self):
        """延迟加载 Whisper 模型（避免未使用时占用显存）"""
        if self._model is None:
            try:
                import whisper

                resolved_device = self._resolve_device()
                if self.download_root:
                    Path(self.download_root).mkdir(parents=True, exist_ok=True)
                logger.info(
                    f"加载 Whisper 模型: {self.model_name} "
                    f"(device={resolved_device}, download_root={self.download_root or 'default'})"
                )
                kwargs: dict = {"device": resolved_device}
                if self.download_root:
                    kwargs["download_root"] = self.download_root
                self._model = whisper.load_model(self.model_name, **kwargs)
                logger.info("Whisper 模型加载完成")
            except ImportError:
                logger.error("whisper 未安装，请运行: pip install openai-whisper")
                raise
            except Exception as e:
                logger.error(f"Whisper 模型加载失败: {e}")
                raise

    def _transcribe_via_api(self, audio_path: Path) -> TranscriptResult:
        """通过 OpenAI 兼容音频转写 API（如 Groq / SiliconFlow / 百炼）生成带时间戳字幕"""
        try:
            from openai import OpenAI

            key = self.api_key or settings.llm.openai_api_key
            client_kwargs: dict = {"api_key": key}
            if self.api_base_url:
                client_kwargs["base_url"] = self.api_base_url
            client = OpenAI(**client_kwargs)

            with audio_path.open("rb") as audio_file:
                resp = client.audio.transcriptions.create(
                    model=self.model_name,
                    file=audio_file,
                    language="zh",
                    response_format="verbose_json",
                    timestamp_granularities=["segment"],
                )

            raw_segments = getattr(resp, "segments", None)
            if raw_segments is None and isinstance(resp, dict):
                raw_segments = resp.get("segments", [])
            segments: list[SubtitleSegment] = []
            for seg in raw_segments or []:
                start = seg.get("start", 0.0) if isinstance(seg, dict) else getattr(seg, "start", 0.0)
                end = seg.get("end", 0.0) if isinstance(seg, dict) else getattr(seg, "end", 0.0)
                text = seg.get("text", "") if isinstance(seg, dict) else getattr(seg, "text", "")
                clean = str(text or "").strip()
                if clean:
                    segments.append(SubtitleSegment(start=float(start), end=float(end), text=clean))

            full_text = getattr(resp, "text", None)
            if full_text is None and isinstance(resp, dict):
                full_text = resp.get("text", "")
            transcript = TranscriptResult(
                video_bvid=audio_path.stem,
                source="asr_api",
                language="zh",
                segments=segments,
                full_text=str(full_text or "").strip() or " ".join(s.text for s in segments),
            )
            self._save_cache(audio_path.stem, transcript)
            logger.info(
                f"云端 ASR 转写完成: {audio_path.stem} "
                f"(片段数={len(segments)}, 总字数={len(transcript.full_text)})"
            )
            return transcript
        except Exception as e:
            logger.error(f"云端 ASR 转写失败 [{audio_path.stem}]: {e}")
            return TranscriptResult(
                video_bvid=audio_path.stem,
                source="asr_api",
            )

    def transcribe(self, audio_path: str | Path) -> TranscriptResult:
        """
        转写音频文件

        Args:
            audio_path: 音频文件路径（支持 mp3/wav/m4a 等）

        Returns:
            TranscriptResult
        """
        audio_path = Path(audio_path)
        if not audio_path.exists():
            logger.error(f"音频文件不存在: {audio_path}")
            return TranscriptResult(
                video_bvid=audio_path.stem,
                source="asr_api" if self.provider == "api" else "whisper",
            )

        # 检查缓存
        cached = self._load_cache(audio_path.stem)
        if cached:
            logger.info(f"从缓存加载转写结果: {audio_path.stem}")
            return cached

        if self.provider == "api":
            return self._transcribe_via_api(audio_path)

        # 加载模型并转写
        self._load_model()
        logger.info(f"开始转写: {audio_path}")

        try:
            result = self._model.transcribe(
                str(audio_path),
                language="zh",
                task="transcribe",
                verbose=False,
            )
        except Exception as e:
            logger.error(f"转写失败: {e}")
            return TranscriptResult(
                video_bvid=audio_path.stem,
                source="whisper",
            )

        # 解析结果
        segments = []
        for seg in result.get("segments", []):
            segments.append(
                SubtitleSegment(
                    start=seg["start"],
                    end=seg["end"],
                    text=seg["text"].strip(),
                )
            )

        transcript = TranscriptResult(
            video_bvid=audio_path.stem,
            source="whisper",
            language="zh",
            segments=segments,
            full_text=result.get("text", "").strip(),
        )

        # 缓存结果
        self._save_cache(audio_path.stem, transcript)
        logger.info(
            f"转写完成: {audio_path.stem} "
            f"(片段数={len(segments)}, 总字数={len(transcript.full_text)})"
        )

        return transcript

    def transcribe_for_video(self, bvid: str, audio_path: str | Path) -> TranscriptResult:
        """
        为指定视频转写音频

        Args:
            bvid: 视频BV号
            audio_path: 音频文件路径

        Returns:
            TranscriptResult (带正确的 video_bvid)
        """
        result = self.transcribe(audio_path)
        result.video_bvid = bvid
        return result

    def _load_cache(self, key: str) -> TranscriptResult | None:
        """从缓存加载转写结果"""
        cache_file = self.cache_dir / f"{key}.json"
        if cache_file.exists():
            try:
                data = json.loads(cache_file.read_text(encoding="utf-8"))
                return TranscriptResult(**data)
            except Exception:
                return None
        return None

    def _save_cache(self, key: str, result: TranscriptResult) -> None:
        """缓存转写结果"""
        cache_file = self.cache_dir / f"{key}.json"
        try:
            cache_file.write_text(
                result.model_dump_json(indent=2),
                encoding="utf-8",
            )
        except Exception as e:
            logger.warning(f"缓存转写结果失败 [{key}]: {e}")
