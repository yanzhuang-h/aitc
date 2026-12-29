"""取证时刻沿用原始时区、业务截止点与独立脚本的调用约定。"""
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from textwrap import dedent
from unittest import TestCase


ROOT = Path(__file__).resolve().parents[1]


class EvidenceTimeTests(TestCase):
    def test_legacy_names_and_time_semantics(self):
        from agent import ops_time
        from agents import observation_contract, round_diagnosis
        from contracts import evidence_time as evidence
        from tools import check_online_learning as check

        self.assertIs(check._time, evidence.parse_time)
        self.assertIs(round_diagnosis._time, evidence.parse_time)
        self.assertIs(round_diagnosis._stamp, evidence.local_stamp)
        self.assertIs(round_diagnosis.BJ, evidence.BJ)
        self.assertIs(check._LOCAL_ZONE, evidence.BJ)
        self.assertIs(ops_time.BJ, evidence.BJ)
        self.assertIs(ops_time.observation_moment, evidence.observation_moment)
        self.assertIs(observation_contract._moment, evidence.observation_moment)
        self.assertEqual(round_diagnosis.SEND_EVIDENCE_NOTE, "平台接收和信号机执行未核实，请核对平台回执和信号机阶段回读。")

        self.assertEqual(check._time(0).isoformat(), "1970-01-01T00:00:00+00:00")
        self.assertEqual(evidence.local_stamp(0.5).isoformat(), "1970-01-01T08:00:00.500000+08:00")
        value = "2026-12-31T17:00:00+01:00"
        self.assertEqual(check._time(value).isoformat(), value)
        midnight = evidence.observation_moment("2027-01-01", "00:00")
        self.assertEqual(evidence.local_stamp(value), midnight)
        self.assertIs(check._time("2027-01-01T00:00").tzinfo, evidence.BJ)
        with self.assertRaises(ValueError):
            check._time("2026-02-29")
        for invalid in (None, "2026-02-29", float("inf"), 10**100):
            self.assertIsNone(evidence.local_stamp(invalid))

    def test_business_time_without_local_sources(self):
        probe = dedent("""
            import sys
            sys.path.insert(0, sys.argv[1])
            from contracts import evidence_time
            assert not {"agent", "agents", "app", "core", "datahub", "models", "runtime"} & sys.modules.keys()
            from agent.ops_agent import _business_time
            value = "2026-12-31T23:59:59.123456+08:00"
            assert _business_time(value).isoformat() == value
            for invalid in (0, "2026-12-31T23:59", "2026-12-31T23:59:59Z", "not-a-time"):
                assert _business_time(invalid) is None
            blocked = {"agents.round_diagnosis", "tools.check_online_learning", "app", "core", "datahub", "runtime"}
            assert not blocked & sys.modules.keys(), blocked & sys.modules.keys()
        """)
        result = subprocess.run([sys.executable, "-I", "-B", "-c", probe, str(ROOT)],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_online_check_script_from_another_directory(self):
        script = ROOT / "tools" / "check_online_learning.py"
        with TemporaryDirectory() as tmp:
            result = subprocess.run([sys.executable, "-I", "-B", str(script), "--start", "2027-01-01T00:00",
                                     "--end", "2027-01-01T00:10+08:00", "--help"],
                                    cwd=tmp, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("--export", result.stdout)
            self.assertEqual(list(Path(tmp).iterdir()), [])
