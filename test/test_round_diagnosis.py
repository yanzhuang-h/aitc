"""总控历史诊断的脱敏证据和真实 HTTP 契约测试。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from agents.round_diagnosis import BJ, EMPTY_TABLE, diagnose_round
from runtime.http_server import HttpRuntimeServer


class RoundDiagnosisTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        env = patch.dict(os.environ, {"AITC_DIAGNOSTIC_LOG_DIR": directory.name})
        env.start()
        self.addCleanup(env.stop)
        self.date = "2026-11-25"
        self.road = "1700035"
        self.t0 = datetime(2026, 11, 25, 8, tzinfo=BJ).timestamp()
        self.ingestor = Mock()
        self.server = HttpRuntimeServer(
            ops_planning=False,  # 旧版自然语言入口对照
            host="127.0.0.1",
            port=0,
            ingestor=self.ingestor,
            config_service=None,
            query_service=None,
        )
        self.server.start()
        self.addCleanup(self.server.stop)

    def append(self, name, **fields):
        with (self.root / name).open("a") as out:
            print(json.dumps(fields), file=out)

    def post(self, path="/api/agent/query", **fields):
        request = Request(
            "http://%s:%d%s" % (*self.server.address, path),
            data=json.dumps(fields).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urlopen(request, timeout=12) as response:
            return json.load(response)

    def query(self, time="08:00", **kwargs):
        fields = dict(intent="diagnose_round", cross_id=self.road, date=self.date, time=time)
        fields.update(kwargs)
        return self.post(**fields)["data"]

    def candidate(self, second, batch):
        self.append(
            f"flow_time_allocator_{self.date}.jsonl",
            road_id=self.road,
            batch_id=batch,
            observed_at=self.t0 + second,
            experience_road_sha256=EMPTY_TABLE,
            selected_schedule_source="new",
            flow_directions=["L"],
            cold_start=dict(
                phase_names=["LR", "U"],
                reference_phase_times=[28, 53],
                allocated_phase_times=[28, 53],
                held_phase_indexes=[0, 1],
                reference_cycle_count=6,
                status="observed_cycle_flow_budget",
            ),
        )

    def send(self, second, batch, greens):
        self.append(
            f"{self.date}_send.txt",
            AITC_DECISION_BATCH_ID=batch,
            AITC_SYS_TS=self.t0 + second,
            additional={
                "tlLogic": {
                    "id": self.road,
                    "programID": 1,
                    "phase": [{"duration": v} for v in greens],
                }
            },
        )

    def decision(self, batch, safety_report, second=2):
        self.append("server.log", event="aitc.decision", intersection_id=self.road,
                    input_timestamp=self.t0 + second, batch_id=batch, status="published",
                    safety_report=safety_report)

    def test_why_exposes_only_matching_batch_bounds_and_known_rule_names(self):
        self.decision("another", {"missing_rules": ["intersection_config"]}, second=42)
        self.decision("chosen", {
            "msg": "不可见", "fallback_reason": {"raw": "不可见"}, "safety_status": "partial",
            "missing_rules": ["phase_1_bounds", "不可见", {"raw": "不可见"}],
            "bounds_check": {
                "status": "checked", "source": "mixed", "checked_indexes": [0, 1],
                "missing_indexes": [], "road_info_indexes": [1], "zero_minimum_indexes": [1],
                "raw": "不可见",
            },
        })
        self.send(14, "chosen", [28, 53])
        response = self.post(intent="ops_query", request_text=f"{self.road} {self.date} 08:00:14 为什么这么发")
        data = response["data"]
        self.assertEqual(data["batch_id"], "chosen")
        self.assertEqual(data["decision"]["missing_rules"], ["phase_1_bounds"])
        self.assertEqual(data["decision"]["bounds_check"]["checked_indexes"], [0, 1])
        self.assertNotIn("不可见", json.dumps(response, ensure_ascii=False))
        for phrase in ("独立边界配置缺少第 2 阶段", "第 1、2 阶段已", "第 2 阶段采用 road_info",
                       "第 2 阶段的绿时下限为 0 秒"):
            self.assertIn(phrase, response["summary"])
        self.assertNotIn("缺少该路口", response["summary"])
        self.assertEqual(data["decision"]["safety_status"], "partial")
        self.assertIn("安全校验仍为部分覆盖", response["summary"])
        self.assertNotIn("未检查绿时", response["summary"])

    def test_safety_fallback_is_flat_and_not_repeated(self):
        self.append("server.log", event="aitc.decision", intersection_id=self.road,
                    input_timestamp=self.t0 + 2, batch_id="one", status="published",
                    fallback_reason=["safety:invalid_signal_plan_contract"],
                    safety_report={"fallback_reason": ["invalid_signal_plan_contract", "empty_active_program"]})
        result = self.query(batch_id="one")
        self.assertEqual(result["reasons"], ["safety:invalid_signal_plan_contract", "empty_active_program"])

    def test_incomplete_bounds_do_not_imply_absent_evidence_or_blocked_send(self):
        self.decision("one", {
            "missing_rules": ["program_config"],
            "bounds_check": {
                "status": "incomplete", "source": "road_info", "checked_indexes": [0],
                "missing_indexes": [1], "road_info_indexes": [0], "zero_minimum_indexes": [],
            },
        })
        self.send(14, "one", [28, 53])
        args = dict(cross_id=self.road, date=self.date, time="08:00", batch_id="one")
        response = self.post(intent="diagnose_round", **args)
        self.assertEqual(response["data"]["decision"]["bounds_check"]["status"], "incomplete")
        self.assertEqual(response["data"]["sent"][0]["greens"], [28, 53])
        for phrase in ("独立边界配置缺少该方案", "第 1 阶段已按 road_info 检查", "第 2 阶段缺少边界规则，未检查"):
            self.assertIn(phrase, response["summary"])
        with patch("safety.coverage.read_bounds_check", side_effect=AssertionError) as read:
            answer = self.post(intent="query_round_send", **args)
            read.assert_not_called()
        self.assertEqual(answer["data"]["status"], "sent")
        self.assertNotIn("边界", answer["summary"])

    def test_legacy_bounds_vs_absent_evidence_and_explicit_missing_rules(self):
        for batch, report, status, expected in (
            ("no-report", None, "unknown", "缺少当批边界检查明细"),
            ("legacy", {"msg": "OK (road_info fallback)"}, "unknown", "旧记录提示用过 road_info"),
            ("malformed", ["不可见"], "unknown", "缺少当批边界检查明细"),
            ("disabled", {"bounds_check": {
                "status": "not_applicable", "source": "none", "checked_indexes": [],
                "missing_indexes": [], "road_info_indexes": [], "zero_minimum_indexes": [],
            }}, "not_applicable", "不适用阶段绿时边界检查"),
            ("period", {"bounds_check": {
                "status": "checked", "source": "controller_period", "checked_indexes": [0, 1],
                "missing_indexes": [], "road_info_indexes": [], "zero_minimum_indexes": [],
            }}, "checked", "按信号机分时合并规则检查"),
            ("no-rules", {"missing_rules": ["intersection_config"], "bounds_check": {
                "status": "missing", "source": "missing", "checked_indexes": [],
                "missing_indexes": [0, 1], "road_info_indexes": [], "zero_minimum_indexes": [],
            }}, "missing", "第 1、2 阶段缺少边界规则，未检查"),
        ):
            with self.subTest(batch=batch):
                self.decision(batch, report)
                response = self.post(intent="diagnose_round", cross_id=self.road,
                                     date=self.date, time="08:00", batch_id=batch)
                self.assertEqual(response["data"]["decision"]["bounds_check"]["status"], status)
                self.assertIn(expected, response["summary"])
                if status == "unknown":
                    self.assertNotIn("未检查绿时", response["summary"])
                    self.assertIn("无法确认", response["summary"])
                self.assertNotIn("不可见", json.dumps(response, ensure_ascii=False))

    def test_lookup_is_directional_and_reference_wins_even_after_a_hit(self):
        self.append(f"flow_time_allocator_{self.date}.jsonl", road_id=self.road, batch_id="one",
                    observed_at=self.t0 + 2, status="ok", selected_schedule_source="new",
                    quality_passed=True, decisions={
                        "L": dict(status="matched_capacity_threshold", requested_flow=23, table_green_time=48,
                                  selected_green_time=48, raw="不可见"),
                        "U": dict(status="fallback_missing_experience_points", requested_flow=3, table_green_time=30),
                        "DTL": dict(status="over_capacity_at_max_time", requested_flow=42, table_green_time=55),
                        "R": dict(status="cold_start_observed_cycle", requested_flow=5, table_green_time=0),
                        "private": {"raw": "不可见"},
                    })
        self.append("server.log", event="aitc.decision", intersection_id=self.road,
                    input_timestamp=self.t0 + 3, batch_id="one", status="published",
                    flow_dispatch={"mode": "reference"})
        self.send(14, "one", [28, 53])
        self.send(14, "one", [28, 53])
        response = self.post(intent="ops_query", request_text=f"{self.road} {self.date} 08:00 这轮用了经验吗")
        self.assertEqual(response["status"], "ok")
        data = response["data"]
        self.assertEqual(data["candidate"]["experience"]["matched_seconds"], {"L": 48})
        self.assertEqual(data["decision"]["dispatch_mode"], "reference")
        self.assertEqual(data["sent"][0]["greens"], [28, 53])
        self.assertNotIn("不可见", json.dumps(response, ensure_ascii=False))
        for phrase in ("采用分时参考", "不能单独证明", "不能仅凭记录条数", "经验点不足", "超过经验覆盖能力"):
            self.assertIn(phrase, response["summary"])
        self.assertEqual(self.query()["candidate"], data["candidate"])
        self.assertIsNone(data["files_checked"]["send"]["socket_observations"]["same_connection_rebroadcasts"])

    def test_first_zero_send_and_missing_decision_keep_all_wire_stages(self):
        self.send(14, "zero", [0, 45, 35])
        text = f"{self.road} {self.date} 08:00 实际发了什么"
        for request in (
            dict(intent="query_round_send", cross_id=self.road, date=self.date, time="08:00"),
            dict(intent="ops_query", request_text=text),
        ):
            response = self.post(**request)
            self.assertEqual(response["data"]["sent"][0]["greens"], [0, 45, 35])
            self.assertIn("首段 0 秒", response["summary"])
            self.assertIn("[0, 45, 35]", response["summary"])
            self.assertIn("发送日志记录 08:00:14", response["summary"])
            self.assertNotIn("时段表", response["summary"])
            self.assertEqual(set(response["data"]["files_checked"]), {"send"})
            self.assertNotIn("candidate_replay", str(response["meta"]["trace"]))
        why = self.post(intent="ops_query", request_text=f"{self.road} {self.date} 08:00 为什么首段 0 秒")
        self.assertEqual(why["data"]["status"], "missing_evidence")
        self.assertEqual(why["data"]["reasons"], [])
        self.assertIn("[0, 45, 35]", why["summary"])
        self.assertIn("成因待核实", why["summary"])
        self.assertNotIn("首段占位", why["summary"])

    def test_first_zero_decision_requires_batch_reference_for_explanation(self):
        # 合成同批证据。候选方向向量与报文的阶段秒数分别保存。
        cold = {"allocated_phase_times": [0, 45, 30], "phase_names": ["U", "UD", "L"]}
        self.append(f"flow_time_allocator_{self.date}.jsonl", road_id=self.road,
                    batch_id="zero", observed_at=self.t0 + 2, cold_start=cold)
        slot = {"program": "1", "stage_numbers": ["5", "1", "6"], "phase_times": [0, 40, 30],
                "secret": "不可见"}
        report = {"safety_status": "partial", "bounds_check": {
            "status": "checked", "source": "platform_timetable", "checked_indexes": [1, 2],
            "missing_indexes": [], "road_info_indexes": [], "zero_minimum_indexes": []}}
        for batch, program in (("zero", "1"), ("other", "2")):
            self.append("server.log", event="aitc.decision", intersection_id=self.road,
                        input_timestamp=self.t0 + 2, batch_id=batch, status="published",
                        trace_id=f"trace-{batch}", safety_report=report,
                        candidate_legacy=[0, 17, 22, 0, 0, 0, 0, 0, 0, 1],
                        final_legacy=[0, 45, 35, 0, 0, 0, 0, 0, 0, 1],
                        formatted_plan={"programID": 1, "phase": [{"duration": x} for x in [0, 45, 35]]},
                        flow_dispatch={"program": "1", "mode": "reference", "phases": ["U", "UD", "L"],
                                       "platform_schedule": dict(slot, program=program)})
        self.send(14, "zero", [0, 45, 35])
        self.send(14, "other", [45, 35])
        args = dict(cross_id=self.road, date=self.date, time="08:00", batch_id="zero")
        answer = self.post(intent="diagnose_round", **args)
        natural = self.post(intent="ops_query", request_text=f"{self.road} {self.date} 08:00 批次 zero 为什么首段是 0 秒")
        self.assertEqual(natural["summary"], answer["summary"])
        data = answer["data"]
        self.assertEqual(data["decision"]["platform_schedule"], {
            "program": "1", "stage_numbers": ["5", "1", "6"], "phase_times": [0, 40, 30]})
        self.assertEqual(data["decision"]["published"]["greens"], [0, 45, 35])
        self.assertEqual(data["candidate"]["allocated_phase_times"], [0, 45, 30])
        self.assertTrue(data["sent_timing_matches_published"])
        self.assertIn("未核实", data["controller_execution"])
        for phrase in ("[0, 45, 30]", "[0, 40, 30]", "[0, 45, 35]", "首段 0 秒", "阶段号 5",
                       "第 2、3 阶段已按平台时段补全", "安全校验仍为部分覆盖", "同批发送与发布一致"):
            self.assertIn(phrase, answer["summary"])
        self.assertNotIn("不可见", json.dumps(answer, ensure_ascii=False))
        self.assertNotIn("17, 22", answer["summary"])
        self.assertNotIn("35, 0", answer["summary"])
        self.assertIn("trace-zero", str(natural["meta"]["trace"]))

        args["batch_id"] = "other"
        conflict = self.post(intent="diagnose_round", **args)
        self.assertFalse(conflict["data"]["sent_timing_matches_published"])
        self.assertIsNone(conflict["data"]["decision"].get("platform_schedule"))
        self.assertIn("同批发送与发布不一致", conflict["summary"])
        self.assertIn("platform_schedule", str(conflict["data"]["needed"]))
        self.assertNotIn("阶段号 5", conflict["summary"])

    def test_short_cycle_bounds_failure_does_not_prove_the_reference_was_sent(self):
        for batch, status, clue in (("short", "no_matching_program_bounds", "未匹配到方案绿时边界"),
                                    ("multi", "conflicting_matching_program_bounds", "绿时边界互相冲突")):
            self.append(f"flow_time_allocator_{self.date}.jsonl", road_id=self.road,
                        batch_id=batch, observed_at=self.t0, cold_start={"status": status})
            result = self.post(intent="diagnose_round", cross_id=self.road, date=self.date,
                               time="08:00", batch_id=batch)
            self.assertIn(clue, result["summary"])
            self.assertFalse(result["data"]["sent"])
            self.assertFalse(result["data"].get("decision"))
            self.assertNotIn("已发布", result["summary"])

    def test_duplicate_stage_ids_cannot_explain_zero_even_with_matching_program(self):
        slot = {"program": "1", "stage_numbers": ["5", "05", "6"], "phase_times": [0, 40, 30]}
        self.append("server.log", event="aitc.decision", intersection_id=self.road,
                    input_timestamp=self.t0, batch_id="amb", status="published",
                    formatted_plan={"programID": 1, "phase": [{"duration": x} for x in [0, 40, 30]]},
                    flow_dispatch={"program": "1", "mode": "reference", "phases": ["U", "U", "L"],
                                   "platform_schedule": slot})
        self.send(14, "amb", [0, 40, 30])
        result = self.post(intent="diagnose_round", cross_id=self.road, date=self.date,
                           time="08:00", batch_id="amb")
        self.assertIsNone(result["data"]["decision"].get("platform_schedule"))
        self.assertIn("platform_schedule", str(result["data"]["needed"]))
        self.assertNotIn("阶段号 5", result["summary"])

    def test_direction_vector_and_padding_cannot_prove_a_zero_stage(self):
        self.append("server.log", event="aitc.decision", intersection_id=self.road,
                    input_timestamp=self.t0 + 2, batch_id="padded", status="published",
                    candidate_legacy=[0, 0, 35, 0, 0, 0, 0, 0, 0, 1],
                    final_legacy=[45, 35, 0, 0, 0, 0, 0, 0, 0, 1],
                    formatted_plan={"programID": 1, "phase": [{"duration": 45}, {"duration": 35}]})
        self.send(14, "padded", [45, 35])
        answer = self.post(intent="diagnose_round", cross_id=self.road, date=self.date, time="08:00")
        self.assertIn("[45, 35]", answer["summary"])
        self.assertNotIn("首段", answer["summary"])
        self.assertNotIn("35, 0", answer["summary"])

    def test_send_clock_and_connection_scope_at_http_boundary(self):
        for connection, broadcast in (("x", "a"), ("y", "a"), ("x", "b"), ("x", "b")):
            self.append(f"{self.date}_send.txt", AITC_DECISION_BATCH_ID="one", AITC_SYS_TS=self.t0 + 62,
                        AITC_CONNECTION_ID=connection, AITC_BROADCAST_ID=broadcast,
                        AITC_SOCKET_SENT_AT_MS=int(self.t0 + 59) * 1000,
                        additional={"tlLogic": {"id": self.road, "programID": 1, "phase": [{"duration": 28}]}})
        response = self.post(intent="query_round_send", cross_id=self.road, date=self.date, time="08:00")
        data = response["data"]
        self.assertEqual(data["status"], "sent")
        self.assertEqual(data["sent"][0]["clock"], "socket_completed")
        self.assertIn("本机写入完成 08:00:59", response["summary"])
        self.assertEqual(data["sent"][0]["at"][11:19], "08:00:59")
        evidence = data["files_checked"]["send"]["socket_observations"]
        self.assertEqual(evidence["same_connection_rebroadcasts"], 1)
        self.assertEqual(evidence["multi_connection_broadcasts"], 1)
        self.assertIn("重发 1 次", response["summary"])
        self.assertNotIn("candidate_replay", str(response["meta"]["trace"]))

    def test_send_batch_and_time_conflict_requires_clarification(self):
        self.send(14, "B1", [28, 53])
        self.send(58, "B2", [31, 47])
        args = dict(intent="query_round_send", cross_id=self.road, date=self.date)
        for time in ("08:00:58", "08:01"):
            with self.subTest(time=time):
                response = self.post(**args, time=time, batch_id="B1")
                data = response["data"]
                self.assertEqual(data["status"], "clarify")
                self.assertEqual(data["sent"], [])
                self.assertIsNone(data["send_records_total"])
                self.assertEqual(set(data["files_checked"]), {"send"})
                self.assertIn("请核对批次和发送时刻", response["summary"])
                for detail in ("未找到", "08:00:14", "B2", "[28, 53]", "[31, 47]"):
                    self.assertNotIn(detail, str(response))
        absent = self.post(**args, time="08:00:58", batch_id="unknown")
        self.assertEqual(absent["data"]["status"], "no_match")

    def test_delayed_batch_is_labelled_and_never_overrides_a_conflicting_record(self):
        self.send(70, "B1", [28, 53])
        args = dict(intent="query_round_send", cross_id=self.road, date=self.date, batch_id="B1")
        late = self.post(**args, time="08:00")
        self.assertEqual(late["data"]["status"], "sent")
        self.assertIn("晚于查询分钟", late["summary"])
        self.assertIn("08:01:10", late["summary"])
        self.assertEqual(self.post(**args, time="08:00:14")["data"]["status"], "clarify")
        self.send(14, "B2", [31, 47])
        self.assertEqual(self.post(**args, time="08:00")["data"]["status"], "clarify")

    def test_send_window_limits_rebroadcasts_but_diagnosis_links_by_batch(self):
        self.decision("B1", {})
        self.send(14.2, "B1", [28, 53])
        self.send(65, "B1", [28, 53])
        for time in ("08:00:14", "08:00"):
            direct = self.query(time, intent="query_round_send", batch_id="B1")
            self.assertEqual(direct["status"], "sent")
            self.assertEqual(direct["send_records_total"], 1)
            self.assertEqual(direct["sent"][0]["at"][11:19], "08:00:14")
            self.assertEqual(direct["files_checked"]["send"]["matches"], 1)
        for time in ("08:00:02", "08:00:14"):
            diagnosis = self.query(time)
            self.assertEqual(diagnosis["batch_id"], "B1")
            self.assertEqual(diagnosis["at"][11:19], "08:00:02")
            self.assertEqual(diagnosis["send_records_total"], 2)

    def test_ambiguous_then_batch_and_actual_send(self):
        self.candidate(2, "first")
        self.candidate(52, "next")
        self.append(
            "server.log",
            event="aitc.decision",
            intersection_id=self.road,
            input_timestamp=self.t0 + 2,
            batch_id="first",
            status="published",
            trace_id="t1",
            formatted_plan={
                "programID": 1,
                "phase": [{"duration": 28}, {"duration": 53}],
            },
        )
        self.send(14, "first", [28, 53])
        self.send(14, "first", [28, 53])
        self.send(14, "unrelated", [25, 50])
        first = self.query()
        self.assertEqual(first["status"], "ambiguous")
        self.assertEqual({r["batch_id"] for r in first["rounds"]}, {"first", "next"})
        result = self.query(batch_id="first")
        self.assertEqual(result["decision"]["published"]["greens"], [28, 53])
        self.assertEqual(len(result["sent"]), 1)
        self.assertEqual(result["sent"][0]["records"], 2)
        self.assertTrue(result["sent_timing_matches_published"])
        self.assertTrue(result["candidate"]["empty_experience"])
        self.assertEqual(result["replay"]["status"], "unavailable")
        self.assertIn("未核实", result["controller_execution"])
        self.assertEqual(self.query("08:00:14")["status"], "ambiguous")

    def test_rotated_trace_wins_for_requested_date_only(self):
        self.candidate(2, "previous")
        self.send(14, "previous", [28, 53])
        self.decision("previous", {})
        name = f"server.log.{self.date}"
        (self.root / "server.log").rename(self.root / name)
        self.append("server.log", event="aitc.decision", intersection_id=self.road,
                    input_timestamp=self.t0 + 86402, batch_id="today", status="published")
        result = self.query("08:00:14")
        self.assertEqual(result["sources"]["decision"], name)
        self.assertEqual(result["batch_id"], "previous")
        self.assertEqual(result["decision"]["status"], "published")
        self.assertEqual(result["sent"][0]["greens"], [28, 53])
        current = self.query(date="2026-11-26")
        self.assertEqual(current["sources"]["decision"], "server.log")
        self.assertEqual(current["batch_id"], "today")

    def test_trace_search_stays_in_explicit_directory_without_following_link_to_siblings(self):
        from datahub.archive import daily_files

        self.decision("outside", {})
        active = self.root / "server.log"
        rotated = active.with_name(f"server.log.{self.date}")
        active.rename(rotated)
        active.touch()
        evidence = self.root / "evidence"
        evidence.mkdir()
        (evidence / "server.log").symlink_to(active)
        with patch("app.paths.PROJECT_ROOT", self.root), patch.dict(
            os.environ, AITC_DIAGNOSTIC_LOG_DIR=str(evidence)
        ):
            self.assertEqual(daily_files(self.date)["trace"], evidence / "server.log")
            self.assertEqual(self.query()["status"], "missing_evidence")

    def test_default_trace_prefers_matching_rotation_then_log_directory(self):
        from datahub.archive import daily_files

        logs = self.root / "logs_data"
        logs.mkdir()
        name = f"server.log.{self.date}"
        (logs / "server.log").touch()
        (self.root / name).touch()
        with patch.multiple("app.paths", DATA_ROOT=self.root, LOGS_DIR=logs, PROJECT_ROOT=self.root):
            os.environ.pop("AITC_DIAGNOSTIC_LOG_DIR")
            self.assertEqual(daily_files(self.date)["trace"], self.root / name)
            (logs / name).touch()
            self.assertEqual(daily_files(self.date)["trace"], logs / name)
            self.assertEqual(daily_files("2026-11-26")["trace"], logs / "server.log")

    def test_indexed_diagnosis_keeps_audit_and_broadcasts_across_seconds(self):
        from datahub.archive import daily_files
        from datahub.archive_index import build_evidence_index, index_status

        self.candidate(2, "first")
        for _ in range(2):
            self.send(14, "first", [28, 53])
        self.send(14, "other", [25, 50])
        for batch, seconds in (("first", 2), ("later", 125)):
            self.append("server.log", event="aitc.decision", batch_id=batch,
                        intersection_id=self.road, input_timestamp=self.t0 + seconds,
                        status="published", trace_id=batch)
        files = daily_files(self.date)
        for kind in ("send", "shadow", "trace"):
            with files[kind].open("ab") as stream:
                stream.write(b'{"event":"aitc.decision",\n')
        queries = [
            dict(intent="query_round_send", cross_id=self.road, date=self.date, time="08:00"),
            dict(intent="diagnose_round", cross_id=self.road, date=self.date, time="08:00"),
            dict(intent="diagnose_round", cross_id=self.road, date=self.date,
                 time="08:00:14", batch_id="first"),
            dict(intent="query_latest_send", cross_id=self.road),
        ]
        index = self.root / "index"
        with patch.dict(os.environ, AITC_ARCHIVE_INDEX_DIR=str(index)):
            baseline = [self.post(**q) for q in queries]
            for kind in ("send", "shadow", "trace"):
                build_evidence_index(files[kind], index, kind)
                self.assertEqual(index_status(files[kind], kind)["unassigned"], 1)
            for q, expected in zip(queries, baseline):
                actual = self.post(**q)
                self.assertEqual(actual["data"], expected["data"])
                self.assertEqual(actual["summary"], expected["summary"])
                self.assertEqual({s["mode"] for s in actual["meta"]["trace"]["steps"]
                                  if s["name"] == "archive_lookup"}, {"index"})
            self.assertEqual(baseline[2]["data"]["sent"][0]["records"], 2)
            self.assertEqual(baseline[2]["data"]["decision"]["trace_id"], "first")
            self.send(55, "new", [30, 55])
            self.assertEqual(index_status(files["send"], "send")["state"], "stale")
            new_result = self.post(**queries[-1])
            self.assertEqual(new_result["data"]["plan"]["greens"], [30, 55])
            self.assertEqual(new_result["data"]["status"], "partial")

    def test_index_preserves_clock_rounding_and_excludes_other_road_nested_ids(self):
        from math import nextafter
        from datahub.archive import daily_files
        from datahub.archive_index import build_evidence_index

        self.append("server.log", event="aitc.decision", intersection_id=self.road,
                    input_timestamp=nextafter(float(self.t0), 0), batch_id="boundary", status="published")
        self.append(f"{self.date}_send.txt", additional={"tlLogic": {
            "id": "1700125", "phase": [{"id": self.road, "duration": "bad"}],
        }})
        files = daily_files(self.date)
        index = self.root / "index"
        args = dict(intent="query_round_send", cross_id=self.road, date=self.date, time="08:00")
        with patch.dict(os.environ, AITC_ARCHIVE_INDEX_DIR=str(index)):
            before = self.query()
            send = self.post(**args)["data"]
            self.assertEqual(before["batch_id"], "boundary")
            self.assertEqual(send["status"], "no_match")
            for kind in ("trace", "send"):
                build_evidence_index(files[kind], index, kind)
            self.assertEqual(before, self.query())
            self.assertEqual(send, self.post(**args)["data"])

    def test_platform_only_does_not_borrow_other_dates(self):
        self.candidate(2, "previous")
        self.send(14, "previous", [28, 53])
        b = self.query(time="08:00:07", date="2026-11-27", platform_greens=[24, 38])
        self.assertEqual(b["status"], "missing_evidence")
        self.assertEqual(b["platform_reported_greens"], [24, 38])
        self.assertIsNone(b["decision"])
        self.assertEqual(b["sent"], [])
        self.assertEqual(b["reasons"], [])
        self.assertIn("2026-11-27_send.txt", " ".join(b["needed"]))

    def test_send_only_preserves_evidence_and_marks_unknown_reason(self):
        self.send(14, "unlocated", [24, 38])
        result = self.query(time="08:00:14")
        self.assertEqual(result["sent"][0]["greens"], [24, 38])
        self.assertEqual(result["send_association"], "time_only")
        self.assertFalse(result["decision"])
        self.assertFalse(result["reasons"])

    def test_withheld_and_inconsistent_sent_timing_remain_visible(self):
        self.append(
            "server.log",
            event="aitc.decision",
            intersection_id=self.road,
            input_timestamp=self.t0 + 2,
            batch_id="b",
            status="withheld",
            fallback_reason=["参考无法匹配"],
        )
        result = self.query("08:00:02")
        self.assertIsNone(result["decision"]["published"])
        self.assertIn("参考无法匹配", result["reasons"])
        self.assertFalse(any("发送记录" in x for x in result["needed"]))
        self.append(
            "server.log",
            event="aitc.decision",
            intersection_id=self.road,
            input_timestamp=self.t0 + 52,
            batch_id="c",
            status="published",
            formatted_plan={"programID": 1, "phase": [{"duration": 38}]},
        )
        self.send(65, "c", [37])
        self.assertFalse(self.query("08:00:52")["sent_timing_matches_published"])

    def test_existing_batch_replay_requires_version_and_runs_isolated(self):
        from agents.round_replay import replay_batch
        from test.fixtures.v2_acceptance import source_payloads
        from test.fixtures.v2_baseline_controller import FIXED_TIME

        capture = self.root / "capture" / "demo"
        capture.mkdir(parents=True)
        payloads = source_payloads(FIXED_TIME)
        for kind, payload in (("tcp", payloads[0][2]), ("http", payloads[2][2])):
            (capture / f"{kind}.jsonl").write_text(
                json.dumps({"source": kind, "received_at": FIXED_TIME, "payload": payload}) + "\n"
            )
        row = {
            "batch_id": "demo",
            "at": datetime.fromtimestamp(FIXED_TIME + 50, BJ).isoformat(),
            "version_hint": None,
            "window": 600,
        }
        self.assertEqual(replay_batch(self.root, row, self.road)["status"], "unavailable")
        row["version_hint"] = "V3.0.0"
        with patch("agents.round_replay._release_matches", return_value=True):
            replay = replay_batch(self.root, row, self.road)
        self.assertEqual(replay["status"], "local_batch_replay")
        self.assertIsNone(replay["matches_historical_publication"])

    def test_diagnostic_archive_is_host_owned(self):
        with self.assertRaises(HTTPError) as exc:
            self.query(root="/elsewhere")
        self.assertEqual(exc.exception.code, 400)
        with self.assertRaises(ValueError):
            diagnose_round(self.road, self.date, "25:00")

    def test_long_investigation_allows_ingest_and_bounds_parallel_queries(self):
        entered, release = Event(), Event()

        def slow(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(8))
            return {
                "status": "missing_evidence",
                "cross_id": self.road,
                "date": self.date,
                "time": "08:00",
            }

        with (
            patch("agents.round_diagnosis.diagnose_round", side_effect=slow),
            ThreadPoolExecutor(1) as pool,
        ):
            future = pool.submit(self.query)
            try:
                self.assertTrue(entered.wait(4))
                self.post("/example/aibi/flow", vehicle="fixture")
                self.ingestor.ingest_http.assert_called_once_with({"vehicle": "fixture"})
                with self.assertRaises(HTTPError) as exc:
                    self.query()
                self.assertEqual(exc.exception.code, 429)
            finally:
                release.set()
            self.assertEqual(future.result()["status"], "missing_evidence")
