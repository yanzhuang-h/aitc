"""覆盖核对工具的解析与判定测试。"""

import io
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.coverage_check import load_workbook_roads, phase_gaps  # noqa: E402

NAMESPACE = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
RELATIONSHIP = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def build_workbook(rows: list[list[str]]) -> Path:
    strings = [value for row in rows for value in row]
    index = {value: position for position, value in enumerate(dict.fromkeys(strings))}
    cells = []
    for row_number, row in enumerate(rows, start=1):
        items = "".join(
            f'<c r="{chr(65 + column)}{row_number}" t="s"><v>{index[value]}</v></c>'
            for column, value in enumerate(row)
        )
        cells.append(f'<row r="{row_number}">{items}</row>')
    sheet = f'<worksheet xmlns="{NAMESPACE}"><sheetData>{"".join(cells)}</sheetData></worksheet>'
    shared = "".join(f"<si><t>{value}</t></si>" for value in index)
    workbook = (
        f'<workbook xmlns="{NAMESPACE}" xmlns:r="{RELATIONSHIP}">'
        '<sheets><sheet name="总表" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    rels = (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="worksheet" Target="worksheets/sheet1.xml"/>'
        "</Relationships>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("xl/workbook.xml", workbook)
        archive.writestr("xl/_rels/workbook.xml.rels", rels)
        archive.writestr("xl/sharedStrings.xml", f'<sst xmlns="{NAMESPACE}">{shared}</sst>')
        archive.writestr("xl/worksheets/sheet1.xml", sheet)
    handle = tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False)
    handle.write(buffer.getvalue())
    handle.close()
    return Path(handle.name)


class WorkbookRoadsTest(unittest.TestCase):
    def test_reads_road_count_and_note(self):
        path = build_workbook([
            ["序号", "路口名称", "允许上线时间", "实际上线情况", "备注"],
            ["1", "1700035", "5.1", "已上线", "数量2，在线1，缺东"],
            ["2", "2706540", "5.2", "部分在线", "数量2，在线2，方案在变"],
            ["3", "2704746", "5.3", "已上线", "数量3，在线2，缺南", "南北没流量，放行时间短30秒"],
        ])
        roads = load_workbook_roads(path)
        self.assertEqual(sorted(roads), ["1700035", "2704746", "2706540"])
        self.assertEqual(roads["1700035"]["counts"], ["数量2，在线1，缺东"])
        self.assertEqual(roads["1700035"]["sheets"], ["总表"])
        self.assertEqual(roads["2704746"]["counts"], ["数量3，在线2，缺南"])
        self.assertEqual(roads["2704746"]["notes"], ["南北没流量，放行时间短30秒"])

    def test_skips_rows_without_road_number(self):
        path = build_workbook([["序号", "路口名称"], ["1", "无编号路口"]])
        self.assertEqual(load_workbook_roads(path), {})


class PhaseGapsTest(unittest.TestCase):
    def test_phase_with_no_controlled_lane_is_never_observable(self):
        config = {"LaneNo": {"L": {"0": "1B"}, "R": {"0": "1B"}}}
        empty, missing = phase_gaps(config, {"phase": ["LR", "U"]})
        self.assertEqual(empty, ["U"])
        self.assertEqual(missing, ["U", "UTL"])

    def test_phase_with_one_controlled_lane_is_observable(self):
        config = {"LaneNo": {"L": {"0": "1B"}}}
        empty, missing = phase_gaps(config, {"phase": ["LR"]})
        self.assertEqual(empty, [])
        self.assertEqual(missing, ["R"])

    def test_dedicated_left_lane_leaves_base_left_unobserved(self):
        config = {"LaneNo": {"L": {"0": "1A"}}}
        empty, missing = phase_gaps(config, {"phase": ["L"]})
        self.assertEqual(empty, [])
        self.assertEqual(missing, ["L"])


if __name__ == "__main__":
    unittest.main()
