"""核对通州路口统计总表与本地配置的一致性。

用法：

    .venv/bin/python tools/coverage_check.py <路口统计总表.xlsx>

逐路口输出：

1. 统计表"数量"与 `lib/cross_info.json` 中摄像机数量不一致的路口；
2. 平台方案里"整相位都没有可控车道"的路口——这个相位永远观测不到，
   该方案只能沿用平台参考方案，AI 调整不会生效；
3. 只有部分方向缺少可控车道的路口——相位仍可观测，但那个方向的经验
   会一直缺测，属于检测器覆盖缺口；
4. 统计表里有、`lib/cross_info.json` 里没有的路口。

判定沿用运行链路的车道策略（`lib/data_ANS/lane_policy.py`）：一个相位只要
还有一个方向能算出可控车道，就不算整相位缺测。

工作簿用标准库解析，不引入 openpyxl 依赖。输出为 TSV 风格文本，便于贴进排查记录。
"""

from __future__ import annotations

import json
import re
import sys
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib.data_ANS.lane_policy import configured_movement_lane_policy  # noqa: E402
from lib.data_ANS.phase_definitions import PHASE_DIRECTION_MAP  # noqa: E402

NS = {
    "m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
}
ROAD_PATTERN = re.compile(r"\d{6,8}")
COUNT_PATTERN = re.compile(r"数量(\d+)")


def sheet_rows(workbook: Path):
    """按工作表名产出 (表名, 行列表)，单元格值一律转成字符串。"""
    with zipfile.ZipFile(workbook) as archive:
        shared = []
        if "xl/sharedStrings.xml" in archive.namelist():
            root = ET.fromstring(archive.read("xl/sharedStrings.xml"))
            for item in root.findall("m:si", NS):
                shared.append("".join(node.text or "" for node in item.iter(f"{{{NS['m']}}}t")))
        rels = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
        targets = {rel.get("Id"): rel.get("Target") for rel in rels}
        book = ET.fromstring(archive.read("xl/workbook.xml"))
        for sheet in book.find("m:sheets", NS):
            name = sheet.get("name")
            rid = sheet.get(f"{{{NS['r']}}}id")
            target = (targets.get(rid) or "").lstrip("/")
            if target and not target.startswith("xl/"):
                target = "xl/" + target
            if not target or target not in archive.namelist():
                continue
            rows = []
            root = ET.fromstring(archive.read(target))
            for row in root.iter(f"{{{NS['m']}}}row"):
                values = []
                for cell in row.findall("m:c", NS):
                    kind = cell.get("t")
                    if kind == "inlineStr":
                        text = "".join(node.text or "" for node in cell.iter(f"{{{NS['m']}}}t"))
                    else:
                        node = cell.find("m:v", NS)
                        text = node.text if node is not None and node.text else ""
                        if kind == "s" and text.isdigit():
                            index = int(text)
                            text = shared[index] if index < len(shared) else ""
                    values.append(str(text).strip())
                rows.append(values)
            yield name, rows


def load_workbook_roads(workbook: Path) -> dict[str, dict]:
    roads: dict[str, dict] = {}
    for sheet, rows in sheet_rows(workbook):
        for values in rows:
            cells = [value for value in values if value]
            road = next((value for value in cells if ROAD_PATTERN.fullmatch(value)), None)
            if road is None:
                continue
            entry = roads.setdefault(road, {"sheets": [], "counts": [], "notes": []})
            if sheet not in entry["sheets"]:
                entry["sheets"].append(sheet)
            counts = next((value for value in cells if "数量" in value), "")
            if counts and counts not in entry["counts"]:
                entry["counts"].append(counts)
            note = next(
                (value for value in cells if len(value) > 8 and "数量" not in value and value != road),
                "",
            )
            if note and note not in entry["notes"]:
                entry["notes"].append(note)
    return roads


def phase_gaps(cross_config: dict, state: dict) -> tuple[list[str], list[str]]:
    """返回 (整相位无任何可控车道的相位, 缺可控车道的方向)。"""
    empty_phases: list[str] = []
    missing_movements: list[str] = []
    for phase in state.get("phase") or []:
        directions = PHASE_DIRECTION_MAP.get(phase, ())
        absent = [
            direction for direction in directions
            if not configured_movement_lane_policy(cross_config, direction)["eligible"]
        ]
        for direction in absent:
            if direction not in missing_movements:
                missing_movements.append(direction)
        if directions and len(absent) == len(directions) and phase not in empty_phases:
            empty_phases.append(phase)
    return empty_phases, missing_movements


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__)
        return 2
    workbook = Path(argv[1])
    roads = load_workbook_roads(workbook)
    cross_info = json.loads((ROOT / "lib" / "cross_info.json").read_text(encoding="utf-8"))
    road_info = json.loads((ROOT / "lib" / "road_info.json").read_text(encoding="utf-8"))

    no_config, mismatched = [], []
    blocked, gaps = [], []
    gap_counter: Counter[str] = Counter()
    for road, entry in sorted(roads.items()):
        cameras = cross_info.get(road)
        if not isinstance(cameras, dict) or not isinstance(cameras.get("jtll_ddbh"), dict):
            no_config.append(road)
            continue
        counts = " / ".join(entry["counts"])
        found = COUNT_PATTERN.search(counts)
        if found and int(found.group(1)) != len(cameras["jtll_ddbh"]):
            mismatched.append(f"{road}\t统计表{found.group(1)}\t配置{len(cameras['jtll_ddbh'])}\t{counts}")
        states = road_info.get(road)
        if not isinstance(states, dict):
            continue
        for program, state in sorted(states.items()):
            empty_phases, missing_movements = phase_gaps(cameras, state)
            if empty_phases:
                blocked.append(f"{road}\t方案{program}\t相位{'+'.join(empty_phases)}")
            if missing_movements:
                gaps.append(f"{road}\t方案{program}\t缺{'+'.join(missing_movements)}")
                gap_counter.update(missing_movements)

    joined = len(roads) - len(no_config)
    print(f"workbook_roads={len(roads)} joined={joined} no_cross_info={len(no_config)}")
    print(f"camera_count_mismatch={len(mismatched)}")
    for line in mismatched:
        print(f"  {line}")
    print(f"never_observable_phase={len(blocked)} roads={len({line.split(chr(9))[0] for line in blocked})}")
    for line in blocked:
        print(f"  {line}")
    print(f"movement_gap={len(gaps)} roads={len({line.split(chr(9))[0] for line in gaps})}")
    for line in gaps:
        print(f"  {line}")
    print("movement_gap_frequency=" + ",".join(f"{name}:{count}" for name, count in gap_counter.most_common()))
    print(f"no_cross_info={len(no_config)}: {','.join(no_config)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
