"""Shared final plan value finalization."""
import json
import logging
from infra.logging import decision_batch_id
from lib.floating_value import _apply_batch_floating_value, apply_floating_value
from lib.instance_roads import road_group
from lib.intersection_strategy import uses_platform_phase_timing
from .phase_adapter import phase_bounds, complete_phase_cycle

LOGGER = logging.getLogger("FlowControl")


def finalize_plan_values(result_action_map, *, road_info=None, corridor_batch=None, platform_timestamp=None):
    """Preserve integer conversion followed by floating-value application."""
    for plan in result_action_map.values():
        for index in range(len(plan)):
            plan[index] = int(plan[index])
    before_floating = {str(road): list(plan) for road, plan in result_action_map.items()
                       if uses_platform_phase_timing(road)}
    if platform_timestamp is None:
        result_action_map, report = apply_floating_value(result_action_map, return_report=True)
    else:
        result_action_map, report = _apply_batch_floating_value(
            result_action_map, platform_timestamp, return_report=True,
        )
    if road_info is not None:
        changes = {str(c["intersection_id"]): c for c in report.get("modifications", ())
                   if "floating_rule" in c}
        for cross_id, plan in result_action_map.items():
            if not uses_platform_phase_timing(cross_id):
                continue
            after_floating = list(plan)
            config = road_info[str(cross_id)][str(plan[9])]
            phases, lows, highs = phase_bounds(config)
            times, audit = complete_phase_cycle(plan[:len(phases)], lows, highs)
            change = changes.get(str(cross_id))
            if change is not None:
                before, _ = complete_phase_cycle(change["before"][:len(phases)], lows, highs)
                change["floating_effective"] = before != times
            plan[:8] = times + [0] * (8-len(times))
            record = {
                "cross_id": str(cross_id), "road_group": road_group(cross_id),
                "batch_id": decision_batch_id.get(),
                "stage": "coordinator_finalization",
                "before_floating": before_floating[str(cross_id)],
                "after_floating_before_bounds": after_floating,
                "selected_program": {key: config[key] for key in (
                    "phase", "min_pass_time", "max_pass_time",
                    "platform_min_pass_time", "platform_max_pass_time") if key in config},
                "bounded_phase_changes": [
                    {"index": i, "before": after_floating[i], "after": plan[i]}
                    for i in range(min(8, len(plan))) if after_floating[i] != plan[i]
                ],
                "state": str(plan[9]), "phase_names": phases,
                "output_phase_vector": list(plan), "is_final": True, **audit,
            }
            LOGGER.info("flow_control_final %s", json.dumps(record, separators=(",", ":")))
            if corridor_batch is not None and str(cross_id) in corridor_batch.roads:
                corridor_batch.finals.append(record)
    return result_action_map, report


def complete_minimum_cycle(result_action_map):
    """Preserve legacy 60-second minimum-cycle completion."""
    for cross_id, plan in result_action_map.items():
        if uses_platform_phase_timing(cross_id):
            continue
        total = sum(plan[:5])
        if total < 60:
            add = 60 - total
            active = sum(1 for value in plan[:6] if value != 0)
            if active:
                for index in range(6):
                    if plan[index] != 0:
                        plan[index] += int(add / active)
        total = sum(plan[:5])
        if total < 60 and plan[0] != 0:
            plan[0] += 60 - total
    return result_action_map
