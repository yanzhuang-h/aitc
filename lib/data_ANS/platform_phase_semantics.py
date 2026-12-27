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
    return aliases.get(_physical_label(phase), phase)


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


def _physical_label(value):
    """统一原始标签的书写，保留不同物理放行之间的区别。"""
    return value.strip().upper() if isinstance(value, str) else value


class StageIdentityError(ValueError):
    """同一容量方向可以对应不同的物理放行，不能借用另一阶段的边界。"""


def verify_alias_stages(road_id, program, stages, programs, cross):
    """以原始方案的有序标签匹配独立的物理周期，不能用本次时段表自证阶段身份。"""
    aliases = PLATFORM_PHASE_ALIASES.get(str(road_id))
    if not aliases:
        return
    if not isinstance(cross, dict) or not isinstance(programs, dict):
        raise StageIdentityError("missing_physical_stage_evidence")
    phase = cross.get("phase", {})
    state = programs.get(program, {})
    names = state.get("phase", []) if isinstance(state, dict) else []
    if not isinstance(phase, dict) or not isinstance(names, list):
        raise StageIdentityError("missing_physical_stage_evidence")
    expected = tuple(_physical_label(name) for name in names if name)
    phase = {stage: _physical_label(name) for stage, name in phase.items()}
    actual = tuple(phase.get(stage) for stage in stages)
    if not any(name in aliases or name in aliases.values() for name in (*expected, *actual)
               if isinstance(name, str)):
        return
    # 容量归一后的 RTL 不能区分 RL 和 LL，必须先拿到两份原始标签。
    if not expected or any(name is None or name in aliases.values() for name in (*expected, *actual)):
        raise StageIdentityError("missing_physical_stage_evidence")
    if actual != expected:
        raise StageIdentityError("physical_stage_label_mismatch")
    cycles = cross.get("Cycle", cross.get("zhouqi"))
    if not isinstance(cycles, list):
        raise StageIdentityError("missing_physical_stage_evidence")
    # 多个方案可有完全相同的原链。按阶段号去重，不能把两个 UD 当作同一阶段。
    matches = {
        tuple(map(str, row)) for row in cycles
        if isinstance(row, list) and all(type(n) in (int, str) for n in row)
        and tuple(phase.get(str(n)) for n in row) == expected
    }
    if len(matches) != 1:
        raise StageIdentityError("ambiguous_physical_stage_chain" if matches else "missing_physical_stage_evidence")
    if tuple(stages) not in matches:
        raise StageIdentityError("physical_stage_order_mismatch")
