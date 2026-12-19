"""公共平台入口和本地策略登记的行为回归。"""
import inspect
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

import lib.DQN_Select as selectors
from lib.AITC_tool import Get_time_map
from lib import intersection_strategy as strategy
from lib.road_groups import TONGZHOU, road_group
from lib.data_ANS.flow_allocator_shadow import record_shadow_comparison, select_pilot_schedule
from lib.control_functions.global_processors.flow_control import process_flow_intersection
from lib.control_functions.global_processors.finalization import finalize_plan_values


def config(phases):
    return {"phase": phases, "min_pass_time": [5]*len(phases),
            "max_pass_time": [100]*len(phases)}


class PlatformEntryTests(unittest.TestCase):
    def test_legacy_aliases_preserve_their_names_signatures_and_calls(self):
        # 保留外部旧调用名；只模拟经验选择和观测特征，不依赖测试机的经验表。
        args = [object() for _ in range(11)]
        expected_names = ["traffic_vector", "queue_vector", "traffic_vector_duration2", "current_time",
                          "flow_map_single_intersection", "queue_map_single_intersection",
                          "stage_map_single_intersection", "extend_map_single_intersection",
                          "coordinate_map_set", "cur_flow_pre_map", "cur_queue_pre_map"]
        # 旧编号入口仍可按名解析，但不再预生成：平台路口统一解析到同一个公共入口。
        legacy_roads = set(strategy.PLATFORM_PHASE_ROAD_IDS)
        self.assertEqual(len(legacy_roads), 99)
        self.assertTrue(callable(selectors.DQN_select_1300068))  # 历史路口仍是独立实现
        with self.assertRaises(AttributeError):
            selectors.DQN_select_9999999
        for road in sorted(legacy_roads):
            with self.subTest(road=road), patch.object(selectors, "get_model_map", return_value="model") as model, \
                    patch.object(selectors, "get_exp", return_value="experience") as experience, \
                    patch.object(selectors, "select_pilot_schedule", return_value=[31, 42]+[0]*8) as pilot:
                old_name = getattr(selectors, "DQN_select_"+road)
                self.assertEqual(list(inspect.signature(old_name).parameters), expected_names)
                result = old_name(*args)
                self.assertEqual(result, ([31, 42]+[0]*8, {"Start1": 1, "start2": 0}, "model", "experience"))
                model.assert_called_once_with(args[0], args[5], args[6])
                experience.assert_called_once_with(args[0], args[2])
                pilot.assert_called_once_with(road, [0]*10, args[4], args[7], coordinate_set=result[1])

    def test_registered_roads_use_the_same_selector_and_current_observations(self):
        args = {name: {} for name in inspect.signature(selectors.DQN_select).parameters}
        flow, extend = {1: {"pass": {}}}, {1: []}
        args.update(current_time=1, flow_map_single_intersection=flow, extend_map_single_intersection=extend)
        del args["cross_id"]
        candidate = [35, 40] + [0] * 8
        for road in sorted(strategy.PLATFORM_PHASE_ROAD_IDS):
            with (
                self.subTest(road=road),
                patch.object(selectors, "get_model_map", return_value="model"),
                patch.object(selectors, "get_exp", return_value="experience"),
                patch.object(selectors, "chuli_shuju", side_effect=AssertionError("旧阶段入口被调用")),
                patch.object(selectors, "chuli_shuju3", side_effect=AssertionError("旧流量入口被调用")),
                patch.object(selectors, "select_pilot_schedule", return_value=candidate) as pilot,
            ):
                result = selectors.DQN_select(**args, cross_id=road)
                self.assertEqual(result, (candidate, {"Start1": 1, "start2": 0}, "model", "experience"))
                pilot.assert_called_once_with(road, [0] * 10, flow, extend, coordinate_set=result[1],
                    phase_service_inputs={"as_of": 1, "queue_map": {}, "overflow_map": {}})

    def test_migrated_road_fallback_requires_the_configured_program(self):
        from test.fixtures.v2_baseline_controller import FixedDate, replay_config

        roads = replay_config("road_info")
        for road, expected, program, fallback in (
            ("1700449", [30, 30], 1, "validated_default_minimums"),
            ("1700542", [48, 36], 0, "time_schedule"),
        ):
            with (
                self.subTest(road=road),
                patch("lib.AITC_tool.date", FixedDate),
                patch.object(strategy, "_load_plan_overrides", return_value={road: program}),
            ):
                self.assertTrue(strategy.uses_platform_phase_timing(road))
                plan, report = process_flow_intersection(
                    road, [0] * 10, roads[road], 8, lambda _, state: state, Get_time_map,
                )
                self.assertTrue(report["success"], report)
                self.assertEqual(report["fallback"], fallback)
                self.assertEqual(plan[:2], expected)
                self.assertEqual(plan[9], program)

    def test_renumbered_program_requires_valid_manual_selection_and_flow_permission(self):
        from lib.road_state import get_forced_state
        from test.fixtures.v2_baseline_controller import FIXED_TIME

        observed = {direction: FIXED_TIME + 60 for direction in "LRUD"}
        # 固定本次重编后的阶段序列，后续现场再改默认号仍能验证同一场景。
        for road, old_default, second in (("1700449", 1, "U"), ("1700542", 0, "UD")):
            states = {pid: dict(config(["LR", second]), min_pass_time=[20, 20]) for pid in ("2", "3")}
            for manual, proof, expected in (
                (None, observed, "flow_program_not_verified"),
                ("99", observed, "flow_program_not_verified"),
                ("3", {}, "no_matching_controller_reference"),
                ("3", observed, "observed_flow"),
            ):
                rules = {road: {"Start_time": "00:00", "end_time": "23:59", "zhuangtai": manual}} if manual else {}
                with (
                    self.subTest(road=road, manual=manual, proof=proof),
                    patch("lib.road_state._load_road_state", return_value=rules),
                    patch.object(strategy, "_load_plan_overrides", return_value={road: old_default}),
                ):
                    plan, report = process_flow_intersection(
                        road, [40, 30, 80, 70] + [0] * 6, states, 8,
                        lambda rid, state: get_forced_state(rid, state, {road: states}, FIXED_TIME)[0],
                        Get_time_map, decision_timestamp=FIXED_TIME, observed_until=proof,
                        resolved_timetable=(states, None),
                    )
                    permit = report["flow_dispatch"]
                    if expected == "observed_flow":
                        self.assertEqual(permit["mode"], expected, report)
                        self.assertEqual(plan, [80, 40] + [0] * 7 + [3])
                    else:
                        self.assertIsNone(plan)
                        self.assertEqual(permit["mode"], "withheld")
                        self.assertEqual(permit["reason"], expected)

    def test_coordinator_removes_withheld_manual_plans_before_returning(self):
        import json
        import Lambdas
        from lib import Global_intersection_coordinate as coordinator
        from lib.control_functions.global_control import process_all_intersections, process_flow_intersections
        from test.fixtures.v2_baseline_controller import FIXED_TIME, isolated_runtime

        invalid, missing, healthy = "1700449", "1700542", "1700452"
        roads = (invalid, missing, healthy)
        rules = {road: {"Start_time": "00:00", "end_time": "23:59",
                        "zhuangtai": "99" if road == invalid else "3"} for road in roads}
        for entry in (coordinator.coordinate, process_flow_intersections, process_all_intersections):
            with (
                self.subTest(entry=entry.__name__), isolated_runtime() as root,
                patch("lib.road_state._load_road_state", return_value=rules),
                patch.object(strategy, "_load_plan_overrides", return_value=dict.fromkeys(roads, 1)),
                patch.object(coordinator.paths, "CONTROLLER_TIMETABLE_PATH", root / "no-schedule.json"),
                patch.object(coordinator, "load_enabled_green_wave_corridors", return_value=[]),
                patch.object(coordinator, "video_flow_road", set(map(int, roads))),
            ):
                path = root / "road_info.json"
                states = json.loads(path.read_text())
                states.update({road: {"3": config(["LR", "U"])} for road in roads})
                path.write_text(json.dumps(states))
                # 保留共用协调规则依赖的旧路口，绕开运行管线的二次过滤，直接检查协调器输出。
                legacy = [r for r in Lambdas.intersection_list if not strategy.uses_platform_phase_timing(r)]
                plans = {r: [40, 30, 80, 70] + [0] * 6 for r in (*legacy, *roads)}
                context = {r: {"s1": 0, "s2": 0} for r in plans}
                for road in roads:
                    observed = {} if road == missing else dict.fromkeys("LRUD", FIXED_TIME + 60)
                    context[road]["flow_observed_until"] = observed
                result = entry(plans, context, {}, {})
                for road, reason in (
                    (invalid, "flow_program_not_verified"), (missing, "no_matching_controller_reference"),
                ):
                    permit = context[road]["flow_dispatch"]
                    self.assertEqual((permit["mode"], permit["reason"]), ("withheld", reason))
                    self.assertNotIn(road, plans)
                    self.assertNotIn(road, result)
                self.assertEqual(result[healthy], [80, 40] + [0] * 7 + [3])

    def test_legacy_replay_without_coverage_cannot_bypass_a_missing_default(self):
        states = {"3": config(["LR", "U"])}
        with patch.object(strategy, "_load_plan_overrides", return_value={"1700449": 1}):
            plan, report = process_flow_intersection(
                "1700449", [40, 30, 80, 70] + [0] * 6, states, 8,
                lambda rid, state: "3", Get_time_map, resolved_timetable=(states, None),
            )
        self.assertFalse(report["success"])
        self.assertEqual(plan, [0] * 10)

    def test_new_road_outside_49_uses_shared_entry_without_offline_lookup(self):
        road = "999999"
        arguments = {name: {} for name in inspect.signature(selectors.DQN_select).parameters}
        arguments.update(cross_id=road, current_time=1)
        with patch.object(strategy, "PLATFORM_PHASE_ROAD_IDS", {road}), \
                patch.dict(selectors.Cross_Video, {road: {"Cross_type": "Video"}}), \
                patch.object(selectors, "get_model_map", return_value={}), \
                patch.object(selectors, "get_exp", return_value={}), \
                patch.object(selectors, "select_pilot_schedule", return_value=[30]*2+[0]*8) as pilot, \
                patch.object(selectors, "Get_time_map", side_effect=AssertionError("不得走旧时段入口")), \
                patch.object(selectors, "chuli_shuju", side_effect=AssertionError("不得读取离线经验")):
            self.assertIsNone(road_group(road))
            result = selectors.DQN_select(**arguments)
            self.assertEqual(result[0][:2], [30,30])
            self.assertEqual(pilot.call_args.args[0], road)

    def test_cold_start_keeps_stage_budget_for_the_selected_platform_program(self):
        # 1700311 两个 LR 阶段共用方向累计时间，但各自已有配好的绿时。
        road = "1700311"
        directions = [30, 30, 75, 75] + [0] * 6
        states = {
            "1": {**config(["LR", "LR"]), "min_pass_time": [15, 25]},
            "2": {**config(["LR", "LR"]), "min_pass_time": [15, 25]},
        }
        record = {"selected_schedule": directions, "selected_schedule_source": "new",
                  "cold_start": {"status": "observed_cycle_flow_budget",
                                 "matching_programs": ["1"], "phase_names": ["LR", "LR"],
                                 "allocated_phase_times": [38, 37], "cold_phase_indexes": [0, 1]}}
        arguments = {name: {} for name in inspect.signature(selectors.DQN_select).parameters}
        arguments.update(cross_id=road, current_time=1)
        with (
            patch.dict("os.environ", {}, clear=True),
            patch.object(selectors, "get_model_map", return_value={}),
            patch.object(selectors, "get_exp", return_value={}),
            patch("lib.data_ANS.flow_allocator_shadow.record_shadow_comparison", return_value=record),
        ):
            current, coordinate, _, _ = selectors.DQN_select(**arguments)
            self.assertEqual(current, directions)
            self.assertIn("cold_start_phase_plan", coordinate)
            record["cold_start"]["cold_phase_indexes"] = [0]
            self.assertNotIn("cold_start_phase_plan", selectors.DQN_select(**arguments)[1])

        candidate = coordinate["cold_start_phase_plan"]
        for state, inputs, program, expected, used in (
            ("1", current, states, [38, 37], True),
            ("2", current, states, [33, 42], False),
            ("1", [30, 30, 77, 77] + [0] * 6, states, [34, 43], False),
            ("1", current, {"1": config(["LR", "UD"])}, [75, 30], False),
            ("1", current, {"1": {**states["1"], "platform_min_pass_time": [40, 25]}}, [45, 30], False),
        ):
            with self.subTest(state=state, inputs=inputs, program=program):
                plan, report = process_flow_intersection(
                    road, inputs, program, 17, lambda rid, default: state, lambda rid: {},
                    cold_start_phase_plan=candidate,
                )
                self.assertTrue(report["success"], report)
                self.assertEqual(plan[:2], expected)
                self.assertEqual("timing_source" in report, used)


    @patch.dict("os.environ", {"AITC_FLOW_ALLOCATOR_SHADOW_ENABLED": "1",
                               "AITC_FLOW_ALLOCATOR_PILOT_MODE": "new"}, clear=True)
    def test_observed_stage_demand_follows_its_program_to_dispatch(self):
        road = "2702794"
        names = ["LR", "L", "LRL", "UD", "UDL"]
        selected = {**config(["LR", "LRL", "UD", "UDL"]), "min_pass_time": [50, 40, 50, 40]}
        observed = {**config(names), "min_pass_time": [50, 50, 40, 50, 40]}
        states = {"1": selected, "3": observed}
        cross = {"phase": {str(i+1): name for i, name in enumerate(names)}, "Cycle": [[1, 2, 3, 4, 5]],
                 "LaneNo": {d: {"1": "1B", "2": "1A"} for d in "UDLR"}}
        pattern = [i+1 for i, duration in enumerate(observed["min_pass_time"]) for _ in range(duration // 2)]
        extend = {1000+t: [{"CrossId": road, "curStageNo": str(pattern[t % len(pattern)])}]
                  for t in range(600)}
        flow = {1200: {"pass": {d: [0, 60, 10]+[0]*7 for d in "UDLR"}}}
        for table_time in (None, 40, 75):
            table = {"U": {str(table_time): [0, 20]+[0]*8}} if table_time else {}
            north_south = max(50, table_time or 0)
            with self.subTest(table_time=table_time), tempfile.TemporaryDirectory() as directory:
                record = record_shadow_comparison(
                    road, [0]*10, flow, extend, experience_table={road: table},
                    cross_info={road: cross}, road_info={road: states}, log_directory=directory, runtime_mode="new",
                )
                self.assertEqual(record["selected_schedule_source"], "new")
                self.assertEqual(record["cold_start"]["matching_programs"], ["3"])
                coordinate = {}
                with patch("lib.data_ANS.flow_allocator_shadow.record_shadow_comparison", return_value=record):
                    current = select_pilot_schedule(road, [0]*10, flow, extend, coordinate_set=coordinate)
                def dispatch(program, programs=states, vector=current):
                    return process_flow_intersection(
                        road, vector, programs, 17, lambda _, default: program, lambda _: {},
                        cold_start_phase_plan=coordinate.get("cold_start_phase_plan"),
                    )
                matched, _ = dispatch("3")
                self.assertEqual(matched[:5], [50, 50, 40, north_south, 40])
                plan, report = dispatch("1")
                self.assertEqual(plan[:4], [50, 40, north_south, 40])
                self.assertEqual(plan[9], 1)
                self.assertEqual(report["cold_start_programs"], ["3"])
                # 同一方案在热更新后也可能具有不同的阶段布局。
                replaced, _ = dispatch("3", {"1": selected, "3": selected})
                self.assertEqual(replaced[:4], plan[:4])
                # 独立提供的新方向向量由正常的阶段适配处理。
                override, _ = dispatch("1", vector=[65]*8+[0, 0])
                self.assertEqual(override[:4], [65]*4)

    def test_two_observed_rounds_supply_one_round_of_selected_program(self):
        current = [70, 0, 101, 101, 70, 0, 0, 0, 0, 0]
        observed = {"direction_vector": current.copy(), "program_ids": ["3"],
                    "phase_names": ["LR", "U", "LR", "U"], "observed_phase_times": [61, 35, 40, 35],
                    "base_direction_times": {"U": 30, "UTL": 30, "L": 30, "R": 30}}
        plan, _ = process_flow_intersection(
            "1700035", current, {"1": config(["U", "RL"])}, 17,
            lambda _, state: state, lambda _: {}, cold_start_phase_plan=observed,
        )
        self.assertEqual(plan[:2], [35, 51])

    def test_other_program_keeps_only_traceable_stage_durations(self):
        phases = ["LR", "L", "UD"]
        current = [65, 65, 112, 70, 0, 0, 42, 0, 0, 0]
        observed = {"direction_vector": current.copy(), "program_ids": ["3"], "phase_names": phases,
                    "observed_phase_times": [70, 42, 65],
                    "base_direction_times": {"U": 37, "D": 37, "L": 30, "R": 30, "LTL": 30}}
        for selected, expected in (
            (["DU", "LR"], [65, 70]),                 # 删掉西单放，东西、南北共放仍能对应
            (["UD", "RL", "L"], [65, 70, 42]),        # 循环起点与阶段别名不同
            (["UD", "LR", "LR"], [65, 15, 15]),       # 一次反馈无法定出两个重复阶段的时长
        ):
            with self.subTest(selected=selected):
                result, report = process_flow_intersection(
                    "2702794", current, {"1": config(selected), "3": config(phases)}, 8,
                    lambda _, default: "1", lambda _: {}, cold_start_phase_plan=observed,
                )
                self.assertTrue(report["success"], report)
                self.assertEqual(result[:len(selected)], expected)
                self.assertEqual(report["timing_source"], "selected_program_stage_projection")

    @patch.dict("os.environ", {"AITC_FLOW_ALLOCATOR_SHADOW_ENABLED": "1",
                               "AITC_FLOW_ALLOCATOR_PILOT_MODE": "new"}, clear=True)
    def shared_phase_case(self, road, shared, limited, phases, *, limited_flow=80, turn_flow=40,
                          turn_table=False, enough_capacity=False, bad_feedback=False, turn_min=20,
                          forced="1", rotate=False, receiver_max=150):
        turn = shared + "TL"
        names = (phases[0], shared, phases[1])
        cross = {"phase": dict(zip(("1", "2", "3"), names)), "Cycle": [[1, 2, 3]],
                 "LaneNo": {d: {"1": "1B"} for d in "UDLR"}}
        cross["LaneNo"][shared]["2"] = "1A"
        def vector(first, second=0):
            return [0, first, second] + [0] * 7
        flow = {1200: {"pass": {d: vector(10) for d in "UDLR"}}}
        flow[1200]["pass"].update({shared: vector(300, turn_flow), limited: vector(limited_flow)})
        table = {d: {"48": vector(200)} for d in "UDLR"}
        table[shared] = {"63": vector(30)}
        table[limited] = {"48": vector(200 if enough_capacity else 30)}
        if turn_table:
            table[turn] = {"63": vector(0, 200)}
        # 现场反馈周期 132 秒，当前候选 159 秒。调整只使用当前选中方案的两阶段预算。
        stages = ["0"] if bad_feedback else ["1"] * 42 + ["2"] * 35 + ["3"] * 55
        extend = {1000 + t: [{"CrossId": road, "curStageNo": stages[t % len(stages)]}] for t in range(600)}
        program = {"phase": list(names), "min_pass_time": [20, turn_min, 35],
                   "max_pass_time": [150] * 3, "platform_max_pass_time": [receiver_max, 150, 150]}
        if rotate:
            program = {k: v[-1:] + v[:-1] for k, v in program.items()}
        with tempfile.TemporaryDirectory() as directory:
            record = record_shadow_comparison(
                road, [0] * 10, flow, extend, experience_table={road: table},
                cross_info={road: cross}, road_info={road: {"1": program}},
                log_directory=directory, runtime_mode="new",
            )
        coordinate = {}
        with patch("lib.data_ANS.flow_allocator_shadow.record_shadow_comparison", return_value=record):
            current = select_pilot_schedule(road, [0] * 10, flow, extend, coordinate_set=coordinate)
        plan, report = process_flow_intersection(
            road, current, {"1": program, "2": program}, 8, lambda rid, state: forced,
            lambda rid: {}, cold_start_phase_plan=coordinate.get("cold_start_phase_plan"),
        )
        self.assertTrue(report["success"], report)
        return plan[:3], report, record

    def test_shared_green_is_counted_once_on_both_axes_and_in_both_directions(self):
        for road, shared, limited, phases in (("1700269", "D", "U", ("UD", "LR")),
                                             ("2703320", "U", "D", ("UD", "LR")),
                                             ("1700240", "R", "L", ("LR", "UD"))):
            with self.subTest(shared=shared):
                plan, report, record = self.shared_phase_case(road, shared, limited, phases)
                self.assertEqual(record["cold_start"]["status"], "shared_phase_demand_available")
                self.assertEqual(plan, [74, 37, 48])
                self.assertEqual(report["served_movement_times"][shared], 111)
                self.assertEqual(report["unmet_movement_times"], {})
                self.assertEqual(report["timing_source"], "shared_phase_flow_budget")
                self.assertEqual(report["shared_phase_transfers"], [{
                    "borrowed": shared + "TL", "limited": limited, "shared": shared,
                    "critical_lane_flows": [40, 80], "seconds": 26,
                }])

    def test_shared_green_respects_measurements_program_and_effective_bounds(self):
        for kwargs, expected in (
            ({"turn_min": 55}, [56, 55, 48]),
            ({"receiver_max": 52}, [52, 59, 48]),
            ({"rotate": True}, [48, 74, 37]),
            ({"turn_flow": 120}, [48, 63, 48]),
            ({"turn_flow": 0}, [48, 30, 48]),
            ({"turn_table": True}, [48, 63, 48]),
            ({"enough_capacity": True}, [48, 63, 48]),
            ({"bad_feedback": True}, [20, 20, 35]),
            ({"forced": "2"}, [48, 63, 48]),
        ):
            with self.subTest(kwargs=kwargs):
                plan, report, _record = self.shared_phase_case("1700269", "D", "U", ("UD", "LR"), **kwargs)
                self.assertEqual(plan, expected)
                self.assertEqual("shared_phase_transfers" in report, bool(kwargs.keys() & {"turn_min", "receiver_max", "rotate"}))

    def test_new_default_program_and_forced_program_survive_finalization(self):
        road = "999999"
        states = {"3": config(["LR", "UD"]), "2": config(["UD", "LR"])}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"overrides.json"
            path.write_text('{"999999": 3}')
            with patch.object(strategy, "PLATFORM_PHASE_ROAD_IDS", {road}), \
                    patch.object(strategy, "_PLAN_OVERRIDES_PATH", path), \
                    patch.object(strategy, "_PLAN_OVERRIDES_CACHE", {"signature": None, "data": {}}):
                for forced, expected in [("3", [80,40]), ("2", [40,80])]:
                    plan, report = process_flow_intersection(
                        road, [40,30,80,70]+[0]*6, states, 17,
                        lambda rid, state: forced, lambda rid: {})
                    self.assertTrue(report["success"], report)
                    self.assertIsNone(report["road_group"])
                    self.assertEqual(plan[:2], expected)
                    plans = {road: plan}
                    with patch("lib.control_functions.global_processors.finalization.apply_floating_value",
                               return_value=(plans, {})):
                        plans, _ = finalize_plan_values(plans, road_info={road: states})
                    self.assertEqual(strategy.resolve_output_program_id(road, plans[road][9]), int(forced))
                self.assertEqual(strategy.resolve_output_program_id(road, 0), 0)
                self.assertEqual(strategy.resolve_output_program_id(road, None), 3)
                plan, report = process_flow_intersection(
                    road, [0]*10, states, 17, lambda rid, state: "9", lambda rid: {})
                self.assertTrue(report["success"], report)
                self.assertEqual(plan[9], 3)
                self.assertEqual(plan[:2], [30,30])

    def test_all_registered_roads_follow_the_same_mode_and_pilot_scope(self):
        from lib.data_ANS import flow_allocator_shadow as shadow

        for env, expected in (({}, "new"), ({"AITC_FLOW_ALLOCATOR_PILOT_MODE": "shadow"}, "shadow"),
                              ({"AITC_FLOW_ALLOCATOR_PILOT_MODE": "legacy"}, "legacy")):
            with self.subTest(env=env), patch.dict("os.environ", env, clear=True):
                self.assertEqual({shadow._pilot_mode(r) for r in strategy.PLATFORM_PHASE_ROAD_IDS}, {expected})
                self.assertTrue(strategy.PLATFORM_PHASE_ROAD_IDS <= shadow._target_road_ids())

        with patch.dict("os.environ", {"AITC_FLOW_ALLOCATOR_PILOT_ROADS": "1700452"}, clear=True):
            with patch.object(shadow, "record_shadow_comparison") as compare:
                self.assertEqual(shadow.select_pilot_schedule("1700124", [30] * 10, {}, {}), [30] * 10)
                compare.assert_not_called()

    def test_explicit_pilot_and_learning_scopes_remain_authoritative(self):
        from lib.data_ANS import flow_allocator_shadow as shadow, experience_runtime as runtime
        env = {"AITC_FLOW_ALLOCATOR_PILOT_ROADS": "190",
               "AITC_EXPERIENCE_POOL_ROADS": "190", "AITC_EXPERIENCE_TABLE_UPDATE_ROADS": "191"}
        with patch.dict("os.environ", env, clear=True):
            self.assertEqual(shadow._target_road_ids(), {"190"})
            self.assertEqual(runtime._configured_update_roads(), {"191"})
            self.assertEqual(runtime._configured_collection_roads(), ["190", "191"])


if __name__ == "__main__":
    unittest.main()
