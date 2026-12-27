"""旧模型调用者保留同名子模块属性，全部迁入 agent.models 后再移除。"""

from .openai_compatible import ChatCompletionResult, OpenAICompatibleLLMClient
from .errors import (
    ModelGatewayError, ModelDisabledError, ModelUnavailableError,
    ModelTimeoutError, ModelRequestError, ModelResponseError,
)
from .gateway import ModelGateway, as_model_gateway
from .providers import DeepSeekProvider, DisabledProvider, MockProvider, QwenProvider
from .schemas import ModelMessage, ModelRequest, ModelResponse
from . import usage
from agent.models import __all__
