"""交警 HTTP 入口的定向回归；脱敏构造，不修改原 60 题。"""

import json
import os
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.request import Request, urlopen

from agents.observation_queries import BJ, PASSAGES, LATEST, GENERATED, SENT, MEMBER
from agents.round_diagnosis import EMPTY_TABLE
from datahub import ConfigService, LongTermMemory, MemoryQueryLayer, ResultWarehouse, ShortTermMemory
from datahub.receiver import RuntimeDataReceiver
from datahub.runtime_processor import RuntimeDataProcessor
from runtime.http_server import HttpRuntimeServer

ROAD = "1700035"
D8 = "2026-12-08"
D9 = "2026-12-09"
MID = datetime(2026, 12, 9, tzinfo=BJ).timestamp()


class ObservationHTTPTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, {"AITC_DIAGNOSTIC_LOG_DIR": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        self.history = LongTermMemory(root=self.root / "repo")
        self.warehouse = ResultWarehouse()
        self.service = MemoryQueryLayer(ShortTermMemory(), self.warehouse, ConfigService(), self.history)
        self.server = HttpRuntimeServer(
            ops_planning=False,  # 旧版自然语言入口对照
            host="127.0.0.1", port=0, ingestor=None, config_service=None, query_service=self.service
        )
        self.server.start()
        self.addCleanup(self.server.stop)
        self.first = self.root / "12.8"
        self.second = self.root / "12.9"
        for p in (self.first, self.second):
            p.mkdir()
            (p / "cross_info.json").write_text(json.dumps({ROAD: {"jtll_ddbh": {"110128": "L"}}}))

    def ask(self, name=None, text="", **kwargs):
        body = dict(kwargs, request_text=text)
        if name:
            body["intent"] = name
        req = Request(
            "http://%s:%d/api/agent/query" % self.server.address,
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urlopen(req, timeout=10) as r:
            result = json.load(r)
        self.assertEqual(result["status"], "ok", result)
        self.assertNotIn("秘密车牌", json.dumps(result, ensure_ascii=False))
        steps = result["meta"]["trace"]["steps"]
        self.assertEqual(steps[-1]["name"], "return")
        self.assertFalse(any(s["name"].startswith("model") for s in steps))
        if name and name != "ops_query" and result["data"]["status"] != "clarify":
            self.assertEqual(next(s["tool"] for s in steps if s["name"] == "tool"), name)
        return result

    @staticmethod
    def write(file, *rows):
        with file.open("a") as out:
            for row in rows:
                out.write(json.dumps(row) + "\n")

    def flow(self, sec, received, **kw):
        return dict(
            jtll_ddbh="110128",
            ycsb_cdbh="4",
            ycsb_xsfx="1C",
            ts=int((MID + sec) * 1000),
            AITC_SYS_TS=MID + received,
            ycsb_cthphm="秘密车牌",
            **kw,
        )

    def test_unknown_without_model_and_write_requests_have_traced_read_only_answers(self):
        for text, mode, hint in (
            ("1700125 现在是否堵车", "clarify", "实际发送"),
            ("修改 1700035 绿时", "read_only", "未执行"),
            ("请把1700035绿灯改为40秒", "read_only", "未执行"),
        ):
            with self.subTest(text=text):
                reply = self.ask(text=text)
                self.assertEqual(reply["data"]["status"], "clarify")
                self.assertIn(hint, reply["summary"])
                self.assertEqual(reply["meta"]["summary_source"], "clarification")
                steps = reply["meta"]["trace"]["steps"]
                self.assertEqual([s["name"] for s in steps], ["route", "return"])
                self.assertEqual(steps[0]["mode"], mode)

    def test_write_request_does_not_fall_into_legacy_autonomous_agent(self):
        with patch.object(self.server.agent_harness, "autonomous_agent") as legacy:
            reply = self.ask(text="请修改 1700035 配时")
            self.assertIn("只能查询", reply["summary"])
            legacy.run.assert_not_called()

    def test_ambiguous_queries_do_not_silently_widen_scope_or_drop_filters(self):
        for text, fields, hint in (
            (f"{ROAD} 和 1700125 {D9} 00:00 有哪些过车记录", {}, "路口"),
            (f"{ROAD} {D9} 00:00 实际发了什么", {"cross_id": "1700125"}, "不一致"),
            (f"{ROAD} {D9} 00:00 和 00:01 实际发了什么", {}, "时间"),
            (f"{ROAD} 昨天最近一次发送了什么", {}, "北京时间"),
            (f"{ROAD} 12月8日和12月9日 08:00 有哪些过车记录", {}, "日期"),
            (f"{ROAD} 最近一次发送 批次 B1", {}, "批次"),
            (f"{ROAD} {D9} 00:00 批次 B1 和批次 B2 发了什么", {}, "批次"),
            (f"{ROAD} 最近一次 FLOW 和 EXTEND 上报", {}, "报文类型"),
            (f"{ROAD} 最近一次灯态上报", {"kind": "flow"}, "不一致"),
            (f"{ROAD} 截至 {D8} 08:20 最近一次生成的配时", {}, "当前结果仓"),
            ("", dict(intent=GENERATED, cross_id=ROAD, date=D8, time="08:20"), "当前结果仓"),
            (f"{ROAD} 最近生成的方案和实际发送的一样吗", {}, "批次"),
            (f"{ROAD} 最近一次为什么只发了30秒", {}, "时刻"),
        ):
            with self.subTest(text=text, fields=fields):
                result = self.ask(text=text, **fields)
                self.assertEqual(result["data"]["status"], "clarify")
                self.assertIn(hint, result["summary"])
                self.assertEqual(result["meta"]["trace"]["steps"][0]["mode"], "clarify")
                self.assertEqual([s["name"] for s in result["meta"]["trace"]["steps"]], ["route", "return"])

    def test_round_intent_uses_requested_evidence_even_when_keywords_overlap(self):
        for phrase, tool in (
            ("这轮看到了哪些 FLOW 记录", "diagnose_round"),
            ("这轮用了哪些过车记录", "diagnose_round"),
            ("为什么最近一次下发只有30秒", "diagnose_round"),
            ("这轮发布和实际发送一致吗", "diagnose_round"),
            ("不问为什么，只查发送", "query_round_send"),
            ("不用解释原因，只查发送结果", "query_round_send"),
            ("有哪些过车记录", PASSAGES),
        ):
            with self.subTest(phrase=phrase):
                result = self.ask(text=f"{ROAD} {D9} 00:00 {phrase}")
                calls = [s["tool"] for s in result["meta"]["trace"]["steps"] if s["name"] == "tool"]
                self.assertEqual(calls, [tool])

    def test_latest_send_with_negated_reason_keeps_send_only_scope(self):
        result = self.ask(text=f"{ROAD}号路口最近一次发送，不问原因")
        self.assertEqual([s["tool"] for s in result["meta"]["trace"]["steps"] if s["name"] == "tool"], [SENT])

    def test_latest_by_received_at_even_out_of_order_and_with_cutoff(self):
        for k, road, stamp in [
            ("flow", ROAD, 10),
            ("extend", ROAD, 50),
            ("flow", ROAD, 15),
            ("flow", ROAD, 2),
            ("flow", "99", 55),
        ]:
            self.history.store_runtime_data(
                k,
                {"ts": 100, "curStageNo": 4},
                "tcp",
                road,
                datetime.fromtimestamp(MID + stamp, BJ).isoformat(),
            )
        q = self.ask(text=f"{ROAD} 最近一次上报是什么时候，上报了什么")
        self.assertEqual(q["data"]["report"]["kind"], "extend")
        self.assertIn("系统接收时间", q["summary"])
        self.assertEqual(self.ask(cross_id=ROAD)["data"]["report"]["kind"], "extend")
        q = self.ask(LATEST, cross_id=ROAD, kind="flow", date=D9, time="00:00:12")
        self.assertIn("00:00:10", q["data"]["report"]["at"])
        q = self.ask(text=f"{ROAD} 截至{D9} 08:20 最近一次 FLOW 上报")
        self.assertIn("00:00:15", q["summary"])
        self.assertEqual(self.ask(text="最近一次上报")["summary"], "请补充路口编号。")

    def test_latest_raw_clock_published_and_sent_are_distinct(self):
        self.write(self.second / f"{D9}_flow.txt", self.flow(-21, 10))
        q = self.ask(LATEST, cross_id=ROAD)
        self.assertEqual(q["data"]["report"]["time_field"], "AITC_SYS_TS")
        self.assertIn("日志记录时间", q["summary"])

        def frame(seconds):
            return {
                "additional": {
                    "tlLogic": {"id": ROAD, "programID": "3", "phase": [{"duration": seconds}]}
                }
            }

        self.warehouse.replace([frame(40)], batch_id="published")
        self.write(
            self.second / f"{D9}_send.txt",
            dict(frame(30), AITC_SYS_TS=MID + 4, AITC_DECISION_BATCH_ID="sent"),
        )
        for name, phrase, green in [
            (GENERATED, "最近一次生成的配时", 40),
            (SENT, "最近一次实际发了什么", 30),
        ]:
            for result in [self.ask(name, cross_id=ROAD), self.ask(text=f"{ROAD} {phrase}")]:
                self.assertEqual(result["data"]["plan"]["greens"], [green])
                self.assertIn(str(green), result["summary"])

        self.assertIn("日志记录时间", result["summary"])
        self.write(
            self.second / f"{D9}_send.txt",
            dict(frame(35), AITC_SYS_TS=MID + 80, AITC_SOCKET_SENT_AT_MS=int(MID + 12) * 1000),
        )
        latest = self.ask(SENT, cross_id=ROAD, date=D9, time="00:00:15")
        self.assertIn("本机写入完成时间", latest["summary"])
        self.assertEqual(latest["data"]["time_field"], "AITC_SOCKET_SENT_AT_MS")
        self.assertEqual(latest["data"]["plan"]["greens"], [35])

    def test_passage_duration_cannot_be_silently_shortened(self):
        self.write(self.first / f"{D8}_flow.txt", self.flow(-600, -599), self.flow(-540, -539))
        self.write(self.second / f"{D9}_flow.txt", self.flow(1, 2))
        for phrase in ("起10分钟", "最近 10 分钟", "前五分钟", "起半小时", "起30秒", "至23:59",
                       "起十分", "起一刻钟", "起10 minutes", "起30 seconds"):
            text = f"{ROAD} {D8} 23:50 {phrase}过车记录"
            for name in (None, PASSAGES):
                with self.subTest(name=name, phrase=phrase):
                    reply = self.ask(name, text=text)
                    self.assertEqual(reply["data"]["status"], "clarify")
                    self.assertIn("一分钟", reply["summary"])
                    self.assertEqual([s["name"] for s in reply["meta"]["trace"]["steps"]], ["route", "return"])
        for phrase in ("起一分钟", "起 60 秒", "到23:51", "起 1 minute", "起60 seconds"):
            reply = self.ask(text=f"{ROAD} {D8} 23:50 {phrase}过车记录")
            self.assertEqual(reply["data"]["total"], 1)
            self.assertEqual(reply["data"]["records"][0]["record"], f"{D8}_flow.txt#L1")

    def test_passage_event_time_crosses_day_and_only_one_day_is_incomplete(self):
        self.write(self.first / f"{D8}_flow.txt", self.flow(-60, -59))
        self.write(self.second / f"{D9}_flow.txt", self.flow(-20.777, 10), self.flow(0, 11))
        q = self.ask(text=f"{ROAD} {D8} 最后一分钟有哪些过车记录")
        self.assertEqual(q["data"]["total"], 2)
        all_roads = self.ask(text="2026 年 12 月 8 日最后一分钟所有路口有哪些过车记录")
        self.assertEqual(all_roads["data"]["late_examples"][0]["record"], f"{D9}_flow.txt#L1")
        self.assertEqual(q["data"]["records"][-1]["event_at"], "2026-12-08T23:59:39.223+08:00")
        with patch.dict(os.environ, {"AITC_DIAGNOSTIC_LOG_DIR": str(self.first)}):
            q = self.ask(PASSAGES, cross_id=ROAD, date=D8, time="23:59")
            self.assertIsNone(q["data"]["total"])
            self.assertIn(D9, q["summary"])
        (self.first / f"{D8}_flow.txt").unlink()
        self.assertIn(D8, self.ask(PASSAGES, cross_id=ROAD, date=D8, time="23:59")["summary"])

    def test_indexed_passages_and_membership_preserve_http_evidence_and_scope(self):
        from datahub.flow_index import build_index

        index_dir = self.root / "index"
        first, second = self.first / f"{D8}_flow.txt", self.second / f"{D9}_flow.txt"
        flow_id = "d" * 32
        self.write(first, self.flow(-60, -59))
        self.write(
            second,
            self.flow(0, 1),
            self.flow(-20.777, 10, AITC_FLOW_ID=flow_id),
            self.flow(-20.777, 11, AITC_FLOW_ID="e" * 32),
        )
        evidence = {"ids": [flow_id], "unidentified": 0, "accepted": 1}
        self.write(
            self.second / "server.log",
            dict(
                event="aitc.decision",
                intersection_id=ROAD,
                batch_id="B",
                trace_id="T",
                flow_evidence={"primary": evidence, "secondary": evidence},
            ),
        )
        line = f"{second.name}#L2"
        queries = [
            dict(text=f"{ROAD} {D8} 最后一分钟有哪些过车记录"),
            dict(name=MEMBER, cross_id=ROAD, batch_id="B", observation_id=flow_id),
            dict(text=f"{ROAD} 的 {line} 这条 FLOW 是否计入批次 B"),
            dict(name=MEMBER, cross_id=ROAD, batch_id="B", observation_id=f"{second.name}#L3"),
        ]
        os.environ.pop("AITC_FLOW_INDEX_DIR", None)  # setUp 的 patch.dict 在用例结束后恢复。
        baseline = [self.ask(**query) for query in queries]
        self.assertEqual(baseline[0]["data"]["total"], 3)
        self.assertEqual(baseline[0]["data"]["late_examples"][0]["record"], line)
        self.assertEqual(
            [q["data"]["status"] for q in baseline[1:]], ["included", "included", "excluded"]
        )
        for file in (first, second):
            build_index(file, index_dir)
        with patch.dict(os.environ, AITC_FLOW_INDEX_DIR=str(index_dir)):
            for query, expected in zip(queries, baseline):
                with self.subTest(query=query):
                    actual = self.ask(**query)
                    self.assertEqual(actual["summary"], expected["summary"])
                    self.assertEqual(actual["data"], expected["data"])
                    lookups = [s for s in actual["meta"]["trace"]["steps"] if s["name"] == "flow_lookup"]
                    self.assertTrue(lookups)
                    self.assertEqual({s["mode"] for s in lookups}, {"index"})
            with patch.dict(os.environ, AITC_DIAGNOSTIC_LOG_DIR=str(self.first)):
                scoped = self.ask(**queries[0])["data"]
                self.assertEqual(scoped["status"], "partial")
                self.assertEqual(scoped["verified"], 1)
                self.assertIn(D9, scoped["needed"][0])
                self.assertNotIn(str(second), scoped["sources"])

            # 单个归档过期时，另一日仍走索引，追加的记录可查且不重复。
            self.write(second, self.flow(-15, 15))
            updated = self.ask(**queries[0])
            modes = {
                s["date"]: s["mode"] for s in updated["meta"]["trace"]["steps"]
                if s["name"] == "flow_lookup"
            }
            self.assertEqual(modes, {D8: "index", D9: "scan"})
            self.assertEqual(updated["data"]["total"], 4)
            with second.open("a") as out:
                out.write("{broken\n")
            incomplete = self.ask(**queries[0])["data"]
            self.assertEqual(incomplete["status"], "partial")
            self.assertEqual(incomplete["verified"], 4)
            self.assertEqual(incomplete["sources"][str(second)]["state"], "parse_failed")

    def test_empty_and_corrupt(self):
        for directory, day in ((self.first, D8), (self.second, D9)):
            (directory / f"{day}_flow.txt").touch()
        query = dict(cross_id=ROAD, date=D8, time="23:59")
        self.assertEqual(self.ask(PASSAGES, **query)["data"]["status"], "no_match")
        (self.second / f"{D9}_flow.txt").write_text("{bad\n")
        q = self.ask(PASSAGES, **query)["data"]
        self.assertEqual(q["status"], "partial")
        self.assertIsNone(q["total"])
        self.assertEqual(list(q["sources"].values())[-1]["state"], "parse_failed")

    def test_membership_without_details_cannot_infer_from_five_cars(self):
        self.write(self.second / f"{D9}_flow.txt", self.flow(-21, 10))
        self.write(
            self.second / "server.log",
            dict(
                event="aitc.decision",
                intersection_id=ROAD,
                batch_id="B",
                trace_id="T",
                traffic_snapshot={"traffic_vector": [0, 5, 0, 0]},
            ),
        )
        q = self.ask(text=f"{ROAD} 的 {D9}_flow.txt#L1 这条 FLOW 是否计入批次 B")
        self.assertEqual(q["data"]["status"], "unknown")
        self.assertIn("汇总 5 辆", q["summary"])
        self.assertIn("当批", q["data"]["needed"][-1])
        self.assertIn("过车", q["summary"])
        self.assertEqual(q["meta"]["trace"]["steps"][-1]["decision_trace_id"], "T")

    def test_real_ingress_duplicate_and_aggregation_membership(self):
        import Lambdas
        from datahub.writer import RuntimeDataWriter
        from datahub.output_store import FileRuntimeOutputStore

        cache = ShortTermMemory()
        writer = RuntimeDataWriter(FileRuntimeOutputStore(root=self.root / "raw"))
        receiver = RuntimeDataReceiver(cache=cache, writer=writer, lambdas_module=Lambdas)
        processor = RuntimeDataProcessor(cache, Lambdas)
        now = datetime.now(BJ)
        row = self.flow(0, 0)
        row["ts"] = int(now.timestamp() * 1000)
        one = receiver.receive(row, source="tcp").item
        two = receiver.receive(row, source="tcp").item
        self.assertNotEqual(one["AITC_FLOW_ID"], two["AITC_FLOW_ID"])
        windows = {}
        for key in ("primary", "secondary"):
            evidence = {}
            if key == "primary":
                processor.flow(evidence=evidence)
            else:
                processor.flow_duration(600, evidence=evidence)
            windows[key] = evidence["roads"][ROAD]
        three = receiver.receive(row, source="tcp").item
        self.write(self.second / f"{D9}_flow.txt", one, two, three)
        self.write(
            self.second / "server.log",
            dict(
                event="aitc.decision",
                intersection_id=ROAD,
                batch_id="b",
                trace_id="T",
                flow_evidence=windows,
            ),
        )
        for i, status in enumerate(["included", "included", "excluded"], 1):
            q = self.ask(
                MEMBER, cross_id=ROAD, date=D9, batch_id="b", observation_id=f"{D9}_flow.txt#L{i}"
            )
            self.assertEqual(q["data"]["status"], status)
        q = self.ask(
            MEMBER, cross_id=ROAD, date=D9, batch_id="other", observation_id=one["AITC_FLOW_ID"]
        )
        self.assertEqual(q["data"]["status"], "unknown")

    def test_candidate_replay_crosses_midnight_and_rejects_late_write(self):
        cross = json.loads(Path("lib/cross_info.json").read_bytes())[ROAD]
        road = json.loads(Path("lib/road_info.json").read_bytes())[ROAD]
        (self.second / "road_info.json").write_text(json.dumps({ROAD: road}))
        self.write(
            self.second / f"flow_time_allocator_{D9}.jsonl",
            dict(
                road_id=ROAD,
                batch_id="midnight",
                observed_at=MID + 10,
                runtime_input={"target_flow_seconds": 600},
                effective_cross_info=cross,
                experience_road_sha256=EMPTY_TABLE,
                cold_start={"status": "observed_cycle_flow_budget"},
            ),
        )
        self.write(self.first / f"{D8}_flow.txt", self.flow(-580, -575), self.flow(-590, -585))
        self.write(self.second / f"{D9}_flow.txt", self.flow(-21, 10), self.flow(-20, 11))
        stage = dict(CrossId=ROAD, stagePlanNo="1", curStageNo="1", curStageRemainLen=10)
        for folder, day, sec in [(self.first, D8, -20), (self.second, D9, 7)]:
            self.write(
                folder / f"{day}_extend.txt",
                dict(stage, time=int((MID + sec) * 1000), AITC_SYS_TS=MID + sec),
            )
        query = dict(cross_id=ROAD, date=D9, time="00:00:10", batch_id="midnight")
        q = self.ask("diagnose_round", **query)
        replay = q["data"]["replay"]
        self.assertEqual(replay["status"], "current_code_candidate_only", replay)
        self.assertEqual(replay["inputs"], {"flow": 3, "extend": 2})
        self.assertEqual(replay["accepted_flow"], 2)  # 恰在事件窗口左端的一条由原聚合器剔除。
        self.assertEqual(len(replay["files_checked"]), 4)
        with patch.dict(os.environ, {"AITC_DIAGNOSTIC_LOG_DIR": str(self.second)}):
            r = self.ask("diagnose_round", **query)["data"]["replay"]
            self.assertEqual(r["status"], "unavailable")
            self.assertIn(f"{D8}_flow.txt", r["needed"])

    def test_live_datahub_query_uses_transport_and_received_time(self):
        import time
        from datahub import TrafficDataHub
        from datahub.classifier import DataSource, DataKind
        from datahub.traffic_schemas import RawTrafficEvent
        import Lambdas

        hub = TrafficDataHub(lambdas_module=Lambdas)
        self.service.datahub = hub
        at = time.time() - 0.5
        hub.ingest(
            RawTrafficEvent(
                kind=DataKind.EXTEND,
                source=DataSource.TCP,
                received_at=at,
                payload={
                    "CrossId": ROAD,
                    "curStageNo": 3,
                    "curStageRemainLen": 20,
                    "time": int((at - 60) * 1000),
                },
            )
        )
        result = self.ask(text=f"{ROAD} 最近一次灯态上报")
        record = result["data"]["report"]
        self.assertEqual(record["source"], "DataHub/tcp")
        self.assertEqual(record["time_field"], "received_at")
        self.assertEqual(record["payload"]["curStageNo"], 3)
        self.assertEqual(record["at"], datetime.fromtimestamp(at, BJ).isoformat())

    def test_partial_list_cannot_exclude_and_wrong_road_cannot_match(self):
        flow_id = "a" * 32
        self.write(self.second / f"{D9}_flow.txt", self.flow(-1, 1, AITC_FLOW_ID=flow_id))
        partial = {"ids": [], "unidentified": 1, "accepted": 1}
        for road, evidence in [
            (ROAD, partial),
            ("9999999", {"ids": [flow_id], "unidentified": 0, "accepted": 1}),
        ]:
            self.write(
                self.second / "server.log",
                dict(
                    event="aitc.decision",
                    intersection_id=road,
                    batch_id="same",
                    trace_id=road,
                    flow_evidence={"primary": evidence, "secondary": evidence},
                ),
            )
        r = self.ask(MEMBER, cross_id=ROAD, batch_id="same", observation_id=flow_id)
        self.assertEqual(r["data"]["status"], "unknown")
        self.assertEqual(r["data"]["decision"]["trace_id"], ROAD)

    def test_archive_heartbeat_only_and_wrong_road(self):
        self.write(
            self.second / f"{D9}_heartbeat.txt",
            dict(CrossId=ROAD, heartbeat=1, AITC_SYS_TS=MID),
            dict(CrossId="9999999", heartbeat=1, AITC_SYS_TS=MID + 1),
        )
        reply = self.ask(text=f"{ROAD} 最近一次心跳上报")
        self.assertEqual(reply["data"]["kinds"], ["heartbeat"])
        self.assertIn("00:00:00", reply["summary"])
