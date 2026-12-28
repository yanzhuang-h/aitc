"""旧版 Qwen 工具和总控共用的单个 JSON 回复解析，禁止重复键。"""
from __future__ import annotations

import json
import re
from typing import Any

from lib._local_json_store import unique_keys


def _parse_json_response(content: str) -> Any:
    """解析模型返回的 JSON，兼容 Qwen3 思考标记与代码块包裹。

    优先直接解析；失败时剥离 ``<think>...</think>`` 思考块后重试，
    最后提取首个 JSON 对象兜底。
    """
    text = content.strip()
    if "<think>" in text:
        text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
    if text.startswith("```"):
        lines = [line for line in text.splitlines() if not line.startswith("```")]
        text = "\n".join(lines).strip()
    # 不允许同一个动作字段出现多次。先转成普通 dict 会静默保留最后一次选择。
    try:
        try:
            return json.loads(text, object_pairs_hook=unique_keys)
        except json.JSONDecodeError:
            start, end = text.find("{"), text.rfind("}")
            if 0 <= start < end and (start or end < len(text) - 1):
                return json.loads(text[start:end + 1], object_pairs_hook=unique_keys)
    except (ValueError, RecursionError):
        return None
    return None
