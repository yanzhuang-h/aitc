"""验证受控报告的 HTTP 浏览与重投影，不重跑任何评测题。"""
from hashlib import sha256
from http.client import HTTPConnection
import json
import os
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from agents.ops_monitor import OpsMonitor
from tools.ops_memory_local import local_server


class ReportTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.root = root / "reports"
        self.root.mkdir()
        archive = root / "archive"
        archive.mkdir()
        self.token = token_hex(32)
        self.enterContext(patch.dict(os.environ, AITC_OPS_LOCAL_TOKEN=self.token, AITC_OPS_EVAL_DIR=str(self.root)))
        self.server = self.enterContext(local_server(archive=archive, db=root/"local.db", ttl_seconds=600, port=0))
        self.scope = self.server._session_scope.legacy_owner
        self.add("first", "report")
        self.add("second", "report")
        self.add("ci", "ci")
        self.history("first", False)
        self.history("second", True)

    def add(self, key, kind, scope=None):
        (self.root/key).mkdir()
        index = self.root/"index.json"
        data = json.loads(index.read_bytes()) if index.exists() else {"runs": []}
        data["runs"].append(dict(key=key, format=kind, owner=sha256((scope or self.scope).encode()).hexdigest(),
                                 origin="historical" if kind == "report" else "simulation"))
        index.write_text(json.dumps(data))

    def get(self, params="", status=200, token=True):
        c = HTTPConnection(*self.server.address, timeout=5)
        try:
            c.request("GET", "/api/agent/observability"+params,
                      headers={"Authorization": "Bearer "+self.token} if token else {})
            res = c.getresponse()
            body = res.read().decode()
            self.assertEqual(res.status, status, body[:150])
            self.assertIn("no-store", res.headers["Cache-Control"])
            for forbidden in (self.token, self.scope, "private-canary", "/tmp/", "api_key", "chat-secret"):
                self.assertNotIn(forbidden, body)
            return json.loads(body)
        finally:
            c.close()

    def history(self, key, ok):
        d = self.root/key
        cid = "investigation-030"
        digest = "1"*64
        rid = "20261222T133019Z-"+key[0]*10 if not ok else "20261222T133714Z-"+"b"*10
        meta = dict(schema=1, mode="real", run_id=rid, cases=1, code="3"*40, dataset=dict(sha256=digest),
                    grading=dict(sha256=digest, investigation=digest), audit=dict(sha256=("4" if ok else "5")*64,
                    passed=int(ok), total=1), original_sha256={"beta": digest}, outcomes={cid: ok})
        (d/"report.json").write_text(json.dumps(meta))
        def turn(tool, ref, stamp, start, answer):
            args = dict(cross_id="1927062")
            if stamp:
                args.update(date="2026-09-17", time="10:00")
            return dict(trace_ids=[str(start)*32, str(start+1)*32], plan=[[tool, args]],
                        calls=[dict(name="tool", tool=tool, status="ok", arguments=dict(args, api_key="private-canary"),
                                    result_status="sent", sources={"/tmp/private-canary/2026-09-17_send.txt": {}})],
                        model_stages=[dict(name="model.select", status="ok", invoked=True, network_attempted=True,
                                           usage={"total_tokens": 11}, reference=ref, raw="chat-secret")],
                        summary=answer)
        first = turn("query_latest_report", "new", True, 1, "日志记录时间 2026-09-17T09:59:52+08:00")
        answer = ("2026-09-17_send.txt#L1 2026-09-17T09:30:13+08:00，方案 6，各阶段 [48, 27] 秒。" if ok else
                  "2026-09-17_send.txt#L3 2026-09-17T10:00:01+08:00，方案 8，各阶段 [62] 秒。")
        last = turn("query_latest_send", "cutoff" if ok else "road", ok, 3, "private-canary "+answer)
        row = dict(id=cid, run_id=rid, suite="beta", mode="real", scores={"passed": ok}, model_calls=2,
                   turn_checks=[{"arguments": True}, {"arguments": ok}], tokens=22,
                   trace_ids=first["trace_ids"]+last["trace_ids"], calls=first["calls"]+last["calls"],
                   summary=last["summary"], models=first["model_stages"]+last["model_stages"])
        (d/"cases.jsonl").write_text(json.dumps(row))
        (d/"raw").mkdir()
        (d/"raw/beta.json").write_text(json.dumps(dict(version=meta["code"], sha256=digest,
                                                      cases={cid: dict(last, setup=first)})))

    def test_historical_pair_separates_model_binding_tool_and_answer(self):
        data = self.get("?run=second&against=first&case=investigation-030")
        diff = data["comparison"]
        self.assertEqual(diff["fixed"], ["investigation-030"])
        self.assertFalse(diff["audit_comparable"])
        self.assertFalse(diff["performance_comparable"])
        for side, ref, program in (("baseline", "road", 8), ("current", "cutoff", 6)):
            turn = data[side]["detail"]["turns"][1]
            plan, confirm = turn["requests"]
            self.assertEqual((plan["kind"], confirm["kind"]), ("plan", "confirm"))
            self.assertEqual(plan["steps"][0]["reference"], ref)
            tool = confirm["steps"][0]
            self.assertIsNone(tool["step_id"])
            self.assertEqual(tool["arguments"], turn["plan"][0]["arguments"])
            self.assertEqual(tool["arguments"].get("time"), "10:00" if ref == "cutoff" else None)
            self.assertEqual(turn["answer"]["program"], program)
            self.assertFalse(tool["result_facts"])  # 旧回答不能反填为工具证据
            self.assertEqual(data[side]["metrics"]["tokens"]["total_tokens"], 22)
        self.assertEqual(self.get("?run=first&against=second")["comparison"]["new_failures"], ["investigation-030"])

    def test_revocation_wrong_scope_and_parameter_injection(self):
        self.add("private", "ci", "other")
        self.assertNotIn("private", [r["key"] for r in self.get()["runs"]])
        self.get("?run=private", 404)
        self.get("?run=first&against=private", 404)
        self.get("?run=first", 401, False)
        for q in ("?run=../first", "?run=%2Fetc%2Fpasswd", "?run=first&run=second", "?file=x",
                  "?run=second&owner=other", "?run=first&case=..", "?run=first&against=..%2fsecond"):
            self.get(q, 400)
        (self.root/"index.json").write_text('{"runs":[]}')
        self.get("?run=first", 404)

    def test_missing_unowned_and_unsafe_files_are_not_followed(self):
        self.assertFalse(OpsMonitor(self.root).snapshot("other")["evaluations"])
        (self.root/"first/cases.jsonl").unlink()
        (self.root/"first/cases.jsonl").symlink_to(self.root/"second/cases.jsonl")
        self.get("?run=first", 404)
        (self.root/"ci/ops-ci.json").hardlink_to(self.root/"second/report.json")
        self.get("?run=ci", 404)
        (self.root/"index.json").write_text('{"runs":[{"key":"second","origin":"historical","format":"report"}]}')
        self.assertEqual(self.get()["runs"], [])
        self.get("?run=second", 404)

    def test_ci_errors_and_old_missing_identifiers(self):
        p = self.root/"ci/ops-ci.json"
        r = dict(schema="ops-ci-v1", mode="offline", status="not_run", completed=0)
        p.write_text(json.dumps(r))
        self.assertFalse(self.get("?run=ci")["current"]["metrics"]["accepted"])
        r.update(status="interrupted", completed=4, total=92, stage="execute", error_type="RuntimeError",
                 error="private-canary")
        p.write_text(json.dumps(r))
        reply = self.get("?run=ci")["current"]
        self.assertEqual(reply["metrics"]["coverage"]["missing"], 88)
        self.assertEqual(reply["error_type"], "RuntimeError")
        r.update(status="assertion_failed", completed=1, total=1, cases=[
            dict(id="tool-001", suite="base", mode="deterministic", scores={"passed": False},
                 turns=[dict(requests=[dict(steps=[dict(stage="tool", tool="query_round_send",
                    status="ok", evidence=["private-canary"], raw="private-canary")])])])])
        p.write_text(json.dumps(r))
        result = self.get("?run=ci&case=tool-001")["current"]
        self.assertFalse(result["metrics"]["accepted"])
        step = result["detail"]["turns"][0]["requests"][0]["steps"][0]
        self.assertIsNone(step["step_id"])
        self.assertEqual(step["id_status"]["tool_call_id"], "not_collected")
        r["status"] = "passed"
        p.write_text(json.dumps(r))
        self.get("?run=ci", 404)

    def test_historical_model_disagreement_cannot_change_reference(self):
        raw = self.root/"second/raw/beta.json"
        d = json.loads(raw.read_bytes())
        d["cases"]["investigation-030"]["model_stages"][0]["reference"] = "road"
        raw.write_text(json.dumps(d))
        self.get("?run=second", 404)

    def test_failed_independent_audit_preserves_score_but_blocks_acceptance(self):
        path = self.root/"second/report.json"
        d = json.loads(path.read_bytes())
        d["audit"]["passed"] = 0
        path.write_text(json.dumps(d))
        report = self.get("?run=second&against=first")
        self.assertFalse(report["current"]["metrics"]["accepted"])
        self.assertEqual(report["comparison"]["fixed"], ["investigation-030"])

    def test_report_without_raw_keeps_unlinked_ids_and_rejects_cross_run(self):
        (self.root/"second/raw/beta.json").unlink()
        case = self.get("?run=second&case=investigation-030")["current"]["detail"]
        self.assertTrue(case["incomplete_turns"])
        self.assertEqual(len(case["turns"][0]["unlinked_trace_ids"]), 4)
        p = self.root/"second/cases.jsonl"
        row = json.loads(p.read_bytes())
        p.write_text(json.dumps(dict(row,run_id="another")))
        self.get("?run=second", 404)
