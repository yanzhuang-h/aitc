"""使用已有采集文件隔离回放固定配时。

Usage: python -m runtime.replay --tcp PATH --http PATH --output logs_data/replay/run
"""

from collections import Counter
from contextlib import ExitStack, redirect_stdout
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from itertools import zip_longest
import hashlib
import io
import json
import logging
import math
import os
from pathlib import Path
import random
import subprocess
import sys
import time
from unittest.mock import patch
from zoneinfo import ZoneInfo

from app import paths
from safety.coverage import PublishedBounds
from runtime.day_inputs import ReplayRecord, timestamp as _timestamp


class ReplayError(ValueError):
    """可直接给操作员显示的采集位置/调用预算错误，不包含原始报文或凭证。"""


def load_capture(path, source, *, limit=10000, skip_invalid=False):
    """仅解析 JSON，不执行采集字符串；原 payload 不重写、不平移时间。"""
    from runtime.day_inputs import parse_row

    path = Path(path)
    records, errors = [], []
    truncated, invalid = False, 0
    with path.open(encoding='utf-8') as file:
        for number, line in enumerate(file, 1):
            if not line.strip():
                continue
            if len(records) >= limit:
                truncated = True
                break
            try:
                remaining = limit - len(records)
                pending = parse_row(line, source, limit=remaining)
                # 仅命中数组上限时核对是否还有条目，截断范围外的记录不参与校验。
                if len(pending) == remaining and line.lstrip().startswith('['):
                    truncated = len(json.loads(line)) > remaining
                records.extend(pending)
            except (ValueError, TypeError, OverflowError):
                invalid += 1
                if len(errors) < 20:
                    errors.append(number)
                if not skip_invalid:
                    raise ReplayError(f'Invalid capture record at {path}:{number}') from None
    with path.open('rb') as file:
        digest = hashlib.file_digest(file, 'sha256').hexdigest()
    gaps = []
    for record in records:
        key = next((key for key in ('ts', 'start_time', 'createTime', 'time') if key in record.payload), None)
        if key is not None:
            try:
                gaps.append(record.received_at - _timestamp(record.payload[key]))
            except (ValueError, TypeError, OverflowError):
                pass  # 接收时间有效的记录仍按原协议处理，不能替它修补传感器时间。
    return records, {'path': str(path.resolve()), 'sha256': digest, 'loaded_records': len(records),
                     'limit_per_file': limit, 'truncated': truncated, 'invalid_lines': invalid,
                     'invalid_line_numbers_first_20': errors,
                     'received_minus_sensor_seconds_min': min(gaps) if gaps else None,
                     'received_minus_sensor_seconds_max': max(gaps) if gaps else None,
                     'sensor_receive_gap_over_600s_records': sum(abs(gap) > 600 for gap in gaps),
                     'timestamp_bases': dict(Counter(record.timestamp_basis for record in records))}


def summarize_model_attempts(traces, prices=None):
    attempts, reasons = [], Counter()
    for trace in traces:
        attempts.extend(trace.get('model_attempts', []))
        if trace.get('model_reason'):
            reasons[trace['model_reason']] += 1
    latencies = sorted(attempt['latency_ms'] for attempt in attempts)
    statuses = Counter(attempt['status'] for attempt in attempts)
    usage = Counter()
    for attempt in attempts:
        usage.update(attempt.get('usage', {}))
    complete = bool(attempts) and all(
        all(key in attempt.get('usage', {}) for key in
            ('prompt_tokens', 'completion_tokens', 'prompt_cache_hit_tokens', 'prompt_cache_miss_tokens'))
        and attempt['usage']['prompt_tokens'] == attempt['usage']['prompt_cache_hit_tokens'] + attempt['usage']['prompt_cache_miss_tokens']
        for attempt in attempts
    )
    cost = None
    if complete and prices:
        # 写成局部变量而不是内联字面量：Cython 3 会常量折叠这个列表，
        # 生成引用未定义 __pyx_cur_scope 的 C 代码，导致 .so 编译失败。
        priced_tokens = [('prompt_cache_hit_tokens', 'cache_hit'),
                         ('prompt_cache_miss_tokens', 'cache_miss'),
                         ('completion_tokens', 'output')]
        cost = str(sum(Decimal(usage.get(token, 0)) * Decimal(prices[price]) / Decimal(1_000_000)
                       for token, price in priced_tokens))
    return {'attempts': len(attempts), 'statuses': dict(statuses),
            'valid_action_rate': statuses['valid_action'] / len(attempts) if attempts else None,
            'latency_p50_ms': latencies[math.ceil(len(latencies)*.5)-1] if latencies else None,
            'latency_p95_ms': latencies[math.ceil(len(latencies)*.95)-1] if latencies else None,
            'usage': dict(usage), 'usage_complete_for_cost': complete,
            'estimated_cost': cost, 'prices': prices,
            'cost_unavailable_reason': None if cost is not None else 'missing_prices_or_complete_usage',
            'decision_reasons': dict(reasons)}


class _TraceSink(logging.Handler):
    def __init__(self, path, *, daily=False):
        super().__init__()
        self.daily = daily
        self.records = []
        self.file = Path(path).open('w', encoding='utf-8')

    def emit(self, record):
        message = record.getMessage()
        if message.startswith('{'):
            item = json.loads(message)
            if item.get('event') == 'aitc.decision':
                self.records.append(item)
            if (item.get('event') in ('aitc.decision', 'aitc.decision_batch')
                    or self.daily and item.get('event') in ('aitc.strategy_shadow', 'aitc.green_wave_shadow')):
                self.file.write(message + '\n')
                self.file.flush()

    def close(self):
        self.file.close()
        super().close()


def _configuration_at_start(settings, *, daily=False):
    """记录启动时可用文件，不代表某批采用了该表。对照键固定，不暴露宿主路径。"""
    from lib.data_ANS.experience_reader import runtime_experience_path

    files = {
        'intersection_result_config.json': paths.INTERSECTION_RESULT_CONFIG_PATH,
        'lib/offline_experience.json': (paths.CONFIG_ROOT or paths.PROJECT_ROOT) / 'lib/offline_experience.json',
        'lib/cross_info.json': (paths.CONFIG_ROOT or paths.PROJECT_ROOT) / 'lib/cross_info.json',
        'lib/road_info.json': paths.ROAD_INFO_PATH,
        'lib/road_state.json': (paths.CONFIG_ROOT or paths.PROJECT_ROOT) / 'lib/road_state.json',
        'lib/floating_value.json': (paths.CONFIG_ROOT or paths.PROJECT_ROOT) / 'lib/floating_value.json',
        'lib/green_wave_corridors.json': paths.GREEN_WAVE_CORRIDORS_PATH,
        'lib/experience_pool/online_experience.json': runtime_experience_path(),
        'datahub/runtime/controller_timetable.json': paths.CONTROLLER_TIMETABLE_PATH,
    }
    if path := os.getenv("AITC_APPROVED_FINE_TURN_PATH"):
        files["approved_fine_turn.json"] = Path(path)
    if settings.green_wave_shadow_path is not None:
        files['green_wave_shadow.json'] = settings.green_wave_shadow_path

    if daily:
        from app.config_store import FILES
        for name in FILES:
            files.setdefault(name, paths.CONFIG_BASE / name)
        for path in sorted(paths.SCHEDULE_DIR.glob('*.json')):
            files[str(path.relative_to(paths.CONFIG_BASE))] = path
    digests, missing = {}, []
    for name, path in files.items():
        try:
            with path.open('rb') as file:
                digests[name] = hashlib.file_digest(file, 'sha256').hexdigest()
        except FileNotFoundError:
            # 缺时段表、经验表等仍由原算法决定如何处理。对比器只接受真实的 SHA-256。
            missing.append(name)
        except OSError:
            raise ReplayError(f'Cannot fingerprint replay configuration: {name}') from None
    # 旧版及无覆盖信息的表不引入额外对照项，覆盖变化单独留指纹。
    from lib.data_ANS.experience_reader import published_lane_masks, load_json_cached
    from lib.data_ANS.experience_release import _canonical_hash
    path = runtime_experience_path()
    if 'lib/experience_pool/online_experience.json' in digests:
        try:
            masks = published_lane_masks(path, load_json_cached(path))
        except (ValueError, TypeError, OSError):
            masks = {}
        if masks:
            digests['lib/experience_pool/seeded_point_lane_masks'] = _canonical_hash(masks)
    return digests, missing


def _day_window(options):
    """以实际接收时刻选预热区间和决策时间线。索引中区间外记录单独记账。"""
    import sqlite3
    from contextlib import closing
    from runtime.day_inputs import iter_records

    stamps, batch_ids = options['decision_times'], options['batch_ids']
    if (not stamps or len(stamps) != len(batch_ids)
            or any(type(t) not in (int, float) or not math.isfinite(t) or t < 0 for t in stamps)
            or any(t > u for t, u in zip(stamps, stamps[1:]))
            or any(b is not None and (not isinstance(b, str) or not b.strip()) for b in batch_ids)):
        raise ReplayError('Invalid daily decision timeline or batch identifiers')
    start = options['start_at']
    if type(start) not in (int, float) or not math.isfinite(start) or not 0 <= start <= stamps[0]:
        raise ReplayError('Invalid daily warmup start')
    dest = Path(options['day_index']).absolute()
    if dest.resolve() != dest or not dest.is_file():
        raise ReplayError('Invalid daily input index')
    with closing(sqlite3.connect(dest.as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
        before = db.execute('SELECT COUNT(*) FROM events WHERE stamp < ?', (start,)).fetchone()[0]
        after = db.execute('SELECT COUNT(*) FROM events WHERE stamp > ?', (stamps[-1],)).fetchone()[0]
    return iter_records(dest, start, stamps[-1]), before, after


def _registration(app, day):
    """核对本进程已注册的路口。缺表不等于历史上未注册，不能借此修改参与协调的集合。"""
    from chinese_calendar import is_workday
    from lib.intersection_strategy import PLATFORM_ROAD_PROGRAMS, uses_platform_phase_timing

    roads = set(app.decision_pipeline.lambdas.intersection_list)
    prefix = 'Time_schedule_' if is_workday(day) else 'Time_schedule_weekend_'
    view = getattr(app.decision_pipeline, 'admission', None)
    active = view.active if view else None
    historical = sorted(road for road in roads if not (road in active.registry.platform_ids
                        if active else uses_platform_phase_timing(road)))
    return {
        'registered_count': len(roads),
        **({'platform_only': True} if paths.PLATFORM_ONLY else {}),
        **({'publication_revision': active.registry.revision, 'registration_issues': dict(active.issues)}
           if active is not None else {}),
        'missing_historical_schedules': [road for road in historical
                                         if not (paths.SCHEDULE_DIR / f'{prefix}{road}.json').is_file()],
        'unregistered_platform_roads': sorted(PLATFORM_ROAD_PROGRAMS.keys() - roads),
        'detector_issues': app.datahub.detector_status.get('issues', {}),
        'historical_registration_verified': False,
    }


def _dispatch_evidence(sender, frame, batch_id):
    """只执行装配到 ResultSender 的逐帧准入检查，不调用发送器，不代表实际发送。"""
    from infra.logging import plan_fingerprint

    if frame is None:
        return dict(send_allowed=False, send_reason='withheld', send_plan_sha256=None)
    try:
        selected = sender.select_frame(frame, batch_id) if sender.select_frame else frame
        if selected is None:
            return dict(send_allowed=False, send_reason='period_dispatch_rejected', send_plan_sha256=None)
        if sender.frame_allowed is not None and not sender.frame_allowed(selected, batch_id):
            return dict(send_allowed=False, send_reason='frame_not_allowed', send_plan_sha256=None)
    except OSError:
        return dict(send_allowed=False, send_reason='dispatch_check_io_error', send_plan_sha256=None)
    return dict(send_allowed=True,
                send_reason='phase_service_expired_baseline' if selected is not frame else 'allowed',
                send_plan_sha256=plan_fingerprint(selected['additional']['tlLogic']))


def _batch_evidence(app, result, traces, summary, historical_batch_id, focus):
    frames, replay_batch_id = app.decision_pipeline.result_warehouse.snapshot_with_batch()
    if not replay_batch_id or frames != result or any(t['batch_id'] != replay_batch_id for t in traces):
        raise ReplayError('Inconsistent replay warehouse or trace batch')
    published = {frame['additional']['tlLogic']['id']: frame for frame in frames}
    roads = {}
    allowed = 0
    for trace in traces:
        road = trace['intersection_id']
        permission = _dispatch_evidence(app.tcp_server.result_sender, published.get(road), replay_batch_id)
        allowed += permission['send_allowed']
        if focus is None or focus == road:
            fields = ('candidate_signal_plan', 'candidate_legacy', 'final_signal_plan', 'final_legacy',
                      'formatted_plan',
                      'plan_sha256', 'status', 'publication_target', 'fallback_reason', 'flow_dispatch')
            roads[road] = {**{key: trace.get(key) for key in fields}, **permission}
    if focus is not None and focus not in roads and app.decision_pipeline.admission.active is not None:
        view = app.decision_pipeline.admission.active
        roads[focus] = dict(status='not_registered', send_allowed=False,
                            fallback_reason=[view.issues.get(focus, 'outside_recorded_scope')])
    summary.update(historical_batch_id=historical_batch_id, replay_batch_id=replay_batch_id,
                   send_allowed_count=allowed, send_blocked_count=len(frames) - allowed)
    return dict(round=summary['round'], decision_time=summary['decision_time'],
                historical_batch_id=historical_batch_id, replay_batch_id=replay_batch_id,
                permission_basis='at_replay_decision_time', actual_send_attempted=False, roads=roads)


@patch.dict(os.environ, AITC_LLM_ENABLED='false', AITC_LLM_REQUIRED='false')
def run_worker(options, mode, *, observe_batch=None):
    """使用固定随机种子、虚拟接收时钟与私有输出目录回放。"""
    if options.get('model'):
        raise ReplayError('Periodic model replay has been retired')
    daily = 'day_index' in options
    if daily and paths.CONFIG_ROOT is None:
        raise ReplayError('Daily replay needs an isolated configuration root')
    if daily:
        context = options.get("approved_context", {"status": "legacy_unknown"})
        os.environ["AITC_APPROVED_FINE_TURN_PATH"] = ""
        if context["status"] == "enabled":
            path = Path(options["output"]) / "state/approved_fine_turn.json"
            if (path.resolve() != path.absolute() or not path.is_file()
                    or hashlib.sha256(path.read_bytes()).hexdigest() != context.get("sha256")):
                raise ReplayError("Missing or invalid archived approved baseline")
            os.environ["AITC_APPROVED_FINE_TURN_PATH"] = str(path)
        elif context["status"] not in ("legacy_unknown", "disabled"):
            raise ReplayError("Unknown archived approved baseline state")
    root = Path(options['output']) / mode
    root.mkdir(parents=True, exist_ok=False)
    os.environ['TZ'] = 'Asia/Shanghai'
    time.tzset()
    os.environ['AITC_FLOW_ALLOCATOR_SHADOW_LOG_DIR'] = str(root / 'shadow')
    from app.config import RuntimeSettings
    from runtime.application import create_application
    from datahub.classifier import DataKind

    if daily:
        options = {'prediction_dir': None, 'seed': 37, 'interval': 120, **options}
        records, before, after = _day_window(options)
        sources = options['day_sources']
        stamps = options['decision_times']
        focus = options.get('road')
        now = [options['start_at']]
    else:
        records, sources = [], []
        for source in ('tcp', 'http'):
            for path in options[source]:
                loaded, metadata = load_capture(path, source, limit=options['limit'], skip_invalid=options['skip_invalid'])
                records.extend(loaded)
                sources.append(metadata)
        records.sort(key=lambda record: record.received_at)
        if not records:
            raise ReplayError('No usable capture records')
        now = [options['start_at'] if options['start_at'] is not None else records[0].received_at]
        stamps = [now[0] + (i + 1) * options['interval'] for i in range(options['rounds'])]
    real_localtime = time.localtime
    zone = ZoneInfo('Asia/Shanghai')

    class ReplayDate(date):
        @classmethod
        def today(cls):
            return datetime.fromtimestamp(now[0], zone).date()

    class ReplayDatetime(datetime):
        @classmethod
        def fromtimestamp(cls, stamp, tz=None):
            value = super().fromtimestamp(stamp, tz or zone)
            return value if tz else value.replace(tzinfo=None)

        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(now[0], tz)

    settings = RuntimeSettings.from_environment(core_only=True).validate_core()
    configuration_files, missing_files = _configuration_at_start(settings, daily=daily)
    settings = replace(settings, runtime_data_dir=root/'history', runtime_output_dir=root/'output',
                       persist_runtime_data=not daily,
                       prediction_data_dir=Path(options['prediction_dir']) if options['prediction_dir'] else root/'prediction',
                       control_snapshot_dir=root/'snapshots', control_snapshot_enabled=False,
                       enable_config_sync=False, enable_prediction_scheduler=False, enable_experience_pool_scheduler=False)
    sink = _TraceSink(root / 'decisions.jsonl', daily=daily)
    logger = logging.Logger(f'replay.{mode}', level=logging.INFO)
    logger.addHandler(sink)
    random.seed(options['seed'])
    # 首次装配也使用历史批次的时间，防止今天已过期的授权影响当时接收。
    with patch('time.time', new=lambda: stamps[0]):
        app = create_application(settings=settings, logger=logger)
    app.decision_pipeline.worker_count = 1
    rounds, cursor, published, gaps = [], 0, 0, set()
    warmup, ingested = None, 0
    bounds = PublishedBounds()
    try:
        with ExitStack() as stack:
            if daily:
                from runtime.day_reheat import WarmupFilter
                warmup = WarmupFilter(app, options.get("warmup_versions", []), stamps[0])
                stack.callback(records.close)
                # 只记录真实匹配调用，不拿底数命中替代最终采用或发送。
                from lib import platform_timetable
                lookup = platform_timetable.approved_slot
                matches = {}
                def observe(road, slot, minute, signature, lows, highs, period, band):
                    selected = lookup(road, slot, minute, signature, lows, highs, period, band)
                    status = context["status"]
                    if status == "enabled":
                        status = ("rejected" if selected.get("baseline_issue") else
                                  "matched" if "baseline_version" in selected else "unmatched")
                    matches[road] = {"status": status, "minute": minute, "signature": signature,
                                     "baseline_version": selected.get("baseline_version")}
                    return selected
                stack.enter_context(patch.object(platform_timetable, "approved_slot", new=observe))
                evidence = stack.enter_context((root / 'batch_evidence.jsonl').open('x', encoding='utf-8'))
                registration = _registration(app, datetime.fromtimestamp(stamps[0], zone).date())
                if (focus is not None and focus not in app.decision_pipeline.lambdas.intersection_list
                        and 'publication_revision' not in registration):
                    raise ReplayError('Selected road is not registered in replay configuration')
                # 保留原分类、质量检查和窗口更新，避免再次复制全部原始上报或生产训练样本。
                writer = app.tcp_server.ingestor.receiver.writer
                stack.enter_context(patch.object(writer, 'write', new=lambda kind, data: None))
                stack.enter_context(patch.object(writer, 'write_experience', new=lambda data, road: None))
                for target in ('datahub.cache_processor.datetime', 'lib.control_functions.schedule_control.datetime'):
                    stack.enter_context(patch(target, ReplayDatetime))
            # 用函数直接替换，避免 Mock 保存全天逐条时钟调用记录。
            stack.enter_context(patch('time.time', new=lambda: now[0]))
            stack.enter_context(patch('time.localtime', new=lambda stamp=None: real_localtime(now[0] if stamp is None else stamp)))
            for target in ('lib.AITC_tool.date', 'lib.DQN_Select.date', 'lib.floating_value.date'):
                stack.enter_context(patch(target, ReplayDate))
            for target in ('lib.Global_intersection_coordinate.datetime', 'lib.green_wave_coordination.datetime',
                           'lib.green_wave_functions.datetime', 'lib.data_ANS.flow_allocator_shadow.datetime',
                           'Flow_predict.datetime', 'Queue_predict.datetime',
                           'datahub.schemas.datetime', 'datahub.output_store.datetime',
                           'datahub.quality.datetime'):
                stack.enter_context(patch(target, ReplayDatetime))
            iterator = iter(records)
            record = next(iterator, None)
            if record is None:
                raise ReplayError('No usable capture records in replay window')
            for index, decision_time in enumerate(stamps):
                while record is not None and record.received_at <= decision_time:
                    now[0] = record.received_at
                    ingest = app.tcp_server.ingestor.ingest_tcp if record.source == 'tcp' else app.tcp_server.ingestor.ingest_http
                    if warmup is None or warmup.accept(record):
                        ingest(record.payload)
                        ingested += 1
                    cursor += 1
                    record = next(iterator, None)
                now[0] = decision_time
                app.datahub.cache.clear_expired()
                if daily:
                    matches.clear()
                result = app.decision_pipeline.run_once()
                if daily and (shadow := app.decision_pipeline.green_wave_shadow) is not None and shadow.worker:
                    # 等待旁路完成，避免下一轮虚拟时间和本批记录串批。
                    shadow.worker.join()
                if result != app.decision_pipeline.result_warehouse.snapshot():
                    raise ReplayError('Result warehouse differs from returned batch')
                with (root / 'results.jsonl').open('a', encoding='utf-8') as file:
                    file.write(json.dumps(result, ensure_ascii=True, allow_nan=False) + '\n')
                traced, sink.records = sink.records, []
                expected = set(app.decision_pipeline.lambdas.intersection_list)
                result_ids = [item['additional']['tlLogic']['id'] for item in result]
                trace_ids = [trace['intersection_id'] for trace in traced]
                published_ids = {trace['intersection_id'] for trace in traced if trace['status'] == 'published'}
                withheld_ids = {trace['intersection_id'] for trace in traced if trace['status'] == 'withheld'
                                and trace.get('fallback_reason') and trace.get('publication_target') is None}
                if (len(trace_ids) != len(expected) or set(trace_ids) != expected
                        or (published_ids | withheld_ids) != expected
                        or len(result_ids) != len(published_ids) or set(result_ids) != published_ids):
                    raise ReplayError('Incomplete, duplicate, or inconsistent intersection batch')
                published += len(published_ids)
                for trace in traced:
                    bounds.observe(trace)
                    if trace['status'] == 'published' and trace['safety_report']:
                        gaps.update((trace['intersection_id'], str(trace['final_signal_plan']['program_id']), rule)
                                    for rule in trace['safety_report']['missing_rules'])
                rounds.append({'round': index + 1, 'decision_time': decision_time,
                               'ingested_total': ingested, 'result_count': len(result), 'withheld_count': len(withheld_ids),
                               'window_counts': {kind.value: app.datahub.cache.size(kind) for kind in
                                                 (DataKind.FLOW, DataKind.QUEUE, DataKind.RADAR, DataKind.BOYAN)},
                               'routes': dict(Counter(' → '.join(trace['route']) for trace in traced)),
                               'safety': dict(Counter(trace['safety_report']['safety_status'] for trace in traced if trace['safety_report']))})
                if daily:
                    selected = matches.copy()
                    item = _batch_evidence(app, result, traced, rounds[-1], options['batch_ids'][index], focus)
                    for road, row in item["roads"].items():
                        row["approved_lookup"] = selected.get(road, {"status": "not_queried"})
                    if observe_batch:
                        observe_batch(item, app.decision_pipeline.admission)
                    evidence.write(json.dumps(item, ensure_ascii=False, allow_nan=False) + '\n')
        report = {'mode': mode, 'model_enabled': False,
                  'seed': options['seed'], 'round_interval_seconds': options['interval'],
                  'capture_provenance': 'indexed_day' if daily else 'operator_supplied_local_capture',
                  'configuration_files_at_start': configuration_files,
                  'missing_configuration_files_at_start': missing_files,
                  'model_provider': 'disabled',
                  'sources': sources, 'rounds': rounds, 'ingested_records': ingested,
                  'records_after_last_round': after if daily else len(records) - cursor, 'prediction_dir': options['prediction_dir'],
                  'model_metrics': summarize_model_attempts(()), 'safety_gaps': [{'intersection_id': road, 'program_id': program, 'missing_rule': rule}
                                                         for road, program, rule in sorted(gaps)],
                  'servers_started': False, 'field_delivery_verified': False,
                  'required_unconfigured_domains': ['pedestrian_min_green', 'conflict_matrix', 'yellow_all_red'],
                  'published_traces': published, 'bounds_coverage': bounds.summary()}
        if daily:
            if before + ingested + warmup.excluded + after != sum(source['loaded_records'] for source in sources):
                raise ReplayError('Daily input counts differ from the selected index')
            report.update(warmup_filter=warmup.summary(), registration=registration,
                          records_before_start=before, warmup_start=options['start_at'],
                          actual_send_attempted=False, focus_road=focus, batch_evidence='batch_evidence.jsonl')
        (root / 'summary.json').write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False), encoding='utf-8')
        return report
    finally:
        app.stop()
        sink.close()


def compare_results(baseline, v2):
    differences = []
    order_differences = []
    for number, (left, right) in enumerate(zip_longest(baseline, v2), 1):
        if left is None or right is None:
            raise ReplayError('Replay round counts differ')
        def keyed(batch):
            indexed = {item['additional']['tlLogic']['id']: item for item in batch}
            if len(indexed) != len(batch):
                raise ReplayError(f'Duplicate intersection IDs in round {number}')
            return indexed
        a, b = keyed(left), keyed(right)
        if list(a) != list(b):
            order_differences.append({'round': number, 'baseline_order': list(a), 'v2_order': list(b)})
        for road in sorted(a.keys() | b.keys()):
            if a.get(road) != b.get(road):
                differences.append({'round': number, 'intersection_id': road})
    return {'outputs_equal': not differences and not order_differences,
            'differences': differences, 'order_differences': order_differences}


def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tcp', action='append', default=[], help='JSONL TCP capture; repeatable')
    parser.add_argument('--http', action='append', default=[], help='JSONL HTTP capture; repeatable')
    parser.add_argument('--output', type=Path, default=paths.LOGS_DIR / 'replay' / datetime.now().strftime('%Y%m%d-%H%M%S'))
    parser.add_argument('--rounds', type=int, default=3)
    parser.add_argument('--interval', type=float, default=120, help='historical seconds per decision round')
    parser.add_argument('--start-at', type=float, help='decision timeline starts at epoch seconds; original records unchanged')
    parser.add_argument('--limit', type=int, default=10000, help='maximum records per input file')
    parser.add_argument('--skip-invalid', action='store_true', help='count and skip invalid lines instead of failing')
    parser.add_argument('--prediction-dir', help='optional existing read-only historical prediction repository')
    parser.add_argument('--seed', type=int, default=37)
    parser.add_argument('--worker', choices=['baseline', 'v2'], help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        try:
            with redirect_stdout(io.StringIO()):
                options = json.load(sys.stdin)
                if 'day_index' in options:
                    raise ReplayError('Use the dedicated daily replay command for indexed inputs')
                run_worker(options, args.worker)
        except Exception as error:
            detail = {'error_type': type(error).__name__}
            if isinstance(error, ReplayError):
                detail['message'] = str(error)
            print(json.dumps(detail), file=sys.stderr)
            return 1
        return 0
    if not (args.tcp or args.http):
        parser.error('Supply at least one --tcp or --http capture file')
    if not 1 <= args.rounds <= 1000 or args.limit <= 0:
        parser.error('rounds must be 1..1000; limit must be positive')
    if not math.isfinite(args.interval) or args.interval <= 0:
        parser.error('interval must be positive and finite')
    if args.start_at is not None and (not math.isfinite(args.start_at) or args.start_at < 0):
        parser.error('start-at must be nonnegative and finite')
    options = vars(args).copy()
    for source in ('tcp', 'http'):
        options[source] = [str(Path(path).resolve()) for path in options[source]]
    if args.prediction_dir:
        options['prediction_dir'] = str(Path(args.prediction_dir).resolve())
    options['output'] = str(args.output.resolve())
    args.output.mkdir(parents=True, exist_ok=False)
    root = Path(__file__).resolve().parents[1]
    # 保留原回放目录和报告格式，两次独立运行可检验确定性。
    for mode in ('baseline', 'v2'):
        worker = subprocess.run([sys.executable, '-m', 'runtime.replay', '--worker', mode],
                                input=json.dumps(options), text=True, capture_output=True, cwd=root)
        if worker.returncode:
            print(f'{mode} replay failed; no field service started. Inspect input format/configuration.', file=sys.stderr)
            print(worker.stderr[-1000:], file=sys.stderr)
            return 1
    with (args.output/'baseline/results.jsonl').open() as baseline, (args.output/'v2/results.jsonl').open() as v2:
        report = compare_results((json.loads(line) for line in baseline), (json.loads(line) for line in v2))
    report.update(baseline=json.loads((args.output/'baseline/summary.json').read_text()),
                  v2=json.loads((args.output/'v2/summary.json').read_text()))
    (args.output/'comparison.json').write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False), encoding='utf-8')
    print(json.dumps({'report': str((args.output/'comparison.json').resolve()),
                      'outputs_equal': report['outputs_equal'], 'rounds': args.rounds,
                      'model_attempts': report['v2']['model_metrics']['attempts']}, ensure_ascii=False))
    return 0 if report['outputs_equal'] else 2


if __name__ == '__main__':
    raise SystemExit(main())
