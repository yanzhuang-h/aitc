"""平台相位标签的逐路口归一。

平台方案与控制器时段表里的相位标签按路口分别解释，同一个标签在不同路口不等于
同一组放行方向。这里只登记已经由现场核实的路口级含义，把配置副本转成统一
相位语义；平台同步的 cross_info / road_info 原文件不改写。
"""

from __future__ import annotations

from app.paths import PLATFORM_ONLY

# 2026-12-22 运维核对（2702736）：
#   阶段 10，平台阶段名 RL：东左转。
#   阶段 11，平台阶段名 LL：东左转 + 东右转。
#   阶段 5 的平台阶段名 U 在该口为北单放 + 东右转，仍按标准 U=(U,UTL) 理解。
# 东右转车道为 1C，lane_policy 不把它计入容量经验；两个阶段按容量方向统一为
# 东进口左转 RTL。平台原始标签保留在平台配置和调度里，不在这里改写。
PLATFORM_PHASE_ALIASES = {
    "2702736": {"RL": "RTL", "LL": "RTL"},
}


if PLATFORM_ONLY:
    PLATFORM_PHASE_ALIASES = {}


def canonical_phase(road_id, phase):
    if not isinstance(phase, str):
        return phase
    aliases = PLATFORM_PHASE_ALIASES.get(str(road_id))
    if not aliases:
        return phase
    return aliases.get(phase.strip().upper(), phase)


def canonical_program(road_id, program):
    if not isinstance(program, dict) or str(road_id) not in PLATFORM_PHASE_ALIASES:
        return program
    phases = program.get("phase")
    if not isinstance(phases, list):
        return program
    mapped = [canonical_phase(road_id, name) for name in phases]
    if mapped == phases:
        return program
    return {**program, "phase": mapped}


def canonical_programs(road_id, programs):
    if not isinstance(programs, dict) or str(road_id) not in PLATFORM_PHASE_ALIASES:
        return programs
    mapped = {key: canonical_program(road_id, state) for key, state in programs.items()}
    if all(mapped[key] is state for key, state in programs.items()):
        return programs
    return mapped


def canonical_cross_config(road_id, cross_config):
    if not isinstance(cross_config, dict) or str(road_id) not in PLATFORM_PHASE_ALIASES:
        return cross_config
    phase = cross_config.get("phase")
    if not isinstance(phase, dict):
        return cross_config
    mapped = {key: canonical_phase(road_id, value) for key, value in phase.items()}
    if mapped == phase:
        return cross_config
    return {**cross_config, "phase": mapped}
