"""证据层：原话核验、时间戳定位、多 UP 主证据汇总、餐后反馈汇总、菜系与来源可信"""

from src.evidence.consensus import classify_dish, summarize_dishes
from src.evidence.credibility import (
    compute_up_credibility,
    leave_one_out_agreement,
    leave_one_out_for_up,
)
from src.evidence.cuisine import normalize_cuisine
from src.evidence.feedback import (
    OUTCOME_TO_VERDICT,
    diner_feedback_counts,
    north_star,
    summarize_personal_alignment,
    summarize_up_feedback,
)
from src.evidence.quotes import (
    QuoteMatch,
    check_dish_attribution,
    format_timestamp,
    locate_quote,
    match_quote,
    published_date,
    video_url,
)
from src.evidence.sponsorship import SponsorshipCheck, detect_sponsorship

__all__ = [
    "OUTCOME_TO_VERDICT",
    "QuoteMatch",
    "SponsorshipCheck",
    "check_dish_attribution",
    "classify_dish",
    "compute_up_credibility",
    "detect_sponsorship",
    "diner_feedback_counts",
    "format_timestamp",
    "leave_one_out_agreement",
    "leave_one_out_for_up",
    "locate_quote",
    "match_quote",
    "normalize_cuisine",
    "north_star",
    "published_date",
    "summarize_dishes",
    "summarize_personal_alignment",
    "summarize_up_feedback",
    "video_url",
]
