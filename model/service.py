"""预检脱敏启动描述，按显式临时端口探测私有回环。不会启动模型。"""
import argparse
from contextlib import closing
from http.client import HTTPConnection, HTTPException
import json
import math
import os
from pathlib import Path
import re
from secrets import token_hex

PROFILE = Path(__file__).resolve().with_name("qwen8b.json")


def check(path=PROFILE):
    profile = json.loads(path.read_text(encoding="utf-8"))
    fixed = {
        "unit": "aitc-qwen8b", "workdir": "/srv/aitc-llm", "model": "Qwen3-8B",
        "api": "http://127.0.0.1:18093/v1", "runtime": "vLLM", "dtype": "bfloat16",
        "enable_thinking": False, "fallback": False,
    }
    fields = {"weights", "context", "max_sequences", "gpu_memory_utilization"}
    if (not isinstance(profile, dict) or profile.keys() != fixed.keys() | fields
            or any(type(profile[k]) is not type(v) or profile[k] != v for k, v in fixed.items())
            or profile["weights"] != f'{profile["workdir"]}/models/{profile["model"]}'
            or any(type(profile[k]) is not int or profile[k] < 1 for k in ("context", "max_sequences"))
            or type(profile["gpu_memory_utilization"]) is not float
            or not 0 < profile["gpu_memory_utilization"] <= 1):
        raise ValueError("profile")
    return profile


def _request(port, timeout, headers, path, body=None):
    # 不解析代理或跟随重定向。读取限制与计划 CLI 对齐。
    with closing(HTTPConnection("127.0.0.1", port, timeout=timeout)) as conn:
        raw = json.dumps(body, ensure_ascii=False).encode() if body else None
        conn.request("POST" if body else "GET", path, raw, headers)
        with conn.getresponse() as reply:
            if reply.status != 200 or reply.getheader("Content-Encoding", "identity") != "identity":
                raise ValueError("http")
            data = reply.read(65537)
            if len(data) > 65536:
                raise ValueError("size")
            return json.loads(data.decode("utf-8"))


def probe(port, timeout):
    profile = check()
    name = profile["model"]
    key = os.environ.get("AITC_MODEL_API_KEY", "")
    if (not 1024 <= port <= 65535 or 18090 <= port <= 18099
            or not math.isfinite(timeout) or not 0 < timeout <= 30
            or not re.fullmatch(r"[!-~]+", key)
            or key in (os.getenv("AITC_CORE_READ_KEY"), os.getenv("AITC_AGENT_SESSION_KEY"))
            or os.getenv("AITC_OPS_FALLBACK_MODEL") or os.getenv("AITC_OPS_FALLBACK_BASE_URL")):
        raise ValueError("private endpoint required")
    headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
    rows = _request(port, timeout, headers, "/v1/models")["data"]
    if not isinstance(rows, list) or not any(row["id"] == name for row in rows):
        raise ValueError("model")
    request_id = token_hex(16)
    result = _request(port, timeout, {**headers, "X-Request-ID": request_id}, "/v1/chat/completions", {
        "model": name, "messages": [{"role": "user", "content": '仅回复 JSON {"状态":"正常"}'}],
        "chat_template_kwargs": {"enable_thinking": False}, "response_format": {"type": "json_object"},
        "temperature": 0, "max_tokens": 32,
    })
    choice, = result["choices"]
    if (result["model"] != name or not re.fullmatch(r"[\w.-]{1,128}", result["id"], re.ASCII)
            or choice["finish_reason"] != "stop"
            or json.loads(choice["message"]["content"]) != {"状态": "正常"}):
        raise ValueError("completion")
    usage = result.get("usage")
    if usage is not None:
        usage = {k: usage[k] for k in ("prompt_tokens", "completion_tokens", "total_tokens")}
        if (any(type(n) is not int or n < 0 for n in usage.values())
                or usage["total_tokens"] != usage["prompt_tokens"] + usage["completion_tokens"]):
            raise ValueError("usage")
    return dict(model=name, request_id=request_id, response_id=result["id"], finish_reason="stop",
                usage=usage, models_http=200, completions_http=200)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    cmd = parser.add_subparsers(dest="command", required=True)
    cmd.add_parser("check")
    test = cmd.add_parser("probe")
    test.add_argument("--port", type=int, required=True)
    test.add_argument("--timeout", type=float, default=3.0)
    args = parser.parse_args()
    try:
        result = check() if args.command == "check" else probe(args.port, args.timeout)
    except TimeoutError:
        print('{"status":"timeout"}')
        return 1
    except (ValueError, TypeError, KeyError, OSError, HTTPException):
        print('{"status":"invalid_or_unavailable"}')
        return 1
    print(json.dumps(dict(status="ok", **result)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
