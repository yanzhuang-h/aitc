"""互联网路口 RID 方向配置（整体覆盖保存）。

对应文档「online 路口配置」：
    GET  /online_intersection_config?Cross_id=1100308
    GET  /online_intersection_config
    POST /online_intersection_config/update

配置写入 lib/online_intersection_config.json，运行时由 Lambdas
优先读取该文件、缺省回退到代码内置映射，因此编译发布后仍然可改。
"""

import copy
import os
from app import config_store
from contextlib import nullcontext

from lib._local_json_store import read_json_object, unique_keys, write_json_object
from lib.data_ANS.experience_pool import pool_update_lock as file_update_lock


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ONLINE_CONFIG_PATH = str(config_store.config_path("lib/online_intersection_config.json", os.path.join(BASE_DIR, "online_intersection_config.json")))


class OnlineConfigReadError(ValueError):
    """现有 RID 配置不可读，不能按空表处理。"""


def _normalize_cross_id(value):
    if value is None or isinstance(value, bool):
        raise ValueError("Cross_id is required")
    cross_id = str(value).strip()
    if not cross_id.isdigit():
        raise ValueError("Cross_id must be numeric")
    return cross_id


def _normalize_rid_list(value, *, stored=False):
    if not isinstance(value, list):
        raise ValueError("rid_list must be a list")

    normalized = []
    seen = set()
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise ValueError(f"rid_list[{index}] must be a JSON object")
        if any(isinstance(item.get(key), (dict, list, bool)) for key in ("rid", "direction")):
            raise ValueError(f"rid_list[{index}] invalid rid or direction")
        rid = str(item.get("rid", "") or "").strip()
        direction = str(item.get("direction", "") or "").strip()
        if not rid:
            raise ValueError(f"rid_list[{index}].rid is required")
        # 旧生成器用 None 标记未知方向。保留原值，不允许新提交继续写入。
        if stored and "direction" in item and item["direction"] is None:
            direction = None
        elif not direction:
            raise ValueError(f"rid_list[{index}].direction is required")
        if rid in seen:
            raise ValueError(f"duplicated rid: {rid}")
        seen.add(rid)
        normalized.append({"rid": rid, "direction": direction})
    return normalized


def _file_label():
    if config_store.root_path():
        return "lib/online_intersection_config.json"
    return os.path.relpath(ONLINE_CONFIG_PATH, os.path.dirname(BASE_DIR)).replace(os.sep, "/")


def load_online_overrides():
    """供 Lambdas 运行时读取，异常时沿用内置映射。"""
    try:
        return read_json_object(ONLINE_CONFIG_PATH)
    except (OSError, ValueError):
        return {}


def _read_for_api():
    # 更新和删除都会重写全表。逐口校验但保留原字段，避免覆盖其他路口的配置。
    try:
        data = read_json_object(ONLINE_CONFIG_PATH, object_pairs_hook=unique_keys)
        for cross_id, rows in data.items():
            if _normalize_cross_id(cross_id) != cross_id:
                raise ValueError("invalid Cross_id")
            _normalize_rid_list(rows, stored=True)
        return data
    except OSError as error:
        raise OnlineConfigReadError(f"RID 配置读取失败 ({type(error).__name__})") from error
    except ValueError as error:
        raise OnlineConfigReadError(f"RID 配置格式错误，{error}") from error


def _default_rows(cross_id):
    """代码内置的 RID 映射（发布包中由 Lambdas 提供）。"""
    try:
        from Lambdas import intersection_to_rid_lambda
    except Exception:
        return []
    return [
        {"rid": str(rid), "direction": str(direction)}
        for rid, direction in intersection_to_rid_lambda.get(str(cross_id), [])
    ]


def get_online_config(cross_id):
    cross_id = _normalize_cross_id(cross_id)
    data = _read_for_api()
    rows = data.get(cross_id)
    if rows is None:
        rows = _default_rows(cross_id)
    return {
        "code": 0,
        "status": "success",
        "Cross_id": cross_id,
        "rid_list": copy.deepcopy(rows),
    }


def list_online_configs():
    data = _read_for_api()
    cross_ids = set(data)
    try:
        from Lambdas import intersection_to_rid_lambda
        cross_ids.update(str(cross_id) for cross_id in intersection_to_rid_lambda)
    except Exception:
        pass

    items = []
    for cross_id in sorted(cross_ids):
        rows = data.get(cross_id)
        if rows is None:
            rows = _default_rows(cross_id)
        items.append({
            "code": 0,
            "status": "success",
            "Cross_id": cross_id,
            "rid_list": copy.deepcopy(rows),
        })
    return items


def _mutation_error(error):
    reason = f"RID 配置存储失败 ({type(error).__name__})" if isinstance(error, OSError) else str(error)
    return {
        "code": 1, "status": "error", "saved": False, "reason": reason,
        "error_type": "storage" if isinstance(error, (OSError, OnlineConfigReadError)) else "validation",
    }


def _mutation_lock(dry_run):
    # ponytail: 单文件整体替换，协作进程锁住整个读改写。无版本号的同口提交按顺序覆盖，
    # 客户端要识别过期重试时需双方约定版本前置条件。预览仅读，不创建锁文件。
    return nullcontext() if dry_run else file_update_lock(ONLINE_CONFIG_PATH)


def validate_and_save_online_config(payload, dry_run=False):
    try:
        if not isinstance(payload, dict):
            raise ValueError("payload must be a JSON object")
        cross_id = _normalize_cross_id(payload.get("Cross_id"))
        rid_list = _normalize_rid_list(payload.get("rid_list"))

        with config_store.mutation("http.online", dry_run), _mutation_lock(dry_run):
            data = _read_for_api()
            if not dry_run:
                data[cross_id] = rid_list
                write_json_object(ONLINE_CONFIG_PATH, data)

        return {
            "code": 0,
            "status": "validated" if dry_run else "success",
            "saved": not dry_run,
            "message": "validation success" if dry_run else "save success",
            "Cross_id": cross_id,
            "file": _file_label(),
            "display_after_save": {
                "method": "GET",
                "url": f"/online_intersection_config?Cross_id={cross_id}",
                "frontend_target": "refresh detail table from response.rid_list",
            },
        }
    except (OSError, ValueError) as error:
        return _mutation_error(error)


def delete_online_config(cross_id, dry_run=False):
    try:
        cross_id = _normalize_cross_id(cross_id)
        with config_store.mutation("http.online", dry_run), _mutation_lock(dry_run):
            data = _read_for_api()
            existed = cross_id in data
            if existed and not dry_run:
                del data[cross_id]
                write_json_object(ONLINE_CONFIG_PATH, data)

        return {
            "code": 0,
            "status": "validated" if dry_run else "success",
            "saved": not dry_run,
            "deleted": existed,
            "Cross_id": cross_id,
            "file": _file_label(),
        }
    except (OSError, ValueError) as error:
        return _mutation_error(error)
