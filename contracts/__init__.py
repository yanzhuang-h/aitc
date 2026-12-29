"""跨服务报文定义。只依赖标准库，不装配服务。"""
import json


def unique_keys(pairs):
    """供 object_pairs_hook 逐层检查。错误信息不回显键或值。"""
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate JSON key")
    return data


def decode_object(text: str) -> dict:
    """只读查询和桥接证据必须是键唯一的 JSON 对象。"""
    value = json.loads(text, object_pairs_hook=unique_keys)
    if not isinstance(value, dict):
        raise ValueError("Request body must be an object")
    return value
