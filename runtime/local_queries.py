"""本机单用户查证的 HTTP 入口。只接受授权查询和观测页面，不接收交通上报。"""

import re

from .http_server import HttpRuntimeServer


class LocalQueries(HttpRuntimeServer):
    def _build_handler(self):
        authorize = self._session_scope

        # 编译扩展中，嵌套类的基类表达式无法可靠取得零参数 super 所需的闭包。
        base = HttpRuntimeServer._build_handler(self)

        class LocalHandler(base):
            def parse_request(self):
                if not base.parse_request(self):
                    return False
                # 原服务接受任意路径上报数据。必须在分派之前拒绝其他方法和路径。
                if self.command == "GET" and self.path.partition("?")[0] in ("/ops", "/api/agent/observability"):
                    return True
                if self.command != "POST" or self.path != "/api/agent/query":
                    self._send_json(404, {"error": "本地仅开放只读查询与观测"})
                    return False
                if authorize(self.headers) is None:
                    self._send_json(401, {"error": "需要有效的本机令牌"})
                    return False
                lengths = self.headers.get_all("Content-Length", [])
                if (
                    "Transfer-Encoding" in self.headers or len(lengths) != 1
                    or not re.fullmatch("[0-9]{1,5}", lengths[0])
                    or not 1 <= int(lengths[0]) <= 65536
                ):
                    self._send_json(400, {"error": "请提交不超过 64 KiB 的 JSON 请求"})
                    return False
                return True

            def _read_json_body(self):
                try:
                    return base._read_json_body(self)
                except (UnicodeDecodeError, RecursionError):
                    self._send_json(400, {"error": "请求不是有效的 UTF-8 JSON"})

            def _post_body(self, path, body):
                if not isinstance(body, dict) or body.get("intent") != "ops_query":
                    self._send_json(400, {"error": "本地只支持 ops_query"})
                    return
                self._handle_ops_query(body)

            def log_message(self, format, *args):
                pass  # 不记录被拒请求的路径、凭据或原文。

        return LocalHandler
