"""离线核对区域建议器。内置样例的路口、排队和蓄车数据均为合成。"""

from copy import deepcopy
import json
from pathlib import Path

from control.dispatch.scheduler import RegionScope
from control.synergy.region import RegionController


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


def main():
    scope, cases = synthetic_cases()
    controller = RegionController()
    results = {name: controller.recommend(batch, scope, evaluated_at_ms=batch["captured_at_ms"])
               for name, batch in cases.items()}
    print(json.dumps({"source": "synthetic", "results": results}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
