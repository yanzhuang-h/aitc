"""明确区分关闭、传输故障与响应契约问题，保留原异常链。"""


class ModelGatewayError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class ModelDisabledError(ModelGatewayError):
    """当前配置未启用模型；不能伪造模型调用成功。"""


class ModelUnavailableError(ModelGatewayError):
    """模型服务网络或 HTTP 故障。"""


class ModelTimeoutError(ModelUnavailableError):
    """原传输层的超时，或服务端明确报告超时。"""


class ModelRequestError(ModelGatewayError):
    """请求在本地构造失败，未发起传输。"""


class ModelResponseError(ModelGatewayError):
    """服务响应不是约定的 JSON/文本结构。"""


def is_transport_timeout(error: Exception) -> bool:
    """网关与用量记录共用同一判定。urllib 可能把 socket 超时包在 URLError.reason。"""
    cause = error.__cause__
    return (getattr(error, "status_code", None) in (408, 504) or isinstance(error, TimeoutError)
            or isinstance(getattr(cause, "reason", cause), TimeoutError))
