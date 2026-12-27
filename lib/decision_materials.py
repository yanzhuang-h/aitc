"""锁外冻结决策输入，保留核准底数及经验布局边界。导出失败不改变配时。"""
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json
import logging
import os
import re

from app import config_store, paths
from lib.data_ANS.experience_layout import learning_layout
from lib.data_ANS.experience_reader import load_json_cached

_BOUND = ContextVar("decision_materials", default=None)


def _approved(document):
    """只保存匹配所需字段，不转存人员备注、候选统计或宿主路径。"""
    version = document.get("version")
    if (document.get("status") != "approved" or type(version) not in (str, int)
            or not re.fullmatch(r"[\w.-]{1,128}", str(version))):
        raise ValueError("核准版本不明")
    roads = {}
    for road, signatures in document["roads"].items():
        if not re.fullmatch("[0-9]{1,20}", road):
            raise ValueError("路口编号异常")
        for key, halves in signatures.items():
            if not re.fullmatch("[A-Za-z0-9_.-]{1,128}", key):
                raise ValueError("底数配置签名异常")
            for minute, row in halves.items():
                values = row["phase_times"]
                if (not re.fullmatch(r"([01][0-9]|2[0-3]):(00|30)", minute)
                        or not isinstance(values, list) or not all(type(v) is int for v in values)):
                    raise ValueError("底数阶段时间异常")
                roads.setdefault(road, {}).setdefault(key, {})[minute] = {"phase_times": values}
    return dict(roads=roads, version=version, status="approved")


def _save(document, layout):
    if layout.invalid:
        raise ValueError("历史布局证据不完整")
    if document is None and not layout.since_ns and not layout.revoked:
        return "disabled"
    data = {"approved": _approved(document) if document is not None else None,
            "learning_layout": {"since_ns": layout.since_ns, "revoked": sorted(layout.revoked)}}
    raw = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    key = hashlib.sha256(raw).hexdigest()
    dest = paths.DATA_ROOT / "decision_materials" / (key + ".json")
    if dest.resolve() != dest.absolute():
        raise ValueError("历史材料路径异常")
    if not dest.exists():
        config_store._atomic(dest, raw)
    elif dest.read_bytes() != raw:
        raise ValueError("已有批次材料损坏")
    return key


def current_id(config_id):
    batch = _BOUND.get()
    return batch[0] if batch and batch[1] == config_id else "unknown"


def approved_document(path):
    batch = _BOUND.get()
    if batch is None:
        return load_json_cached(path) if path else None
    if batch[3] is not None:
        raise batch[3]
    return batch[2]


@contextmanager
def freeze_materials():
    """与 copy_context 同步到所有 worker。重放进程没有活动启动段，不写原始材料。"""
    from app.run_history import experience_id
    if not os.environ.get("AITC_CONFIG_ROOT") or not experience_id():
        yield
        return
    document = error = revision = None
    try:
        revision = config_store.current_id()
        if path := os.getenv("AITC_APPROVED_FINE_TURN_PATH"):
            try:
                document = load_json_cached(path)
            except (OSError, ValueError, TypeError) as exc:
                error = exc
        key = _save(document, learning_layout()) if error is None else "unknown"
    except (OSError, TypeError, ValueError, AttributeError, KeyError, RecursionError) as exc:
        key = "unknown"
        logging.getLogger(__name__).warning("decision_materials_missing reason=%s", type(exc).__name__)
    token = _BOUND.set((key, revision, document, error))
    try:
        yield
    finally:
        _BOUND.reset(token)
