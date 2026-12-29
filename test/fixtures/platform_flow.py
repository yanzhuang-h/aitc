"""通州有流与缺测验收的合成输入。只生成原始观测、配置和经验，期望输出由各验收端核对。"""
from test.fixtures.v2_baseline_controller import FIXED_TIME

LEGACY, STARTUP = "1700452", "1700233"
DYNAMIC, REFERENCE, HAIDIAN = "9900851", "9900852", "1300271"
ROADS = LEGACY, STARTUP, DYNAMIC, REFERENCE
NOW = FIXED_TIME + 6 * 3600 + 12 * 60  # 14:42 北京时间，平峰
CAMERAS = {r: {d: str(997100 + i * 10 + j) for j, d in enumerate("LRU")}
           for i, r in enumerate(ROADS)}


def config_for(road, *, fixed=False):
    cross = {"phase": {"3": "LR", "5": "U"}, "Cycle": [[3, 5]],
             "jtll_ddbh": {k: d for d, k in CAMERAS[road].items()},
             "LaneNo": {"L": {"1": "1B"}, "R": {"1": "1B"}, "U": {"1": "1B", "2": "1B"}}}
    config = {"phase": ["LR", "U"], "min_pass_time": [20, 20], "max_pass_time": [90, 90],
              "platform_min_pass_time": [20, 20], "platform_max_pass_time": [90, 90],
              "phase_weight": [0, 0]}
    if fixed:
        for key in ("min_pass_time", "max_pass_time", "platform_min_pass_time", "platform_max_pass_time"):
            config[key] = [50, 35]
    return cross, {"4": config}


def timetable_for(roads):
    plan = [{"seqNo": 2, "stageNo": 5, "stageTime": 35},
            {"seqNo": 1, "stageNo": 3, "stageTime": 50}]
    return {r: {"4": plan} for r in roads}, {r: {"1": {"00:00": "4_31"}} for r in roads}


def capacity_for(roads):
    return {r: {"L": {"35": [0, 20]}, "R": {"35": [0, 20]}, "U": {"49": [0, 20, 0]}}
            for r in roads}


def passage(road, direction, offset):
    return {"jtll_ddbh": CAMERAS[road][direction], "ycsb_cdbh": "1",
            "ycsb_xsfx": "1B", "ts": (NOW - offset) * 1000}


def partial(roads=ROADS):
    # 一轮完整稳定灯态，首尾残段仅供识别边界。两条 FLOW 都在对应绿灯内，R 缺测。
    rows = []
    for road in roads:
        for i, stage in enumerate([5] * 5 + [3] * 50 + [5] * 35 + [3] * 5):
            rows.append({"CrossId": road, "time": (NOW - 95 + i) * 1000,
                         "curStageNo": stage, "curStageRemainLen": 1})
        rows.extend((passage(road, "L", 70), passage(road, "U", 20)))
    return rows
