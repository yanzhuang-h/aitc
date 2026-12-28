"""独立回环进程。只返回合成健康检查或单口只读查询计划，不读取业务数据。"""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
from secrets import token_hex
from time import sleep


class Stub(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, status, body):
        data = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def authorized(self):
        return self.headers.get("Authorization") == "Bearer " + self.server.key

    def do_GET(self):
        if not self.authorized() or self.path != "/v1/models":
            return self.reply(403, {})
        print(json.dumps(dict(path=self.path, model=self.server.model)), flush=True)
        model = "wrong" if self.server.mode == "wrong_list" else self.server.model
        self.reply(200, dict(data=[dict(id=model, object="model")], object="list"))

    def do_POST(self):
        if not self.authorized() or self.path != "/v1/chat/completions":
            return self.reply(403, {})
        cid = self.headers.get("X-Request-ID", "")
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 65536:
                return self.reply(413, {})
            raw = self.rfile.read(size)
            body = json.loads(raw.decode())
            schema = body.get("response_format", {}).get("type")
            chinese = any(0x4e00 <= ord(c) <= 0x9fff for c in raw.decode())
            if (not re.fullmatch("[a-f0-9]{32}", cid) or body["model"] != self.server.model
                    or body["chat_template_kwargs"]["enable_thinking"] is not False or not chinese
                    or "response_format" in body.get("extra_body", {})
                    or schema not in ("json_object", "json_schema", None)):
                return self.reply(400, {})
        except (AttributeError, ValueError, TypeError, KeyError):
            return self.reply(400, {})
        mode = self.server.mode
        # 使用网关允许记录的合成回执格式，保持响应与接收端回执可核对。
        rid = "chatcmpl-" + re.sub(r"[^A-Za-z0-9]", "", self.server.identity) + token_hex(12)
        print(json.dumps(dict(path=self.path, authorized=True, model=self.server.model, call_id=cid,
                              response_id=None if mode in ("busy", "timeout") else rid,
                              schema=schema, chinese=chinese, thinking=False, nested=False)), flush=True)
        if mode == "timeout":
            sleep(10)
            return
        if mode == "busy":
            return self.reply(503, {})
        smoke = body.get("messages") == [{"role": "user", "content": '仅回复 JSON {"状态":"正常"}'}]
        answer = {"状态": "正常"} if smoke else {"goals": ["query_latest_plan"]}
        msg = {"role": "assistant", "content": json.dumps(answer, ensure_ascii=False)}
        choice = dict(message=None if mode == "malformed" else msg,
                      finish_reason="length" if mode == "length" else "stop")
        res = dict(id=rid, model="wrong" if mode == "wrong_reply" else self.server.model, choices=[choice])
        if mode != "missing":
            res["usage"] = dict(prompt_tokens=11, completion_tokens=7, total_tokens=18)
        self.reply(200, res)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--port", type=int, default=0)
    cli.add_argument("--identity", default="stub")
    cli.add_argument("--model", default="Qwen3-8B")
    cli.add_argument("--mode", choices=("normal", "wrong_list", "wrong_reply", "missing", "malformed",
                                        "timeout", "busy", "length"), default="normal")
    args = cli.parse_args()
    key = os.environ.get("AITC_MODEL_API_KEY", "")
    if (not re.fullmatch(r"[!-~]+", key) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,24}", args.identity)
            or not re.fullmatch(r"[a-zA-Z0-9._-]{1,64}", args.model)
            or args.port and (args.port < 1024 or args.port > 65535 or 18090 <= args.port <= 18099)):
        cli.error("需要私有端口、合成身份和临时凭据")
    with ThreadingHTTPServer(("127.0.0.1", args.port), Stub) as server:
        server.identity, server.model, server.mode, server.key = args.identity, args.model, args.mode, key
        print(json.dumps(dict(port=server.server_port)), flush=True)
        server.serve_forever()
