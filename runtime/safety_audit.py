"""只读审计时刻表或历史决策。历史记录仅按当批证据统计。"""

from collections import Counter
import json
from pathlib import Path

from app.paths import LOGS_DIR

from control.adapters import signal_plan_from_legacy
from datahub.archive import read_rows
from datahub.archive_index import DECISION_MARKER
from safety.coverage import PublishedBounds
from safety.service import ControlSafetyEngine


def audit_schedules(config, schedules, roads):
    engine = ControlSafetyEngine(config_supplier=lambda: config, phase_check=lambda value: (value, {}))
    statuses, gaps, invalid, required = Counter(), set(), [], {}
    missing_files = []
    for road in roads:
        for day in ('workday', 'weekend'):
            schedule = schedules.get((road, day))
            if schedule is None:
                missing_files.append({'intersection_id': road, 'day': day})
                continue
            for hour, raw in schedule.items():
                result = engine.check(road, raw, config=config)
                statuses[result.status] += 1
                for rule in result.missing_rules:
                    gaps.add((road, str(result.plan.program_id), rule))
                if result.status == 'invalid':
                    invalid.append({'intersection_id': road, 'day': day, 'hour': hour,
                                    'issues': result.issues})
                try:
                    plan = signal_plan_from_legacy(road, raw)
                except ValueError:
                    continue
                active = required.setdefault(road, {}).setdefault(str(plan.program_id), set())
                active.update(index for index, value in enumerate(plan.phase_times) if value > 0)
    return {'inspection': 'raw_schedules_before_existing_bounds_repair',
            'schedule_status_counts': dict(statuses), 'missing_schedule_files': missing_files,
            'missing_rules': [{'intersection_id': road, 'program_id': program, 'missing_rule': rule}
                              for road, program, rule in sorted(gaps)],
            'invalid_raw_schedules': invalid,
            'required_active_phases': {road: {program: sorted(phases) for program, phases in programs.items()}
                                      for road, programs in required.items()},
            'unconfigured_domains': ['pedestrian_min_green', 'conflict_matrix', 'yellow_all_red'],
            'configuration_modified': False,
            'notes': 'Raw out-of-bounds schedules may be repaired by the existing production phase_check. Historical timings do not establish safe bounds.'}


def audit_decisions(path):
    """流式读取一份回放或服务日志。按记录计数，停发和损坏行单列。"""
    audit, statuses, coverage = {}, Counter(), PublishedBounds()
    safety = Counter()
    invalid = 0
    for line, row in read_rows(path, audit, marker=DECISION_MARKER):
        if row.get("event") != "aitc.decision":
            continue
        status = row.get("status")
        road = row.get("intersection_id")
        if (status not in ("published", "withheld", "batch_failed", "pending")
                or not isinstance(road, str) or not road.isdecimal()):
            invalid += 1
            continue
        statuses[status] += 1
        if status == "published":
            report = row.get("safety_report")
            state = report.get("safety_status") if isinstance(report, dict) else None
            safety[state if state in ("partial", "valid", "invalid", "no_action") else "unknown"] += 1
        coverage.observe(row, line=line)
    scan = audit[str(path)]
    if invalid:
        scan["invalid"] += invalid
        if scan["state"] == "read_ok":
            scan["state"] = "parse_failed"
    return {"inspection": "decision_records", "scan": scan, "decision_counts": dict(statuses),
            "published_safety": dict(safety), "bounds_coverage": coverage.summary(), "field_delivery_verified": False}


def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--decisions', type=Path, help='只读统计 server.log 或 decisions.jsonl 中的决策证据')
    parser.add_argument('--config', type=Path, default=Path('intersection_result_config.json'))
    parser.add_argument('--schedules', type=Path, default=Path('time_schedule/schedule_json'))
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if args.decisions:
        report = audit_decisions(args.decisions)
        content = json.dumps(report, ensure_ascii=False, indent=2)
        if args.output is None:
            print(content)
        else:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            with args.output.open('x', encoding='utf-8') as output:
                output.write(content + '\n')
        if report['scan']['state'] != 'read_ok':
            raise SystemExit(1)
        return

    import Lambdas
    args.output = args.output or LOGS_DIR / 'replay' / 'safety_inventory.json'
    config = json.loads(args.config.read_text())
    if not isinstance(config, dict):
        parser.error('config must be a JSON object')
    schedules = {}
    for road in Lambdas.intersection_list:
        for day, prefix in [('workday', 'Time_schedule_'), ('weekend', 'Time_schedule_weekend_')]:
            path = args.schedules / f'{prefix}{road}.json'
            if path.exists():
                data = json.loads(path.read_text())
                if not isinstance(data, dict):
                    parser.error(f'schedule must be an object: {path}')
                schedules[road, day] = data
    report = audit_schedules(config, schedules, Lambdas.intersection_list)
    report['config_path'] = str(args.config.resolve())
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({'report': str(args.output.resolve()), 'missing_rule_entries': len(report['missing_rules']),
                      'raw_schedule_statuses': report['schedule_status_counts']}, ensure_ascii=False))


if __name__ == '__main__':
    main()
