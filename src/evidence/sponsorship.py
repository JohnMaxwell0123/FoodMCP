"""
商业合作 / 商单声明识别

第②a层"诚实"的基础信号：扫描视频标题、简介与字幕中的推广/合作/受邀声明，
同时通过否定词窗口避免将"无广""绝非商单""自费探店"误判为商单。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_SPONSOR_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?:本(?:期|条|次)?视频|本期)由.{1,25}?(?:赞助|独家冠名|特约|支持|出品)"
        r"|由.{1,20}?(?:赞助|独家冠名|特约赞助)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:商业合作|品牌合作|本期合作|推广合作|广告合作|含商业推广|含推广"
        r"|恰饭(?:视频)?|接广|商单|推广视频|广告植入)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:感谢.{0,20}?(?:邀请|招待|请客|赞助)"
        r"|受邀(?:探店|体验|试吃|品鉴)|品牌方邀请|商家邀请)",
        re.IGNORECASE,
    ),
)

_NEGATION_MARKERS: tuple[str, ...] = (
    "非", "无", "不是", "绝非", "并非", "没有",
    "绝不", "不接", "没收", "不恰", "拒绝", "自费", "不用",
)

# 口语自嘲/比喻前缀（仅用于转录文本：如"今天已经变成一期恰饭视频了，因为每个都好吃"）
_RHETORICAL_MARKERS: tuple[str, ...] = (
    "变成", "搞得像", "感觉像", "好像", "仿佛", "像是", "以为是", "别以为", "快成", "成了", "疑似",
)


@dataclass(frozen=True)
class SponsorshipCheck:
    """合作声明检测结果"""

    is_sponsored: bool
    signal: str = ""
    source: str = ""


def _has_negation_prefix(
    text: str,
    start: int,
    *,
    include_rhetorical: bool = False,
) -> bool:
    window = text[max(0, start - 14) : start]
    if any(neg in window for neg in _NEGATION_MARKERS):
        return True
    if include_rhetorical and any(rhet in window for rhet in _RHETORICAL_MARKERS):
        return True
    return False


def _snippet(text: str, start: int, end: int, pad: int = 12, max_len: int = 40) -> str:
    left = max(0, start - pad)
    right = min(len(text), end + pad)
    raw = " ".join(text[left:right].split())
    if len(raw) > max_len:
        return raw[:max_len] + "…"
    return raw


def detect_sponsorship(
    title: str = "",
    description: str = "",
    transcript_text: str = "",
) -> SponsorshipCheck:
    """
    从视频标题、简介与字幕中识别商业合作/受邀声明。

    返回命中的第一条非否定声明；未命中时返回 SponsorshipCheck(is_sponsored=False)。
    """
    sources = (
        ("title", title or ""),
        ("description", description or ""),
        ("transcript", transcript_text or ""),
    )
    for source_name, text in sources:
        if not text:
            continue
        for pattern in _SPONSOR_PATTERNS:
            for match in pattern.finditer(text):
                if _has_negation_prefix(
                    text, match.start(), include_rhetorical=(source_name == "transcript")
                ):
                    continue
                return SponsorshipCheck(
                    is_sponsored=True,
                    signal=_snippet(text, match.start(), match.end()),
                    source=source_name,
                )
    return SponsorshipCheck(is_sponsored=False)
