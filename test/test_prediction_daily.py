"""预测读取、产物发布及调度隔离的回归。所有子进程仅访问临时数据。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from weakref import ref
from unittest.mock import Mock, patch

import Flow_predict
import Queue_predict
from datahub.prediction_repository import FilePredictionRepository
from datahub.prediction_windows import generate_target_windows, is_workday
from runtime import prediction_scheduler as scheduler


class DailyPredictionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.repo = FilePredictionRepository(self.root)
        self.now = datetime(2026, 12, 30, 3)
        self.roads = ["1700035", "empty"]

    def _history(self, kind, day, i):
        category = kind + "_pre"
        path, legacy = self.repo._history_paths(category, day)
        path.parent.mkdir(exist_ok=True)
        key = self.roads[0]

        def sample(time, v):
            data = (dict(flow_dur1=[v, -v, 0, 1], flow_dur2=[9] if v == 1 else [v] * 4)
                    if kind == "flow" else dict(L=list(range(v, v + 7)), R=[9]))
            return {"time": f"{day:%Y-%m-%d}-{time}", kind + "_data": {key: data, "unknown": data}}

        rows = [json.dumps(sample("04:59", 999)), repr(sample("05:09", i)),
                "not-json", "null", "{}", '{"time":"oops"}',
                json.dumps(sample("05:00", 1)), json.dumps(sample("05:00", 1)),
                json.dumps(sample("05:10", 19)), json.dumps(sample("23:59", 29))]
        if i == 1:
            legacy.write_text(json.dumps(sample("05:00", 999)), encoding="utf-8")
        if i == 2:
            path = legacy
        path.write_text("\n".join(rows) + "\n", encoding="utf-8")

    def _compare(self, kind, now):
        workday = is_workday(now)
        count = 10 if workday else 3
        target = now.replace(hour=5)
        days = generate_target_windows(f"{target:%Y-%m-%d-%H:%M}", count, workday)
        # 末日缺档，不能改用更早日期或异型日。
        for i, (day, _) in enumerate(days[:-1], 1):
            self._history(kind, day, i)
        self._history(kind, days[-1][0] - timedelta(days=1), 999)
        times = [f"{target + timedelta(minutes=10 * i):%Y-%m-%d-%H:%M}" for i in range(114)]
        job = Flow_predict.daily_prediction_job if kind == "flow" else Queue_predict.daily_queue_prediction
        with patch.object(self.repo, "iter_history_day", wraps=self.repo.iter_history_day) as scan:
            job(self.repo, now, intersection_ids=self.roads)
        self.assertEqual([call.args[1] for call in scan.call_args_list], [day for day, _ in days])
        actual = json.loads(self.repo.daily_path(kind, now).read_text(encoding="utf-8"))
        self.assertEqual(list(actual), times)
        for key, result in actual.items():
            self.assertEqual(list(result), self.roads)
            rows = self.repo.read_history(kind + "_pre", generate_target_windows(key, count, workday))
            for road in self.roads:
                samples = [r[kind + "_data"][road] for r in rows if road in r[kind + "_data"]]
                if kind == "flow":
                    expected = {}
                    for k in (1, 2):
                        values = [s[f"flow_dur{k}"] for s in samples]
                        columns = zip(*(v if len(v) == 4 else [0] * 4 for v in values))
                        expected[f"avg_dur{k}"] = [round(sum(c) / len(c), 2) for c in columns] or [0.] * 4
                else:
                    expected = {d: [0.] * len(samples) for d in "LRUD"}
                    expected["L"] = [round(sum(r["L"]) / 7, 2) for r in samples]
                self.assertEqual(result[road], expected, key)
        final = actual[times[-1]][self.roads[0]]
        self.assertEqual(final["avg_dur1"][0] if kind == "flow" else final["L"][0],
                         29 if kind == "flow" else 32)

    def test_workday_flow_windows(self):
        self.assertTrue(is_workday(self.now))
        self._compare("flow", self.now)

    def test_weekend_queue_windows(self):
        saturday = datetime(2027, 1, 2, 3)
        self.assertFalse(is_workday(saturday))
        self._compare("queue", saturday)

    def test_streaming_releases_completed_records(self):
        class Row(dict):
            pass

        # 即使记录都落入同一窗也不能持有整窗或整天的原件。
        live = []
        peak = 0

        def source(kind, day):
            nonlocal peak
            for _ in range(100):
                record = Row(flow_data={self.roads[0]: {"flow_dur1": [3, 7, 4, 2]}})
                live[:] = [item for item in live if item() is not None]
                live.append(ref(record))
                peak = max(peak, len(live))
                yield day, record

        with patch.object(self.repo, "iter_history_day", source):
            Flow_predict.daily_prediction_job(self.repo, self.now, intersection_ids=self.roads)
        self.assertLessEqual(peak, 3)
        result = self.repo.get_current_prediction("flow", self.now.replace(hour=5))
        self.assertEqual(result[self.roads[0]]["avg_dur1"], [3., 7., 4., 2.])

    def test_custom_history_and_replacement_permissions(self):
        class History(FilePredictionRepository):
            def read_history(self, category, windows):
                return [{"flow_data": {"1700035": {"flow_dur1": [1, 2, 3, 4]}}}]

        old = self.repo.save_daily_predictions("flow", self.now, {})
        old.chmod(0o640)
        Flow_predict.daily_prediction_job(History(self.root), self.now, intersection_ids=self.roads)
        self.assertEqual(old.stat().st_mode & 0o777, 0o640)
        result = self.repo.get_current_prediction("flow", self.now.replace(hour=5))
        self.assertEqual(result[self.roads[0]]["avg_dur1"], [1., 2., 3., 4.])

    def test_partial_result_is_never_visible(self):
        path = self.repo.save_daily_predictions("flow", self.now, {"old": {}})
        before = path.read_bytes()

        def interrupted(data, handle, **_):
            handle.write("{")
            handle.flush()
            self.assertEqual(path.read_bytes(), before)
            raise OSError("simulated write error")

        with patch.object(json, "dump", side_effect=interrupted), self.assertRaises(OSError):
            self.repo.save_daily_predictions("flow", self.now, {"new": {}})
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(list(path.parent.iterdir()), [path])

    def _start(self, timeout=30):
        clock = patch.object(scheduler, "datetime")
        clock.start().now.return_value = self.now
        self.addCleanup(clock.stop)
        roads = patch.object(Flow_predict.Lambdas, "intersection_list", self.roads)
        roads.start()
        self.addCleanup(roads.stop)
        queue = patch.object(Queue_predict, "INTERSECTION_IDS", self.roads)
        queue.start()
        self.addCleanup(queue.stop)
        engine = scheduler.PredictionScheduler(
            hour=3, minute=0, scheduler_factory=Mock, repository=self.repo, timeout=timeout,
        )
        self.addCleanup(engine.stop)
        engine.start()
        jobs = engine._scheduler.add_job.call_args_list
        self.assertEqual([(j.kwargs["id"], j.kwargs["max_instances"]) for j in jobs],
                         [("flow_prediction", 1), ("queue_prediction", 1)])
        return engine, jobs[0].args[0], jobs[1].args[0]

    def test_file_worker_preserves_input_snapshot_and_prior_result_on_error(self):
        engine, flow, queue = self._start()
        day = self.now - timedelta(days=1)
        for kind in ("flow", "queue"):
            self._history(kind, day, 1)
        flow()
        queue()
        self.assertIsNone(engine._worker)
        out = self.repo.daily_path("flow", self.now)
        out.chmod(0o640)
        flow()
        self.assertEqual(out.stat().st_mode & 0o777, 0o640)
        before = out.read_bytes()
        values = json.loads(before)["2026-12-30-05:00"]
        self.assertEqual(list(values), self.roads)
        self.assertEqual(values[self.roads[0]]["avg_dur2"], [0.] * 4)
        result = self.repo.get_current_prediction("queue", self.now.replace(hour=5))
        self.assertEqual(result[self.roads[0]]["L"], [4., 4., 4.])
        self.repo._history_paths("flow_pre", day)[0].write_bytes(b"\xff")
        with self.assertRaises(ChildProcessError):
            flow()
        self.assertEqual(out.read_bytes(), before)
        self.assertEqual(list(out.parent.iterdir()), [out])

    @staticmethod
    def _slow():
        return subprocess.Popen([sys.executable, "-I", "-B", "-c", "import time; time.sleep(30)"],
                                stdin=subprocess.PIPE)

    def test_timeout_reaps_child_and_retains_output(self):
        engine, flow, _ = self._start(timeout=0.1)
        out = self.repo.save_daily_predictions("flow", self.now, {"old": {}})
        child = self._slow()
        with patch.object(scheduler, "_launch", return_value=child) as launch:
            with self.assertRaises(subprocess.TimeoutExpired):
                flow()
            self.assertEqual(launch.call_count, 1)
        self.assertIsNotNone(child.returncode)
        self.assertIsNone(engine._worker)
        self.assertEqual(json.loads(out.read_bytes()), {"old": {}})
        self.assertEqual(list(out.parent.iterdir()), [out])

    def test_stop_reaps_active_job_and_cancels_serial_waiter(self):
        engine, flow, queue = self._start()
        started = threading.Event()
        children = []

        def launch():
            child = self._slow()
            children.append(child)
            started.set()
            return child

        with patch.object(scheduler, "_launch", side_effect=launch), ThreadPoolExecutor(2) as executor:
            running = executor.submit(flow)
            self.assertTrue(started.wait(5))
            queued = executor.submit(queue)
            self.assertTrue(engine._slot.locked())
            engine.stop()
            engine.start()
            running.result(timeout=5)
            queued.result(timeout=5)
            queue()  # 重启前捕获的调用不能补跑
        self.assertEqual(len(children), 1)
        self.assertIsNotNone(children[0].returncode)
        self.assertIsNone(engine._worker)
        self.assertFalse(list(self.root.rglob("*.json")))
