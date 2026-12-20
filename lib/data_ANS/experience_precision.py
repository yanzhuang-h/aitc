"""只读对照试验。日更时保留车道估计的小数，输出时才按现行规则取整。"""

from collections import Counter
from datetime import date, timedelta
import math
from zoneinfo import ZoneInfo

from .experience_pool import DEFAULT_NEW_WEIGHT, DEFAULT_OLD_WEIGHT, select_pool_lane_value


def update_estimate(previous, selected):
    """单位为同一路口、方向、绿秒数、车道的过车数，不是绿灯秒数。"""
    if selected is None:
        return previous
    if previous is None:
        return float(selected)
    return previous * DEFAULT_OLD_WEIGHT + selected * DEFAULT_NEW_WEIGHT


def _integer(value):
    return math.floor(value + 0.5)


def _cell(table, road, direction, seconds, lane):
    vector = table.get(road, {}).get(direction, {}).get(seconds)
    return None if vector is None else vector[int(lane)]


def _target(records, day, cell, selection):
    # 拒绝将后来补入的样本误作当时已知的资料。历史数据和日更记录要能互相复核。
    flows = [r["flow"] for r in records if r["date"] <= day]
    if len(flows) != cell["sample_count"] or len(flows) < selection["minimum_sample_count"]:
        raise ValueError(f"{day} 经验样本数与日更记录不符")
    selected, _ = select_pool_lane_value(
        flows,
        selection_method=selection["selection_method"],
        cluster_fraction=selection["cluster_fraction"],
    )
    if selected != cell["selected_value"]:
        raise ValueError(f"{day} 无法按当时样本复现日更目标")
    return selected


def _score(pairs):
    n = len(pairs)
    return {
        "samples": n,
        "published_mae": round(sum(x for x, _ in pairs) / n, 4) if n else None,
        "candidate_mae": round(sum(y for _, y in pairs) / n, 4) if n else None,
        "improved": sum(y < x for x, y in pairs),
        "worsened": sum(y > x for x, y in pairs),
        "tied": sum(y == x for x, y in pairs),
    }


def compare_precision(pool, releases, evaluate_through: date, road_ids=None):
    """用完整连续的日更链试算，冻结两个版本后按未来同一车道单元的观测评分。"""
    estimates = {}
    stats = Counter(
        eligible_published_updates=0, rounded_to_previous=0,
        changed_cells=0, paired_cells=0, paired_changed_cells=0,
    )
    cutoff = None
    timezone = ZoneInfo("Asia/Shanghai")
    for day, published_at, before, after in releases:
        if cutoff is not None and published_at < cutoff:
            raise ValueError("经验发布时间逆序")
        if date.fromisoformat(day) > published_at.astimezone(timezone).date():
            raise ValueError(f"{day} 样本日期晚于发布日")
        cutoff = published_at
        daily = pool["state"]["daily_runs"][day]
        blend = daily["blend"]
        selection = daily["compression"]
        if selection["selection_method"] != "densest_cluster_median":
            raise ValueError(f"{day} 仅支持当前密集区中位数策略")
        if (blend["old_weight"], blend["new_weight"]) != (DEFAULT_OLD_WEIGHT, DEFAULT_NEW_WEIGHT):
            raise ValueError(f"{day} 历史权重与当前默认值不同")
        for key, cell in selection["lane_cells"].items():
            road, direction, seconds, lane = key.split("/")
            if road_ids and road not in road_ids:
                continue
            if cell["selected_value"] is None:
                continue
            records = pool["roads"][road][direction][seconds][lane]
            selected = _target(records, day, cell, selection)
            previous = _cell(before, road, direction, seconds, lane)
            published = _cell(after, road, direction, seconds, lane)
            if published is None:
                continue
            stats["eligible_published_updates"] += 1
            if previous is None or (previous == 0 and published == selected and selected > 0):
                # 新点/首次填充的车道没有旧估计，沿用历史发布结果。
                if published != selected:
                    raise ValueError(f"{day} {key} 新经验与发布值不一致")
                estimates[key] = float(published)
                continue
            if _integer(update_estimate(previous, selected)) != published:
                raise ValueError(f"{day} {key} 基线与发布值不一致")
            if previous != selected and previous == published:
                stats["rounded_to_previous"] += 1
            estimates[key] = update_estimate(estimates.get(key, previous), selected)

    if cutoff is None:
        raise ValueError("没有可核对的发布版本")
    # 丢弃发布当日，避免当天早于实际发布的窗口混入评分。
    first = cutoff.astimezone(timezone).date() + timedelta(days=1)
    if first > evaluate_through:
        raise ValueError("没有晚于发布日的完整留出日期")
    first_day, last_day = first.isoformat(), evaluate_through.isoformat()
    # 同一日期内未达门槛或未命中的单元也计入覆盖分母。
    holdout_samples = sum(
        first_day <= record["date"] <= last_day
        for road, directions in pool["roads"].items() if not road_ids or road in road_ids
        for times in directions.values()
        for lanes in times.values()
        for records in lanes.values()
        for record in records
    )
    by_road = {}
    changed_pairs = []
    all_pairs = []
    daily_scores = {}
    for key, estimate in estimates.items():
        road, direction, seconds, lane = key.split("/")
        current = _cell(after, road, direction, seconds, lane)
        candidate = _integer(estimate)
        changed = current != candidate
        stats["changed_cells"] += changed
        paired = False
        seen = set()
        for record in pool["roads"][road][direction][seconds][lane]:
            if not first_day <= record["date"] <= last_day:
                continue
            source = record.get("source_id")
            if source and source in seen:
                raise ValueError(f"{key} 留出样本重复")
            seen.add(source)
            if record["window_start"] < cutoff.timestamp():
                raise ValueError(f"{key} 样本时间早于冻结版本")
            observed = record["flow"]
            pair = (abs(current - observed), abs(candidate - observed))
            all_pairs.append(pair)
            by_road.setdefault(road, []).append(pair)
            daily_scores.setdefault(record["date"], []).append(pair)
            if changed:
                changed_pairs.append(pair)
            paired = True
        stats["paired_cells"] += paired
        stats["paired_changed_cells"] += paired and changed
    return {
        "released_at": cutoff.isoformat(),
        "evaluation_start": first_day,
        "evaluation_end": last_day,
        "holdout_samples": holdout_samples,
        "evaluated_roads": len(by_road),
        "unpaired_requested_roads": sorted(set(road_ids or ()) - by_road.keys()),
        "updated_cells": len(estimates),
        **stats,
        "all_pairs": _score(all_pairs),
        "changed_pairs": _score(changed_pairs),
        "by_date": {d: _score(daily_scores[d]) for d in sorted(daily_scores)},
        "by_road": {r: _score(by_road[r]) for r in sorted(by_road)},
    }
