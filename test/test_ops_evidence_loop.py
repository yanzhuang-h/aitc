"""经 HTTP、Harness 和真实只读工具查证。模型桩只指定下一步，不提供业务答案。"""

from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.request import Request, urlopen

from agents import ops_prompts
from agents.observation_queries import GENERATED, LATEST, LEARNING, MEMBER, PASSAGES, SENT
from agents.ops_agent import SEND, WHY, WAVE
from datahub import ConfigService, MemoryQueryLayer, ResultWarehouse, ShortTermMemory
from models import ModelGateway
from models.providers import MockProvider
from models.schemas import ModelResponse
from runtime.http_server import HttpRuntimeServer
from tools.eval_ops_agent import DATASET, install_inputs

ROAD = "1900001"
DAY = "2026-11-25"
OBS = "f" * 32
ROUND = dict(cross_id=ROAD, date=DAY, time="08:00")


class EvidenceLoopTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, {"AITC_DIAGNOSTIC_LOG_DIR": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        self.fixtures = json.loads((DATASET / "fixtures.json").read_text())
        decision = self.fixtures["d"]["rows"][0]
        decision["flow_evidence"] = {"primary": {"ids": [OBS], "accepted": 1, "unidentified": 0}}
        install_inputs(self.root, ["c", "d", "s"], self.fixtures)
        self.flow = self.root / f"{DAY}_flow.txt"
        self.row = dict(CrossId=ROAD, ts=1795564800000, AITC_SYS_TS=1795564801,
                        AITC_FLOW_ID=OBS, ycsb_cthphm="隐私车牌")
        self.flow.write_text(json.dumps(self.row) + "\n")
        (self.root / "2026-11-26_flow.txt").touch()
        (self.root / "cross_info.json").write_text(json.dumps({ROAD: {"jtll_ddbh": {}}}))
        warehouse = ResultWarehouse()
        warehouse.replace(self.fixtures["s"]["rows"], batch_id="current")
        service = MemoryQueryLayer(ShortTermMemory(), warehouse, ConfigService())
        self.provider = MockProvider()
        self.legacy = Mock()
        self.server = HttpRuntimeServer(
            ops_planning=False,  # 旧版自然语言入口对照
            host="127.0.0.1", port=0, ingestor=None, config_service=None, query_service=service,
            qwen_tool_router_agent=SimpleNamespace(model_gateway=ModelGateway(self.provider), run=self.legacy),
        )
        self.server.agent_harness.ops_agent.backup = None
        self.server.start()
        self.addCleanup(self.server.stop)

    def ask(self, actions, text="核查这笔记录", **fields):
        self.provider.invoke = Mock(side_effect=[
            a if isinstance(a, Exception) else ModelResponse(content=json.dumps(a)) for a in actions
        ])
        req = Request("http://%s:%d/api/agent/query" % self.server.address,
                      data=json.dumps(dict(request_text=text, **fields)).encode(),
                      headers={"Content-Type": "application/json"})
        with urlopen(req, timeout=10) as r:
            reply = json.load(r)
        self.legacy.assert_not_called()
        self.requests = [json.loads(c.args[0].messages[-1].content)
                         for c in self.provider.invoke.call_args_list]
        self.assertNotIn("隐私车牌", json.dumps([reply, self.requests], ensure_ascii=False))
        self.assertNotIn(str(self.root), json.dumps(self.requests))
        self.steps = reply["meta"]["trace"]["steps"]
        self.calls = [s for s in self.steps if s["name"] == "tool"]
        return reply

    def test_direct_round_queries_need_neither_model_nor_graph(self):
        with patch.dict("sys.modules", {"langgraph.graph": None, "langchain.agents": None}):
            for question, tool, status in (("实际发了什么", SEND, "sent"), ("为什么这么发", WHY, "located")):
                with self.subTest(tool):
                    result = self.ask([], f"{ROAD} {DAY} 08:00 {question}")
                    self.assertEqual(result["data"]["status"], status)
                    self.assertEqual([s["tool"] for s in self.calls], [tool])
                    self.assertFalse(self.requests)
                    self.assertEqual(self.steps[0]["mode"], "direct")

    def test_langchain_can_check_learning_for_confirmed_send_batch(self):
        reply = self.ask([{"tool_name": SEND}, {"next": LEARNING}],
                         f"{ROAD} {DAY} 08:00 先查实际发了什么，再查同批经验是否影响绿时")
        self.assertEqual(self.steps[0]["planner"], "langchain.create_agent")
        self.assertEqual([e.get("skill_section") for e in self.steps if e.get("skill")], ["learning"])
        self.assertNotIn("经验", self.requests[0]["问题"])
        self.assertIn("同批经验", self.requests[1]["问题"])
        self.assertEqual([s["tool"] for s in self.calls], [SEND, LEARNING])
        self.assertEqual(self.calls[1]["arguments"], dict(cross_id=ROAD, date=DAY, batch_id="B1"))
        self.assertEqual(len(self.requests), 2)
        self.assertNotIn("B1", str(self.requests))
        self.assertIn("同日学习记录仅供对照", reply["summary"])
        self.assertEqual(reply["meta"]["stop_reason"], "terminal_tool")

    def test_timing_skill_is_scoped_to_confirmed_followup_and_trace(self):
        self.ask([{"tool_name": SEND}, {"next": WHY}, {"use_summary": True}],
                 "先查传出去的方案各段多长，再查依据", **ROUND)
        steps = [s for s in self.steps if s["name"].startswith("model.")]
        self.assertEqual([s.get("skill") for s in steps], [None, "aitc-timing-evidence", None])
        for event, call in zip(steps, self.provider.invoke.call_args_list, strict=True):
            content = call.args[0].messages[0].content
            self.assertEqual(event["prompt_sha256"], sha256(content.encode("utf-8")).hexdigest())
            self.assertEqual(ops_prompts.prompt("decision", skill=True) in content, "skill" in event)
            for other in ("learning", "wave"):
                self.assertNotIn(ops_prompts.prompt(other, skill=True), content)
            for hidden in ("1300069", "路口控制函数化", "process_all_intersections", "SKILL.md", "B1"):
                self.assertNotIn(hidden, content)

    def test_missing_prompt_files_do_not_block_direct_queries_or_leak_paths(self):
        with patch.object(ops_prompts, "_PROMPTS", self.root / "missing.md"):
            direct = self.ask([], f"{ROAD} {DAY} 08:00 实际发了什么")
            self.assertEqual(direct["data"]["status"], "sent")
            reply = self.ask([], **ROUND)
            self.assertEqual(reply["data"]["status"], "clarify")
            self.assertFalse(self.requests)
            self.assertEqual(self.steps[1]["error"], "PromptUnavailable")
            self.assertNotIn(str(self.root), str(reply))

    def test_unavailable_optional_skill_preserves_authorized_followup(self):
        with patch.object(ops_prompts, "_SKILL", self.root / "missing-skill.md"):
            self.ask([{"tool_name": SEND}, {"next": LEARNING}],
                     f"{ROAD} {DAY} 08:00 先查实际发了什么，再查同批经验是否影响绿时")
            self.assertEqual([s["tool"] for s in self.calls], [SEND, LEARNING])
            event = next(s for s in self.steps if s["name"] == "model.summary")
            self.assertEqual(event["skill_status"], "unavailable")
            self.assertNotIn("skill", event)

    def test_broken_review_block_keeps_successful_tool_result(self):
        file = self.root / "incomplete.md"
        file.write_text('```prompt select\nselect\n```\n', encoding="utf-8")
        with patch.object(ops_prompts, "_PROMPTS", file):
            reply = self.ask([{"tool_name": SEND}], **ROUND)
            self.assertEqual(reply["data"]["status"], "sent")
            self.assertEqual(reply["meta"]["summary_source"], "tool")
            self.assertEqual(self.steps[-2]["error"], "PromptUnavailable")
            self.assertEqual((len(self.calls), len(self.requests)), (1, 1))

    def test_unfinished_explicit_followup_preserves_first_result(self):
        query = f"{ROAD} {DAY} 08:00 先查实际发了什么，再查同批经验是否影响绿时"
        for action in ({"use_summary": True}, {"next": WAVE}, TimeoutError()):
            with self.subTest(action=action):
                reply = self.ask([{"tool_name": SEND}, action], query)
                self.assertEqual(list(self.requests[1]["可续查"]), [LEARNING])
                self.assertEqual([s["tool"] for s in self.calls], [SEND])
                self.assertEqual(reply["data"]["status"], "sent")
                self.assertIn("尚未完成", reply["summary"])
                self.assertEqual(reply["meta"]["pending_tool"], LEARNING)
                self.assertEqual(self.steps[-1]["completion"], "partial")

    def test_followup_failure_keeps_batch_and_structured_send(self):
        registry = self.server.agent_harness.ops_agent.registry
        invoke = registry.invoke

        def fail_learning(name, args):
            if name == LEARNING:
                raise ValueError("PRIVATE_FIXTURE")
            return invoke(name, args)

        with patch.object(registry, "invoke", side_effect=fail_learning):
            reply = self.ask([{"tool_name": SEND}, {"next": LEARNING}],
                             f"{ROAD} {DAY} 08:00 先查实际发了什么，再查同批经验是否影响绿时")
        self.assertEqual([s["status"] for s in self.calls], ["ok", "failed"])
        self.assertEqual(reply["data"]["sent"][0]["greens"], [21, 42])
        self.assertEqual(self.steps[-1]["batch_id"], "B1")
        self.assertEqual(reply["meta"]["completion"], "partial")
        self.assertEqual(reply["meta"]["stop_reason"], "tool_failed")
        self.assertIn("ValueError", reply["meta"]["evidence"][LEARNING]["summary"])
        self.assertNotIn("PRIVATE_FIXTURE", str((reply, self.requests)))

    def test_separate_time_scope_never_shifts_first_question_or_uses_its_batch(self):
        for later in ("最近一次经验是否影响绿时", "这次补训是否入池"):
            with self.subTest(later=later):
                reply = self.ask([{"tool_name": SEND}], f"{ROAD} {DAY} 08:00 先查实际发了什么，再核实{later}")
                self.assertNotIn(SENT, self.requests[0]["可用工具"])
                self.assertEqual([s["tool"] for s in self.calls], [SEND])
                self.assertEqual(len(self.requests), 1)
                self.assertEqual(reply["data"]["status"], "sent")
                self.assertEqual(reply["meta"]["stop_reason"], "separate_scope")
                self.assertIn("独立时间范围", reply["summary"])

    def test_model_can_choose_daily_learning_with_date_only(self):
        self.ask([{"tool_name": LEARNING}], f"{ROAD} {DAY} 这天样本达标了吗")
        self.assertEqual([s["tool"] for s in self.calls], [LEARNING])
        self.assertEqual(self.calls[0]["arguments"], dict(cross_id=ROAD, date=DAY))

    def test_model_selected_tool_error_is_sanitized_and_stops_investigation(self):
        registry = self.server.agent_harness.ops_agent.registry
        with patch.object(registry, "invoke", side_effect=ValueError("PRIVATE_FIXTURE")) as invoke:
            result = self.ask([{"tool_name": SEND}], **ROUND)
        invoke.assert_called_once()
        self.assertEqual([s["tool"] for s in self.calls], [SEND])
        self.assertEqual(self.calls[0]["status"], "failed")
        self.assertEqual(result["meta"]["stop_reason"], "tool_failed")
        self.assertEqual(len(self.requests), 1)
        self.assertNotIn("PRIVATE_FIXTURE", str((result, self.requests)))

    def test_all_diagnostic_tools_selectable_with_host_parameters(self):
        for tool, fields, status in (
            (LATEST, {"cross_id": ROAD, "kind": "flow"}, "latest"),
            (GENERATED, {"cross_id": ROAD}, "published"),
            (SENT, {"cross_id": ROAD}, "sent"),
            (SEND, ROUND, "sent"),
            (WHY, ROUND, "located"),
            (WAVE, ROUND, "missing_evidence"),
            (PASSAGES, ROUND, "matched"),
            (MEMBER, dict(cross_id=ROAD, batch_id="B1", observation_id=OBS), "included"),
        ):
            with self.subTest(tool=tool):
                reply = self.ask([{"tool_name": tool}, {"use_summary": True}], **fields)
                self.assertIn(tool, self.requests[0]["可用工具"])
                self.assertEqual([s["tool"] for s in self.calls], [tool])
                self.assertEqual(self.calls[0]["arguments"], fields)
                self.assertEqual(reply["data"]["status"], status)

    def test_unsupported_passage_window_never_reaches_model(self):
        reply = self.ask([], "先查发送，再查十分钟过车记录", **ROUND)
        self.assertEqual(reply["data"]["status"], "clarify")
        self.assertIn("一分钟", reply["summary"])
        self.assertFalse(self.requests)
        self.assertFalse(self.calls)

    def test_send_then_wave_uses_unique_batch_and_stops_without_llm_summary(self):
        event = {
            "event": "aitc.green_wave_shadow", "read_only": True, "batch_id": "B1",
            "decision_traces": {ROAD: "T1"},
            "roads": {ROAD: {"choice": "retain_original_path", "corridors": ["C1"]}},
            "corridors": {"C1": {"config_version": "v1", "members": [ROAD],
                                 "issues": [{"reason": "manual_adjustment"}],
                                 "recommendation": {"private": "UNRELATED_RAW_LOG"}}},
        }
        with (self.root / "server.log").open("a") as stream:
            print(json.dumps(event), file=stream)
        result = self.ask(
            [{"tool_name": SEND}, {"next": WAVE}],
            f"{ROAD} {DAY} 08:00 先查发了什么，再查这轮绿波建议",
        )
        self.assertEqual([s["tool"] for s in self.calls], [SEND, WAVE])
        self.assertEqual(self.calls[1]["arguments"], dict(ROUND, batch_id="B1"))
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(result["data"]["green_wave"]["choice"], "retain_original_path")
        self.assertNotIn("UNRELATED_RAW_LOG", str(self.provider.invoke.call_args_list))
        self.assertNotIn("UNRELATED_RAW_LOG", json.dumps(result))

    def test_four_steps_propagate_real_ids_and_retain_all_evidence(self):
        reply = self.ask(
            [{"tool_name": SEND}, {"next": WHY}, {"next": PASSAGES}, {"next": MEMBER}],
            f"{ROAD} {DAY} 08:00 先查发了什么，再查原因和这一分钟过车，核实是否计入当批",
        )
        tools = [SEND, WHY, PASSAGES, MEMBER]
        self.assertEqual([s["tool"] for s in self.calls], tools)
        self.assertEqual(self.calls[1]["arguments"], dict(ROUND, batch_id="B1"))
        self.assertEqual(self.calls[2]["arguments"], ROUND)
        self.assertEqual(self.calls[3]["arguments"], dict(
            cross_id=ROAD, date=DAY, batch_id="B1", observation_id=OBS,
        ))
        self.assertEqual(reply["data"]["status"], "included")
        self.assertEqual(self.steps[-1]["decision_trace_id"], "T1")
        self.assertEqual(self.steps[-1]["stop_reason"], "tool_limit")
        self.assertEqual(list(reply["meta"]["evidence"]), tools)
        self.assertIn("21, 42", reply["summary"])
        self.assertIn("已计入", reply["summary"])
        self.assertIn("计入 1 条 FLOW，聚合截止时间未知", reply["summary"])
        self.assertNotIn("空输入", reply["summary"])
        self.assertEqual(reply["summary"].count("发送日志记录 08:00:14"), 1)
        self.assertEqual(len(self.requests), 4)
        self.assertNotIn(OBS, json.dumps(self.requests))
        for name, req in zip(tools[1:], self.requests[1:]):
            self.assertIn(name, req["可续查"])

    def test_partial_evidence_can_lead_to_another_check_without_disclosing_ids(self):
        reply = self.ask(
            [{"tool_name": WAVE}, {"next": LEARNING}, {"next": SEND}, {"use_summary": True}],
            f"{ROAD} {DAY} 08:00 先查这轮绿波建议，再核对经验是否影响绿时，最后看同批实际发送",
        )
        self.assertEqual([s["tool"] for s in self.calls], [WAVE, LEARNING, SEND])
        self.assertEqual([s["result_status"] for s in self.calls], ["missing_evidence", "partial", "sent"])
        self.assertEqual(self.calls[-1]["arguments"], dict(ROUND, time="08:00:14", batch_id="B1"))
        self.assertNotIn("pending_tools", reply["meta"])
        for private in ("B1", "T1", "server.log", OBS):
            self.assertNotIn(private, str(self.requests))

    def test_concurrent_goals_deduplicate_and_respect_exclusions(self):
        reply = self.ask(
            [{"tool_name": SEND}, {"next": WHY}, {"next": LEARNING}],
            f"{ROAD} {DAY} 08:00 先查发送，再看原因和经验，核对配时依据，不要查绿波建议",
        )
        self.assertEqual([s["tool"] for s in self.calls], [SEND, WHY, LEARNING])
        self.assertEqual([list(r["可续查"]) for r in self.requests[1:]], [[WHY], [LEARNING]])
        self.assertNotIn("pending_tools", reply["meta"])

    def test_conflicting_evidence_never_enters_answer_or_replaces_anchor(self):
        registry = self.server.agent_harness.ops_agent.registry
        invoke = registry.invoke
        for mismatch in (dict(cross_id="1900002"), dict(date="2026-11-27"), dict(decision_batch_id="B2")):
            def wrong_scope(name, args):
                result = invoke(name, args)
                if name == LEARNING:
                    result["data"].update(mismatch)
                    result["summary"] = "UNRELATED_EVIDENCE"
                return result

            with self.subTest(mismatch=mismatch), patch.object(registry, "invoke", side_effect=wrong_scope):
                reply = self.ask([{"tool_name": SEND}, {"next": LEARNING}],
                                 f"{ROAD} {DAY} 08:00 先查实际发了什么，再查经验是否影响绿时，然后查绿波建议")
                self.assertEqual(self.calls[-1]["error"], "evidence_scope_mismatch")
                self.assertEqual(self.steps[-1]["batch_id"], "B1")
                self.assertEqual(reply["meta"]["pending_tools"], [LEARNING, WAVE])
                self.assertIn("21, 42", reply["summary"])
                self.assertNotIn("UNRELATED_EVIDENCE", str((reply, self.requests)))

    def test_batch_echo_without_decision_is_not_evidence_for_continuation(self):
        registry = self.server.agent_harness.ops_agent.registry
        invoke = registry.invoke

        def echo(name, args):
            if name == LEARNING:
                return dict(status="ok", summary="缺档。", data=dict(status="missing", **args))
            return invoke(name, args)

        with patch.object(registry, "invoke", side_effect=echo):
            reply = self.ask([{"tool_name": SEND}, {"next": LEARNING}],
                             f"{ROAD} {DAY} 08:00 先查实际发了什么，再查同批经验是否影响绿时，随后查绿波建议")
        self.assertEqual([s["tool"] for s in self.calls], [SEND, LEARNING])
        self.assertEqual(reply["meta"]["pending_tools"], [WAVE])
        self.assertEqual(reply["meta"]["stop_reason"], "unlinked_evidence")
        self.assertEqual(reply["meta"]["round_anchor"]["batch_id"], "B1")
        self.assertIsNone(self.calls[-1]["batch_id"])
        self.assertEqual(len(self.requests), 2)

    def test_four_call_limit_reports_remaining_checks(self):
        reply = self.ask([{"tool_name": SEND}, {"next": WHY}, {"next": LEARNING}, {"next": WAVE}],
                         f"{ROAD} {DAY} 08:00 先查发送，再核对原因和经验，然后查绿波建议，最后查这一分钟过车记录")
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(reply["meta"]["stop_reason"], "tool_limit")
        self.assertEqual(reply["meta"]["pending_tools"], [PASSAGES])
        self.assertIn("过车记录尚未完成", reply["summary"])

    def test_send_summary_and_ordered_query_have_distinct_stopping_instructions(self):
        first = self.ask([{"tool_name": SEND}, {"use_summary": True}], "传出去的方案各段多长？", **ROUND)
        self.assertEqual(first["data"]["status"], "sent")
        self.assertEqual([s["tool"] for s in self.calls], [SEND])
        single = self.provider.invoke.call_args_list[1].args[0].messages[0].content
        self.ask([{"tool_name": SEND}, {"next": WHY}, {"use_summary": True}],
                 "先查传出去的方案各段多长，再查依据", **ROUND)
        ordered = self.provider.invoke.call_args_list[1].args[0].messages[0].content
        self.assertNotIn(ops_prompts.prompt("decision", skill=True), single)
        self.assertNotEqual(single, ordered)
        self.assertEqual([s["tool"] for s in self.calls], [SEND, WHY])

    def test_summary_schema_scoped_to_current_evidence_and_endpoint(self):
        from jsonschema import Draft202012Validator

        with patch.dict(os.environ, {"AITC_OPS_SUMMARY_FORMAT": "json_schema"}):
            self.ask([{"tool_name": SEND}, {"next": WHY}, {"use_summary": True}],
                     "先查当时出了什么，再查依据", **ROUND)
        selection, first, last = [call.args[0] for call in self.provider.invoke.call_args_list]
        self.assertIsNone(selection.extra_body)
        for request, inputs in zip((first, last), self.requests[1:]):
            fmt = request.extra_body["response_format"]
            self.assertEqual(fmt["type"], "json_schema")
            schema = fmt["json_schema"]["schema"]
            Draft202012Validator.check_schema(schema)
            validate = Draft202012Validator(schema).is_valid
            order = list(range(len(inputs["证据句"])))
            self.assertTrue(validate({"use_summary": True}))
            self.assertTrue(validate({"order": order}))
            self.assertFalse(validate({"use_summary": True, "order": order}))
            self.assertFalse(validate({"order": order + [len(order)]}))
            self.assertFalse(validate({"next": "unsafe"}))
            self.assertEqual(validate({"next": WHY}), WHY in inputs["可续查"])
        self.assertEqual([s["tool"] for s in self.calls], [SEND, WHY])
        self.assertEqual([s["action"] for s in self.steps if s["name"] == "model.summary"],
                         ["next", "use_summary"])
        with patch.dict(os.environ, {"AITC_OPS_SUMMARY_FORMAT": "prompt"}):
            self.ask([{"tool_name": SEND}, {"use_summary": True}], **ROUND)
        self.assertIsNone(self.provider.invoke.call_args_list[1].args[0].extra_body)
        self.assertEqual(self.steps[-2]["response_format"], "prompt")

    def test_fallback_endpoint_uses_its_own_format_after_selection_timeout(self):
        for primary, fallback in (("json_schema", "prompt"), ("prompt", "json_schema")):
            with self.subTest(primary=primary), patch.dict(os.environ, {
                "AITC_OPS_SUMMARY_FORMAT": primary, "AITC_OPS_FALLBACK_SUMMARY_FORMAT": fallback,
            }):
                backup = MockProvider(model="other-endpoint")
                backup.invoke = Mock(side_effect=[
                    ModelResponse(content=json.dumps({"tool_name": SEND})),
                    ModelResponse(content='{"use_summary":true}'),
                ])
                self.server.agent_harness.ops_agent.backup = ModelGateway(backup)
                result = self.ask([TimeoutError()], **ROUND)
                self.assertEqual(len(self.calls), 1)
                self.assertEqual(result["data"]["status"], "sent")
                self.assertEqual(self.steps[-2]["role"], "backup")
                self.assertEqual(self.steps[-2]["response_format"], fallback)
                extra = backup.invoke.call_args_list[-1].args[0].extra_body
                self.assertEqual(bool(extra), fallback == "json_schema")

    def test_invalid_summary_rejected_without_requery_even_with_schema(self):
        invalid = [
            ({"use_summary": True, "order": [0, 1], "extra": "PRIVATE"}, "multiple_actions"),
            ({"use_summary": True, "order": [0, 1]}, "multiple_actions"),
            ({"use_summary": True, "order": [0, 1], "next": WHY, "extra": 0}, "multiple_actions"),
            ({"order": [0, 0]}, "invalid_order"), ({"order": [False, True]}, "invalid_order"),
            ({"use_summary": 1}, "invalid_use_summary"), ({"next": SEND}, "invalid_next"),
            ({"use_summary": True, "PRIVATE": None}, "unexpected_field"),
            ([], "invalid_object"),
        ]
        with patch.dict(os.environ, {"AITC_OPS_SUMMARY_FORMAT": "json_schema"}):
            for obj, reason in invalid:
                with self.subTest(reason=reason, proposal=obj):
                    result = self.ask([{"tool_name": SEND}, obj], **ROUND)
                    self.assertEqual(len(self.calls), 1)
                    self.assertEqual(len(self.requests), 2)
                    self.assertEqual(self.steps[-2]["action_error"], reason)
                    self.assertEqual(result["meta"]["summary_source"], "tool")
                    self.assertEqual(result["meta"]["stop_reason"], "use_tool_result")
                    self.assertIn("21, 42", result["summary"])
                    self.assertNotIn("PRIVATE", str(result))

    def test_non_linkable_evidence_never_offers_next_or_carries_tool_arguments(self):
        from jsonschema import Draft202012Validator

        install_inputs(self.root, ["c2"], self.fixtures)
        with patch.dict(os.environ, {"AITC_OPS_SUMMARY_FORMAT": "json_schema"}):
            result = self.ask([{"tool_name": WHY}, {"use_summary": True}], **ROUND)
        request = self.provider.invoke.call_args_list[1].args[0]
        schema = request.extra_body["response_format"]["json_schema"]["schema"]
        self.assertNotIn("next", request.messages[0].content)
        self.assertFalse(Draft202012Validator(schema).is_valid({"next": SEND}))
        self.assertEqual(result["data"]["status"], "ambiguous")

    def test_decision_then_send_uses_same_batch_actual_send_time(self):
        reply = self.ask(
            [{"tool_name": WHY}, {"next": SEND}, {"use_summary": True}],
            f"{ROAD} {DAY} 08:00:02 先核对依据，再查同批实际发送",
        )
        self.assertEqual(list(self.requests[0]["可用工具"]), [WHY])
        self.assertEqual(list(self.requests[1]["可续查"]), [SEND])
        self.assertEqual([row["tool"] for row in self.calls], [WHY, SEND])
        self.assertEqual(self.calls[1]["arguments"], dict(ROUND, time="08:00:14", batch_id="B1"))
        self.assertEqual(reply["data"]["status"], "sent")

    def test_model_cannot_substitute_second_question_for_explicit_first(self):
        reply = self.ask([{"tool_name": SEND}], f"{ROAD} {DAY} 08:00 先看配时依据，再查同批实际发送")
        self.assertEqual(reply["data"]["status"], "clarify")
        self.assertEqual(list(self.requests[0]["可用工具"]), [WHY])
        self.assertEqual(self.calls, [])

    def test_counts_and_cutoff_are_separate_evidence(self):
        decision = self.fixtures["d"]["rows"][0]
        for window, expected in (
            ({"accepted": 0}, "计入 0 条 FLOW，聚合截止时间未知"),
            ({"accepted": 3}, "计入 3 条 FLOW，聚合截止时间未知"),
            ({"ids": [OBS], "unidentified": 1}, "计入 2 条 FLOW，聚合截止时间未知"),
            ({"ids": []}, "计入条数未知，聚合截止时间未知"),
            ({"accepted": 1, "cutoff_ms": 1795564801000, "window_seconds": 600},
             "计入 1 条 FLOW，聚合截止 2026-11-25T08:00:01+08:00，窗长 600 秒"),
        ):
            with self.subTest(window=window):
                decision["flow_evidence"] = {"primary": window}
                (self.root / "server.log").write_text(json.dumps(decision) + "\n")
                reply = self.ask([], "这轮为什么这么发", **ROUND)
                self.assertIn(expected, reply["summary"])
                self.assertNotIn("空输入", reply["summary"])
                self.assertFalse(self.requests)

    def test_multiple_rounds_are_listed_without_sending_batch_ids_to_model(self):
        install_inputs(self.root, ["c2"], self.fixtures)
        reply = self.ask([{"tool_name": WHY}, {"use_summary": True}], "这一分钟算了几轮配时", **ROUND)
        self.assertEqual(reply["data"]["status"], "ambiguous")
        self.assertIn("08:00:02（B1）", reply["summary"])
        self.assertIn("08:00:52（B2）", reply["summary"])
        self.assertNotIn("B1", json.dumps(self.requests))
        self.assertNotIn("B2", json.dumps(self.requests))
        self.assertEqual([s["tool"] for s in self.calls], [WHY])

    def test_latest_send_uses_actual_timestamp_not_cutoff(self):
        reply = self.ask([{"tool_name": SENT}, {"next": WHY}, {"use_summary": True}],
                         "截至这个时刻，核对上一笔出站记录", cross_id=ROAD, date=DAY, time="08:20")
        self.assertNotIn(SEND, self.requests[0]["可用工具"])
        self.assertEqual(reply["data"]["status"], "located")
        self.assertEqual(self.calls[1]["arguments"], dict(ROUND, time="08:00:14", batch_id="B1"))

    def test_reject_unknown_repeat_write_injection_and_loss_of_filters(self):
        write = Mock()
        self.server.agent_harness.ops_agent.registry.register("unsafe", "修改配时", {}, write)
        for proposal in ({"tool_name": GENERATED}, {"tool_name": "unsafe"},
                         {"tool_name": SEND, "arguments": {"cross_id": "1700125"}}):
            with self.subTest(proposal=proposal):
                reply = self.ask([proposal], **ROUND)
                self.assertNotIn(GENERATED, self.requests[0]["可用工具"])
                self.assertNotIn(SENT, self.requests[0]["可用工具"])
                self.assertNotIn("unsafe", self.requests[0]["可用工具"])
                self.assertEqual(reply["data"]["status"], "clarify")
                self.assertFalse(self.calls)
        for follow in ({"next": SEND}, {"next": "unsafe"}, {"next": WHY, "batch_id": "B2"}):
            with self.subTest(follow=follow):
                reply = self.ask([{"tool_name": SEND}, follow], **ROUND)
                self.assertEqual([s["tool"] for s in self.calls], [SEND])
                self.assertEqual(reply["data"]["status"], "sent")
                self.assertEqual(self.steps[-2]["degradation"], "use_tool_result")
        write.assert_not_called()

    def test_multiple_batches_and_multiple_or_incomplete_flow_do_not_auto_join(self):
        install_inputs(self.root, ["next"], self.fixtures)
        reply = self.ask([{"tool_name": SEND}, {"next": WHY}], **ROUND)
        self.assertEqual(reply["data"]["status"], "ambiguous")
        self.assertEqual(self.requests[-1]["可续查"], {})
        self.assertEqual(len(self.calls), 1)
        for count, obs in [(1, None), (2, OBS), (1, OBS)]:
            with self.subTest(count=count, obs=obs):
                self.flow.write_text((json.dumps(dict(self.row, AITC_FLOW_ID=obs)) + "\n") * count)
                if count == 1 and obs:
                    (self.root / "2026-11-26_flow.txt").unlink()
                reply = self.ask([{"tool_name": PASSAGES}, {"next": MEMBER}], **ROUND)
                self.assertEqual([s["tool"] for s in self.calls], [PASSAGES])
                self.assertIn("请指定", reply["summary"])

    def test_clear_or_conflicting_question_does_not_call_model(self):
        for text, fields in [
            ("先核对这笔记录，再查原因", dict(cross_id=ROAD, time="08:00")),
            ("核实这笔记录", {}),
            ("核实 1700035 的记录", ROUND),
            ("核对昨天的记录", dict(cross_id=ROAD)),
            (f"{ROAD} 查灯态", {"kind": "flow"}),
            (f"{ROAD} FLOW {OBS} 和 FLOW {'b' * 32} 是否参与批次 B1", {}),
        ]:
            with self.subTest(text=text):
                self.assertEqual(self.ask([], text, **fields)["data"]["status"], "clarify")
                self.assertFalse(self.requests or self.calls)
        self.ask([], "只查发送", **ROUND)
        self.assertEqual([s["tool"] for s in self.calls], [SEND])
        self.assertFalse(self.requests)

    def test_model_timeout_after_two_steps_preserves_successes(self):
        reply = self.ask([{"tool_name": SEND}, {"next": WHY}, TimeoutError()], **ROUND)
        self.assertEqual([s["tool"] for s in self.calls], [SEND, WHY])
        self.assertEqual(reply["data"]["status"], "located")
        self.assertEqual(list(reply["meta"]["evidence"]), [SEND, WHY])
        self.assertEqual(self.steps[-2]["status"], "timeout")
        self.assertEqual(reply["meta"]["summary_source"], "tool")

    def test_deadline_prevents_another_tool_even_if_model_returns_late(self):
        with patch("agents.ops_agent.monotonic", side_effect=[0, 1, 2, 3, 4, 5, 26]):
            reply = self.ask([{"tool_name": SEND}, {"next": WHY}], **ROUND)
        self.assertEqual([s["tool"] for s in self.calls], [SEND])
        self.assertEqual(reply["data"]["status"], "sent")
        self.assertEqual(self.steps[-1]["stop_reason"], "deadline")

    def test_unknown_wording_keeps_kind_and_reads_only_the_road_in_the_question(self):
        result = self.ask([{"tool_name": LATEST}], f"{ROAD} 那边 FLOW 最后何时进来的")
        self.assertEqual(self.calls[0]["arguments"], {"cross_id": ROAD, "kind": "flow"})
        self.assertEqual(result["data"]["report"]["kind"], "flow")
        self.assertEqual(len(self.requests), 1)

    def test_archive_day_and_numeric_batch_are_not_the_query_day_or_road(self):
        result = self.ask([], f"{ROAD} {DAY} 这条 2026-11-26_flow.txt#L1 是否计入批次 ID：1700125")
        self.assertEqual(result["data"]["status"], "unknown")
        self.assertEqual(self.calls[0]["arguments"], dict(
            cross_id=ROAD, date=DAY, batch_id="1700125", observation_id="2026-11-26_flow.txt#L1",
        ))
