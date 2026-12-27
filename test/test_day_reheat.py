"""隔离合成日包，按单个批号查询也需跨越真实的失权区间。"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from app import config_store, paths
from runtime.day_inputs import ReplayRecord
from runtime.day_reheat import WarmupFilter
from test import day_fixture, test_replay_day
from test.test_daily_sources import _event, _snapshot
from tools import daily_sources, replay_day


ROAD = day_fixture.ROAD
OTHER = "1700035"


def _publication(revision, revoked):
    return dict(schema=1, accepted_ns=1, publication=dict(
        revision=revision, controls=[ROAD, OTHER], revoked=revoked,
    ))


class ReheatReplayTests(TestCase):
    setUp = test_replay_day.ReplayDay.setUp
    execute = test_replay_day.ReplayDay.execute

    def test_single_selected_batch_after_regrant_keeps_neighbour_and_only_new_flow(self):
        original = day_fixture._batches
        expected = {}

        def batches(streams, midnight, logs, day, run, switch):
            original(streams, midnight, logs, day, run, switch)
            shared = logs.parent
            versions = shared / daily_sources.CONFIG
            identity = run["config_id"]
            old = versions / identity
            files = {name: json.loads((old / "files" / name).read_bytes())
                     for name in json.loads((old / "manifest.json").read_bytes())}
            begin = midnight + 8 * 3600
            # 08:00 撤销，08:04 恢复。50 秒周期下第一轮激活是 08:04:10。
            ids = []
            for offset, revoked in ((0, [ROAD]), (240, [])):
                files[config_store.PUBLICATION] = _publication(len(ids) + 1, revoked)
                version = _snapshot(shared, daily_sources.CONFIG, files)
                _event(shared, daily_sources.CONFIG, at_ns=(begin + offset) * 10**9,
                       id=version, previous=ids[-1] if ids else identity, deleted=[])
                ids.append(version)
            server = streams["server"]
            server.flush()
            lines = Path(server.name).read_text().splitlines(keepends=True)
            server.seek(0)
            for line in lines:
                if "aitc.config_batch " in line and line[11:19] >= "08:00:00":
                    line = line.replace(identity, ids[int(line[11:19] >= "08:04:00")])
                # 首次刷新后即使决策缺失，激活时刻仍有唯一可核实的配置绑定。
                if line[11:19] == "08:04:10" and '"aitc.decision"' in line:
                    continue
                server.write(line)
            server.truncate()

            flow = streams["flow"]
            flow.flush()
            rows = [json.loads(line) for line in Path(flow.name).read_bytes().splitlines()]
            fresh = [row for row in rows if begin + 250 < row["AITC_SYS_TS"] <= begin + 300]
            self.assertTrue(fresh)
            # 同批在其他口补入一条撤销期间的有效车流。输入文件第一、末条时刻不变。
            camera, direction = next(iter(files["lib/cross_info.json"][OTHER]["jtll_ddbh"].items()))
            lane, movement = next(iter(files["lib/cross_info.json"][OTHER]["LaneNo"][direction].items()))
            rows.append(dict(AITC_SYS_TS=begin + 120, ts=(begin + 120) * 1000, jtll_ddbh=camera,
                             ycsb_cdbh=int(lane), ycsb_xsfx=movement))
            flow.seek(0)
            for row in sorted(rows, key=lambda rec: rec["AITC_SYS_TS"]):
                day_fixture._line(flow, row)
            flow.truncate()
            expected.update(activation=begin + 250, count=len(fresh) + 1, batch=f"batch{begin + 300}")

        with patch.object(day_fixture, "_batches", side_effect=batches):
            day_fixture.make_day(self.base, self.day)
        report = self.execute("selected", "--batch", expected["batch"], "--road", ROAD,
                              "--start", "08:05", "--end", "08:05:01", expected=2)
        self.assertTrue(any("切换同秒" in note for note in report["gaps"]))
        self.assertEqual(len(report["segments"]), 1)
        warmup = report["segments"][0]["warmup_filter"]
        self.assertEqual(warmup["reset_at"], {ROAD: expected["activation"]})
        self.assertEqual(warmup["controller_reset_at"], warmup["reset_at"])
        self.assertEqual({(r["road"], r["kind"]) for r in warmup["exclusions"]},
                         {(ROAD, "flow"), (ROAD, "extend")})
        summary = json.loads((self.path / "selected/0001/replay/summary.json").read_bytes())
        self.assertEqual(summary["rounds"][0]["window_counts"]["flow"], expected["count"])
        self.assertEqual(summary["ingested_records"] + warmup["excluded"] + summary["records_before_start"]
                         + summary["records_after_last_round"], report["inputs"]["loaded_records"])
        self.assertFalse(report["actual_send_attempted"])


class WarmupFilterTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        roads = frozenset((ROAD, OTHER))
        registry = SimpleNamespace(active_platform_ids=roads, aliases={}, detector_routes={
            1: (ROAD, "L"), 2: (OTHER, "R")})
        self.app = SimpleNamespace(decision_pipeline=SimpleNamespace(
            admission=SimpleNamespace(base=registry), lambdas=SimpleNamespace(road_registry=registry)))

    def guard(self, snapshots, activations):
        timeline = []
        for i, files in enumerate(snapshots):
            if files is not None:
                files = {"lib/cross_info.json": {ROAD: {}, OTHER: {}}, **files}
                identity = _snapshot(self.root, daily_sources.CONFIG, files)
            else:
                identity = None
            timeline.append(dict(boot_id="demo", at_ns=i * 100_000_000_000, config_id=identity))
        group = dict(boot_id="demo", decision_times=[300])
        versions = replay_day._warmup_versions(timeline, activations, group)
        active = self.root / daily_sources.CONFIG / timeline[-1]["config_id"] / "files"
        with patch.object(paths, "CONFIG_ROOT", active):
            return WarmupFilter(self.app, versions, 300)

    def test_between_batches_and_both_identifiers(self):
        guard = self.guard([{}, {config_store.PUBLICATION: _publication(1, [ROAD])},
                            {config_store.PUBLICATION: _publication(2, [])}], {0: 0, 2: 210})
        for payload in (dict(jtll_ddbh="1", ycsb_xsfx="1A", Cross_id=OTHER),
                        dict(jtll_ddbh=1, car_nums=3), dict(jtll_ddbh=1, distance=2, ts=220),
                        dict(CrossId=ROAD, curStageRemainLen=17), dict(CrossId=int(ROAD), curStageLen=24)):
            with self.subTest(kind=sorted(payload)):
                for receipt in (50, 170, 201, 210):
                    self.assertFalse(guard.accept(ReplayRecord(receipt, "tcp", payload, "received_at")))
                self.assertTrue(guard.accept(ReplayRecord(211, "tcp", payload, "received_at")))
        self.assertTrue(guard.accept(ReplayRecord(45, "tcp", dict(jtll_ddbh=2, car_nums=3), "received_at")))
        self.assertTrue(guard.accept(ReplayRecord(45, "tcp", dict(CrossId=OTHER, curStageLen=1), "received_at")))
        self.assertFalse(guard.accept(ReplayRecord(211, "tcp", dict(jtll_ddbh=1, car_nums=3), "inferred:ts")))
        self.assertTrue(guard.summary()["gaps"])

    def test_layout_only_and_unknown_version(self):
        guard = self.guard([{}, {"lib/cross_info.json": {ROAD: {"LaneNo": {"L": {}}}, OTHER: {}}}],
                           {0: 0, 1: 100})
        self.assertEqual(guard.cutoffs, {ROAD: 100})
        self.assertEqual(guard.controllers, {})
        self.assertFalse(guard.summary()["gaps"])
        unknown = self.guard([{}, None, {}], {0: 0, 2: 200})
        self.assertTrue(unknown.summary()["gaps"])
        self.assertFalse(unknown.accept(ReplayRecord(50, "tcp", dict(jtll_ddbh=1, car_nums=3), "received_at")))
        self.assertTrue(unknown.accept(ReplayRecord(201, "tcp", dict(jtll_ddbh=1, car_nums=3), "received_at")))

    def test_same_timestamp_revoke_and_detector_collision(self):
        points = [dict(at_ns=i * 10**9, boot_id="b", config_id="a") for i in (0, 50)]
        events = [dict(at_ns=50 * 10**9, config_id=cfg) for cfg in ("revoked", "a")]
        data = replay_day._warmup_versions(points, {0: 1, 1: 70},
                                           dict(boot_id="b", decision_times=[100]), events)
        self.assertEqual([v["config_id"] for v in data], ["a", "revoked", "a"])
        self.assertEqual(data[-1]["activated"], 70)

        def inputs(second):
            return {"lib/cross_info.json": {ROAD: {"jtll_ddbh": {"1": "L"}},
                                            OTHER: {"jtll_ddbh": {second: "R"}}}}

        guard = self.guard([inputs("2"), inputs("1"), inputs("2")], {0: 1, 1: 110, 2: 210})
        self.assertEqual(guard.cutoffs, {ROAD: 210, OTHER: 210})
        self.assertEqual(guard.controllers, {})

    def test_revision_only_is_not_a_cache_epoch_and_dynamic_scope_is_per_road(self):
        first = _publication(1, [])
        renew = _publication(2, [])
        enable = _publication(3, [])
        enable["publication"]["dynamic_ids"] = [ROAD]
        start = {config_store.PUBLICATION: first}
        same = {config_store.PUBLICATION: renew}
        self.assertFalse(self.guard([start, same], {0: 0, 1: 120}).cutoffs)
        changed = self.guard([start, same, {config_store.PUBLICATION: enable}], {0: 0, 1: 120, 2: 230})
        self.assertEqual(changed.cutoffs, {ROAD: 230})
        first["publication"]["expires_at"] = 90
        expired = self.guard([start, same], {0: 0, 1: 110})
        self.assertEqual(expired.controllers, {ROAD: 110, OTHER: 110})
