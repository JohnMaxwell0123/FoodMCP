"""
可信度报告

把 PORTFOLIO 第六章里的指标算出来：
  - 可核对率：原话能在字幕中找到的评价占比（领先指标，形态内即可观测）
  - 北极星：照推荐去吃之后没有踩雷的比例（需要 Agent 代收的餐后反馈）
  - 每位 UP 主的说法与食客反馈的一致率，按菜系拆分

用法:
  python -m scripts.trust_report
"""

from __future__ import annotations

import asyncio
import inspect
import sys

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

import click

from src.evidence.credibility import compute_up_credibility, leave_one_out_agreement
from src.evidence.feedback import north_star, summarize_up_feedback


async def _safe_call_list(pg, method_name: str) -> list[dict]:
    try:
        getter = getattr(pg, method_name, None)
        if callable(getter):
            res = getter()
            if inspect.isawaitable(res):
                res = await res
            if isinstance(res, list):
                return res
    except Exception:
        pass
    return []


async def build_report(pg) -> dict:
    """从已连接的 PostgresStore 计算可信度报告"""
    stats = await pg.get_verification_stats()
    total, verified = stats["total"], stats["verified"]
    sponsored = stats.get("sponsored", 0)
    rows = await pg.get_feedback_rows()
    shared_rows = await _safe_call_list(pg, "get_shared_dish_reviews")
    up_counts = await _safe_call_list(pg, "list_up_master_review_counts")

    up_index: dict[str, dict] = {}
    for u in up_counts:
        uid = str(u["id"])
        up_index[uid] = {
            "id": uid,
            "name": u.get("name", ""),
            "total_reviews": int(u.get("total_reviews") or 0),
            "sponsored_reviews": int(u.get("sponsored_reviews") or 0),
        }
    if not up_index:
        for r in [*rows, *shared_rows]:
            uid = str(r.get("up_master_id") or "")
            if uid and uid not in up_index:
                up_index[uid] = {
                    "id": uid,
                    "name": r.get("up_name", ""),
                    "total_reviews": 0,
                    "sponsored_reviews": 0,
                }

    credibility_list = []
    for u in up_index.values():
        cred = compute_up_credibility(
            rows,
            shared_rows,
            u["id"],
            total_reviews=u["total_reviews"],
            sponsored_reviews=u["sponsored_reviews"],
        )
        credibility_list.append({"up_master_id": u["id"], "up": u["name"], **cred})
    credibility_list.sort(
        key=lambda c: (c["score"] is None, -(c["score"] or 0.0), -(c["diner_reports"] + c["peer_shared_dishes"]), c["up"])
    )

    verifiable: dict = {
        "reviews": total,
        "verified": verified,
        "rate": f"{verified / total * 100:.1f}%" if total else "N/A",
    }
    if sponsored:
        verifiable["sponsored"] = sponsored

    return {
        "verifiable": verifiable,
        "north_star": north_star(rows),
        "up_feedback": summarize_up_feedback(rows),
        "peer_agreement": leave_one_out_agreement(shared_rows),
        "credibility": credibility_list,
    }


def render_report(report: dict) -> str:
    """把报告渲染成终端文本"""
    v = report["verifiable"]
    ns = report["north_star"]
    lines = [
        "=" * 60,
        "FoodMCP 可信度报告",
        "=" * 60,
        f"可核对率（领先指标）: {v['rate']}  "
        f"({v['verified']}/{v['reviews']} 条评价的原话能在字幕中找到)",
    ]
    if v.get("sponsored"):
        lines.append(f"  其中含商业合作/推广声明 {v['sponsored']} 条（已排除出共识计票）")
    lines += [
        "",
        f"北极星（照推荐去吃没有踩雷）: {ns['no_regret_rate']}",
        f"  餐后反馈 {ns['feedback_reports']} 次，"
        f"其中照推荐去吃 {ns['followed_recommendations']} 次，踩雷 {ns['regretted']} 次",
    ]
    if not ns["feedback_reports"]:
        lines.append("  还没有餐后反馈：Agent 可以通过 report_dining_outcome 回写")

    lines += ["", "UP 主说法与食客反馈的一致率:"]
    if not report["up_feedback"]:
        lines.append("  暂无")
    for up in report["up_feedback"]:
        note = f"（{up['note']}）" if up.get("note") else ""
        lines.append(f"  {up['up']}: {up['agreement_rate']}，反馈 {up['reports']} 条{note}")
        for c in up["by_cuisine"]:
            lines.append(f"    - {c['cuisine']}: {c['agreement_rate']}（{c['reports']} 条）")

    lines += ["", "UP 主留一法同行一致率（剔除商单，仅作校准参考）:"]
    peer_list = report.get("peer_agreement") or []
    if not peer_list:
        lines.append("  暂无足够共同评价菜品")
    for up in peer_list:
        note = f"（{up['note']}）" if up.get("note") else ""
        lines.append(
            f"  {up['up']}: {up['agreement_rate']}，"
            f"共同评价 {up['shared_dishes']} 道（一致 {up['agreed']} 道）{note}"
        )
        for c in up["by_cuisine"]:
            lines.append(f"    - {c['cuisine']}: {c['agreement_rate']}（{c['shared_dishes']} 道）")

    cred_list = report.get("credibility") or []
    if cred_list:
        lines += ["", "UP 主综合可信度（食客 0.7 + 同行校准 0.3，商单率独立披露）:"]
        for c in cred_list:
            score_str = f"{c['score']:.3f} [{c['basis']}]" if c["score"] is not None else "未计算（样本不足）"
            lines.append(
                f"  {c['up']}: {score_str} | 食客 {c['diner_reports']} 条 | "
                f"同行 {c['peer_shared_dishes']} 道 | 商单率 {c['sponsored_rate'] * 100:.1f}%"
            )

    lines.append("=" * 60)
    return "\n".join(lines)


async def _run(update_db: bool) -> None:
    from src.storage.pg_store import PostgresStore

    pg = PostgresStore()
    await pg.connect()
    try:
        await pg.init_tables()  # 确保证据字段与反馈表已迁移
        report = await build_report(pg)
        if update_db:
            updated = 0
            for c in report.get("credibility") or []:
                await pg.update_up_credibility(c["up_master_id"], c["score"])
                updated += 1
            click.echo(f"已更新 {updated} 位 UP 主的 credibility_score")
    finally:
        await pg.close()
    click.echo(render_report(report))


@click.command()
@click.option("--update-db", is_flag=True, help="将合成的 credibility_score 写回 up_masters 表")
def main(update_db: bool) -> None:
    """输出可核对率、北极星、UP 主一致率与综合可信度"""
    asyncio.run(_run(update_db))


if __name__ == "__main__":
    main()
