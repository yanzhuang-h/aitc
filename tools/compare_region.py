"""离线核对区域建议器。内置样例的路口、排队和蓄车数据均为合成。"""

import argparse
from copy import deepcopy
import json
from pathlib import Path

from control.dispatch.scheduler import RegionScope
from control.synergy.region import RegionController
from tools.compare_green_wave import load_batches


SOURCE_FIELDS = ("topology", "stages", "queue", "capacity", "service_rates")
LINK_FIELD_TYPES = {
    **dict.fromkeys(("upstream", "downstream", "upstream_program", "downstream_program",
                     "upstream_movement", "downstream_movement"), (str,)),
    **dict.fromkeys(("upstream_stage_no", "downstream_stage_no"), (str, int)),
    **dict.fromkeys(("queue_vehicles", "capacity_vehicles", "upstream_vehicles_per_hour",
                     "downstream_vehicles_per_hour", "observed_at_ms", "valid_until_ms"), (int,)),
}


def synthetic_cases():
    example = Path(__file__).resolve().parents[1] / "examples" / "tongzhou_coordination" / "input.json"
    base = json.loads(example.read_text(encoding="utf-8"))["normal"]
    now = base["captured_at_ms"]
    base["region_link"] = {
        "upstream": "A", "downstream": "B",
        "upstream_program": "2", "downstream_program": "2",
        "upstream_stage_no": "1", "downstream_stage_no": "1",
        "upstream_movement": "L", "downstream_movement": "L",
        "queue_vehicles": 26, "capacity_vehicles": 42,
        "upstream_vehicles_per_hour": 1800, "downstream_vehicles_per_hour": 1800,
        "observed_at_ms": now - 1000, "valid_until_ms": now + 5000,
    }
    cases = {name: deepcopy(base) for name in ("normal", "missing", "conflict", "expired")}
    del cases["missing"]["region_link"]
    cases["conflict"]["region_link"]["capacity_vehicles"] = 30
    cases["expired"]["region_link"]["valid_until_ms"] = now
    for name, batch in cases.items():
        batch["batch_id"] = name
    return RegionScope("synthetic-region", "demo-v1", ("A", "B", "C"), 30, True), cases


def _evidence_for_batch(batch, scope, evidence):
    if evidence is None:
        return None, {"status": "unverified", "reason": "link_evidence_missing"}
    if (not isinstance(evidence, dict) or evidence.get("region_id") != scope.region_id
            or evidence.get("config_version") != scope.config_version
            or type(evidence.get("captured_at_ms")) is not int
            or evidence.get("captured_at_ms") != batch["captured_at_ms"]):
        return None, {"status": "unverified", "reason": "link_evidence_mismatch"}
    references = evidence.get("sources")
    missing = [key for key in SOURCE_FIELDS if not isinstance(references, dict)
               or not isinstance(references.get(key), str) or not references[key].strip()]
    if missing:
        return None, {"status": "unverified", "reason": "link_source_missing", "missing_sources": missing}
    link = evidence.get("region_link")
    if not isinstance(link, dict):
        return None, {"status": "unverified", "reason": "link_evidence_missing"}
    inputs = {"evidence": link}
    if "region_link" in batch:
        embedded = batch["region_link"]
        if not isinstance(embedded, dict):
            return None, {"status": "unverified", "reason": "link_evidence_invalid",
                          "invalid_source": "snapshot"}
        inputs["snapshot"] = embedded
    for source, record in inputs.items():
        invalid = [key for key, types in LINK_FIELD_TYPES.items() if type(record.get(key)) not in types]
        if invalid:
            return None, {"status": "unverified", "reason": "link_evidence_invalid",
                          "invalid_source": source, "invalid_fields": invalid}
    if "region_link" in batch:
        # 包括附加字段也按 JSON 类型比较，防止布尔值、整数和浮点数被 Python 判成相等。
        if json.dumps(embedded, sort_keys=True) != json.dumps(link, sort_keys=True):
            return None, {"status": "unverified", "reason": "link_evidence_conflicting"}
    return link, {"status": "supplied", "source_fields": list(SOURCE_FIELDS)}


def replay_region(scope, batches, evidence_by_batch, *, elapsed_ms=0):
    """将可追溯断面证据补入快照副本，按历史时点调用现有建议器。"""
    if (not isinstance(evidence_by_batch, dict) or type(elapsed_ms) is not int or elapsed_ms < 0):
        raise ValueError("断面证据须按批次提供，回放延迟须为非负整数毫秒")
    snapshots = {}
    for batch in batches:
        if (not isinstance(batch, dict) or not isinstance(batch.get("batch_id"), str)
                or not batch["batch_id"].strip() or type(batch.get("captured_at_ms")) is not int
                or batch["captured_at_ms"] < 0):
            raise ValueError("批次须含批次号和采集时间")
        if batch["batch_id"] in snapshots:
            raise ValueError("同一批次只能回放一次")
        snapshots[batch["batch_id"]] = batch
    if not snapshots or evidence_by_batch.keys() - snapshots.keys():
        raise ValueError("断面证据须与输入批次对应")
    controller = RegionController()
    results = {}
    for key, batch in snapshots.items():
        link, audit = _evidence_for_batch(batch, scope, evidence_by_batch.get(key))
        snapshot = {**batch, "region_link": link}
        item = controller.recommend(snapshot, scope, evaluated_at_ms=batch["captured_at_ms"] + elapsed_ms)
        results[key] = {**item, "link_evidence": audit}
    return {"source": "provided_snapshots", "read_only": True, "results": results}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", type=Path, help="登记的区域范围及版本")
    parser.add_argument("--snapshots", nargs="+", type=Path, help="同批 DataHub 快照")
    parser.add_argument("--link-evidence", type=Path, help="按批次组织的断面值和采集来源")
    parser.add_argument("--elapsed-ms", type=int, default=0, help="相对批次采集时间的回放延迟")
    args = parser.parse_args(argv)
    try:
        if args.scope or args.snapshots or args.link_evidence or args.elapsed_ms:
            if not args.scope or not args.snapshots:
                raise ValueError("回放须同时指定区域范围和批次快照")
            config = json.loads(args.scope.read_text(encoding="utf-8"))
            if not isinstance(config, dict) or not isinstance(config.get("members"), list):
                raise ValueError("区域登记须提供成员列表")
            config["members"] = tuple(config["members"])
            evidence = json.loads(args.link_evidence.read_text(encoding="utf-8")) if args.link_evidence else {}
            report = replay_region(RegionScope(**config), load_batches(args.snapshots), evidence,
                                   elapsed_ms=args.elapsed_ms)
        else:
            scope, cases = synthetic_cases()
            controller = RegionController()
            results = {name: controller.recommend(batch, scope, evaluated_at_ms=batch["captured_at_ms"])
                       for name, batch in cases.items()}
            report = {"source": "synthetic", "results": results}
    except (OSError, ValueError, TypeError) as error:
        parser.error(str(error))
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
