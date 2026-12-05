"""
原话核验与时间戳定位

LLM 抽取的 UP 主原话必须能在字幕里找到，才算可核对的证据；
对上的字幕片段起点就是这句话在视频里的时间点。

评测（src/eval/evaluator.py 的保真度）与入库（src/pipeline/runner.py）共用这里的匹配规则，
所以离线评测的保真率和线上每条评价的 quote_verified 是同一个口径。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from rapidfuzz import fuzz

from src.models.entities import TranscriptResult

# partial_ratio 阈值：容忍 ASR 切词差异与个别错字，但不接受改写
QUOTE_MATCH_THRESHOLD: float = 80.0
# 短于此长度的原话无法有意义地核验
MIN_QUOTE_CHARS: int = 3

_NON_WORD = re.compile(r"[^\w一-龥]")
_CHINA_TZ = timezone(timedelta(hours=8))


@dataclass(frozen=True)
class QuoteMatch:
    """原话与字幕的匹配结果"""

    checked: bool  # 原话足够长、参与了核验
    verified: bool  # 能在字幕中找到（精确或模糊）
    score: float = 0.0  # 0 ~ 100
    start_seconds: float | None = None  # 对上的字幕片段起点（秒），只有带时间轴的字幕才有
    match_start: int = -1  # 原话在去标点字幕文本中的字符起点
    dish_attributed: bool | None = None  # True=归属该菜，False=疑似串菜，None=未检测/无法判定


def normalize(text: str) -> str:
    """只保留文字，去掉标点与空白"""
    return _NON_WORD.sub("", text)


def _search(clean_quote: str, clean_text: str) -> tuple[float, int]:
    """返回 (匹配得分, 在 clean_text 中的起点)"""
    if not clean_quote or not clean_text:
        return 0.0, -1
    pos = clean_text.find(clean_quote)
    if pos >= 0:
        return 100.0, pos
    alignment = fuzz.partial_ratio_alignment(clean_quote, clean_text)
    return alignment.score, alignment.dest_start


def match_quote(quote: str, text: str) -> QuoteMatch:
    """核验原话是否出现在一段纯文本字幕中（不定位时间）"""
    quote = quote.strip()
    clean_quote = normalize(quote)
    if len(quote) < MIN_QUOTE_CHARS or not clean_quote:
        return QuoteMatch(checked=False, verified=False)

    score, pos = _search(clean_quote, normalize(text))
    return QuoteMatch(
        checked=True,
        verified=score >= QUOTE_MATCH_THRESHOLD,
        score=score,
        match_start=pos,
    )


def _dish_anchor_terms(dish_name: str) -> list[str]:
    """提取用于字幕定位的菜名锚点（完整名、去括号名及长菜名的核心后缀词）"""
    raw = (dish_name or "").strip()
    if not raw:
        return []
    no_paren = re.sub(r"[（(][^()（）]*[）)]", "", raw).strip()
    terms: list[str] = []
    for candidate in (normalize(raw), normalize(no_paren)):
        if len(candidate) >= 2 and candidate not in terms:
            terms.append(candidate)
    base = normalize(no_paren) or normalize(raw)
    if len(base) >= 4:
        for tail_len in (3, 2):
            tail = base[-tail_len:]
            if tail not in terms:
                terms.append(tail)
    return terms


def _locate_dish_positions(
    dish_name: str,
    clean_text: str,
    *,
    exclude_fallback_terms: set[str] | None = None,
) -> list[int]:
    """在去标点字幕文本中定位某道菜名出现的所有起点位置"""
    if not clean_text:
        return []
    terms = _dish_anchor_terms(dish_name)
    if not terms:
        return []

    positions: list[int] = []
    # 优先用完整名/去括号名精确匹配；未命中再用核心后缀词；最后兜底模糊匹配
    for term in terms[:2]:
        start = 0
        while True:
            idx = clean_text.find(term, start)
            if idx < 0:
                break
            positions.append(idx)
            start = idx + 1
        if positions:
            return sorted(set(positions))

    for term in terms[2:]:
        if exclude_fallback_terms and term in exclude_fallback_terms:
            continue
        start = 0
        while True:
            idx = clean_text.find(term, start)
            if idx < 0:
                break
            positions.append(idx)
            start = idx + 1
        if positions:
            return sorted(set(positions))

    alignment = fuzz.partial_ratio_alignment(terms[0], clean_text)
    if alignment.score >= 75.0:
        return [alignment.dest_start]
    return []


def _assess_dish_attribution(
    dish_name: str,
    quote: str,
    quote_pos: int,
    clean_text: str,
    peer_dish_names: list[str] | None = None,
) -> bool | None:
    """基于菜名锚点与原话位置窗口判断原话是否归属该菜品"""
    if quote_pos < 0 or not clean_text or not dish_name:
        return None

    clean_quote = normalize(quote)
    self_primary = _dish_anchor_terms(dish_name)[:2]
    peer_norms = {
        normalize(peer)
        for peer in (peer_dish_names or [])
        if normalize(peer) and normalize(peer) != normalize(dish_name)
    }
    # 原话本身直接点名了当前菜品（且未同时点名包含该主名的同店其他菜品），即使字幕菜名有 ASR 错字也归属为真
    for t in self_primary:
        if t in clean_quote:
            shadowed_by_peer = any(
                t != pn and t in pn and pn in clean_quote for pn in peer_norms
            )
            if not shadowed_by_peer:
                return True

    self_positions = _locate_dish_positions(dish_name, clean_text)
    if not self_positions:
        return None

    self_norm = normalize(dish_name)
    self_short_terms = {t for t in _dish_anchor_terms(dish_name) if len(t) <= 3}
    peer_positions: list[int] = []
    seen_peers: set[str] = set()
    for peer in peer_dish_names or []:
        peer_norm = normalize(peer)
        if not peer_norm or peer_norm == self_norm or peer_norm in seen_peers:
            continue
        seen_peers.add(peer_norm)
        peer_positions.extend(
            _locate_dish_positions(peer, clean_text, exclude_fallback_terms=self_short_terms)
        )

    quote_end = quote_pos + len(normalize(quote))

    # 原话内部直接点名该菜品
    if any(quote_pos <= p < quote_end for p in self_positions):
        return True

    pre_self = [p for p in self_positions if quote_pos - 260 <= p < quote_end]
    pre_peer = [p for p in peer_positions if quote_pos - 260 <= p < quote_end]
    best_self_pre = max(pre_self) if pre_self else None
    best_peer_pre = max(pre_peer) if pre_peer else None

    if best_self_pre is not None:
        if best_peer_pre is None or best_self_pre >= best_peer_pre:
            return True
        return False

    # 先夸/贬后点名的句式（如"太嫩了，这个清蒸鱼"），且此前窗口无其他菜名抢占
    if best_peer_pre is None and any(quote_pos < p <= quote_end + 40 for p in self_positions):
        return True

    if best_peer_pre is not None:
        return False

    if not peer_positions:
        return True
    return None


def check_dish_attribution(
    dish_name: str,
    quote: str,
    text: str,
    peer_dish_names: list[str] | None = None,
) -> QuoteMatch:
    """
    核验原话是否存在于字幕中，并检查原话在上下文窗口内是否确实归属该菜品（防串菜/张冠李戴）。
    """
    match = match_quote(quote, text)
    if not match.checked or not match.verified or match.match_start < 0:
        return match

    attributed = _assess_dish_attribution(
        dish_name=dish_name,
        quote=quote,
        quote_pos=match.match_start,
        clean_text=normalize(text),
        peer_dish_names=peer_dish_names,
    )
    return replace(match, dish_attributed=attributed)


def locate_quote(
    quote: str,
    transcript: TranscriptResult | None,
    *,
    dish_name: str = "",
    peer_dish_names: list[str] | None = None,
) -> QuoteMatch:
    """
    在字幕中定位原话；传入 dish_name 时同步执行菜品归属核验（防串菜）。

    有时间轴时返回对上的字幕片段起点；只有纯文本时退化为 match_quote / check_dish_attribution。
    """
    if transcript is None:
        return QuoteMatch(checked=False, verified=False)
    if not transcript.segments:
        text = transcript.to_full_text()
        if not dish_name:
            return match_quote(quote, text)
        m = check_dish_attribution(dish_name, quote, text, peer_dish_names)
        if m.dish_attributed is False:
            return replace(m, verified=False, start_seconds=None)
        return m

    quote = quote.strip()
    clean_quote = normalize(quote)
    if len(quote) < MIN_QUOTE_CHARS or not clean_quote:
        return QuoteMatch(checked=False, verified=False)

    # 拼接去标点后的字幕，并记录每个片段在拼接文本中的起点
    parts: list[str] = []
    offsets: list[tuple[int, float]] = []
    cursor = 0
    for seg in transcript.segments:
        clean = normalize(seg.text)
        if not clean:
            continue
        offsets.append((cursor, seg.start))
        parts.append(clean)
        cursor += len(clean)

    clean_joined = "".join(parts)
    score, pos = _search(clean_quote, clean_joined)
    if score < QUOTE_MATCH_THRESHOLD:
        return QuoteMatch(checked=True, verified=False, score=score, match_start=pos)

    attributed: bool | None = None
    if dish_name:
        attributed = _assess_dish_attribution(
            dish_name=dish_name,
            quote=quote,
            quote_pos=pos,
            clean_text=clean_joined,
            peer_dish_names=peer_dish_names,
        )
        if attributed is False:
            return QuoteMatch(
                checked=True,
                verified=False,
                score=score,
                start_seconds=None,
                match_start=pos,
                dish_attributed=False,
            )

    start_seconds = None
    for offset, seg_start in offsets:
        if offset > pos:
            break
        start_seconds = seg_start
    return QuoteMatch(
        checked=True,
        verified=True,
        score=score,
        start_seconds=start_seconds,
        match_start=pos,
        dish_attributed=attributed,
    )


def format_timestamp(seconds: float | None) -> str:
    """秒数 → mm:ss（超过一小时为 h:mm:ss）"""
    if seconds is None:
        return ""
    total = int(seconds)
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def video_url(bvid: str, seconds: float | None = None) -> str:
    """B 站视频链接；带秒数时可直接跳到原话所在的时间点"""
    if not bvid:
        return ""
    url = f"https://www.bilibili.com/video/{bvid}"
    if seconds is not None:
        url += f"?t={int(seconds)}"
    return url


def published_date(raw: str | int | None) -> str:
    """B 站发布时间（Unix 秒，或已格式化的日期）→ YYYY-MM-DD（北京时间）"""
    if raw is None:
        return ""
    text = str(raw).strip()
    if not text:
        return ""
    if text.isdigit():
        return datetime.fromtimestamp(int(text), tz=_CHINA_TZ).strftime("%Y-%m-%d")
    return text[:10]
