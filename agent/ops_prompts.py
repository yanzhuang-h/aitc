"""只读总控的提示词资源。索引和文字来自本地固定文件，查询参数不能指定路径。"""

from functools import cache
from hashlib import sha256
from pathlib import Path
import re
from string import Template


_PROMPTS = Path(__file__).with_name("ops_prompts.md")
TIMING_SKILL = "aitc-timing-evidence"
_SKILL = _PROMPTS.parent / "skills" / TIMING_SKILL / "SKILL.md"


def resource_digests():
    """保留历史报告键。指纹直接取当前加载器使用的两份文件。"""
    return {
        "agents/ops_prompts.md": sha256(_PROMPTS.read_bytes()).hexdigest(),
        "agents/skills/aitc-timing-evidence/SKILL.md": sha256(_SKILL.read_bytes()).hexdigest(),
    }


class PromptUnavailable(ValueError):
    """资源缺失或格式错误，供查询追踪区分模型故障。"""


@cache
def _blocks(path):
    # 只读取标记的代码块，开发说明、历史示例和技能元数据都留在文档中。
    text = path.read_text(encoding="utf-8")
    blocks = {}
    for key, body in re.findall(r"^```prompt ([a-z_]+)\n(.*?)^```[ \t]*$", text, re.M | re.S):
        if key in blocks or not body.strip() or "```" in body:
            raise PromptUnavailable(key)
        blocks[key] = Template(body.strip())
    return blocks


def prompt(key, *, skill=False, **values):
    try:
        return _blocks(_SKILL if skill else _PROMPTS)[key].substitute(values)
    except (OSError, KeyError, ValueError) as exc:
        raise PromptUnavailable(key) from exc


def selection(ordered):
    return (prompt("select_first") if ordered else "") + prompt("select")
