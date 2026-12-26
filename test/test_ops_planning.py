"""真实只读入口和临时归档。模型桩只提供目标及引用，不能构造执行结果。"""
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agents.harness import AgentHarness
from agents.observation_queries import BJ, LATEST, LEARNING, MEMBER, PASSAGES, SENT
from agents.ops_agent import SEND, WHY, WAVE
from agents.ops_memory import OpsMemory
from app.core.models import ToolResponse
from models import ModelGateway
from models.providers import MockProvider
from models.schemas import ModelResponse
from runtime.http_server import HttpRuntimeServer
from test import test_ops_approval as http
from tools.eval_ops_agent import DATASET, install_inputs

ROAD, DAY = "1900001", "2026-11-25"
AT = f"{ROAD} {DAY} 08:00 "
OBS = "a" * 32


class PlanningTests(unittest.TestCase):
    post, ref = http.ApprovalTests.post, http.ApprovalTests.ref

    def reply(self, plan):
        return self.post(http.ApprovalTests.reply(self, plan))

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            "AITC_DIAGNOSTIC_LOG_DIR": str(root), "AITC_OPS_FALLBACK_MODEL": "",
            "AITC_OPS_PLAN_FORMAT": "json_schema",
        }))
        fixtures = json.loads((DATASET / "fixtures.json").read_text())
        fixtures["d"]["rows"][0]["flow_evidence"] = {"primary": {"ids": [OBS]}}
        install_inputs(root, ["c", "d", "s"], fixtures)
        (root / "cross_info.json").write_text(json.dumps({ROAD: {}}))
        (root / f"{DAY}_flow.txt").write_text(json.dumps(dict(
            CrossId=ROAD, ts=1795564800000, AITC_SYS_TS=1795564801, AITC_FLOW_ID=OBS, private="RAW")))
        (root / "2026-11-26_flow.txt").touch()
        self.calls = []
        self.script = []

        def invoke(request):
            self.calls.append(request)
            action = self.script.pop(0)
            if isinstance(action, Exception):
                raise action
            return ModelResponse(content=json.dumps(action, ensure_ascii=False))

        provider = MockProvider()
        provider.invoke = invoke
        self.harness = AgentHarness(
            qwen_tool_router_agent=SimpleNamespace(model_gateway=ModelGateway(provider)),
            ops_roads={ROAD: "新华东街东口", "1900002": "新华东街西口"},
        )
        self.agent = self.harness.ops_agent
        self.server = HttpRuntimeServer(
            host="127.0.0.1", port=0, ingestor=None, config_service=None, query_service=None,
            agent_harness=self.harness, ops_memory=OpsMemory(root / "ops.db", ttl_seconds=600),
            session_scope=lambda headers: "alice" if headers.get("Authorization") == "a" else None,
        )
        self.server.start()
        self.addCleanup(self.server.stop)

    def ask(self, question, goals, last=None, **proposal):
        self.script.append(dict(goals=goals, **proposal))
        body = {"request_text": question}
        if last:
            m = last["meta"]["memory"]
            body["memory"] = dict(conversation_id=m["conversation_id"], after_turn=m["turn"])
        first = self.post(body)
        self.assertFalse(self.tools(first))
        return first

    @staticmethod
    def tools(response):
        return [s for s in response["meta"]["trace"]["steps"] if s["name"] == "tool"]

    def test_dev_wording_is_not_reparsed_and_no_authorization_in_model(self):
        for text in ("不用解释原因，实际发了什么", "别解释原因，只告诉我实际发了什么",
                     "我没问为什么，我想知道实际发了什么", "推给信号机的是哪套方案"):
            first = self.ask(AT + text, [SEND], excluded=[WHY])
            self.assertEqual(first["data"]["plan"]["excluded"], ["配时依据"])
            final = self.reply(first)
            self.assertEqual(final["data"]["sent"][0]["greens"], [21, 42])
            self.assertEqual([x["tool"] for x in self.tools(final)], [SEND])
            self.assertEqual(final["meta"]["trace"]["steps"][0]["planned_from"],
                             first["meta"]["trace"]["query_trace_id"])
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(self.calls[0].extra_body["response_format"]["type"], "json_schema")
        flow = self.reply(self.ask(AT + "这六十秒内通过的车有几台", [PASSAGES]))
        self.assertEqual(flow["data"]["total"], 1)

    def test_diagnose_then_send_keeps_original_minute_and_same_batch(self):
        result = self.reply(self.ask(AT + "先看原因再看发送", [WHY, SEND]))
        self.assertEqual([s["tool"] for s in self.tools(result)], [WHY, SEND])
        self.assertEqual(self.tools(result)[1]["arguments"], dict(
            cross_id=ROAD, date=DAY, time="08:00", batch_id="B1"))
        self.assertEqual(result["data"]["sent"][0]["greens"], [21, 42])

    def test_only_positive_verified_filters_are_executable(self):
        for text, goals, proposal in (
            (f"{DAY} 08:00 批次 {ROAD} 发了什么", [SEND], dict(cross_id=ROAD)),
            (f"{DAY} 08:00 不要查全部路口，查一分钟过车", [PASSAGES], dict(all_roads=True)),
            (f"{ROAD} 别查 FLOW，查最近上报", ["query_latest_report"], {}),
            (AT + "查最新 FLOW 和发送", ["query_latest_report", SEND], dict(kind="queue")),
        ):
            with self.subTest(text=text):
                result = self.ask(text, goals, **proposal)
                self.assertEqual(result["data"]["status"], "clarify")
                self.assertNotIn("approval", result["data"])

    def test_one_minute_window_can_end_next_day(self):
        result = self.ask(f"{ROAD} {DAY} 23:59 到 00:00 查过车", [PASSAGES])
        window = result["data"]["plan"]["steps"][0]["time_label"]
        self.assertEqual(window, "[2026-11-25 23:59:00, 2026-11-26 00:00:00)")
        self.assertEqual(self.tools(self.reply(result))[0]["arguments"]["time"], "23:59")

    def test_middleware_exposes_only_the_confirmed_tools_per_query(self):
        from agents.ops_runtime import _EvidenceModel

        observed = []
        bind = _EvidenceModel.bind_tools

        def record(model, tools, **kwargs):
            observed.append({tool.name for tool in tools})
            return bind(model, tools, **kwargs)

        with patch.object(_EvidenceModel, "bind_tools", record):
            for goals in ([SEND], [PASSAGES], [SEND, WHY]):
                observed.clear()
                plan = self.ask(AT + "查证", goals)
                self.assertFalse(observed)
                self.reply(plan)
                self.assertTrue(observed)
                self.assertTrue(all(names == set(goals) for names in observed))

    def test_expiry_between_steps_preserves_result_and_requires_new_approval(self):
        original = self.agent.registry.invoke
        now = [100.0]

        def slow(name, args):
            result = original(name, args)
            now[0] += 2
            return result

        clock = [1000]
        self.server._ops_memory._clock = lambda: clock[0]
        plan = self.ask(AT + "先查发送再看原因", [SEND, WHY])
        clock[0] += 299
        with (patch("agents.ops_memory.monotonic", side_effect=lambda: now[0]),
              patch("agents.ops_agent.monotonic", side_effect=lambda: now[0]),
              patch.object(self.agent.registry, "invoke", side_effect=slow)):
            partial = self.reply(plan)
        self.assertEqual([s["tool"] for s in self.tools(partial)], [SEND])
        self.assertIn("21, 42", partial["summary"])
        self.assertEqual(partial["meta"]["stop_reason"], "approval_expired")
        clock[0] += 2
        again = self.ask("继续", [], partial, reference="continue")
        self.assertEqual(again["data"]["status"], "confirmation_required")
        self.assertEqual(again["data"]["plan"]["steps"][0]["arguments"]["batch_id"], "B1")
        self.assertEqual([s["tool"] for s in self.tools(self.reply(again))], [WHY])

    def test_independent_flow_and_required_order(self):
        for names in ([SEND, PASSAGES], [PASSAGES, SEND]):
            result = self.reply(self.ask(AT + "实际发了什么，顺便查一下这分钟有多少车经过", names))
            self.assertEqual([row["tool"] for row in self.tools(result)], names)
            self.assertEqual(list(result["meta"]["evidence"]), names)
            self.assertEqual(result["meta"]["stop_reason"], "completed")

    def test_four_steps_use_only_verified_evidence(self):
        plan = self.ask(AT + "查发送、原因、这一分钟的过车以及是否计入", [SEND, WHY, PASSAGES, MEMBER])
        result = self.reply(plan)
        tools = self.tools(result)
        self.assertEqual(tools[1]["arguments"]["batch_id"], "B1")
        self.assertEqual(tools[3]["arguments"], dict(cross_id=ROAD, batch_id="B1", date=DAY, observation_id=OBS))
        self.assertEqual(result["data"]["status"], "included")
        self.assertEqual(len(self.calls), 1)
        self.assertNotIn(OBS, str(self.calls))
        self.assertNotIn("RAW", str(self.calls))

    def test_only_explicit_bypasses_model_and_binding(self):
        self.agent.gateway = None
        response = self.post(dict(intent=SEND, cross_id=ROAD, date=DAY, time="08:00"), token="bad")
        self.assertEqual(response["data"]["status"], "sent")
        for token in ("bad", "a"):
            result = self.post(dict(request_text=AT + "实际发了什么"), token=token)
            self.assertEqual(result["data"]["status"], "clarify")
            self.assertFalse(self.tools(result))

    def test_scope_errors_and_hallucinated_ids(self):
        for text, extra in (
            (AT + "批次 A1 或批次 A2", {}), (AT + "或 09:00", {}), (AT + "另一个路口1900002", {}),
            (AT + "查记录", {"cross_id": "1900002"}), ("1999999 " + DAY + " 上午八点", {}),
            (AT + "查记录", {"batch_id": "B5"}), (AT, {"approval": True}),
            (AT, {"excluded": [SEND]}), ("2026-02-31 08:00", {}),
        ):
            self.script.clear()
            self.assertEqual(self.ask(text, [SEND], **extra)["data"]["status"], "clarify")
        self.script.clear()
        for goals in (["green_wave.delete"], [SEND, SEND], [SENT, WHY]):
            self.assertEqual(self.ask(AT + "批次 B1", goals)["data"]["status"], "clarify")
        self.assertEqual(self.ask(DAY + " 08:00 过车", [PASSAGES], all_roads=True)["data"]["status"], "clarify")

    def test_named_roads_relative_time_and_pending(self):
        first = self.ask("新华东街昨天上午八点推的方案", [SEND], cross_name="新华东街")
        self.assertIn("1900002", first["summary"])
        second = self.ask(ROAD, [], first, reference="pending")
        arg = second["data"]["plan"]["steps"][0]["arguments"]
        self.assertEqual(arg, dict(cross_id=ROAD, date=str(datetime.now(BJ).date()-timedelta(days=1)), time="08:00"))
        first = self.ask("新华东街东口的配时原因", [WHY], cross_name="新华东街东口")
        second = self.ask("二〇二六年十一月二十五日上午八点", [], first, reference="pending")
        self.assertEqual(second["data"]["plan"]["steps"][0]["arguments"],
                         dict(cross_id=ROAD, date=DAY, time="08:00"))

    def test_recheck_contract_and_authorization(self):
        first = self.ask(AT, [SEND])
        self.agent.roads.pop(ROAD)
        stale = self.reply(first)
        self.assertFalse(self.tools(stale))
        self.assertEqual(stale["data"]["status"], "clarify")

    def test_reference_and_unknown_batch_do_not_expand(self):
        first = self.reply(self.ask(AT, [SEND]))
        second = self.ask("那一批用了经验吗", [LEARNING], first, reference="round")
        self.assertEqual(second["data"]["plan"]["steps"][0]["arguments"],
                         dict(cross_id=ROAD, date=DAY, batch_id="B1"))
        self.assertNotIn("B1", self.calls[-1].messages[-1].content)
        third = self.ask("那一批为何采用", [WHY], self.reply(second), reference="round")
        self.assertEqual(third["data"]["plan"]["steps"][0]["arguments"]["batch_id"], "B1")
        missing = self.reply(self.ask(AT.replace("08:00", "09:00"), [SEND, WHY]))
        self.assertEqual(len(self.tools(missing)), 1)
        self.assertEqual(missing["meta"]["stop_reason"], "unlinked_evidence")

    def test_cross_day_latest_never_reverts_to_cutoff(self):
        plan = self.ask(f"{ROAD} 截至2026-11-26 08:00 最近一次发送、原因、绿波", [SENT, WHY, WAVE])
        self.assertEqual(plan["data"]["plan"]["steps"][2]["arguments"], {"cross_id": ROAD})
        result = self.reply(plan)
        self.assertEqual([s["arguments"]["date"] for s in self.tools(result)], ["2026-11-26", DAY, DAY])

    def test_model_can_only_continue_to_approved_tool(self):
        for answer, count in (({"next": WHY}, 2), ({"next": WAVE}, 1), (TimeoutError(), 1)):
            plan = self.ask(AT + "查发送，必要时查原因", [SEND, WHY], conditional=[WHY])
            self.script.append(answer)
            final = self.reply(plan)
            self.assertEqual(len(self.tools(final)), count)
            self.assertNotIn("B1", self.calls[-1].messages[-1].content)
            if count == 1:
                self.assertIn("21", final["summary"])
                self.assertEqual(final["meta"]["summary_source"], "tool")
                self.assertEqual(final["meta"]["stop_reason"], "use_tool_result")

    def test_resume_reconfirms_only_failed_work_and_pins_batch(self):
        original = self.agent.registry.invoke
        def fail(name, args):
            if name == WHY:
                raise OSError("sensitive")
            return original(name, args)

        plan = self.ask(AT + "发了什么，原因呢", [SEND, WHY, WAVE])
        with patch.object(self.agent.registry, "invoke", side_effect=fail):
            partial = self.reply(plan)
        self.assertIn("21", partial["summary"])
        self.assertNotIn("sensitive", str(partial))
        self.assertTrue(partial["meta"]["memory"]["can_resume"])
        resume = self.ask("继续", [], partial, reference="continue")
        result = self.reply(resume)
        self.assertEqual([s["tool"] for s in self.tools(result)], [WHY, WAVE])
        self.assertTrue(all(s["arguments"]["batch_id"] == "B1" for s in self.tools(result)))

    def test_conflicting_batch_is_not_delivered(self):
        first = self.ask(AT + "批次 B1", [WHY])
        fake = ToolResponse.ok("不可泄漏", dict(status="located", cross_id=ROAD, batch_id="B2")).to_dict()
        with patch.object(self.agent.registry, "invoke", return_value=fake):
            final = self.reply(first)
        self.assertNotIn("不可泄漏", str(final))
        self.assertEqual(final["meta"]["stop_reason"], "tool_failed")

    def test_planning_timeout_and_backup(self):
        self.script.extend([TimeoutError(), dict(goals=[SEND])])
        self.agent.backup = ModelGateway(self.agent.gateway.provider)
        proposal = self.post(dict(request_text=AT))
        self.assertEqual(proposal["data"]["status"], "confirmation_required")
        self.assertEqual(len(self.calls), 2)

    def test_ambiguous_batch_must_be_resolved_before_access(self):
        listing = ToolResponse.ok("有两批", dict(
            status="ambiguous", cross_id=ROAD,
            rounds=[dict(batch_id=f"TEST{i}", at=f"{DAY}T08:00:0{i}") for i in (1, 2)],
        )).to_dict()
        with patch.object(self.agent.registry, "invoke", return_value=listing):
            answer = self.reply(self.ask(AT, [WHY, LEARNING]))
        self.assertEqual(len(self.tools(answer)), 1)
        second = self.ask("第二轮", [WHY], answer, reference="choice", choice=2)
        self.assertEqual(second["data"]["plan"]["steps"][0]["arguments"]["batch_id"], "TEST2")
        self.assertNotIn("TEST2", str(self.calls))

    def test_claim_is_checked_after_confirmation_without_saving_question(self):
        plan = self.ask(f"{ROAD} {DAY} PRIVATE_NOTE table_updated=False", [LEARNING])
        fake = ToolResponse.ok("日志显示已更新", dict(cross_id=ROAD, status="ok", table_updated=True)).to_dict()
        with patch.object(self.agent.registry, "invoke", return_value=fake):
            result = self.reply(plan)
        self.assertTrue(result["data"]["reported_value_conflict"])
        self.assertNotIn("PRIVATE_NOTE", str(plan))
        self.assertNotIn("PRIVATE_NOTE", str(result))

    def test_named_flow_and_explicit_full_archive_only(self):
        plan = self.ask(f"{ROAD} 最新 FLOW", ["query_latest_report"])
        self.assertEqual(plan["data"]["plan"]["steps"][0]["arguments"]["kind"], "flow")
        plan = self.ask(f"{DAY} 08:00 所有路口过车", [PASSAGES], all_roads=True)
        self.assertTrue(plan["data"]["plan"]["steps"][0]["arguments"]["all_roads"])
        self.assertIn("全部路口", plan["data"]["plan"]["notices"][0])

    def test_no_query_for_expanded_window_or_unsafe_plan(self):
        for text in (AT + "看十分钟车流", AT + "至08:05的过车", AT + "或者 1900002 的过车"):
            self.script.clear()
            self.assertEqual(self.ask(text, [PASSAGES])["data"]["status"], "clarify")
        self.script.clear()
        self.assertEqual(self.ask(AT, [], issue="write")["data"]["status"], "clarify")
        self.assertEqual(self.ask(AT, [SEND, WHY, WAVE], conditional=[WHY])["data"]["status"], "clarify")

    def test_registered_name_without_model_copy_and_conflicting_locations(self):
        plan = self.ask("新华东街东口 " + DAY + " 08:00 的过车", [PASSAGES])
        self.assertEqual(plan["data"]["plan"]["cross_id"], ROAD)
        schema = self.calls[-1].extra_body["response_format"]["json_schema"]["schema"]
        self.assertTrue({"time", "date", "cross_id", "choice"}.isdisjoint(schema["properties"]))
        self.assertEqual(schema["properties"]["reference"]["enum"], ["new"])
        for text in ("新华东街西口", "新华东街东口和新华东街西口", "不要查新华东街东口"):
            with self.subTest(text=text):
                self.assertEqual(self.ask(AT + text, [SEND])["data"]["status"], "clarify")
        self.agent.roads["1900003"] = "新华东街东口"
        answer = self.ask("新华东街东口 " + DAY + " 08:00 的过车", [PASSAGES])
        self.assertIn("1900003", answer["summary"])

    def test_minute_is_not_batch_and_each_followup_needs_confirmation(self):
        flow = self.reply(self.ask(AT + "过车", [PASSAGES]))
        plan = self.ask("这分钟下发和依据", [SEND, WHY], flow, reference="window")
        self.assertEqual(plan["data"]["status"], "confirmation_required")
        refs = self.calls[-1].extra_body["response_format"]["json_schema"]["schema"]["properties"]["reference"]
        self.assertIn("window", refs["enum"])
        self.assertNotIn("round", refs["enum"])
        send, why = self.tools(self.reply(plan))
        self.assertNotIn("batch_id", send["arguments"])
        self.assertEqual(why["arguments"]["batch_id"], "B1")
        for text, ref in (("同一批", "round"), ("另一分钟 09:00", "window"), ("1900002", "window")):
            flow = self.reply(self.ask(AT + "过车", [PASSAGES]))
            conflict = self.ask(text, [SEND], flow, reference=ref)
            self.assertEqual(conflict["data"]["status"], "clarify")

    def test_pending_rejects_exclusion_and_reissue_cannot_become_history(self):
        first = self.ask(DAY + " 08:00 发的是什么", [SEND])
        result = self.ask(ROAD + "，不要发送记录", [], first, reference="pending", excluded=[SEND])
        self.assertEqual(result["data"]["status"], "clarify")
        for question in ("请重新下发", "请帮我原样再下发一次", "帮我重发一次"):
            result = self.ask(AT + question, [SEND])
            self.assertIn("只读", result["summary"])
            self.assertNotIn("approval", result["data"])

    def test_repeated_spoken_time_keeps_period_but_conflicting_times_need_clarification(self):
        at = ROAD + " " + DAY + " 下午三点半。"
        result = self.ask(at + "查截至三点半的最近发送", [SENT])
        self.assertEqual(result["data"]["plan"]["steps"][0]["arguments"]["time"], "15:30")
        for tail in ("还是上午三点半", "或者 03:30", "四点才对"):
            self.script.clear()
            self.assertEqual(self.ask(at + tail, [SENT])["data"]["status"], "clarify")

    def test_cutoff_and_matched_batch_have_separate_clocks(self):
        def latest():
            return self.reply(self.ask(f"{ROAD} 截至 {DAY} 08:03 最近发送", [SENT]))

        first = latest()
        actual = first["data"]["at"][11:19]
        self.assertNotEqual(actual, "08:03:00")
        same = self.ask("相同截止点查最近上报", [LATEST], first, reference="cutoff", kind="flow")
        args = same["data"]["plan"]["steps"][0]["arguments"]
        self.assertEqual(args, dict(cross_id=ROAD, date=DAY, time="08:03", kind="flow"))
        follow = self.ask("到那时为止的最后一次发送", [SENT], self.reply(same), reference="cutoff")
        self.assertEqual(self.reply(follow)["data"]["at"], first["data"]["at"])
        batch = self.ask("那轮的原因", [WHY], latest(), reference="round")
        self.assertEqual(batch["data"]["plan"]["steps"][0]["arguments"]["time"], actual)
        for text, goals, ref in (("还是这个截止点", [LATEST], "road"), ("那时有多少车", [PASSAGES], "cutoff"),
                                 ("改成 09:05", [SENT], "cutoff"), ("1900002 查报文", [LATEST], "cutoff")):
            with self.subTest(text=text):
                self.assertEqual(self.ask(text, goals, latest(), reference=ref)["data"]["status"], "clarify")
        self.assertEqual(self.ask("同一截止时间", [SENT], reference="cutoff")["data"]["status"], "clarify")

    def test_recalled_send_reconfirms_cutoff_and_reads_new_evidence(self):
        self.script.append(dict(goals=[SENT]))
        first = self.reply(self.post(dict(request_text=f"{ROAD} 截至 2026-11-26 08:00 最近发送",
                                         memory=dict(new=True, remember=True))))
        self.assertEqual(first["data"]["at"][:10], DAY)
        self.assertTrue(self.server._ops_memory.compact_once())
        topic, = self.post({"memory": {"recall": True}})["data"]["topics"]
        cutoff = dict(date="2026-11-26", time="08:00")
        self.assertEqual(topic["cutoff"], cutoff)
        self.assertEqual(topic["date"], DAY)
        self.assertEqual(topic["time"], first["data"]["at"][11:19])

        def recheck(reference):
            self.script.append(dict(goals=[SENT], reference=reference))
            answer = self.post({"memory": {"new": True, "from": topic["from"]},
                                "request_text": "截至当时最近发送的是哪套方案？"})
            self.assertFalse(self.tools(answer))
            return answer

        self.assertEqual(recheck("road")["data"]["status"], "clarify")
        plan = recheck("cutoff")
        self.assertEqual(plan["data"]["status"], "confirmation_required")
        self.assertNotEqual(self.ref(first)["conversation_id"], self.ref(plan)["conversation_id"])
        args = dict(cross_id=ROAD, **cutoff)
        self.assertEqual(plan["data"]["plan"]["steps"][0]["arguments"], args)
        # 补入截止点前后各一条记录，验证复查既不会重用旧答案，也不会读成最新发送。
        stamp = int(datetime(2026, 11, 26, 8, tzinfo=BJ).timestamp())
        log = Path(os.environ["AITC_DIAGNOSTIC_LOG_DIR"]) / "2026-11-26_send.txt"
        with log.open("w") as stream:
            for offset, program in ((-1, 6), (1, 8)):
                frame = dict(id=ROAD, programID=program, phase=[dict(duration=48), dict(duration=27)])
                stream.write(json.dumps(dict(AITC_SYS_TS=stamp + offset, additional={"tlLogic": frame})) + "\n")
        final = self.reply(plan)
        tool, = self.tools(final)
        self.assertEqual(tool["arguments"], args)
        self.assertEqual(final["data"]["at"][:19], "2026-11-26T07:59:59")
        self.assertEqual(str(final["data"]["plan"]["program"]), "6")

    def test_window_to_round_never_silently_narrows_to_a_second(self):
        for seconds in ("00", "20"):
            flow = self.reply(self.ask(f"{ROAD} {DAY} 08:00:{seconds} 起一分钟过车", [PASSAGES]))
            result = self.ask("这分钟发了什么", [SEND], flow, reference="window")
            if seconds == "00":
                self.assertEqual(result["data"]["plan"]["steps"][0]["arguments"]["time"], "08:00")
                self.assertEqual(self.reply(result)["data"]["status"], "sent")
            else:
                self.assertEqual(result["data"]["status"], "clarify")
                self.assertIn("跨两个自然分钟", result["summary"])

    def test_missing_report_retains_requested_cutoff_not_a_verified_batch(self):
        for status in ("partial", "file_missing"):
            with self.subTest(status=status):
                answer = ToolResponse.ok("归档不完整", dict(status=status, cross_id=ROAD)).to_dict()
                plan = self.ask(f"{AT}之前最近上报", [LATEST])
                with patch.object(self.agent.registry, "invoke", return_value=answer):
                    result = self.reply(plan)
                followup = self.ask("同个截止点查最新发送", [SENT], result, reference="cutoff")
                self.assertEqual(followup["data"]["plan"]["steps"][0]["arguments"],
                                 dict(cross_id=ROAD, date=DAY, time="08:00"))
                props = self.calls[-1].extra_body["response_format"]["json_schema"]["schema"]["properties"]
                self.assertNotIn("round", props["reference"]["enum"])

    def test_model_removed_after_confirmation_retains_read_with_zero_calls(self):
        plan = self.ask(AT + "查发送，必要时查原因", [SEND, WHY], conditional=[WHY])
        self.agent.gateway = self.agent.backup = None
        reply = self.reply(plan)
        self.assertEqual([s["tool"] for s in self.tools(reply)], [SEND])
        self.assertIn("21, 42", reply["summary"])
        trace = reply["meta"]["trace"]
        event, = [s for s in trace["steps"] if s["name"] == "model.summary"]
        self.assertIs(event["invoked"], False)
        self.assertEqual(trace["model_usage"]["calls"], 0)
        self.assertEqual(reply["meta"]["pending_tools"], [WHY])
