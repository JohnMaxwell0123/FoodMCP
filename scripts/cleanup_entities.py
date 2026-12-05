"""
存量实体清洗与高德地理信息重核验脚本

支持：
  1. --drop-restaurant-id / --drop-restaurant-name: 清理指定历史遗留错误样本餐厅
  2. --merge-restaurants: 合并同城前缀别名重复餐厅
  3. --merge-dishes: 合并同店菜品变体（异体字/营销前缀/规格括号/跨视频高相似 ASR 变体）
  4. --reverify-geo: 清理 '{}' 脏地理字段，并以新版高德置信度排序重核验短名老字号 POI

默认仅运行 --dry-run 预览；显式传入 --apply 才写入数据库。
"""

from __future__ import annotations

import asyncio
import sys
from collections import defaultdict
from typing import Any

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

import click

from src.evidence.normalize import (
    branches_conflict,
    canonical_dish_key,
    dishes_conflict,
    is_valid_restaurant_alias,
    match_dish_in_restaurant,
    normalize_traditional,
)
from src.geocode.amap_client import AmapClient, normalize_city
from src.storage.pg_store import PostgresStore


def _dish_keep_sort_key(d: dict[str, Any]) -> tuple[int, int, int, int, int, str]:
    name = str(d.get("name", "")).strip()
    has_parens = 1 if ("(" in name or "（" in name) else 0
    has_variant_char = 0 if name == normalize_traditional(name) else 1
    up_cnt = int(d.get("up_count") or 0)
    rev_cnt = int(d.get("review_count") or 0)
    return (-up_cnt, -rev_cnt, has_parens, has_variant_char, len(name), name)


def _rest_keep_sort_key(r: dict[str, Any]) -> tuple[int, int, int, int, int, str]:
    name = str(r.get("name", "")).strip()
    has_parens = 1 if ("(" in name or "（" in name) else 0
    return (
        -int(r.get("up_count") or 0),
        -int(r.get("review_count") or 0),
        0 if r.get("geo_verified") else 1,
        has_parens,
        len(name),
        name,
    )


def plan_restaurant_merges(restaurants: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """规划同城前缀别名重复餐厅的合并方案"""
    by_city: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in restaurants:
        city_key = normalize_city(str(r.get("city") or "")) or "未知"
        by_city[city_key].append(r)

    plans: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    for city_key, group in sorted(by_city.items()):
        ordered = sorted(group, key=_rest_keep_sort_key)
        for i, anchor in enumerate(ordered):
            aid = str(anchor["id"])
            if aid in used_ids:
                continue
            drops: list[dict[str, Any]] = []
            for cand in ordered[i + 1 :]:
                cid = str(cand["id"])
                if cid in used_ids:
                    continue
                if not branches_conflict(str(anchor["name"]), str(cand["name"])) and is_valid_restaurant_alias(
                    str(anchor["name"]), str(cand["name"])
                ):
                    drops.append(cand)
                    used_ids.add(cid)
            if drops:
                used_ids.add(aid)
                plans.append({"city": city_key, "keep": anchor, "drops": drops})
    return plans


def plan_dish_merges(dishes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    规划同店菜品变体安全合并方案：
      - Tier 1: 规范键精确一致（允许清理同视频 ASR 抽重）
      - Tier 2: 同店高相似度归并（严格要求视频集合不重合 + 无食材/烹法冲突）
    """
    by_rest: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for d in dishes:
        by_rest[str(d["restaurant_id"])].append(d)

    plans: list[dict[str, Any]] = []
    for rest_id, rest_dishes in by_rest.items():
        rest_name = str(rest_dishes[0].get("restaurant_name") or rest_id)

        # Tier 1: 按 canonical_dish_key 分组
        tier1_buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
        singletons: list[dict[str, Any]] = []
        for d in rest_dishes:
            key = canonical_dish_key(str(d.get("name") or ""))
            if len(key) >= 2:
                tier1_buckets[key].append(d)
            else:
                singletons.append(d)

        reps: list[dict[str, Any]] = []
        for key, bucket in sorted(tier1_buckets.items()):
            ordered = sorted(bucket, key=_dish_keep_sort_key)
            keep = dict(ordered[0])
            combined_bvids = set(keep.get("video_bvids") or [])
            combined_up = int(keep.get("up_count") or 0)
            combined_rev = int(keep.get("review_count") or 0)
            drops = ordered[1:]
            for d in drops:
                combined_bvids.update(d.get("video_bvids") or [])
                combined_up += int(d.get("up_count") or 0)
                combined_rev += int(d.get("review_count") or 0)
            keep["video_bvids"] = sorted(combined_bvids)
            keep["_combined_up_count"] = combined_up
            keep["_combined_review_count"] = combined_rev
            reps.append(keep)
            if drops:
                plans.append(
                    {
                        "tier": "Tier1-规范键",
                        "restaurant_id": rest_id,
                        "restaurant_name": rest_name,
                        "keep": keep,
                        "drops": drops,
                    }
                )
        for d in singletons:
            reps.append(dict(d))

        # Tier 2: 跨视频高相似度配对（不传递链式扩展）
        reps.sort(key=_dish_keep_sort_key)
        consumed: set[str] = set()
        for i, a in enumerate(reps):
            aid = str(a["id"])
            if aid in consumed:
                continue
            a_bvids = set(a.get("video_bvids") or [])
            cluster = [a]
            for b in reps[i + 1 :]:
                bid = str(b["id"])
                if bid in consumed:
                    continue
                b_bvids = set(b.get("video_bvids") or [])
                # 同一支视频共现的不同菜品绝不跨 Tier 2 合并
                if a_bvids & b_bvids:
                    continue
                if dishes_conflict(str(a["name"]), str(b["name"])):
                    continue
                matched, kind = match_dish_in_restaurant(
                    str(b["name"]),
                    [a],
                    exclude_ids=set(),
                    allow_tier1_excluded=False,
                )
                if matched is not None and kind == "fuzzy":
                    cluster.append(b)
                    consumed.add(bid)
                    a_bvids.update(b_bvids)
            if len(cluster) > 1:
                consumed.add(aid)
                ordered_cluster = sorted(cluster, key=_dish_keep_sort_key)
                plans.append(
                    {
                        "tier": "Tier2-高相似",
                        "restaurant_id": rest_id,
                        "restaurant_name": rest_name,
                        "keep": ordered_cluster[0],
                        "drops": ordered_cluster[1:],
                    }
                )

    return plans


async def run_cleanup(
    *,
    apply: bool = False,
    merge_restaurants: bool = True,
    merge_dishes: bool = True,
    reverify_geo: bool = True,
    drop_ids: tuple[str, ...] = (),
    drop_names: tuple[str, ...] = (),
) -> dict[str, Any]:
    """执行（或预览）实体清洗与地理核验修正"""
    pg = PostgresStore()
    amap = AmapClient()
    await pg.connect()
    await pg.init_tables()

    summary: dict[str, Any] = {
        "apply": apply,
        "dropped_restaurants": [],
        "restaurant_merges": [],
        "dish_merges": [],
        "malformed_geo_fixed": 0,
        "geo_updates": [],
    }

    try:
        restaurants = await pg.list_all_restaurants_with_stats()

        # 1. 清理显式指定的历史错误样本餐厅
        drop_id_set = {rid.strip() for rid in drop_ids if rid.strip()}
        drop_name_set = {name.strip() for name in drop_names if name.strip()}
        to_drop = [
            r
            for r in restaurants
            if str(r["id"]) in drop_id_set or str(r["name"]).strip() in drop_name_set
        ]
        for r in to_drop:
            summary["dropped_restaurants"].append(
                {
                    "id": r["id"],
                    "name": r["name"],
                    "city": r["city"],
                    "dishes": int(r.get("dish_count") or 0),
                    "reviews": int(r.get("review_count") or 0),
                }
            )
            if apply:
                await pg.delete_restaurant(str(r["id"]))

        dropped_ids = {str(r["id"]) for r in to_drop}
        remaining_restaurants = [r for r in restaurants if str(r["id"]) not in dropped_ids]

        # 2. 合并同城前缀别名重复餐厅
        if merge_restaurants:
            rest_plans = plan_restaurant_merges(remaining_restaurants)
            for plan in rest_plans:
                keep = plan["keep"]
                drops = plan["drops"]
                summary["restaurant_merges"].append(
                    {
                        "city": plan["city"],
                        "keep": keep["name"],
                        "keep_id": keep["id"],
                        "drops": [d["name"] for d in drops],
                    }
                )
                if apply:
                    await pg.merge_restaurants(str(keep["id"]), [str(d["id"]) for d in drops])

        # 3. 合并同店菜品变体
        if merge_dishes:
            dishes = await pg.list_all_dishes_with_reviews()
            if not apply:
                dishes = [d for d in dishes if str(d["restaurant_id"]) not in dropped_ids]
            dish_plans = plan_dish_merges(dishes)
            for plan in dish_plans:
                keep = plan["keep"]
                drops = plan["drops"]
                summary["dish_merges"].append(
                    {
                        "tier": plan["tier"],
                        "restaurant": plan["restaurant_name"],
                        "keep": keep["name"],
                        "keep_id": keep["id"],
                        "drops": [d["name"] for d in drops],
                    }
                )
                if apply:
                    await pg.merge_dishes(str(keep["id"]), [str(d["id"]) for d in drops])

        # 4. 清理 '{}' 脏字段并重核验高德 POI
        if reverify_geo:
            malformed = [
                r
                for r in remaining_restaurants
                if r.get("district") in ("{}", "[]") or r.get("address") in ("{}", "[]")
            ]
            summary["malformed_geo_fixed"] = len(malformed)
            if apply and malformed:
                await pg.fix_malformed_geo_fields()

            current_restaurants = (
                await pg.list_all_restaurants_with_stats() if apply else remaining_restaurants
            )
            for idx, r in enumerate(current_restaurants):
                city = normalize_city(str(r.get("city") or ""))
                if not city or city == "未知":
                    continue
                if idx > 0:
                    await asyncio.sleep(0.45)

                candidates = await amap.search_poi_candidates(str(r["name"]), city=city)
                verified_candidates = [c for c in candidates if c["geo"].is_verified]
                if not verified_candidates:
                    continue
                geo = verified_candidates[0]["geo"]

                old_addr = "" if r.get("address") in ("{}", "[]", None) else str(r.get("address"))
                old_dist = "" if r.get("district") in ("{}", "[]", None) else str(r.get("district"))
                old_lat = r.get("latitude")
                old_lng = r.get("longitude")

                if r.get("geo_verified"):
                    matched_old = None
                    for cand in candidates:
                        c_geo = cand["geo"]
                        addr_match = bool(
                            old_addr
                            and c_geo.address
                            and (old_addr in c_geo.address or c_geo.address in old_addr)
                        )
                        coord_match = (
                            old_lat is not None
                            and old_lng is not None
                            and abs(float(old_lat) - c_geo.latitude) < 0.002
                            and abs(float(old_lng) - c_geo.longitude) < 0.002
                        )
                        if addr_match or coord_match:
                            matched_old = cand
                            break
                    if (
                        matched_old is not None
                        and matched_old["confidence"] >= 0.90
                        and not matched_old["is_generic_type"]
                    ):
                        continue

                lat_diff = abs((old_lat or 0.0) - geo.latitude)
                lng_diff = abs((old_lng or 0.0) - geo.longitude)
                changed = (
                    not r.get("geo_verified")
                    or old_addr != geo.address
                    or old_dist != geo.district
                    or lat_diff > 0.001
                    or lng_diff > 0.001
                )
                if changed:
                    geo_city = normalize_city(geo.city) or city
                    summary["geo_updates"].append(
                        {
                            "restaurant": r["name"],
                            "city": geo_city,
                            "old_district": old_dist,
                            "old_address": old_addr,
                            "new_poi": geo.name,
                            "new_district": geo.district,
                            "new_address": geo.address,
                            "confidence": geo.confidence,
                        }
                    )
                    if apply:
                        await pg.update_restaurant_geo(
                            restaurant_id=str(r["id"]),
                            address=geo.address,
                            city=geo_city,
                            district=geo.district,
                            latitude=geo.latitude,
                            longitude=geo.longitude,
                            geo_verified=geo.is_verified,
                            force=True,
                        )
    finally:
        await pg.close()

    return summary


def _render_summary(summary: dict[str, Any]) -> str:
    mode = "APPLY（已写入数据库）" if summary["apply"] else "DRY-RUN（仅预览，未改库）"
    lines = ["=" * 64, f"FoodMCP 存量实体清洗报告 [{mode}]", "=" * 64]

    dropped = summary["dropped_restaurants"]
    lines.append(f"1. 待清理指定历史错误餐厅 ({len(dropped)} 家):")
    for r in dropped:
        lines.append(
            f"   - {r['name']} [{r['city']}] (id={r['id']}, {r['dishes']} 菜 / {r['reviews']} 评价)"
        )

    rest_merges = summary["restaurant_merges"]
    lines.append(f"2. 同城餐厅前缀别名合并 ({len(rest_merges)} 组):")
    for m in rest_merges:
        lines.append(f"   - [{m['city']}] {m['keep']} <- {m['drops']}")

    dish_merges = summary["dish_merges"]
    lines.append(f"3. 同店菜品变体合并 ({len(dish_merges)} 组):")
    for m in dish_merges:
        lines.append(f"   - [{m['tier']}] {m['restaurant']}: {m['keep']} <- {m['drops']}")

    lines.append(f"4. 清理 '{{}}'/'[]' 脏地理字段: {summary['malformed_geo_fixed']} 家")
    geo_updates = summary["geo_updates"]
    lines.append(f"5. 高德 POI 高置信度重核验修正 ({len(geo_updates)} 家):")
    for g in geo_updates:
        lines.append(
            f"   - {g['restaurant']} [{g['city']}]: "
            f"({g['old_district']} {g['old_address']}) -> "
            f"{g['new_poi']} ({g['new_district']} {g['new_address']}, conf={g['confidence']:.3f})"
        )
    lines.append("=" * 64)
    return "\n".join(lines)


@click.command()
@click.option("--apply", "apply_changes", is_flag=True, help="确认写回 PostgreSQL（默认仅 dry-run 预览）")
@click.option("--dry-run", "dry_run", is_flag=True, help="仅预览不改库（默认行为）")
@click.option("--merge-restaurants/--no-merge-restaurants", default=True, help="是否合并同城前缀别名餐厅")
@click.option("--merge-dishes/--no-merge-dishes", default=True, help="是否合并同店菜品变体")
@click.option("--reverify-geo/--no-reverify-geo", default=True, help="是否重核验高德 POI 并清理脏地理字段")
@click.option("--drop-restaurant-id", multiple=True, help="按 ID 清理指定历史遗留错误餐厅")
@click.option("--drop-restaurant-name", multiple=True, help="按名称清理指定历史遗留错误餐厅")
def main(
    apply_changes: bool,
    dry_run: bool,
    merge_restaurants: bool,
    merge_dishes: bool,
    reverify_geo: bool,
    drop_restaurant_id: tuple[str, ...],
    drop_restaurant_name: tuple[str, ...],
) -> None:
    """存量实体清洗、菜品变体归并与高德老字号 POI 重核验"""
    apply = bool(apply_changes and not dry_run)
    summary = asyncio.run(
        run_cleanup(
            apply=apply,
            merge_restaurants=merge_restaurants,
            merge_dishes=merge_dishes,
            reverify_geo=reverify_geo,
            drop_ids=drop_restaurant_id,
            drop_names=drop_restaurant_name,
        )
    )
    click.echo(_render_summary(summary))


if __name__ == "__main__":
    main()
