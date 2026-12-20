"""OpenAI-compatible chat completion client.

This adapter keeps AITC independent from local torch/transformers versions.
It can talk to vLLM, SGLang, DashScope-compatible gateways, or any service
that exposes `/v1/chat/completions`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import time
from typing import Any, Literal, Mapping, Sequence
from urllib import error, request

from .errors import ModelRequestError
from .schemas import ChatCompletionEnvelope
from .usage import model_attempt, response_fields


@dataclass(frozen=True, slots=True)
class ChatCompletionResult:
    """Normalized chat result returned to the agent layer."""

    content: str
    reasoning_content: str | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)


class LLMServiceError(RuntimeError):
    """LLM 服务调用失败，携带可选的 HTTP 状态码（网络错误为 None）。"""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


# 可重试的 HTTP 状态码：限流与服务端临时错误
_RETRYABLE_HTTP_CODES = {429, 500, 502, 503, 504}


class OpenAICompatibleLLMClient:
    """Small dependency-free client for OpenAI-compatible model services."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8000/v1",
        model: str = "Qwen3-0.6B",
        api_key: str = "EMPTY",
        timeout_seconds: float = 60,
        default_max_tokens: int = 1024,
        enable_thinking: bool = False,
        max_retries: int = 2,
        api_style: Literal["qwen", "deepseek"] = "qwen",
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.timeout_seconds = timeout_seconds
        self.default_max_tokens = default_max_tokens
        self.enable_thinking = enable_thinking
        self.max_retries = max_retries
        if api_style not in {"qwen", "deepseek"}:
            raise ValueError("unsupported model API style")
        self.api_style = api_style

    def chat(
        self,
        messages: Sequence[Mapping[str, str]],
        temperature: float = 0.7,
        top_p: float = 0.8,
        max_tokens: int | None = None,
        extra_body: Mapping[str, Any] | None = None,
        max_retries: int | None = None,
        timeout_seconds: float | None = None,
    ) -> ChatCompletionResult:
        """发送对话请求；对限流/服务端错误/网络错误做退避重试。"""
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [dict(message) for message in messages],
            "temperature": temperature,
            "top_p": top_p,
            "max_tokens": max_tokens or self.default_max_tokens,
        }
        if self.api_style == "deepseek":
            # urllib 直接发送 JSON，SDK 的 extra_body 内容应放在请求顶层。
            payload["thinking"] = {"type": "enabled" if self.enable_thinking else "disabled"}
            if extra_body:
                payload.update(dict(extra_body))
        else:
            if self.enable_thinking:
                payload["extra_body"] = {"enable_thinking": True}
            # 显式关闭 Qwen3 思考块，防止工具 JSON 的输出预算被占用。
            payload["chat_template_kwargs"] = {"enable_thinking": self.enable_thinking}
            if extra_body:
                # vLLM 在 HTTP 顶层识别 response_format，保留其余既有扩展字段的位置。
                extra = dict(extra_body)
                if "response_format" in extra:
                    payload["response_format"] = extra.pop("response_format")
                if extra:
                    payload.setdefault("extra_body", {}).update(extra)

        retries = self.max_retries if max_retries is None else max_retries
        try:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        except (TypeError, ValueError, OverflowError) as exc:
            raise ModelRequestError("无法序列化模型请求") from exc
        attempt = 0
        while True:
            try:
                req = request.Request(
                    self.base_url + "/chat/completions", data=body, headers=self._headers(), method="POST"
                )
            except ValueError as exc:
                raise ModelRequestError("模型请求地址无效") from exc
            try:
                with model_attempt(self, attempt + 1) as observation:
                    response = self._open_json(req, timeout_seconds=timeout_seconds, observation=observation)
                    response_fields(observation, response)
                    message = ChatCompletionEnvelope.model_validate(response).choices[0].message
                break
            except LLMServiceError as exc:
                if attempt >= retries or not self._is_retryable(exc.status_code):
                    raise
                attempt += 1
                time.sleep(0.5 * (2 ** (attempt - 1)))

        return ChatCompletionResult(
            content=message.content or "",
            reasoning_content=message.reasoning_content,
            raw=response,
        )

    def list_models(self) -> Mapping[str, Any]:
        return self._get_json("/models")

    def _get_json(self, path: str) -> Mapping[str, Any]:
        req = request.Request(
            self.base_url + path,
            headers=self._headers(),
            method="GET",
        )
        return self._open_json(req)

    def _open_json(
        self, req: request.Request, *, timeout_seconds: float | None = None, observation: dict | None = None,
    ) -> Mapping[str, Any]:
        try:
            with request.urlopen(req, timeout=self.timeout_seconds if timeout_seconds is None else timeout_seconds) as response:
                if observation is not None and isinstance(status := getattr(response, "status", None), int):
                    observation["http_status"] = int(status)
                return json.loads(response.read().decode("utf-8"))
        except error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise LLMServiceError(
                f"LLM service returned HTTP {exc.code}: {detail}",
                status_code=exc.code,
            ) from exc
        except error.URLError as exc:
            raise LLMServiceError(f"LLM service is unavailable: {exc.reason}") from exc

    @staticmethod
    def _is_retryable(status_code: int | None) -> bool:
        """网络错误（无状态码）与限流/服务端临时错误可重试，其余不重试。"""
        if status_code is None:
            return True
        return status_code in _RETRYABLE_HTTP_CODES

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
