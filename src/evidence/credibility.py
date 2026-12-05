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
