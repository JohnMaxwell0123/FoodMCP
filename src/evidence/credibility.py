"""
第②b层校准信号：留一法同行一致率

对于被至少 2 位非商单 UP 主共同评价过的菜品，逐一考察每位 UP 主的结论
与其余同行（严格多数，平票跳过）是否一致，并按归一化菜系拆分统计。

注意：一致率只用于校准 UP 主的尺度差异，不等同于绝对真值（同行可能互相跟拍）。
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from src.evidence.consensus import VERDICTS
from src.evidence.cuisine import normalize_cuisine

MIN_SHARED_DISHES: int = 3
MIN_CREDIBILITY_DINER_REPORTS: int = 5
MIN_CREDIBILITY_PEER_SHARED: int = 5
MIN_CREDIBILITY_MIXED_EACH: int = 3
DINER_WEIGHT: float = 0.7
PEER_WEIGHT: float = 0.3


def _rate(numerator: int, denominator: int) -> str:
    return f"{numerator / denominator * 100:.1f}%" if denominator else "N/A"


def _recency(row: dict[str, Any]) -> tuple[str, str]:
    return (str(row.get("video_published_at") or ""), str(row.get("created_at") or ""))


def leave_one_out_agreement(
    rows: list[dict[str, Any]],
    min_shared: int = MIN_SHARED_DISHES,
) -> list[dict[str, Any]]:
    """
    计算每位 UP 主剔除商单后的留一法同行一致率（按菜系拆分）。

    每行需要 dish_id/dish_name、up_master_id/up_name、sentiment，
    可选 cuisine、is_sponsored、video_published_at、created_at。
    """
    # 1. 过滤商单并按 (dish, up) 取最新一条（每人对每道菜一票）
    by_dish: dict[str, dict[str, dict[str, Any]]] = {}
    for row in rows:
        if row.get("is_sponsored"):
            continue
        dish_key = str(row.get("dish_id") or row.get("dish_name") or "")
        up_key = str(row.get("up_master_id") or row.get("up_name") or "")
        if not dish_key or not up_key:
            continue
        by_up = by_dish.setdefault(dish_key, {})
        current = by_up.get(up_key)
        if current is None or _recency(row) > _recency(current):
            by_up[up_key] = row

    # 2. 对被 >=2 位 UP 主评价的菜品做留一法比较
    stats: dict[str, dict[str, Any]] = {}
    for by_up in by_dish.values():
        if len(by_up) < 2:
            continue

        verdicts = {
            up_key: (r.get("sentiment") if r.get("sentiment") in VERDICTS else "一般")
            for up_key, r in by_up.items()
        }
        for up_key, row in by_up.items():
            peer_counts = Counter(
                v for peer_key, v in verdicts.items() if peer_key != up_key
            )
            most_common = peer_counts.most_common(2)
            if not most_common:
                continue
            # 同行平票时不强行裁决，跳过这道菜对该 UP 主的比较
            if len(most_common) >= 2 and most_common[0][1] == most_common[1][1]:
                continue

            majority_verdict = most_common[0][0]
            agreed = int(verdicts[up_key] == majority_verdict)
            cuisine = normalize_cuisine(row.get("cuisine") or "")

            bucket = stats.setdefault(
                up_key,
                {
                    "up": row.get("up_name", ""),
                    "shared": 0,
                    "agreed": 0,
                    "by_cuisine": {},
                },
            )
            bucket["shared"] += 1
            bucket["agreed"] += agreed
            c_bucket = bucket["by_cuisine"].setdefault(cuisine, {"shared": 0, "agreed": 0})
            c_bucket["shared"] += 1
            c_bucket["agreed"] += agreed

    results: list[dict[str, Any]] = []
    for up_key, data in stats.items():
        entry: dict[str, Any] = {
            "up_master_id": up_key,
            "up": data["up"],
            "shared_dishes": data["shared"],
            "agreed": data["agreed"],
            "agreement_rate": _rate(data["agreed"], data["shared"]),
            "by_cuisine": [
                {
                    "cuisine": cname,
                    "shared_dishes": c["shared"],
                    "agreed": c["agreed"],
                    "agreement_rate": _rate(c["agreed"], c["shared"]),
                }
                for cname, c in sorted(
                    data["by_cuisine"].items(), key=lambda x: (-x[1]["shared"], x[0])
                )
            ],
        }
        if data["shared"] < min_shared:
            entry["note"] = f"共同评价菜品少于 {min_shared} 道，仅供参考"
        results.append(entry)

    results.sort(key=lambda s: (-s["shared_dishes"], -s["agreed"], s["up"]))
    return results


def leave_one_out_for_up(
    rows: list[dict[str, Any]],
    up_master_id: str,
    min_shared: int = MIN_SHARED_DISHES,
) -> dict[str, Any]:
    """获取指定 UP 主的留一法同行一致率摘要"""
    for item in leave_one_out_agreement(rows, min_shared=min_shared):
        if item["up_master_id"] == str(up_master_id):
            return {k: v for k, v in item.items() if k not in ("up_master_id", "up")}
    return {
        "shared_dishes": 0,
        "agreement_rate": "N/A",
        "by_cuisine": [],
        "note": "暂无与其他 UP 主共同评价的菜品",
    }


def _synthesize_score(
    diner_cnt: int,
    diner_agreed: int,
    peer_cnt: int,
    peer_agreed: int,
    *,
    single_min: int,
    mixed_min: int,
) -> tuple[float | None, str, str]:
    """合成可信度得分 (0~1)，不足阈值返回 None"""
    d_rate = diner_agreed / diner_cnt if diner_cnt else None
    p_rate = peer_agreed / peer_cnt if peer_cnt else None

    if diner_cnt >= mixed_min and peer_cnt >= mixed_min and d_rate is not None and p_rate is not None:
        score = round(DINER_WEIGHT * d_rate + PEER_WEIGHT * p_rate, 3)
        conf = "high" if diner_cnt >= MIN_CREDIBILITY_DINER_REPORTS else "medium"
        return score, "diner_and_peer", conf
    if diner_cnt >= single_min and d_rate is not None:
        return round(d_rate, 3), "diner_feedback", "high"
    if peer_cnt >= single_min and p_rate is not None:
        return round(p_rate, 3), "peer_calibration_only", "medium"
    return None, "insufficient", "insufficient"


def compute_up_credibility(
    diner_rows: list[dict[str, Any]],
    shared_rows: list[dict[str, Any]],
    up_master_id: str,
    *,
    total_reviews: int = 0,
    sponsored_reviews: int = 0,
) -> dict[str, Any]:
    """
    合成第②层 UP 主可信度（食客一致率 0.7 + 留一法同行一致率 0.3，按菜系拆分）。

    商单占比独立披露，不混入可信度分；样本不足时 score 为 None，不输出占位分。
    """
    uid = str(up_master_id)
    my_diner = [r for r in diner_rows if str(r.get("up_master_id") or "") == uid]
    diner_reports = len(my_diner)
    diner_agreed = sum(1 for r in my_diner if r.get("up_verdict") == r.get("diner_verdict"))

    diner_by_cuisine: dict[str, dict[str, int]] = {}
    for r in my_diner:
        cname = normalize_cuisine(r.get("cuisine") or "")
        bucket = diner_by_cuisine.setdefault(cname, {"reports": 0, "agreed": 0})
        bucket["reports"] += 1
        bucket["agreed"] += int(r.get("up_verdict") == r.get("diner_verdict"))

    peer = leave_one_out_for_up(shared_rows, uid)
    peer_shared = int(peer.get("shared_dishes", 0))
    peer_agreed = int(peer.get("agreed", 0))
    peer_by_cuisine = {
        c["cuisine"]: {"shared": c["shared_dishes"], "agreed": c["agreed"]}
        for c in peer.get("by_cuisine", [])
    }

    score, basis, confidence = _synthesize_score(
        diner_reports,
        diner_agreed,
        peer_shared,
        peer_agreed,
        single_min=MIN_CREDIBILITY_DINER_REPORTS,
        mixed_min=MIN_CREDIBILITY_MIXED_EACH,
    )

    all_cuisines = sorted(
        set(diner_by_cuisine) | set(peer_by_cuisine),
        key=lambda name: (
            -(diner_by_cuisine.get(name, {}).get("reports", 0) + peer_by_cuisine.get(name, {}).get("shared", 0)),
            name,
        ),
    )
    by_cuisine: list[dict[str, Any]] = []
    for cname in all_cuisines:
        dc = diner_by_cuisine.get(cname, {"reports": 0, "agreed": 0})
        pc = peer_by_cuisine.get(cname, {"shared": 0, "agreed": 0})
        c_score, _, _ = _synthesize_score(
            dc["reports"], dc["agreed"], pc["shared"], pc["agreed"], single_min=3, mixed_min=3,
        )
        by_cuisine.append({
            "cuisine": cname,
            "diner_reports": dc["reports"],
            "diner_agreement_rate": _rate(dc["agreed"], dc["reports"]),
            "peer_shared": pc["shared"],
            "peer_agreement_rate": _rate(pc["agreed"], pc["shared"]),
            "score": c_score,
        })

    sponsored_rate = round(sponsored_reviews / total_reviews, 4) if total_reviews > 0 else 0.0
    result: dict[str, Any] = {
        "score": score,
        "basis": basis,
        "confidence": confidence,
        "diner_reports": diner_reports,
        "diner_agreement_rate": _rate(diner_agreed, diner_reports),
        "peer_shared_dishes": peer_shared,
        "peer_agreement_rate": peer["agreement_rate"],
        "sponsored_reviews": sponsored_reviews,
        "sponsored_rate": sponsored_rate,
        "by_cuisine": by_cuisine,
    }
    if score is None:
        result["note"] = "样本不足（需至少 5 条餐后反馈、或 5 道同行共同评价、或各至少 3 条）"
    return result
