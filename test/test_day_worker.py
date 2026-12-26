"""按日回放按实际时钟逐批推进，测试只用隔离合成记录，不调用真实服务。"""
from datetime import datetime
import io
import json
from pathlib import Path
import random
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from app import paths
from app.config import RuntimeSettings
from datahub.result_warehouse import ResultWarehouse
from infra.logging import plan_fingerprint
from runtime.day_inputs import build_index
from runtime.replay import ReplayError, load_capture, main, run_worker
# 发布版 -m 包装器仅导出公开函数。内部断言和桩应始终指向真正的实现。
from importlib import import_module
implementation = import_module(run_worker.__module__)
_day_window, _dispatch_evidence = implementation._day_window, implementation._dispatch_evidence

DAY = '2026-12-24'
START = datetime.fromisoformat(DAY + 'T00:00:00+08:00').timestamp()


class DayWorkerTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        source = self.root / 'raw'
        source.mkdir()
        self.flow = source / f'{DAY}_flow.txt'
        self.flow.write_text(''.join(json.dumps({'AITC_SYS_TS': START + offset, 'ts': 7, 'order': n}) + '\n'
                                     for n, offset in enumerate([0, 4, 6, 6, 7.25, 8, 10])))
        (source / f'{DAY}_send.txt').write_text(json.dumps({'AITC_SYS_TS': START + 5, 'order': -1}))
        index = self.root / 'work/index.sqlite'
        metadata = build_index(source, DAY, index)
        self.options = dict(output=str(index.parent), day_index=str(index), day_sources=metadata['sources'],
                            start_at=START + 4, decision_times=[START + 6, START + 8],
                            batch_ids=['original-1', 'original-2'])
        self.enterContext(patch.object(paths, 'CONFIG_ROOT', self.root / 'config'))
        self.enterContext(patch.object(paths, 'SCHEDULE_DIR', self.root / 'config/time_schedule/schedule_json'))
        self.enterContext(patch.object(implementation, '_configuration_at_start', return_value=({'test': 'a' * 64}, [])))
        self.enterContext(patch.object(RuntimeSettings, 'from_environment', return_value=RuntimeSettings(llm_enabled=False)))
        self.enterContext(patch('runtime.application.create_application', side_effect=self.application))
        for target in ('socket.socket.connect', 'socket.socket.bind', 'socket.socket.sendall'):
            self.enterContext(patch(target, side_effect=AssertionError('unexpected transport')))
        self.addCleanup(time.tzset)
        self.addCleanup(random.setstate, random.getstate())

    def application(self, *, settings, logger):
        self.assertFalse(any((settings.persist_runtime_data, settings.enable_prediction_scheduler,
                              settings.enable_config_sync, settings.enable_experience_pool_scheduler,
                              settings.llm_enabled)))
        self.assertTrue(settings.runtime_output_dir.is_relative_to(self.root))
        self.received, self.observed, self.checks = [], [], []
        warehouse = ResultWarehouse()

        def ingest(payload):
            self.received.append((time.time(), payload['order'], payload['ts']))

        def run_once():
            self.observed.append((time.time(), len(self.received)))
            batch = f'replay-{len(self.observed)}'
            plan = dict(id='101', programID='0', phase=[])
            for road in ('101', '102'):
                published = road == '101'
                logger.info(json.dumps(dict(
                    event='aitc.decision', batch_id=batch, intersection_id=road,
                    candidate_signal_plan={'program_id': 2}, final_signal_plan={'program_id': 0} if published else None,
                    formatted_plan=plan if published else None, plan_sha256=plan_fingerprint(plan) if published else None,
                    status='published' if published else 'withheld', route=['controller'], safety_report=None,
                    fallback_reason=[] if published else ['flow_program_not_verified'],
                    publication_target='result_warehouse' if published else None,
                )))
            warehouse.replace([{'additional': {'tlLogic': plan}}], batch_id=batch)
            return warehouse.snapshot()

        def select(frame, batch):
            self.checks.append((time.time(), batch))
            return frame if batch == 'replay-1' else None

        writer = SimpleNamespace(write=None, write_experience=None)
        ingestor = SimpleNamespace(ingest_tcp=ingest, receiver=SimpleNamespace(writer=writer))
        sender = SimpleNamespace(select_frame=select, frame_allowed=None)
        pipeline = SimpleNamespace(run_once=run_once, lambdas=SimpleNamespace(intersection_list=['101', '102']),
                                   result_warehouse=warehouse, green_wave_shadow=None)
        return SimpleNamespace(decision_pipeline=pipeline, tcp_server=SimpleNamespace(ingestor=ingestor, result_sender=sender),
                               datahub=SimpleNamespace(cache=Mock(size=lambda kind: 0), detector_status={}), stop=Mock())

    def test_warmup_same_timestamp_and_permission_are_batch_scoped(self):
        report = run_worker(self.options, 'baseline')
        self.assertEqual(self.observed, [(START + 6, 3), (START + 8, 5)])
        self.assertEqual(self.received, [(START + offset, i, 7)
                                         for i, offset in enumerate([4, 6, 6, 7.25, 8], 1)])
        self.assertEqual(self.checks, [(START + 6, 'replay-1'), (START + 8, 'replay-2')])
        self.assertEqual((report['records_before_start'], report['ingested_records'],
                          report['records_after_last_round']), (1, 5, 1))
        self.assertEqual(report['registration']['missing_historical_schedules'], ['101', '102'])
        self.assertFalse(report['actual_send_attempted'])
        first, second = self.read_batches('baseline')
        self.assertEqual((first['historical_batch_id'], first['replay_batch_id']), ('original-1', 'replay-1'))
        self.assertEqual(first['roads']['101']['candidate_signal_plan']['program_id'], 2)
        self.assertEqual(first['roads']['101']['send_plan_sha256'], first['roads']['101']['plan_sha256'])
        self.assertEqual(first['roads']['102']['fallback_reason'], ['flow_program_not_verified'])
        self.assertFalse(first['roads']['102']['send_allowed'])
        self.assertEqual(second['roads']['101']['send_reason'], 'period_dispatch_rejected')
        self.assertFalse(second['roads']['101']['send_allowed'])

    def read_batches(self, mode):
        return [json.loads(line) for line in (self.root / 'work' / mode / 'batch_evidence.jsonl').read_text().splitlines()]

    def test_focus_does_not_drop_other_intersections_or_invent_history(self):
        report = run_worker(dict(self.options, road='102', batch_ids=[None, None]), 'v2')
        self.assertEqual(len(self.checks), 2)
        for item in self.read_batches('v2'):
            self.assertEqual(list(item['roads']), ['102'])
            self.assertIsNone(item['historical_batch_id'])
        self.assertEqual(report['rounds'][0]['result_count'], 1)
        self.assertEqual(report['rounds'][0]['withheld_count'], 1)
        with self.assertRaises(ReplayError):
            run_worker(dict(self.options, road='999'), 'missing')

    def test_guard_replacement_and_rejection_use_selected_payload(self):
        frame = {'additional': {'tlLogic': {'id': '1', 'programID': '0'}}}
        replacement = {'additional': {'tlLogic': {'id': '1', 'programID': '1'}}}
        sender = SimpleNamespace(select_frame=lambda *args: replacement,
                                 frame_allowed=lambda selected, batch: selected is replacement)
        checked = _dispatch_evidence(sender, frame, 'batch')
        self.assertEqual(checked['send_reason'], 'phase_service_expired_baseline')
        self.assertEqual(checked['send_plan_sha256'], plan_fingerprint(replacement['additional']['tlLogic']))
        sender.frame_allowed = lambda *args: False
        self.assertFalse(_dispatch_evidence(sender, frame, 'batch')['send_allowed'])

    def test_legacy_worker_rejects_day_index_and_missing_daily_configuration(self):
        with patch.object(paths, 'CONFIG_ROOT', None), self.assertRaises(ReplayError):
            run_worker(self.options, 'baseline')
        with patch('sys.argv', ['runtime.replay', '--worker', 'baseline']), \
                patch('sys.stdin', io.StringIO(json.dumps(self.options))), patch('sys.stderr', io.StringIO()) as errors:
            self.assertEqual(main(), 1)
            self.assertIn('dedicated daily replay', errors.getvalue())
        self.assertFalse((self.root / 'work/baseline').exists())

    def test_invalid_timeline_is_rejected_and_legacy_capture_limit_is_preserved(self):
        for change in [dict(batch_ids=[]), dict(start_at=START + 7),
                       dict(decision_times=[START + 6, START + 5]), dict(decision_times=[START, float('nan')])]:
            with self.assertRaises(ReplayError):
                _day_window(dict(self.options, **change))
        self.flow.write_text('[{"ts":1},{"ts":2},{"ts":false}]\n')
        records, metadata = load_capture(self.flow, 'tcp', limit=2)
        self.assertEqual(len(records), 2)
        self.assertTrue(metadata['truncated'])
        self.flow.write_text('[{"ts":1},{"ts":2}]\n')
        self.assertFalse(load_capture(self.flow, 'tcp', limit=2)[1]['truncated'])
