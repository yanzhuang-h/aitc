"""存量登记及旧默认号迁移核对。直接执行模块时只打印仓库对照与合成验证结果。"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import Lambdas
from app import paths
from datahub.service import TrafficDataHub
from lib import cross_info_functions, intersection_strategy as strategy
from lib.control_functions.global_processors.flow_control import process_flow_intersection
from lib.platform_registration import build_registry, platform_additions, registered_platform_programs
from lib.platform_timetable import compile_timetable, resolve_timetable
from lib.road_groups import TONGZHOU
from lib.road_state import get_forced_state
from phase_check import verify_flow_frame
from test.fixtures.v2_baseline_controller import FIXED_TIME


ROOT = Path(__file__).resolve().parents[1]


def _lib(name):
    return json.loads((ROOT / "lib" / (name + ".json")).read_bytes())


def _mismatches():
    programs = registered_platform_programs(_lib("plan_id_overrides"))
    road_info = _lib("road_info")
    return {road: (programs[road], sorted(road_info[road])) for road in sorted(TONGZHOU)
            if str(programs[road]) not in road_info[road]}


def _probe_defaults():
    """使用仓库默认号，叠加显式合成的有效双表和相位。不根据已有键猜生效号。"""
    gaps = _mismatches()
    stages = [{"seqNo": 1, "stageNo": 101, "stageTime": 61},
              {"seqNo": 2, "stageNo": 102, "stageTime": 42}]
    plans = {r: {"4": stages} for r in gaps}
    schedules = {r: {strategy.CONTROLLER_SCHEDULE_IDS.get(r, "1"): {"07:00": "4_31"}} for r in gaps}
    cross = {r: {"phase": {"101": "LR", "102": "U"}} for r in gaps}
    states = {"4": {"phase": ["LR", "U"], "min_pass_time": [20, 35], "max_pass_time": [100, 100]}}
    with TemporaryDirectory() as folder:
        timetable = Path(folder) / "controller.json"
        mapping = Path(folder) / "cross.json"
        timetable.write_text(json.dumps(compile_timetable(plans, schedules)), encoding="utf-8")
        mapping.write_text(json.dumps(cross), encoding="utf-8")
        with (
            patch.object(paths, "CONTROLLER_TIMETABLE_PATH", timetable),
            patch.object(cross_info_functions, "CROSS_INFO_PATH", mapping),
            patch.object(strategy, "_load_plan_overrides", return_value=_lib("plan_id_overrides")),
        ):
            for road, (default, available) in gaps.items():
                resolved = resolve_timetable(road, states, FIXED_TIME)
                slot = resolved[1]

                def select(rid, candidate):
                    return get_forced_state(rid, candidate, {rid: states}, FIXED_TIME,
                                            path=ROOT / "lib" / "road_state.json")[0]

                plan, report = process_flow_intersection(
                    road, [0] * 10, states, 8, select, lambda _: {},
                    decision_timestamp=FIXED_TIME, observed_until={}, resolved_timetable=resolved,
                )
                if not slot or not plan:
                    raise AssertionError((road, report))
                frame = {"id": road, "programID": plan[-1], "phase": [{"duration": v} for v in plan[:2]]}
                verify_flow_frame(road, frame, report["flow_dispatch"], FIXED_TIME, states=states)
                yield {"road": road, "static_input": road in Lambdas.static_intersection_ids,
                       "old_default": default, "repository_keys": available,
                       "synthetic_schedule": slot["schedule_id"], "synthetic_basis": slot["program"],
                       "after_rules": report["state"], "checked_frame": frame["programID"]}


class RoadRegistryTests(TestCase):
    def test_startup_projection_matches_old_inputs_and_legacy_owners(self):
        old = Lambdas.static_intersection_ids
        programs = registered_platform_programs(_lib("plan_id_overrides"))
        cross, states = _lib("cross_info"), _lib("road_info")
        detectors, aliases = Lambdas.static_detector_routes, Lambdas.aibi_to_xinkongji
        additions, issues = platform_additions(programs, old, cross, states, detectors, aliases)
        self.assertFalse(issues)
        self.assertEqual((len(set(old) - TONGZHOU), len(set(old) & TONGZHOU), len(additions)), (168, 67, 32))
        registry = build_registry(old, TONGZHOU, programs, cross, states, detectors, aliases, Lambdas.static_inputs)
        self.assertEqual(registry.active_platform_ids, TONGZHOU)
        self.assertEqual(registry.active_ids, (*old, *additions))
        self.assertEqual(len(set(registry.active_ids)), 267)
        expected_routes = dict(detectors)
        for mapping in additions.values():
            expected_routes.update(mapping)
        self.assertEqual(registry.detector_routes, expected_routes)
        for kind, original in Lambdas.static_inputs.items():
            expected = (*original, *(r for r in additions if r not in original))
            self.assertEqual(registry.inputs[kind], expected)
        for road, row in registry.records.items():
            self.assertEqual(row.source, "platform" if road in TONGZHOU else "static")
            self.assertEqual(row.input_kinds, {k for k, ids in registry.inputs.items() if road in ids})
        self.assertEqual(Lambdas.road_registry.legacy_inputs(),
                         (Lambdas.intersection_list, Lambdas.config_lambda, Lambdas.location_to_intersection_lambda))

    def test_explicit_registration_no_default_and_conflict_isolation(self):
        road, other = "991901", "991902"
        cross = {"jtll_ddbh": {"100009": "U"}, "phase": {"1": "U"}, "LaneNo": {"U": {"1": "1B"}}}
        states = {"4": {"phase": ["U"], "min_pass_time": [20], "max_pass_time": [70]}}
        args = ({road: cross, other: cross}, {road: states, other: states})
        registry = build_registry([], {road}, {}, *args, {}, {}, {"flow": []})
        self.assertEqual(registry.active_ids, (road,))
        self.assertNotIn(other, registry.records)
        self.assertEqual(registry.records[road].detectors, ((100009, "U"),))
        self.assertEqual(registry.detector_routes[100009], (road, "U"))
        blocked = build_registry([other], {road}, {}, *args, {100009: (other, "R")}, {}, {})
        self.assertTrue(blocked.records[road].issue)
        self.assertEqual(blocked.active_ids, (other,))
        self.assertEqual(blocked.detector_routes[100009], (other, "R"))
        self.assertEqual(build_registry([], {road}, {}, *args, {}, {}, {}, enrolled={}).active_ids, ())
        with self.assertRaisesRegex(ValueError, "duplicate"):
            build_registry([road, road], {road}, {}, *args, {}, {}, {})

    def test_instance_refresh_does_not_mutate_other_instances_or_registration(self):
        first, second = [TrafficDataHub(lambdas_module=Lambdas, refresh_platform_detectors=True)
                         for _ in range(2)]
        original = second.lambdas.road_registry
        with self.assertRaises(TypeError):
            original.detector_routes[1] = ("changed", "D")
        first.apply_detector_layout({}, set(original.active_platform_ids))
        refreshed = first.lambdas.road_registry
        self.assertGreater(refreshed.revision, original.revision)
        self.assertEqual(refreshed.active_ids, original.active_ids)
        self.assertEqual(refreshed.detector_routes, first.lambdas.location_to_intersection_lambda)
        self.assertEqual(refreshed.records["1700035"].detector_issue, "invalid_cross_info")
        self.assertIs(second.lambdas.road_registry, original)
        self.assertIs(Lambdas.road_registry, original)

    def test_repository_default_gaps_do_not_override_synthetic_timetable(self):
        rows = list(_probe_defaults())
        self.assertEqual((len(rows), sum(r["static_input"] for r in rows)), (34, 24))
        for row in rows:
            with self.subTest(road=row["road"]):
                self.assertEqual((row["synthetic_basis"], row["after_rules"], row["checked_frame"]),
                                 ("4", "4", 4))


if __name__ == "__main__":
    print(json.dumps(list(_probe_defaults()), ensure_ascii=False, indent=2))
