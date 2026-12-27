"""38 号离线样例共用的输入与仲裁材料，不读 expected 或复核答案。"""

import json
from pathlib import Path
from typing import NamedTuple

from control.dispatch.coordination_shadow import arbitrate_shadow
from control.dispatch.scheduler import RegionScope
from control.synergy.green_wave import GreenWaveCorridor, load_corridor
from tools.compare_green_wave import compare_batches
from tools.compare_region import replay_region


FIXTURES = Path(__file__).parent / "fixtures" / "coordination_38"


def fixture(stem):
    return json.loads((FIXTURES / f"{stem}.json").read_text(encoding="utf-8"))


class PilotBatch(NamedTuple):
    batch: dict
    corridor: GreenWaveCorridor
    scope: RegionScope
    context: dict
    wave: dict
    region: dict
    joint: dict


def pilot_batch(name="normal"):
    """用真实建议器核对一个合成批次，发布与许可复用原 A/B/C 对照样例。"""
    corridor = load_corridor(FIXTURES / "corridor.json")
    config = fixture("scope")
    config["members"] = tuple(config["members"])
    scope = RegionScope(**config)
    batch = fixture("snapshots")[name]
    evidence = fixture("links")[name]
    wave, = compare_batches([batch], [corridor])["results"]
    region = replay_region(scope, [batch], {name: evidence})["results"][name]
    audit = region.pop("link_evidence")
    if audit["status"] != "supplied":
        raise ValueError(audit)
    batch["region_link"] = evidence["region_link"]

    template = Path(__file__).parents[1] / "examples/tongzhou_coordination/arbitration.json"
    context = json.loads(template.read_text(encoding="utf-8"))["normal"]
    for row in context["decisions"] + context["flow_control_final"]:
        row["batch_id"] = name
    now = batch["captured_at_ms"]
    key = corridor.corridor_id
    context.update(as_of_ms=now, received_at_ms={key: now, scope.region_id: now})
    joint = arbitrate_shadow(batch, {key: corridor}, {key: wave, scope.region_id: region}, context,
                             region=scope)
    return PilotBatch(batch, corridor, scope, context, wave, region, joint)
