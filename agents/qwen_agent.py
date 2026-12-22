"""Qwen 编排层。

保留结构化动作路由，并新增基于 OpenAI 兼容模型服务的自然语言调用链。
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Mapping

from app.core.models import ToolResponse
from lib._local_json_store import unique_keys
from models import ModelRequest, as_model_gateway
from models.usage import model_stage

from .tools import DataQueryTools

logger = logging.getLogger("aitc.qwen")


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


class SymbolicDataAgent:
    """基于明确动作名称的只读数据查询 Agent。"""

    _ACTION_TO_TOOL = {
        "runtime.recent": "query_recent_runtime_data",
        "runtime.history": "query_runtime_history",
        "results.latest": "query_latest_results",
        "config.get": "query_config",
        "signal.timing.single": "generate_single_intersection_signal_timing",
    }

    def __init__(self, tools: DataQueryTools) -> None:
        self.tools = tools
        # 优先使用统一注册中心维护的动作映射，未提供时回退到内置映射
        self._action_to_tool = (
            dict(tools.actions()) if hasattr(tools, "actions") else dict(self._ACTION_TO_TOOL)
        )

    def run(self, request: Mapping[str, Any]) -> dict[str, Any]:
        action = request.get("action")
        if not isinstance(action, str):
            return self._error("action must be a string")

        tool_name = self._action_to_tool.get(action)
        if tool_name is None:
            return self._error(f"unsupported read-only action: {action}")

        arguments = request.get("arguments", {})
        if not isinstance(arguments, Mapping):
            return self._error("arguments must be an object")

        result = self.tools.invoke(tool_name, arguments)
        response = ToolResponse(
            status=result["status"],
            summary=result["summary"],
            data=result["data"],
            meta=result.get("meta", {}),
        )
        return response.with_meta(action=action, tool_name=tool_name).to_dict()

    def action_schemas(self) -> list[dict[str, Any]]:
        tool_schemas = {item["name"]: item for item in self.tools.tool_schemas()}
        return [
            {
                "action": action,
                "tool_name": tool_name,
                "parameters": tool_schemas[tool_name]["parameters"],
            }
            for action, tool_name in self._action_to_tool.items()
            if tool_name in tool_schemas
        ]

    @staticmethod
    def _error(message: str) -> dict[str, Any]:
        return ToolResponse.error(message).to_dict()


class QwenSignalTimingAgent:
    """让 Qwen 先选工具，再调用现有单路口方案工具。"""

    def __init__(self, llm_client, tools: DataQueryTools) -> None:
        self.llm_client = llm_client
        self.model_gateway = as_model_gateway(llm_client)
        self.tools = tools
        self.symbolic_agent = SymbolicDataAgent(tools)

    def run(self, request: Mapping[str, Any]) -> dict[str, Any]:
        request_text = request.get("request_text")
        cross_id = request.get("cross_id")
        if not isinstance(request_text, str) or not request_text.strip():
            return ToolResponse.error("request_text must be a non-empty string").to_dict()
        if not isinstance(cross_id, str) or not cross_id.strip():
            return ToolResponse.error("cross_id must be a non-empty string").to_dict()

        request_text = request_text.strip()
        cross_id = cross_id.strip()

        action_request = self._choose_action(request_text, cross_id)
        action = action_request.get("action")
        arguments = action_request.get("arguments")
        if not isinstance(action, str):
            action = "signal.timing.single"
        if not isinstance(arguments, Mapping):
            arguments = {}

        if action != "signal.timing.single" or arguments.get("cross_id", cross_id) != cross_id:
            return ToolResponse.error("单口试算仅允许查询指定路口的放行方案。").to_dict()
        tool_arguments = dict(arguments, cross_id=cross_id, request_text=request_text)

        tool_result = self.symbolic_agent.run({"action": action, "arguments": tool_arguments})
        answer = self._summarize_answer(request_text, cross_id, action, tool_result)
        return ToolResponse.ok(
            summary=answer,
            data={
                "request_text": request_text,
                "cross_id": cross_id,
                "action": action,
                "tool_result": tool_result,
                "answer": answer,
            },
            meta={
                "tool_name": tool_result.get("meta", {}).get("tool_name"),
                "llm_model": getattr(self.llm_client, "model", None),
            },
        ).to_dict()

    @model_stage("model.select")
    def _choose_action(self, request_text: str, cross_id: str) -> dict[str, Any]:
        messages = [
            {
                "role": "system",
                "content": (
                    "你是交通信号控制助手。只返回 JSON，对应字段为 action 和 arguments。"
                    "可用 action 仅限 signal.timing.single。"
                    "如果用户在询问某个路口的放行方案，请把 cross_id 放入 arguments。"
                ),
            },
            {
                "role": "user",
                "content": f"路口编号：{cross_id}\n需求：{request_text}",
            },
        ]
        try:
            result = self.model_gateway.invoke_sync(ModelRequest(
                messages=messages, temperature=0.2, top_p=0.9, max_tokens=512,
            ))
            parsed = _parse_json_response(result.content)
            if isinstance(parsed, dict):
                parsed.setdefault("action", "signal.timing.single")
                parsed.setdefault("arguments", {})
                return parsed
        except Exception:
            pass
        return {"action": "signal.timing.single", "arguments": {"cross_id": cross_id, "request_text": request_text}}

    @model_stage("model.summary")
    def _summarize_answer(self, request_text: str, cross_id: str, action: str, tool_result: dict[str, Any]) -> str:
        messages = [
            {
                "role": "system",
                "content": "你是交通信号方案助手。请根据工具结果，用简洁中文给出最终答案，不要输出 JSON。",
            },
            {
                "role": "user",
                "content": (
                    f"用户需求：{request_text}\n"
                    f"路口编号：{cross_id}\n"
                    f"动作：{action}\n"
                    f"工具结果：{tool_result}"
                ),
            },
        ]
        try:
            result = self.model_gateway.invoke_sync(ModelRequest(
                messages=messages, temperature=0.4, top_p=0.9, max_tokens=1024,
            ))
            if result.content.strip():
                return result.content.strip()
        except Exception:
            pass
        return tool_result.get("summary", "已生成放行方案。")


class QwenToolRouterAgent:
    """旧版自然语言入口仅兼容数据读取。需人工确认的调查统一交给总控。"""

    def __init__(self, llm_client, tools: DataQueryTools) -> None:
        self.llm_client = llm_client
        self.model_gateway = as_model_gateway(llm_client)
        self.tools = tools

    def run(self, request: Mapping[str, Any]) -> dict[str, Any]:
        request_text = request.get("request_text")
        if not isinstance(request_text, str) or not request_text.strip():
            return ToolResponse.error("request_text must be a non-empty string").to_dict()
        request_text = request_text.strip()
        cross_id = request.get("cross_id")
        cross_id = cross_id.strip() if isinstance(cross_id, str) and cross_id.strip() else None

        stages = {
            "selection": {"model": self.model_gateway.model},
            "tool": {"status": "not_run"},
            "summary": {"status": "not_run"},
        }
        choice = self._choose_tool(request_text, cross_id, stages["selection"])
        tool_name = choice.get("tool_name")
        arguments = choice.get("arguments")
        if not isinstance(tool_name, str) or not tool_name.strip():
            return ToolResponse.error("模型未能从工具中选择可用工具",meta={"stages":stages}).to_dict()
        tool_name = tool_name.strip()
        # 自主路由和未知意图兜底同样经过这里，不能只靠提示词限制模型选项。
        if tool_name not in DataQueryTools.READ_QUERIES or tool_name not in self.tools.registry:
            stages["selection"].update(status="failed", error="unknown_tool")
            return ToolResponse.error(
                "未知工具或超出旧版只读范围。请通过 /api/agent/query 确认调查计划。",
                meta={"stages": stages},
            ).to_dict()
        if not isinstance(arguments, Mapping):
            arguments = {}

        tool_arguments = dict(arguments)
        spec = next(s for s in self.tools.registry.all_specs() if s.name == tool_name)
        # 配置查询使用 cross_id，运行历史使用 intersection_id。模型不能改写宿主定位。
        if cross_id:
            if not {"cross_id", "intersection_id"}.intersection(spec.parameters["properties"]):
                stages["selection"].update(status="failed", error="unsupported_scope")
                return ToolResponse.error("该工具无法限定路口，未执行全量查询。", meta={"stages": stages}).to_dict()
            for field in ("cross_id", "intersection_id"):
                if field in spec.parameters["properties"]:
                    if tool_arguments.get(field, cross_id) != cross_id:
                        stages["selection"].update(status="failed", error="road_conflict")
                        return ToolResponse.error("模型选择与指定路口冲突，未执行查询。", meta={"stages": stages}).to_dict()
                    tool_arguments[field] = cross_id

        tool_result = self.tools.invoke(tool_name, tool_arguments)
        stages["tool"] = {
            "status": tool_result.get("status"),
            "name": tool_name,
            "arguments": {
                k: v
                for k, v in tool_arguments.items()
                if k in ("cross_id", "date", "time", "batch_id", "limit")
            },
        }
        if tool_result.get("status") == "error":
            return ToolResponse.error(
                tool_result.get("summary", "工具执行失败"), meta={"stages": stages}
            ).to_dict()
        answer = self._summarize_answer(request_text, tool_name, tool_result, stages["summary"])
        return ToolResponse.ok(
            summary=answer,
            data={
                "request_text": request_text,
                "cross_id": cross_id,
                "tool_name": tool_name,
                "tool_result": tool_result,
                "answer": answer,
            },
            meta={
                "tool_name": tool_name,
                "llm_model": getattr(self.llm_client, "model", None),"stages":stages,
            },
        ).to_dict()

    @model_stage("model.select")
    def _choose_tool(self, request_text: str, cross_id: str | None, stage: dict) -> dict[str, Any]:
        schemas = json.dumps(
            [s for s in self.tools.tool_schemas() if s["name"] in DataQueryTools.READ_QUERIES],
            ensure_ascii=False,
        )
        messages = [
            {
                "role": "system",
                "content": (
                    "你是交通信号控制助手。请根据用户需求，从下列工具中选择最合适的一个，"
                    "只返回 JSON：{\"tool_name\": \"...\", \"arguments\": {...}}。"
                    "arguments 必须与所选工具的 parameters 匹配，没有把握的参数不要填写。"
                    f"\n可用工具：\n{schemas}"
                ),
            },
            {
                "role": "user",
                "content": f"路口编号（可为空）：{cross_id or '无'}\n需求：{request_text}",
            },
        ]
        try:
            result = self.model_gateway.invoke_sync(ModelRequest(
                messages=messages, temperature=0.2, top_p=0.9, max_tokens=1024,
            ))
            parsed = _parse_json_response(result.content)
            if isinstance(parsed, dict) and isinstance(parsed.get("tool_name"), str):
                stage.update(status="ok",model=result.raw.get("model") or self.model_gateway.model)
                parsed.setdefault("arguments", {})
                return parsed
            stage.update(status="failed",error="invalid_selection")
            logger.warning("Qwen 工具选择返回无法解析")
        except Exception as exc:
            stage.update(status="failed",error=type(exc).__name__)
            logger.warning("Qwen 工具选择调用异常: %s", type(exc).__name__)
        return {"tool_name": "", "arguments": {}}

    @model_stage("model.summary")
    def _summarize_answer(
        self,
        request_text: str,
        tool_name: str,
        tool_result: dict[str, Any],
        stage: dict,
    ) -> str:
        messages = [
            {
                "role": "system",
                "content": "你是交通信号方案助手。请根据工具结果，用简洁中文给出最终答案，不要输出 JSON。",
            },
            {
                "role": "user",
                "content": (
                    f"用户需求：{request_text}\n"
                    f"所选工具：{tool_name}\n"
                    f"查询摘要：{tool_result.get('summary', '')[:512]}"
                ),
            },
        ]
        try:
            result = self.model_gateway.invoke_sync(ModelRequest(
                messages=messages, temperature=0.4, top_p=0.9, max_tokens=1024,
            ))
            if result.content.strip():
                stage.update(status="ok",source="model",model=result.raw.get("model") or self.model_gateway.model)
                return result.content.strip()
            stage.update(
                status="failed", source="tool", error="empty_summary", model=self.model_gateway.model
            )
        except Exception as exc:
            stage.update(
                status="timeout" if "timeout" in type(exc).__name__.lower() else "failed",
                source="tool",
                model=self.model_gateway.model,
                error=type(exc).__name__,
            )
        return tool_result.get("summary", "已生成结果。") if isinstance(tool_result, dict) else "已生成结果。"
