"""构造隔离归档，经真实 HTTP、Harness 及总控只读工具验证同会话追问。"""

import json
import os
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from agents.ops_memory import MemoryUnavailable, OpsMemory
from agents.round_diagnosis import BJ
from runtime.http_server import HttpRuntimeServer


class OpsMemoryHTTPTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, {"AITC_DIAGNOSTIC_LOG_DIR": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        self.now = 1000
        self.store = OpsMemory(self.root / "ops.sqlite3", ttl_seconds=20, clock=lambda: self.now)
        self.server = HttpRuntimeServer(
            ops_planning=False,  # 旧版自然语言入口对照
            host="127.0.0.1",
            port=0,
            ingestor=None,
            config_service=None,
            query_service=None,
            ops_memory=self.store,
            session_scope=lambda headers: {
                "fixture1": "server-assigned-scope-1",
                "fixture2": "server-assigned-scope-2",
            }.get(headers.get("Authorization")),
        )
        self.server.start()
        self.addCleanup(self.server.stop)
        self.day = "2026-11-25"
        self.road = "1700035"
        self.t0 = datetime(2026, 11, 25, 8, tzinfo=BJ).timestamp()
        self.sendfile = self.root / f"{self.day}_send.txt"
        self.send(14, "B1")
        self.trace = self.root / "server.log"
        self.trace.write_text(
            json.dumps(
                dict(
                    event="aitc.decision",
                    intersection_id=self.road,
                    input_timestamp=self.t0 + 2,
                    trace_id="D1",
                    batch_id="B1",
                    status="published",
                )
            )
            + "\n"
        )

    def send(self, delta, batch):
        frame = dict(id=self.road, programID=1, phase=[dict(duration=28), dict(duration=53)])
        with self.sendfile.open("a") as out:
            print(
                json.dumps(
                    dict(
                        AITC_DECISION_BATCH_ID=batch,
                        AITC_SYS_TS=self.t0 + delta,
                        additional={"tlLogic": frame},
                    )
                ),
                file=out,
            )

    def post(self, text=None, *, token="fixture1", expect=200, **body):
        body.setdefault("intent", "ops_query")
        if text is not None:
            body["request_text"] = text
        request = Request(
            "http://%s:%d/api/agent/query" % self.server.address,
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "Authorization": token},
        )
        try:
            response = urlopen(request, timeout=15)
        except HTTPError as exc:
            response = exc
        with response:
            result = json.load(response)
            self.assertEqual(response.status, expect, result)
        return result

    def first(self, **kw):
        return self.post(
            "实际发了什么？",
            cross_id=self.road,
            date=self.day,
            time="08:00",
            memory={"new": True},
            **kw,
        )

    @staticmethod
    def resume(result):
        saved = result["meta"]["memory"]
        return dict(conversation_id=saved["conversation_id"], after_turn=saved["turn"])

    def wave_record(self, reason="feedback_program_missing"):
        return {
            "event": "aitc.green_wave_shadow", "read_only": True, "batch_id": "B1",
            "decision_traces": {self.road: "D1"}, "captured_at_ms": int(self.t0 * 1000),
            "roads": {self.road: {"choice": "retain_original_path", "corridors": ["C1"]}},
            "corridors": {"C1": {"config_version": "v1", "members": [self.road],
                                 "issues": [{"reason": reason}],
                                 "recommendation": {"private": "UNRELATED_RAW_LOG"}}},
        }

    def test_wave_followup_joins_trace_and_never_replays_or_uses_blocked_recommendation(self):
        wave = json.dumps(self.wave_record()) + "\n"
        self.trace.write_text(wave + self.trace.read_text() + wave)
        with patch("agents.round_diagnosis._raw_replay", side_effect=AssertionError):
            answer = self.first()
            self.assertNotIn("green_wave_lookup", [s["name"] for s in answer["meta"]["trace"]["steps"]])
            result = self.post("那这轮为什么没用绿波？", memory=self.resume(answer))
        data = result["data"]
        self.assertEqual(data["status"], "located")
        self.assertEqual(data["green_wave"]["choice"], "retain_original_path")
        self.assertEqual(data["sources"]["green_wave"], "server.log")
        self.assertIn("缺少反馈方案号", result["summary"])
        self.assertIn("08:00:14", result["summary"])
        self.assertNotIn("UNRELATED_RAW_LOG", json.dumps(result))
        span = next(s for s in result["meta"]["trace"]["steps"] if s["name"] == "green_wave_lookup")
        self.assertEqual((span["batch_id"], span["decision_trace_id"], span["result_status"]), ("B1", "D1", "matched"))
        again = self.post("这轮实际发了什么？", memory=self.resume(result))
        self.assertEqual(again["data"]["status"], "sent")

    def test_wave_does_not_own_every_question_about_a_corridor(self):
        for question, tool in (("这个绿波路口最近一次上报是什么", "query_latest_report"),
                               ("绿波走廊这一分钟过车多少", "query_flow_passages"),
                               ("绿波路口实际发了什么", "query_round_send")):
            reply = self.post(f"{self.road} {self.day} 08:00 {question}")
            calls = [s["tool"] for s in reply["meta"]["trace"]["steps"] if s["name"] == "tool"]
            self.assertEqual(calls, [tool])
        change = self.post("请开启绿波", cross_id=self.road, date=self.day, time="08:00")
        self.assertNotIn("tool", [s["name"] for s in change["meta"]["trace"]["steps"]])

    def test_wave_reports_the_affected_corridor_member(self):
        record = self.wave_record("manual_adjustment")
        review = record["corridors"]["C1"]
        review["members"].append("1700125")
        review["issues"][0]["road"] = "1700125"
        with self.trace.open("a") as stream:
            print(json.dumps(record), file=stream)
        result = self.post(f"{self.road} {self.day} 08:00 绿波建议呢？")
        self.assertIn("1700125 本轮有人工调整", result["summary"])
        self.assertNotIn("UNRELATED_RAW_LOG", json.dumps(result))

    def test_wave_no_inference_from_other_batch_or_conflicting_evidence(self):
        decision = self.trace.read_text()
        wave = self.wave_record()
        def line(**changes):
            return json.dumps({**wave, **changes}) + "\n"
        for extra, expected in (
            ("", "no_match"),
            (line(batch_id="B2"), "no_match"),
            (line(roads={"1700036": {}}), "no_match"),
            (line(read_only=False), "conflict"),
            (line(decision_traces={self.road: "D2"}), "conflict"),
            (line() + json.dumps(self.wave_record("manual_adjustment")), "conflict"),
            (line() + decision.replace('"D1"', '"D2"'), "conflict"),
            ('{"event":"aitc.green_wave_shadow","batch_id":"B1",', "parse_failed"),
        ):
            with self.subTest(state=expected, extra=extra):
                self.trace.write_text(decision + extra)
                result = self.post(f"{self.road} {self.day} 08:00 绿波建议了什么？")
                data = result["data"]
                self.assertEqual(data["status"], "missing_evidence")
                self.assertIsNone(data["green_wave"])
                self.assertEqual(data["files_checked"]["green_wave"]["state"], expected)
                self.assertIn("无法判定", result["summary"])
                self.assertNotIn("缺少反馈方案号", result["summary"])
        self.trace.write_text(line())
        answer = self.first()
        reply = self.post("这轮绿波呢？", memory=self.resume(answer))
        self.assertEqual(reply["data"]["files_checked"]["green_wave"]["state"], "awaiting_decision")
        self.assertIn("稍后重查", reply["summary"])
        # 决策稍后到达，另一批的坏行不应掩盖这批可独立核实的对照。
        self.trace.write_text(line() + decision + '{"event":"aitc.green_wave_shadow","batch_id":"B2",')
        reply = self.post(f"{self.road} {self.day} 08:00 这轮绿波为何未采用？")
        self.assertEqual(reply["data"]["files_checked"]["green_wave"]["state"], "matched")

    def test_wave_ambiguous_round_requires_selection_and_never_matches_another_date(self):
        decision = self.trace.read_text()
        second = json.dumps(dict(json.loads(decision), batch_id="B2", trace_id="D2", input_timestamp=self.t0 + 33))
        self.trace.write_text(decision + second + "\n" + json.dumps(self.wave_record()) + "\n")
        first = self.post(f"{self.road} {self.day} 08:00 这轮绿波呢？", memory={"new": True})
        self.assertEqual(first["data"]["status"], "ambiguous")
        self.assertNotIn("green_wave_lookup", [s["name"] for s in first["meta"]["trace"]["steps"]])
        picked = self.post("B1", memory=self.resume(first))
        self.assertEqual(picked["data"]["batch_id"], "B1")
        self.assertEqual(picked["data"]["green_wave"]["choice"], "retain_original_path")
        choices = self.post(f"{self.road} {self.day} 08:00 这轮绿波呢？", memory={"new": True})
        later = self.post("B2", memory=self.resume(choices))
        self.assertEqual(later["data"]["batch_id"], "B2")
        self.assertIsNone(later["data"]["green_wave"])
        self.assertEqual(later["data"]["status"], "missing_evidence")
        self.assertNotIn("缺少反馈方案号", later["summary"])
        repeat = self.post("这轮绿波建议呢？", memory=self.resume(later))
        self.assertEqual(repeat["data"]["batch_id"], "B2")
        self.assertEqual(repeat["data"]["decision"]["trace_id"], "D2")
        other = self.post("那 2026-11-27 08:00 这轮绿波呢？", memory=self.resume(picked))
        self.assertEqual(other["data"]["status"], "missing_evidence")
        self.assertNotIn("D1", json.dumps(other["data"]))

    def test_answer_only_missing_conditions_and_keep_unfinished_sessions_separate(self):
        a = self.post(f"{self.day} 08:00 实际发了什么？PRIVATE_NOTE", memory={"new": True})
        b = self.post(f"{self.road} {self.day} 为什么这么发？", memory={"new": True})
        self.assertIn("路口", a["summary"])
        self.assertIn("时刻", b["summary"])
        self.assertEqual(self.post(self.road, memory=self.resume(a))["data"]["status"], "sent")
        self.assertEqual(self.post("早上八点", memory=self.resume(b))["data"]["batch_id"], "B1")
        self.assertNotIn(b"PRIVATE_NOTE", self.store.path.read_bytes())
        self.assertEqual(self.post(self.road)["meta"]["trace"]["steps"][1]["tool"], "query_latest_report")

    def test_pending_passages_do_not_discard_duration(self):
        question = self.post(f"{self.road} {self.day} 过车数", memory={"new": True})
        reply = self.post("08:00 起十分钟", memory=self.resume(question))
        self.assertEqual(reply["data"]["status"], "clarify")
        self.assertIn("一分钟", reply["summary"])
        self.assertNotIn("tool", [s["name"] for s in reply["meta"]["trace"]["steps"]])

    def test_partial_dates_and_new_intent_do_not_mix_queries(self):
        first = self.post(f"{self.road} 实际发了什么？", memory={"new": True})
        date = self.post(self.day, memory=self.resume(first))
        self.assertIn("时刻", date["summary"])
        self.assertEqual(self.post("8:00", memory=self.resume(date))["data"]["status"], "sent")
        other = self.post(f"{self.day} 08:00 发了什么", memory={"new": True})
        last = self.post(f"{self.road} 最近一次实际发了什么？", memory=self.resume(other))
        step = next(s for s in last["meta"]["trace"]["steps"] if s["name"] == "tool")
        self.assertEqual(step["arguments"], {"cross_id": self.road})
        self.assertEqual(step["tool"], "query_latest_send")

    def test_peak_context_needs_a_clock_but_accepts_a_precise_minute(self):
        params = dict(cross_id=self.road, date=self.day)
        text = "核对早高峰的过车记录，这一分钟一共多少辆？"
        ask = self.post(text, **params, memory={"new": True})
        self.assertEqual(ask["data"]["status"], "clarify")
        self.assertNotIn("tool", [s["name"] for s in ask["meta"]["trace"]["steps"]])
        for reply in (self.post(text, **params, time="08:00"), self.post("08:00", memory=self.resume(ask))):
            tool = next(s for s in reply["meta"]["trace"]["steps"] if s["name"] == "tool")
            self.assertEqual(tool["tool"], "query_flow_passages")
            self.assertEqual(tool["arguments"], dict(params, time="08:00"))

    def test_time_switch_does_not_reuse_morning_batch(self):
        for text in ("中午十二点这个路口为什么这么发？", "下午三点这个路口为什么这么发？", "今晚这个路口为什么这么发？"):
            with self.subTest(text=text):
                result = self.post(text, memory=self.resume(self.first()))
                self.assertNotIn("B1", json.dumps(result))
                self.assertIn(result["data"]["status"], {"clarify", "missing_evidence"})

    def test_completed_query_frees_slot_before_http_writer_returns(self):
        from threading import Event

        handler = self.server._server.RequestHandlerClass
        original = handler._send_json
        writing, release = Event(), Event()

        def hold_first_writer(request, status, payload):
            if not writing.is_set():
                writing.set()
                original(request, status, payload)
                release.wait(10)
            else:
                original(request, status, payload)

        with patch.object(handler, "_send_json", hold_first_writer):
            try:
                self.first()
                self.assertTrue(writing.is_set())
                self.first()
            finally:
                release.set()

    def test_select_only_listed_batch_or_second(self):
        self.send(58, "B2")
        for answer, expected in (("B1", "B1"), ("看 B2 那轮", "B2"), ("就查 58 秒那轮", "B2")):
            with self.subTest(answer=answer):
                result = self.post(answer, memory=self.resume(self.first()))
                self.assertEqual(result["data"]["sent"][0]["batch_id"], expected)
        conflict = self.post("08:00:58 批次 B1", memory=self.resume(self.first()))
        self.assertEqual(conflict["data"]["status"], "clarify")
        self.assertNotIn("tool", [s["name"] for s in conflict["meta"]["trace"]["steps"]])
        self.assertEqual(self.post("批次 B2", memory=self.resume(conflict))["data"]["sent"][0]["batch_id"], "B2")

    def test_pick_displayed_round_and_follow_the_same_batch(self):
        self.send(58, "B2")  # 绿时相同，不能按绿时推断是否同批。
        for answer, batch, at in (("第一轮", "B1", "08:00:14"), ("看第2轮", "B2", "08:00:58"),
                                  ("查 58 秒那轮", "B2", "08:00:58"), ("08:00:14", "B1", "08:00:14")):
            with self.subTest(answer=answer):
                first = self.first()
                picked = self.post(answer, memory=self.resume(first))
                self.assertEqual(picked["data"]["status"], "sent")
                self.assertEqual(picked["data"]["sent"][0]["batch_id"], batch)
                steps = picked["meta"]["trace"]["steps"]
                self.assertFalse(any(s["name"].startswith("model.") or "replay" in s["name"] for s in steps))
                call, = [s for s in steps if s["name"] == "tool"]
                self.assertEqual(call["arguments"], dict(cross_id=self.road, date=self.day, time=at, batch_id=batch))
                why = self.post("为什么这么发？", memory=self.resume(picked))
                self.assertEqual(why["data"]["sent"][0]["batch_id"], batch)
                self.assertEqual(why["data"]["status"], "located" if batch == "B1" else "missing_evidence")
        self.assertIn("第1轮", first["summary"])
        self.assertIn("第2轮", first["summary"])

    def test_pick_and_investigate_in_one_turn(self):
        self.send(58, "B2")
        for text, tool in (("第一轮为什么这么发？", "diagnose_round"),
                           ("14 秒那轮为什么没用绿波？", "query_round_green_wave")):
            with self.subTest(text=text):
                reply = self.post(text, memory=self.resume(self.first()))
                call, = [s for s in reply["meta"]["trace"]["steps"] if s["name"] == "tool"]
                self.assertEqual(call["tool"], tool)
                self.assertEqual(call["arguments"]["batch_id"], "B1")
                self.assertEqual(reply["data"]["decision"]["trace_id"], "D1")

    def test_round_choice_requires_consistency_and_keeps_options_for_retry(self):
        self.send(58, "B2")
        for text, params in (("14秒那轮，批次 B2", {}), ("第3轮", {}), ("第0轮", {}), ("第一轮还是第二轮", {}),
                             ("不要看第一轮", {}), ("不是第一轮", {}), ("第二轮", {"batch_id": "B1"}),
                             ("第二轮", {"cross_id": "1700125"}), ("第二轮", {"date": "2026-11-26"}),
                             ("第二轮", {"time": "08:00:14"}), ("查 37 秒那轮", {})):
            with self.subTest(text=text, params=params):
                reply = self.post(text, memory=self.resume(self.first()), **params)
                self.assertEqual(reply["data"]["status"], "clarify")
                self.assertNotIn("tool", [s["name"] for s in reply["meta"]["trace"]["steps"]])
                fixed = self.post("第二轮", memory=self.resume(reply))
                self.assertEqual(fixed["data"]["sent"][0]["batch_id"], "B2")

    def test_same_second_and_updated_log_never_substitute_a_different_batch(self):
        self.send(14, "B2")
        first = self.first()
        same = self.post("14 秒那轮", memory=self.resume(first))
        self.assertEqual(same["data"]["status"], "clarify")
        self.assertNotIn("tool", [s["name"] for s in same["meta"]["trace"]["steps"]])
        selected = self.post("第2轮", memory=self.resume(same))
        self.assertEqual(selected["data"]["sent"][0]["batch_id"], "B2")
        first = self.first()
        self.sendfile.write_text("")
        self.send(14, "B3")
        later = self.post("第一轮", memory=self.resume(first))
        self.assertEqual(later["data"]["status"], "no_match")
        self.assertFalse(later["data"]["sent"])

    def test_ambiguous_trace_does_not_link_a_truncated_send_list(self):
        for offset in range(15, 27):
            self.send(offset, "B1")
        self.send(58, "B2")
        for question in ("实际发了什么？", "为什么这么发？"):
            with self.subTest(question=question):
                reply = self.post(f"{self.road} {self.day} 08:00 {question}", memory={"new": True})
                self.assertEqual(reply["data"]["status"], "ambiguous")
                self.assertEqual([r["batch_id"] for r in reply["data"]["rounds"]], ["B1", "B2"])
                steps = reply["meta"]["trace"]["steps"]
                for step in steps:
                    if step["name"] in ("tool", "return", "batch_link"):
                        self.assertIsNone(step.get("batch_id"))
                self.assertNotIn("candidate_replay", [s["name"] for s in steps])
                second = self.post("第二轮为什么这么发？", memory=self.resume(reply))
                self.assertEqual(second["data"]["status"], "missing_evidence")
                self.assertEqual(second["data"]["sent"][0]["batch_id"], "B2")

    def test_selected_decision_and_send_do_not_have_to_share_a_second(self):
        self.send(58, "B2")
        first = self.post(f"{self.road} {self.day} 08:00 为什么这么发？", memory={"new": True})
        self.assertEqual(first["data"]["rounds"][0]["at"][11:19], "08:00:02")
        picked = self.post("2 秒那轮实际发了什么？", memory=self.resume(first))
        self.assertEqual(picked["data"]["sent"][0]["at"][11:19], "08:00:14")
        self.assertEqual(picked["data"]["sent"][0]["batch_id"], "B1")
        stale = self.post("第二轮为什么这么发？", memory=self.resume(picked))
        self.assertEqual(stale["data"]["status"], "clarify")
        self.assertNotIn("tool", [s["name"] for s in stale["meta"]["trace"]["steps"]])

    def test_new_question_with_green_durations_does_not_select_an_old_round(self):
        self.send(58, "B2")
        other = self.post(f"1700125 {self.day} 08:00 为什么给28秒和53秒？", memory=self.resume(self.first()))
        tool, = [s for s in other["meta"]["trace"]["steps"] if s["name"] == "tool"]
        self.assertEqual(tool["arguments"], {"cross_id": "1700125", "date": self.day, "time": "08:00"})
        self.assertEqual(other["data"]["status"], "missing_evidence")

    def test_unverified_batch_is_an_argument_not_a_confirmed_link(self):
        reply = self.post(f"{self.road} {self.day} 08:00 批次 B404 为什么没用绿波？")
        self.assertEqual(reply["data"]["status"], "missing_evidence")
        steps = reply["meta"]["trace"]["steps"]
        call, = [s for s in steps if s["name"] == "tool"]
        self.assertEqual(call["arguments"]["batch_id"], "B404")
        self.assertIsNone(call.get("batch_id"))
        self.assertIsNone(steps[-1].get("batch_id"))

    def test_time_choices_are_bound_to_one_date_and_road(self):
        self.send(58, "B2")
        ask = self.post(f"{self.road} {self.day} 08:00:14 还是 08:00:58 实际发了什么？", memory={"new": True})
        self.assertEqual(ask["data"]["status"], "clarify")
        follow = self.post("按交班本就查 58 秒那轮", memory=self.resume(ask))
        self.assertEqual(follow["data"]["sent"][0]["batch_id"], "B2")
        ask = self.post(f"{self.road} {self.day} 08:00:14 还是 09:00:14 实际发了什么？", memory={"new": True})
        self.assertEqual(self.post("14 秒那轮", memory=self.resume(ask))["data"]["status"], "clarify")

    def test_no_unintended_scope_expansion_on_follow_up(self):
        ask = self.post(f"{self.day} 整个归档的过车数", memory={"new": True})
        reply = self.post("08:00 只看这个路口", memory=self.resume(ask))
        self.assertEqual(reply["data"]["status"], "clarify")
        self.assertIn("路口", reply["summary"])
        self.assertNotIn("tool", [s["name"] for s in reply["meta"]["trace"]["steps"]])
        self.send(58, "B2")
        for params in ({"cross_id": "1700036"}, {"batch_id": "B2"}):
            reply = self.post("B1", memory=self.resume(self.first()), **params)
            self.assertEqual(reply["data"]["status"], "clarify")
            self.assertNotIn("tool", [s["name"] for s in reply["meta"]["trace"]["steps"]])

    def test_missing_road_for_flow_requires_explicit_archive_scope(self):
        (self.root / f"{self.day}_flow.txt").write_text("".join(
            json.dumps(dict(CrossId=road, ts=int(self.t0 * 1000), AITC_SYS_TS=self.t0)) + "\n"
            for road in (self.road, "1700036")
        ))
        (self.root / "2026-11-26_flow.txt").touch()
        (self.root / "cross_info.json").write_text(json.dumps({self.road: {"jtll_ddbh": {}}}))
        for answer, total in [(self.road, 1), ("所有路口", 2), ("全量", 2), ("所有路口的过车数", 2)]:
            first = self.post(f"{self.day} 08:00 一分钟过车多少？", memory={"new": True})
            self.assertIn("路口", first["summary"])
            self.assertFalse(any(s["name"] == "tool" for s in first["meta"]["trace"]["steps"]))
            follow = self.post(answer, memory=self.resume(first))
            self.assertEqual(follow["data"]["total"], total)
        q = self.post(f"{self.day} 8:00 到 8:01 整个归档一共过了多少辆车？")
        self.assertEqual(q["data"]["total"], 2)
        for scope, total in (("查全量", 2), (self.road + "的全量", 1)):
            reply = self.post(f"{self.day} 08:00 {scope}过车记录")
            self.assertEqual(reply["data"]["total"], total)
        for bad in ("不要查全部路口", "这个路口所有车辆", "仅限单口", "别查所有路口",
                    "这个路口的全量过车记录", "19组所有路口", "通州区全部路口", self.road + "和所有路口"):
            self.assertEqual(self.post(f"{self.day} 08:00 {bad} 过车数")["data"]["status"], "clarify")

    def test_no_implicit_scope_from_partial_area_or_unresolved_time(self):
        for reply in ("只看中山路所有路口", "我负责的所有路口", "上一分钟所有路口的过车数",
                      "昨天所有路口的过车数", "换个路口，查看这一分钟的过车数"):
            with self.subTest(reply=reply):
                first = self.post(f"{self.day} 08:00 过车数", memory={"new": True})
                result = self.post(reply, memory=self.resume(first))
                self.assertEqual(result["data"]["status"], "clarify")
                self.assertNotIn("tool", [s["name"] for s in result["meta"]["trace"]["steps"]])
        for text in ("换个路口，为什么这么发？", "这个路口最近一轮为什么这么发？"):
            with self.subTest(text=text):
                reply = self.post(text, memory=self.resume(self.first()))
                self.assertEqual(reply["data"]["status"], "clarify")
                self.assertNotIn("B1", json.dumps(reply))
        reply = self.post(f"{self.day} 08:00 它的全量过车记录", memory=self.resume(self.first()))
        call = next(s for s in reply["meta"]["trace"]["steps"] if s["name"] == "tool")
        self.assertEqual(call["arguments"]["cross_id"], self.road)

    def test_changing_or_rejecting_scope_does_not_reuse_old_evidence(self):
        for text in ("下个路口为什么这么发", "隔壁路口为什么这么发", "上一次为什么这么发",
                     "B2批次为什么这么发", "B2那轮为什么这么发"):
            with self.subTest(text=text):
                result = self.post(text, memory=self.resume(self.first()))
                self.assertEqual(result["data"]["status"], "clarify")
                self.assertNotIn("B1", json.dumps(result))
        for text in ("别查1700125", "1700125以外"):
            start = self.post(f"{self.day} 08:00 过车数", memory={"new": True})
            result = self.post(text, memory=self.resume(start))
            self.assertEqual(result["data"]["status"], "clarify")
        self.send(58, "B2")
        for text in ("不要14秒那轮，查58秒那轮", "14秒还是58秒那轮"):
            result = self.post(text, memory=self.resume(self.first()))
            self.assertEqual(result["data"]["status"], "clarify")
            self.assertNotIn("tool", [s["name"] for s in result["meta"]["trace"]["steps"]])

    def test_flow_scope_survives_clarification(self):
        question = f"{self.day} 08:00 过车记录"
        first = self.post(question, archive_end=self.day, memory={"new": True})
        follow = self.post(self.road, memory=self.resume(first))
        call = next(s for s in follow["meta"]["trace"]["steps"] if s["name"] == "tool")
        self.assertEqual(call["tool"], "query_flow_passages")
        self.assertEqual(call["arguments"]["archive_end"], self.day)
        scoped = self.post(f"{self.day} 08:00 全量过车记录", cross_id=self.road)
        call = next(s for s in scoped["meta"]["trace"]["steps"] if s["name"] == "tool")
        self.assertEqual(call["arguments"]["cross_id"], self.road)
        self.assertNotIn("all_roads", call["arguments"])
        for end in ("2026-11-24", "2026-12-27"):
            rejected = self.post(question, archive_end=end, cross_id=self.road, expect=400)
            self.assertIn("31", rejected["error"])

    def test_never_discard_user_filters_to_call_an_incompatible_tool(self):
        for text, kwargs in (
            (f"{self.road} {self.day} 08:00 批次 B1 的过车记录", {}),
            (f"{self.road} {self.day} 08:00 过车数", {"observation_id": "a" * 32}),
            ("", dict(intent="query_round_send", cross_id=self.road, date=self.day, time="08:00", kind="flow")),
            (f"{self.road} 最近一次上报", {"archive_end": self.day}),
        ):
            with self.subTest(text=text, kwargs=kwargs):
                r = self.post(text, **kwargs)
                self.assertEqual(r["data"]["status"], "clarify")
                self.assertFalse(any(s["name"] == "tool" for s in r["meta"]["trace"]["steps"]))

    def test_bad_parameters_and_internal_tool_failures_do_not_leak(self):
        args = dict(intent="query_flow_passages", cross_id=self.road, time="08:00")
        for fields in ({"date": 123}, {"date": "PRIVATE_FIXTURE"}, {"date": "2026-02-31"},
                       {"date": self.day, "all_roads": "false"}):
            with self.subTest(fields=fields):
                response = self.post(**args, **fields, expect=400)
                self.assertNotIn("PRIVATE_FIXTURE", str(response))
        registry = self.server.agent_harness.ops_agent.registry
        for err in (TypeError, ValueError):
            with self.subTest(error=err), patch.object(registry, "invoke", side_effect=err("PRIVATE_FIXTURE")):
                reply = self.post(**args, date=self.day)
                self.assertEqual(reply["status"], "error")
                steps = reply["meta"]["trace"]["steps"]
                self.assertEqual(steps[-1]["stop_reason"], "tool_failed")
                self.assertEqual(steps[-2]["error"], err.__name__)
                self.assertNotIn("PRIVATE_FIXTURE", str(reply))
        self.assertNotIn("PRIVATE_FIXTURE", str(self.server.agent_harness.recent_calls()))

    def test_explicit_archive_scope_type_and_conflicts(self):
        params = dict(intent="query_flow_passages", date=self.day, time="08:00")
        for fields in ({}, {"all_roads": False}, {"all_roads": True, "cross_id": self.road}):
            response = self.post(**params, **fields)
            self.assertEqual(response["data"]["status"], "clarify")
            self.assertNotIn("tool", [s["name"] for s in response["meta"]["trace"]["steps"]])
        self.assertIn("全部路口", self.post("08:00 过车多少", **params, all_roads=True)["summary"])
        response = self.post(**params, all_roads=True)
        self.assertIn("全部路口", response["summary"])
        tool = next(s for s in response["meta"]["trace"]["steps"] if s["name"] == "tool")
        self.assertTrue(tool["arguments"]["all_roads"])
        self.assertNotIn("cross_id", tool["arguments"])

    def test_followup_rechecks_original_sources_and_uses_new_trace(self):
        first = self.first()
        self.assertEqual(first["data"]["sent"][0]["greens"], [28, 53])
        self.assertEqual(first["meta"]["memory"]["turn"], 1)
        self.assertEqual(
            [s["tool"] for s in first["meta"]["trace"]["steps"] if s["name"] == "tool"],
            ["query_round_send"],
        )
        second = self.post("为什么这么发？", memory=self.resume(first))
        self.assertEqual(second["data"]["status"], "located")
        self.assertEqual(second["data"]["batch_id"], "B1")
        self.assertEqual(second["data"]["decision"]["trace_id"], "D1")
        self.assertEqual(second["data"]["at"][11:19], "08:00:02")
        self.assertEqual(second["data"]["sent"][0]["at"][11:19], "08:00:14")
        trace = second["meta"]["trace"]
        self.assertNotEqual(trace["query_trace_id"], first["meta"]["trace"]["query_trace_id"])
        self.assertIn("batch_id", trace["steps"][0]["inherited"])
        self.assertNotIn("conversation_id", json.dumps(trace))
        self.assertEqual(second["meta"]["memory"]["turn"], 2)
        self.trace.rename(self.root / "missing")
        self.sendfile.rename(self.root / "unavailable")
        third = self.post("为什么这么发？", memory=self.resume(second))
        self.assertEqual(third["data"]["status"], "missing_evidence")
        self.assertFalse(third["data"]["sent"])

    def test_scope_missing_expiry_conflict_and_delete(self):
        key = self.resume(self.first())
        bad = self.post("为什么这么发？", token="fixture2", memory=key)
        self.assertEqual(bad["meta"]["memory"], {"state": "not_found"})
        lost = self.post("为什么这么发？", token="invalid", memory=key)
        self.assertEqual(lost["meta"]["memory"], {"state": "unavailable"})
        self.assertEqual(lost["data"]["status"], "clarify")
        self.assertNotIn(self.road, json.dumps(lost))
        advanced = self.post("为什么这么发？", memory=key)
        stale = self.post("为什么这么发？", memory=key)
        self.assertEqual(stale["meta"]["memory"]["state"], "conflict")
        key2 = self.resume(advanced)
        self.assertEqual(self.post(memory=dict(key2, delete=True))["data"]["status"], "deleted")
        self.assertEqual(self.post("为什么这么发？", memory=key2)["summary"], bad["summary"])
        current = self.resume(self.first())
        self.now += 21
        expired = self.post("为什么这么发？", memory=current)
        self.assertEqual(expired["summary"], bad["summary"])

    def test_untrusted_fields_and_disabled_memory(self):
        self.post("为什么", memory={"new": True}, intent="diagnose_round", expect=400)
        self.post("为什么", memory={"new": True, "scope": "fake"}, expect=400)
        self.post("为什么", memory={"new": True}, scope="fake", expect=400)
        self.post("为什么", memory={"new": True, "after_turn": 2}, expect=400)
        self.post("为什么", memory={"conversation_id": "1" * 32, "after_turn": True}, expect=400)
        self.assertFalse(self.store.path.exists())
        plain = self.post(f"{self.road} {self.day} 08:00 发了什么")
        self.assertNotIn("memory", plain["meta"])
        self.assertFalse(self.store.path.exists())
        with patch.object(self.server, "_ops_memory", None):
            unbound = self.first()
            self.assertEqual(unbound["data"]["status"], "sent")
            self.assertEqual(unbound["meta"]["memory"]["state"], "unavailable")
        with patch.object(self.server, "_session_scope", side_effect=ValueError("secret")):
            unbound = self.first()
            self.assertNotIn("secret", json.dumps(unbound))
        self.assertFalse(self.store.path.exists())

    def test_busy_memory_does_not_repeat_or_invalidate_a_query(self):
        registry = self.server.agent_harness.ops_agent.registry
        with (
            patch.object(self.store, "_append", side_effect=MemoryUnavailable()),
            patch.object(registry, "invoke", wraps=registry.invoke) as invoke,
        ):
            first = self.first()
        self.assertEqual(invoke.call_count, 1)
        self.assertEqual(first["data"]["status"], "sent")
        self.assertEqual(first["meta"]["memory"], {"state": "unavailable"})

    def test_no_cross_date_road_or_time_leakage_and_no_mutations(self):
        for text, fields in [
            ("1700036 为什么这么发", {}),
            ("2026-11-27 为什么这么发", {}),
            ("09:00 为什么这么发", {}),
            ("9:00 为什么这么发？", {}),
            ("2026/11/27 这轮为什么这么发？", {}),
            ("下一个批次为什么这么发？", {}),
            ("下一轮为什么这么发？", {}),
            ("修改这个路口的绿时", {}),
            ("昨天这个路口为什么这么发", {}),
            ("1700036 为什么这么发", {"cross_id": self.road}),
        ]:
            with self.subTest(text=text):
                result = self.post(text, memory=self.resume(self.first()), **fields)
                self.assertNotIn("B1", json.dumps(result))
                self.assertNotEqual(result["data"]["status"], "located")
        self.send(42, "B2")
        latest = self.post(
            "该路口最近一次实际发了什么",
            memory=self.resume(
                self.post(f"{self.road} {self.day} 08:00:14 发了什么", memory={"new": True})
            ),
        )
        self.assertEqual(latest["data"]["batch_id"], "B2")

    def test_ambiguous_followup_waits_for_explicit_batch(self):
        self.send(42, "B2")
        first = self.first()
        self.assertEqual(first["data"]["status"], "ambiguous")
        clarify = self.post("为什么这么发？", memory=self.resume(first))
        self.assertEqual(clarify["data"]["status"], "clarify")
        self.assertNotIn("tool", [s["name"] for s in clarify["meta"]["trace"]["steps"]])
        answer = self.post("批次 B1", memory=self.resume(clarify))
        self.assertEqual(answer["data"]["decision"]["trace_id"], "D1")

    def test_follow_up_survives_removed_trace_and_ambiguous_choice(self):
        # 展示层可以裁剪 Trace，续问仍须按真实工具参数查证。
        harness = self.server.agent_harness
        call = harness.handle_query

        def without_trace(*args, **kwargs):
            result = call(*args, **kwargs)
            result["meta"].pop("trace", None)
            return result

        self.send(58, "B2")
        with patch.object(harness, "handle_query", side_effect=without_trace):
            first = self.post(f"{self.day} 08:00 发了什么？", memory={"new": True})
            choices = self.post(self.road, memory=self.resume(first))
            self.assertEqual(choices["data"]["status"], "ambiguous")
            selected = self.post("14 秒那轮", memory=self.resume(choices))
            self.assertEqual(selected["data"]["sent"][0]["batch_id"], "B1")
            self.assertNotIn("turn_state", selected["meta"])
        follow = self.post("为什么这么发", memory=self.resume(selected))
        self.assertEqual(follow["data"]["batch_id"], "B1")
        self.assertEqual(follow["data"]["decision"]["trace_id"], "D1")

    def test_loop_remembers_actual_last_tool_despite_summary_timeout(self):
        from tools.eval_ops_agent import ScriptedProvider, SEND
        from models import ModelGateway

        agent = self.server.agent_harness.ops_agent
        agent.gateway = ModelGateway(ScriptedProvider([SEND, "follow", "timeout"], "stub"))
        agent.backup = None
        harness = self.server.agent_harness
        call = harness.handle_query

        def redact(*args, **kwargs):
            result = call(*args, **kwargs)
            result["meta"]["trace"]["steps"].clear()
            return result

        with patch.object(harness, "handle_query", side_effect=redact):
            reply = self.post("核查这笔记录", cross_id=self.road, date=self.day, time="08:00", memory={"new": True})
        self.assertEqual(reply["meta"]["stop_reason"], "use_tool_result")
        self.assertEqual(reply["data"]["status"], "located")
        with self.store.query("server-assigned-scope-1", **self.resume(reply)) as session:
            self.assertEqual(session.previous["tool"], "diagnose_round")
            self.assertEqual(session.previous["batch_id"], "B1")
            self.assertEqual(session.previous["decision_trace_id"], "D1")
            self.assertNotIn("核查这笔", str(session.previous))
        result = self.post("这轮发了什么？", memory=self.resume(reply))
        self.assertEqual(result["data"]["sent"][0]["greens"], [28, 53])

    def test_direct_learning_preserves_verified_round_for_fresh_lookup(self):
        # 三次独立 HTTP 请求，经验明细不全也不应丢掉已确认的发送批次。
        for first in (self.first, lambda: self.post(f"{self.road} 最近一次实际发了什么", memory={"new": True}),
                      lambda: self.post(f"{self.road} {self.day} 08:00 为什么这么发", memory={"new": True})):
            answer = self.post("同批经验是否改变绿时", memory=self.resume(first()))
            self.assertEqual(answer["data"]["decision_batch_id"], "B1")
            self.send(48, "B2")
            answer = self.post("那这轮为什么这么发？", memory=self.resume(answer))
            self.assertEqual(answer["data"]["status"], "located", answer["summary"])
            self.assertEqual(answer["data"]["decision"]["trace_id"], "D1")
            self.assertEqual(answer["data"]["batch_id"], "B1")
            self.assertFalse(any(s["name"].startswith("model.") for s in answer["meta"]["trace"]["steps"]))
            self.sendfile.unlink()
            self.send(14, "B1")

    def test_direct_learning_missing_record_keeps_only_locator(self):
        self.trace.unlink()
        learning = self.post("这批经验是否影响绿时？", memory=self.resume(self.first()))
        self.assertEqual(learning["data"]["status"], "missing")
        self.sendfile.unlink()
        again = self.post("这轮实际发了什么", memory=self.resume(learning))
        self.assertEqual(again["data"]["status"], "file_missing", again["summary"])
        self.assertFalse(again["data"].get("sent"))
        self.assertNotIn("[28, 53]", again["summary"])

    def test_learning_after_choosing_a_round_keeps_just_that_batch(self):
        self.send(48, "B2")
        for choice, expected in (("第一轮", "B1"), ("第二轮", "B2")):
            prompt = self.post("这批经验有影响吗", memory=self.resume(self.first()))
            self.assertEqual(prompt["data"]["status"], "clarify")
            picked = self.post(choice, memory=self.resume(prompt))
            reply = self.post("这轮实际发了什么", memory=self.resume(picked))
            self.assertEqual([s["batch_id"] for s in reply["data"]["sent"]], [expected])

    def test_ordered_followup_uses_verified_batch_and_only_allowed_tools(self):
        from tools.eval_ops_agent import ScriptedProvider, WHY, LEARNING
        from models import ModelGateway

        agent = self.server.agent_harness.ops_agent
        agent.gateway = ModelGateway(ScriptedProvider([WHY, "learning"], "stub"))
        agent.backup = None
        first = self.first()
        self.send(43, "B2")
        question = "这轮先查为什么这么发，再查同批经验是否影响绿时"
        result = self.post(question, memory=self.resume(first))
        steps = result["meta"]["trace"]["steps"]
        calls = [s for s in steps if s["name"] == "tool"]
        self.assertEqual([s["tool"] for s in calls], [WHY, LEARNING], result["summary"])
        self.assertEqual([s["arguments"]["batch_id"] for s in calls], ["B1", "B1"])
        self.assertEqual(result["data"]["decision_trace_id"], "D1")
        self.assertIn("learning", [s.get("skill_section") for s in steps])
        agent.gateway = ModelGateway(ScriptedProvider([WHY, "learning"], "stub"))
        again = self.post("批次 B1 " + question, memory=self.resume(result))
        self.assertEqual([s["tool"] for s in again["meta"]["trace"]["steps"] if s["name"] == "tool"],
                         [WHY, LEARNING])
        for conflict in ("另一个路口", "1700036", "2026-11-26", "批次 B2", "下一轮", "今天", "08:01",
                         "43 秒那轮", "不是这轮", "四十三秒那批"):
            seed = self.post(f"{self.road} {self.day} 08:00:14 实际发了什么", memory={"new": True})
            reply = self.post(conflict + "，" + question, memory=self.resume(seed))
            self.assertEqual(reply["data"]["status"], "clarify")
            self.assertFalse(any(s["name"] == "tool" or s["name"].startswith("model.")
                                 for s in reply["meta"]["trace"]["steps"]))

    def interrupt_checks(self, follow="同批经验是否影响绿时，然后查绿波建议", outcome="timeout", **kwargs):
        from tools.eval_ops_agent import ScriptedProvider, SEND
        from models import ModelGateway

        agent = self.server.agent_harness.ops_agent
        agent.gateway = ModelGateway(ScriptedProvider([SEND, outcome], "stub"))
        agent.backup = None
        return self.post(f"{self.road} {self.day} 08:00 先查实际发了什么，再查{follow}",
                         memory={"new": True, "remember": True}, **kwargs)

    def test_resume_after_model_timeout_runs_only_explicit_missing_checks(self):
        first = self.interrupt_checks()
        tasks = ["query_learning_evidence", "query_round_green_wave"]
        self.assertTrue(first["meta"]["memory"]["can_resume"])
        self.assertEqual(first["meta"]["pending_tools"], tasks)
        self.assertIn("28, 53", first["summary"])
        self.send(43, "B2")
        self.server.agent_harness.ops_agent.gateway = None
        # 归档在两次查询之间补齐。补查应读取新证据，同时保持原批次。
        with self.trace.open("a") as out:
            print(json.dumps(self.wave_record()), file=out)
        again = self.post("继续", memory=self.resume(first))
        trace = again["meta"]["trace"]
        self.assertEqual(trace["model_usage"]["calls"], 0)
        self.assertEqual(trace["steps"][0]["mode"], "resume")
        self.assertEqual(trace["steps"][0]["resumed_from"], first["meta"]["trace"]["query_trace_id"])
        calls = [s for s in trace["steps"] if s["name"] == "tool"]
        self.assertEqual([s["tool"] for s in calls], tasks)
        for step in calls:
            args = step["arguments"]
            self.assertEqual((args["cross_id"], args["date"], args["batch_id"]), (self.road, self.day, "B1"))
        self.assertNotIn("time", calls[0]["arguments"])
        self.assertEqual(calls[1]["arguments"]["time"], "08:00:14")
        self.assertEqual(again["data"]["status"], "located", again["summary"])
        self.assertNotIn("pending_tools", again["meta"])
        done = self.post("继续", memory=self.resume(again))
        self.assertEqual(done["data"]["status"], "clarify")
        self.assertNotIn("tool", [s["name"] for s in done["meta"]["trace"]["steps"]])
        self.assertEqual(self.post("继续", memory=self.resume(first))["meta"]["memory"]["state"], "conflict")

    def test_read_failure_stays_pending_but_missing_material_is_a_result(self):
        registry = self.server.agent_harness.ops_agent.registry
        invoke = registry.invoke

        def unreadable(name, args):
            if name == "query_learning_evidence":
                return dict(status="ok", data={"status": "error"}, summary="无法读归档。")
            return invoke(name, args)

        with patch.object(registry, "invoke", side_effect=unreadable):
            r = self.interrupt_checks("同批经验是否影响绿时", "learning")
            self.assertIn("28, 53", r["summary"])
            self.assertEqual(r["meta"]["stop_reason"], "tool_failed")
            self.assertEqual(r["meta"]["pending_tools"], ["query_learning_evidence"])
            retry = self.post("只补查缺项", memory=self.resume(r))
            self.assertTrue(retry["meta"]["memory"]["can_resume"])
            self.assertEqual(retry["meta"]["trace"]["steps"][1]["status"], "failed")
        self.trace.unlink()
        result = self.post("继续", memory=self.resume(retry))
        self.assertEqual(result["data"]["status"], "missing")
        self.assertNotIn("can_resume", result["meta"]["memory"])
        self.assertNotIn("pending_tools", result["meta"])

    def test_resume_never_replays_successful_checks_or_exposes_conflicting_results(self):
        first = self.interrupt_checks()
        registry = self.server.agent_harness.ops_agent.registry
        invoke = registry.invoke

        def bad_wave(name, args):
            if name == "query_round_green_wave":
                return dict(status="ok", data={"status": "located", "batch_id": "B2"}, summary="UNRELATED")
            return invoke(name, args)

        with patch.object(registry, "invoke", side_effect=bad_wave):
            halfway = self.post("继续补查", memory=self.resume(first))
        self.assertNotIn("UNRELATED", str(halfway))
        self.assertEqual(halfway["meta"]["pending_tools"], ["query_round_green_wave"])
        last = self.post("继续", memory=self.resume(halfway))
        self.assertEqual([s["tool"] for s in last["meta"]["trace"]["steps"] if s["name"] == "tool"],
                         ["query_round_green_wave"])
        self.assertEqual(last["meta"]["trace"]["steps"][1]["arguments"]["batch_id"], "B1")

    def test_resume_does_not_include_excluded_or_cancelled_checks(self):
        for text, expected in (("原因，别查经验和绿波", "diagnose_round"),
                               ("同批经验和绿波建议，算了不要查绿波", "query_learning_evidence")):
            with self.subTest(text):
                reply = self.interrupt_checks(text)
                self.assertEqual(reply["meta"]["pending_tools"], [expected])
                again = self.post("继续", memory=self.resume(reply))
                self.assertEqual([s["tool"] for s in again["meta"]["trace"]["steps"] if s["name"] == "tool"],
                                 [expected])

    def test_resume_rejects_mixed_send_rows_even_without_top_level_batch(self):
        from tools.eval_ops_agent import ScriptedProvider, WHY
        from models import ModelGateway

        agent = self.server.agent_harness.ops_agent
        agent.gateway = ModelGateway(ScriptedProvider([WHY, "timeout"], "stub"))
        agent.backup = None
        first = self.post(f"{self.road} {self.day} 08:00 先查为什么这么发，再查实际发了什么",
                          memory={"new": True})
        self.assertTrue(first["meta"]["memory"]["can_resume"])
        mixed = dict(status="ok", summary="UNRELATED", data=dict(
            status="sent", sent=[{"batch_id": "B2"}, {"batch_id": "B1"}]))
        with patch.object(agent.registry, "invoke", return_value=mixed):
            result = self.post("继续", memory=self.resume(first))
        self.assertNotIn("UNRELATED", str(result))
        self.assertEqual(result["meta"]["trace"]["steps"][1]["error"], "evidence_scope_mismatch")
        self.assertTrue(result["meta"]["memory"]["can_resume"])
        fixed = self.post("继续", memory=self.resume(result))
        self.assertEqual(fixed["data"]["sent"][0]["batch_id"], "B1")

    def test_resume_is_short_lived_and_never_widens_scope(self):
        first = self.interrupt_checks()
        with self.store.query("server-assigned-scope-1", **self.resume(first)) as session:
            self.assertNotIn("28, 53", str(session.previous))
        while self.store.compact_once():
            pass
        digest = self.post(memory=dict(self.resume(first), digest=True))
        self.assertNotIn("resume", str(digest["data"]))
        other = self.post("继续", memory=self.resume(first), token="fixture2")
        self.assertEqual(other["meta"]["memory"]["state"], "not_found")
        for body in (dict(memory={"new": True}), dict(memory=self.resume(first), batch_id="B2")):
            r = self.post("继续", **body)
            self.assertEqual(r["data"]["status"], "clarify")
            self.assertEqual([s["name"] for s in r["meta"]["trace"]["steps"]], ["route", "return"])
        for r in (self.interrupt_checks("最近一次实际发送"), self.interrupt_checks("这一分钟过车记录"),
                  self.post("这轮实际发了什么", memory=self.resume(self.first()))):
            self.assertNotIn("can_resume", r["meta"]["memory"])
            reply = self.post("继续", memory=self.resume(r))
            self.assertEqual(reply["data"]["status"], "clarify")
        self.send(48, "B2")
        ambiguous = self.interrupt_checks()
        self.assertNotIn("can_resume", ambiguous["meta"]["memory"])
        pick = self.post("继续", memory=self.resume(ambiguous))
        self.assertEqual(pick["data"]["status"], "clarify")
        chosen = self.post("第一轮", memory=self.resume(pick))
        self.assertEqual(chosen["data"]["sent"][0]["batch_id"], "B1")

    def test_stage_duration_is_not_a_round_selector(self):
        result = self.post("这轮为什么给了43秒", memory=self.resume(self.first()))
        self.assertEqual(result["data"]["batch_id"], "B1")
        for text in ("43秒那轮为什么这么发", "这轮先查为什么这么发，再查43秒那轮的经验是否影响绿时"):
            answer = self.post(text, memory=self.resume(self.first()))
            self.assertEqual(answer["data"]["status"], "clarify")
            self.assertNotIn("B1", json.dumps(answer))

    def investigate_learning(self):
        from tools.eval_ops_agent import ScriptedProvider, SEND
        from models import ModelGateway

        agent = self.server.agent_harness.ops_agent
        agent.gateway = ModelGateway(ScriptedProvider([SEND, "learning"], "stub"))
        agent.backup = None
        return self.post(f"{self.road} {self.day} 08:00 先查实际发了什么，再查同批经验是否影响绿时",
                         memory={"new": True})

    def test_learning_tail_keeps_verified_send_separate_from_missing_or_partial_evidence(self):
        anchor = dict(cross_id=self.road, date=self.day, time="08:00:14", batch_id="B1")
        for status in ("partial", "missing"):
            with self.subTest(status=status):
                if status == "missing":
                    self.trace.rename(self.root / "missing")
                first = self.investigate_learning()
                self.assertEqual(first["data"]["status"], status)
                self.assertEqual(first["meta"]["round_anchor"], anchor)
                with self.store.query("server-assigned-scope-1", **self.resume(first)) as session:
                    self.assertEqual(session.previous["tool"], "query_learning_evidence")
                    self.assertEqual(session.previous["status"], status)
                while self.store.compact_once():
                    pass
                digest = self.post(memory=dict(self.resume(first), digest=True))
                self.assertNotIn("round_anchor", digest["data"]["topics"][0])
                again = self.post("这批经验是否影响绿时？", memory=self.resume(first))
                self.assertEqual(again["data"]["status"], status)
                self.assertEqual(again["data"]["batch_id"], "B1")
                answer = self.post("这轮发了什么？", memory=self.resume(again))
                tool, = (s for s in answer["meta"]["trace"]["steps"] if s["name"] == "tool")
                self.assertEqual(tool["arguments"], anchor)
                self.assertEqual(answer["data"]["sent"][0]["greens"], [28, 53])

    def test_learning_anchor_never_substitutes_for_fresh_evidence_or_another_scope(self):
        for prompt in ("1700036 这轮发了什么？", "2026-11-26 这轮发了什么？", "批次 B2 这轮发了什么？",
                       "改查 B2，为什么这么发？", "这次查 B2 实际发了什么？", "另外一个批次为什么这么发？",
                       "这轮十分钟后的经验是否影响绿时？", "这次补训成功了吗？"):
            with self.subTest(prompt=prompt):
                answer = self.post(prompt, memory=self.resume(self.investigate_learning()))
                self.assertEqual(answer["data"]["status"], "clarify")
                self.assertNotIn("B1", json.dumps(answer))
        first = self.investigate_learning()
        self.sendfile.rename(self.root / "removed")
        follow = self.post("这轮发了什么？", memory=self.resume(first))
        self.assertNotEqual(follow["data"]["status"], "sent")
        self.assertFalse(follow["data"].get("sent"))

    def test_qwen_http_round_usage_keeps_missing_summary_unknown(self):
        from models.usage_log import ModelUsageLog
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from threading import Thread
        from agents.endpoint_breaker import EndpointBreakers
        from models import ModelGateway
        from models.openai_compatible import OpenAICompatibleLLMClient
        from models.providers import QwenProvider

        self.server.agent_harness.model_usage = ModelUsageLog(self.root / "meter")

        def report(path):
            with urlopen("http://%s:%d/api/agent/usage" % self.server.address + path, timeout=5) as rx:
                return json.load(rx)

        requests = []

        class Endpoint(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.path, body["model"]))
                selection = len(requests) % 2 == 1
                count = 12 if selection else 7
                if len(requests) == 4:
                    self.send_error(504)
                    return
                answer = {"tool_name": "query_round_send"} if selection else {"use_summary": True}
                payload = dict(
                    model="served-qwen",
                    choices=[{"message": {"role": "assistant", "content": json.dumps(answer)}}],
                    usage={"prompt_tokens": count, "completion_tokens": 2, "total_tokens": count + 2},
                )
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(payload).encode())

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as endpoint:
            worker = Thread(target=endpoint.serve_forever, daemon=True)
            worker.start()
            try:
                agent = self.server.agent_harness.ops_agent
                client = OpenAICompatibleLLMClient(base_url="http://%s:%d/v1" % endpoint.server_address, model="qwen")
                agent.gateway = ModelGateway(QwenProvider(client))
                agent.breakers = EndpointBreakers()
                agent.backup = None
                direct = self.first()
                usage = direct["meta"]["trace"]["model_usage"]
                self.assertEqual((usage["calls"], usage["total_tokens"], requests), (0, 0, []))
                self.assertFalse((self.root / "meter").exists())
                args = dict(cross_id=self.road, date=self.day, time="08:00")
                success = self.post("核查这笔记录", **args)
                trace = success["meta"]["trace"]
                stages = [s for s in trace["steps"] if s["name"].startswith("model.")]
                self.assertEqual([s["model"] for s in stages], ["served-qwen"] * 2)
                self.assertEqual([s["usage"]["total_tokens"] for s in stages], [14, 9])
                usage = trace["model_usage"]
                self.assertEqual((usage["calls"], usage["network_attempts"], usage["total_tokens"]), (2, 2, 23))
                query = "?query_trace_id=" + trace["query_trace_id"]
                rows = report("/details" + query)["calls"]
                self.assertEqual({r["call_id"] for r in rows}, {r["call_id"] for r in stages})
                self.assertEqual(report(query)["total"]["total_tokens"], 23)
                failed = self.post("核查这笔记录", **args)
                trace = failed["meta"]["trace"]
                usage = trace["model_usage"]
                self.assertEqual((usage["known_total_tokens"], usage["missing_usage"]), (14, 1))
                self.assertIsNone(usage["total_tokens"])
                self.assertEqual(failed["data"]["sent"][0]["greens"], [28, 53])
                self.assertEqual(failed["meta"]["summary_source"], "tool")
                self.assertEqual(sum(s["name"] == "tool" for s in trace["steps"]), 1)
                total = report("?bucket=minute")["total"]
                self.assertEqual((total["calls"], total["timeouts"], total["known_total_tokens"]), (4, 1, 37))
                self.assertIsNone(total["total_tokens"])
                self.assertEqual(total["degradations"], {"use_tool_result": 1})
                self.assertEqual(report("/details?status=timeout")["calls"][0]["query_trace_id"], trace["query_trace_id"])
                self.assertEqual(requests, [("/v1/chat/completions", "qwen")] * 4)
            finally:
                endpoint.shutdown()
                worker.join()

    def test_damaged_send_can_display_a_record_but_cannot_pin_follow_up(self):
        with self.sendfile.open("a") as f:
            print("broken", file=f)
        result = self.first()
        self.assertEqual(result["data"]["status"], "sent")
        self.assertEqual(result["data"]["sent"][0]["batch_id"], "B1")
        self.assertNotEqual(result["data"]["files_checked"]["send"]["state"], "matched")
        follow = self.post("为什么这么发？", memory=self.resume(result))
        self.assertEqual(follow["data"]["status"], "clarify")
        self.assertNotIn("tool", [s["name"] for s in follow["meta"]["trace"]["steps"]])

    def test_same_time_without_a_batch_is_not_a_join(self):
        self.sendfile.write_bytes(b"")
        self.send(14, None)
        result = self.post("为什么这么发？", memory=self.resume(self.first()))
        self.assertEqual(result["data"]["status"], "clarify")
        self.assertFalse(any(s["name"] == "tool" for s in result["meta"]["trace"]["steps"]))

    def test_digest_is_private_bounded_and_does_not_advance_turn(self):
        first = self.post(f"{self.road} {self.day} 08:00 发了什么？敏感原文", memory={"new": True})
        key = self.resume(first)
        request = dict(key, digest=True)
        pending = self.post(memory=request)
        self.assertEqual(pending["meta"]["memory"]["state"], "pending")
        self.assertEqual(pending["data"]["topics"], [])
        self.assertEqual(pending["data"]["through_turn"], 0)
        self.assertTrue(self.store.compact_once())
        other = self.post(token="fixture2", memory=request)
        self.assertEqual(other["meta"]["memory"]["state"], "not_found")
        self.assertNotIn("topics", other["data"])
        ready = self.post(memory=request)
        self.assertEqual(ready["meta"]["memory"]["state"], "ready")
        self.assertEqual(ready["data"]["through_turn"], 1)
        self.assertEqual(ready["data"]["topics"][0]["batch_id"], "B1")
        self.assertNotIn("敏感原文", json.dumps(ready, ensure_ascii=False))
        self.assertNotIn("server-assigned", json.dumps(ready))
        self.assertNotIn("tool", [s["name"] for s in ready["meta"]["trace"]["steps"]])
        second = self.post("为什么这么发？", memory=key)
        self.assertEqual(second["meta"]["memory"]["turn"], 2)
        self.assertEqual(self.post(memory=request)["meta"]["memory"]["state"], "conflict")
        waiting = self.post(memory=dict(self.resume(second), digest=True))
        self.assertEqual(waiting["data"]["status"], "pending")
        self.assertEqual(waiting["data"]["through_turn"], 1)
        self.post("发了什么", memory=request, expect=400)
        self.post(memory=dict(request, delete=True), expect=400)

    def test_unique_flow_reference_is_checked_against_batch(self):
        flow = self.root / f"{self.day}_flow.txt"
        row = dict(
            CrossId=self.road,
            ts=int(self.t0 * 1000),
            AITC_SYS_TS=self.t0,
            AITC_FLOW_ID="f" * 32,
            ycsb_cthphm="隐私牌照",
        )
        flow.write_text(json.dumps(row) + "\n")
        (self.root / "2026-11-26_flow.txt").touch()
        (self.root / "cross_info.json").write_text(json.dumps({self.road: {"jtll_ddbh": {}}}))
        first = self.post(f"{self.road} {self.day} 08:00 有哪些过车记录？", memory={"new": True})
        self.assertEqual(first["data"]["total"], 1)
        # 重新整理归档，第一行被另一条接收记录占据。追问必须仍定位原 FLOW。
        flow.write_text(json.dumps(dict(row, AITC_FLOW_ID="e" * 32)) + "\n" + flow.read_text())
        follow = self.post("这条 FLOW 是否参与批次 B1？", memory=self.resume(first))
        self.assertEqual(follow["data"]["status"], "unknown")
        self.assertEqual(follow["data"]["raw"]["record"], flow.name + "#L2")
        self.assertEqual(follow["data"]["raw"]["observation_id"], "f" * 32)
        self.assertNotIn("隐私牌照", json.dumps(follow, ensure_ascii=False))
        self.assertTrue(self.store.compact_once())
        digest = self.post(memory=dict(self.resume(follow), digest=True))
        self.assertNotIn("隐私牌照", json.dumps(digest, ensure_ascii=False))
        self.assertNotIn("batch_id", digest["data"]["topics"][-1])

    def test_digest_distinguishes_archive_from_a_live_report(self):
        file = self.root / f"{self.day}_flow.txt"
        row = dict(CrossId=self.road, ts=int(self.t0 * 1000), AITC_SYS_TS=self.t0)
        file.write_text(json.dumps(row) + "\n")
        (self.root / "cross_info.json").write_text(json.dumps({self.road: {"jtll_ddbh": {}}}))
        answer = self.post(f"{self.road} 最近一次上报", kind="flow", memory={"new": True})
        self.assertTrue(self.store.compact_once())
        topic = self.post(memory=dict(self.resume(answer), digest=True))["data"]["topics"][0]
        self.assertEqual((topic["source"], topic["time_field"]), ("archive", "AITC_SYS_TS"))
        self.assertNotIn(str(self.root), json.dumps(topic))

    def test_without_stable_flow_id_never_implicitly_uses_a_moved_line(self):
        file = self.root / f"{self.day}_flow.txt"
        row = dict(CrossId=self.road, ts=int(self.t0 * 1000), AITC_SYS_TS=self.t0)
        file.write_text(json.dumps(row) + "\n")
        (self.root / "2026-11-26_flow.txt").touch()
        (self.root / "cross_info.json").write_text(json.dumps({self.road: {"jtll_ddbh": {}}}))
        first = self.post(f"{self.road} {self.day} 08:00 有哪些过车记录？", memory={"new": True})
        self.assertEqual(first["data"]["total"], 1)
        file.write_text(json.dumps(dict(row, AITC_FLOW_ID="e" * 32)) + "\n")
        answer = self.post("这条 FLOW 是否参与批次 B1？", memory=self.resume(first))
        self.assertEqual(answer["data"]["status"], "clarify")
        self.assertNotIn("tool", [s["name"] for s in answer["meta"]["trace"]["steps"]])

    def test_optional_worker_cannot_block_http_start(self):
        self.server.stop()
        with patch.object(self.store, "start", side_effect=RuntimeError("thread unavailable")):
            self.server.start()
        reply = self.first()
        self.assertEqual(reply["meta"]["memory"]["state"], "unavailable")
        self.assertEqual(reply["data"]["status"], "sent")
        self.assertFalse(self.store.path.exists())
