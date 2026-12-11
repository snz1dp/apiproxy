# /*********************************************
#                    _ooOoo_
#                   o8888888o
#                   88" . "88
#                   (| -_- |)
#                   O\  =  /O
#                ____/`---'\____
#              .'  \\|     |//  `.
#             /  \\|||  :  |||//  \
#            /  _||||| -:- |||||-  \
#            |   | \\\  -  /// |   |
#            | \_|  ''\---/''  |   |
#            \  .-\__  `-`  ___/-. /
#          ___`. .'  /--.--\  `. . __
#       ."" '<  `.___\_<|>_/___.'  >'"".
#      | | :  `- \`.;`\ _ /`;.`/ - ` : | |
#      \  \ `-.   \_ __\ /__ _/   .-` /  /
# ======`-.____`-.___\_____/___.-`____.-'======
#                    `=---='

# ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
#            佛祖保佑       永无BUG
#            心外无法       法外无心
#            三宝弟子       三德子宏愿
# *********************************************/

import time
import asyncio
from datetime import datetime
from functools import partial
from typing import Any, Mapping, Callable
import anyio
from fastapi.responses import StreamingResponse
import shortuuid
from typing import Optional, Any, Dict, List, Literal, Union, Generic, TypeVar
from uuid import UUID
from pydantic import BaseModel, ConfigDict, Field, field_validator
from openaiproxy.services.database.models.node.model import ModelType, ProtocolType, QuotaResetCycle
from starlette._utils import collapse_excgroups
from starlette.responses import ContentStream
from starlette.background import BackgroundTask
from starlette.requests import ClientDisconnect
from starlette.types import Receive, Scope, Send

T = TypeVar('T')


def normalize_allowed_models(value: Optional[List[str]]) -> Optional[List[str]]:
    """标准化模型白名单，空结果统一视为不限制。"""
    if value is None:
        return None

    normalized_models: list[str] = []
    seen_models: set[str] = set()
    for model_name in value:
        if not isinstance(model_name, str):
            continue
        stripped_name = model_name.strip()
        if not stripped_name or stripped_name in seen_models:
            continue
        seen_models.add(stripped_name)
        normalized_models.append(stripped_name)

    return normalized_models or None

class DisconnectHandlerStreamingResponse(StreamingResponse):
    """Streaming response that runs disconnect and background hooks reliably."""

    def __init__(
        self,
        content: ContentStream,
        status_code: int = 200,
        headers: Mapping[str, str] | None = None,
        media_type: str | None = None,
        background: BackgroundTask | None = None,
        on_disconnect: Callable | None = None,
    ):
        # 保留原始内容引用，用于在异步包装器关闭后显式关闭同步生成器
        self._raw_content = content
        super().__init__(content, status_code, headers, media_type, background)
        self.on_disconnect = on_disconnect

    async def _run_on_disconnect(self) -> None:
        """Invoke the disconnect callback once the client connection is gone."""
        if self.on_disconnect is None:
            return
        coro = self.on_disconnect()
        if asyncio.iscoroutine(coro):
            await coro

    async def _close_body_iterator(self) -> None:
        """Close the streaming iterator so generator-finally blocks can flush state."""
        async_close = getattr(self.body_iterator, 'aclose', None)
        if callable(async_close):
            await async_close()
        else:
            close = getattr(self.body_iterator, 'close', None)
            if callable(close):
                close()

        # 显式关闭原始同步生成器，确保其 except/finally 块能够执行。
        # 当 body_iterator 是 iterate_in_threadpool 包装的异步生成器时，
        # 仅关闭异步包装器不会立即关闭底层的同步生成器。
        if self._raw_content is not None and self._raw_content is not self.body_iterator:
            sync_close = getattr(self._raw_content, 'close', None)
            if callable(sync_close):
                try:
                    sync_close()
                except ValueError:  # noqa: PERF203
                    # 生成器正在线程池中执行 next()，无法立即关闭，
                    # 此时流数据已在处理中，不应视为客户端断连
                    pass

    async def listen_for_disconnect(self, receive: Receive) -> None:
        """Wait for the ASGI disconnect event without invoking the callback.

        断连回调不在此处触发，而是由 task group 退出后统一通过
        _close_body_iterator 关闭生成器，让生成器内部的
        except GeneratorExit 分支根据 stream_completed 状态自行判断
        是否需要记录断连错误，避免流已正常完成时的竞态误报。
        """
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                break

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Ensure background finalization still runs when streaming aborts early."""
        spec_version = tuple(map(int, scope.get("asgi", {}).get("spec_version", "2.0").split(".")))
        disconnect_cause: OSError | None = None

        try:
            if spec_version >= (2, 4):
                try:
                    await self.stream_response(send)
                except OSError as exc:
                    disconnect_cause = exc
                    await self._close_body_iterator()
                    await self._run_on_disconnect()
            else:
                stream_finished = False
                with collapse_excgroups():
                    async with anyio.create_task_group() as task_group:

                        async def wrap(func: Callable[[], Any]) -> None:
                            await func()
                            task_group.cancel_scope.cancel()

                        async def guarded_stream() -> None:
                            nonlocal stream_finished
                            await self.stream_response(send)
                            stream_finished = True

                        task_group.start_soon(wrap, partial(guarded_stream))
                        await wrap(partial(self.listen_for_disconnect, receive))

                # task group 退出后统一关闭 body iterator：
                # - 若流已正常完成，生成器已耗尽，close() 为空操作，不会误记断连
                # - 若客户端在流式传输中途断开，生成器仍挂起，close() 触发
                #   GeneratorExit，由生成器内部的 except 分支判断并记录错误
                await self._close_body_iterator()
                # 仅在流未正常完成时触发断连回调，避免流完成后的正常断连被误记
                if not stream_finished:
                    await self._run_on_disconnect()
        finally:
            if self.background is not None:
                await self.background()

        if disconnect_cause is not None:
            raise ClientDisconnect() from disconnect_cause

class ModelPermission(BaseModel):
    """Model permissions."""
    id: str = Field(default_factory=lambda: f'modelperm-{shortuuid.random()}')
    object: str = 'model_permission'
    created: int = Field(default_factory=lambda: int(time.time()))
    allow_create_engine: bool = False
    allow_sampling: bool = True
    allow_logprobs: bool = True
    allow_search_indices: bool = True
    allow_view: bool = True
    allow_fine_tuning: bool = False
    organization: str = '*'
    group: Optional[str] = None
    is_blocking: bool = False


class ModelCard(BaseModel):
    """Model cards."""
    id: str
    object: str = 'model'
    created: int = Field(default_factory=lambda: int(time.time()))
    owned_by: str = 'apiproxy'
    root: Optional[str] = None
    parent: Optional[str] = None
    permission: List[ModelPermission] = []


class ModelList(BaseModel):
    """Model list consists of model cards."""
    object: str = 'list'
    data: List[ModelCard] = []


class UsageInfo(BaseModel):
    """Usage information."""
    prompt_tokens: int = 0
    total_tokens: int = 0
    completion_tokens: Optional[int] = 0


class Function(BaseModel):
    """Function descriptions."""
    description: Optional[str] = Field(default=None, examples=[None])
    name: str
    parameters: Optional[object] = None


class Tool(BaseModel):
    """Function wrapper."""
    type: str = Field(default='function', examples=['function'])
    function: Function


class ToolChoiceFuncName(BaseModel):
    """The name of tool choice function."""
    name: str


class ToolChoice(BaseModel):
    """The tool choice definition."""
    function: ToolChoiceFuncName
    type: Literal['function'] = Field(default='function',
                                      examples=['function'])


class StreamOptions(BaseModel):
    """The stream options."""
    include_usage: Optional[bool] = False


class JsonSchema(BaseModel):
    name: str
    # description is not used since it depends on model
    description: Optional[str] = None
    # use alias since pydantic does not support the OpenAI key `schema`
    json_schema: Optional[Dict[str, Any]] = Field(
        default=None,
        alias='schema',
        examples=[None]
    )
    # strict is not used
    strict: Optional[bool] = False


class ResponseFormat(BaseModel):
    # regex_schema is extended by apiproxy to support regex output
    type: Literal['text', 'json_object', 'json_schema', 'regex_schema']
    json_schema: Optional[JsonSchema] = None
    regex_schema: Optional[str] = None


class ChatCompletionRequest(BaseModel):
    """Chat completion request."""

    model_config = ConfigDict(extra='allow')

    model: str
    # yapf: disable
    messages: Union[str, List[Dict[str, Any]]] = Field(
        examples=[[{'role': 'user', 'content': 'hi'}]]
    )  # noqa
    temperature: Optional[float] = 0.7
    top_p: Optional[float] = 1.0
    tools: Optional[List[Tool]] = Field(default=None, examples=[None])
    tool_choice: Optional[Union[
        ToolChoice, Literal['auto', 'required', 'none']
    ]] = Field(default=None, examples=['none'])  # noqa
    logprobs: Optional[bool] = False
    top_logprobs: Optional[int] = None
    n: Optional[int] = 1
    logit_bias: Optional[Dict[str, float]] = Field(default=None, examples=[None])  # noqa
    max_tokens: Optional[int] = Field(default=None, examples=[None])
    stop: Optional[Union[str, List[str]]] = Field(default=[], examples=[None])  # noqa
    # yapf: enable
    stream: Optional[bool] = False
    stream_options: Optional[StreamOptions] = Field(default=None,
                                                    examples=[None])
    presence_penalty: Optional[float] = 0.0
    frequency_penalty: Optional[float] = 0.0
    user: Optional[str] = None
    response_format: Optional[ResponseFormat] = Field(default=None,
                                                      examples=[None])  # noqa
    # additional argument of apiproxy
    repetition_penalty: Optional[float] = 1.0
    session_id: Optional[Union[int, str]] = None
    ignore_eos: Optional[bool] = False
    skip_special_tokens: Optional[bool] = True
    spaces_between_special_tokens: Optional[bool] = True
    top_k: Optional[int] = 40
    seed: Optional[int] = None
    min_new_tokens: Optional[int] = Field(default=None, examples=[None])
    min_p: float = 0.0


class FunctionResponse(BaseModel):
    """Function response."""
    name: str
    arguments: str


class ToolCall(BaseModel):
    """Tool call response."""
    id: str
    type: Literal['function'] = 'function'
    function: FunctionResponse


class ChatMessage(BaseModel):
    """Chat messages."""
    role: str
    content: str
    tool_calls: Optional[List[ToolCall]] = Field(default=None, examples=[None])


class LogProbs(BaseModel):
    text_offset: List[int] = Field(default_factory=list)
    token_logprobs: List[Optional[float]] = Field(default_factory=list)
    tokens: List[str] = Field(default_factory=list)
    top_logprobs: Optional[List[Optional[Dict[str, float]]]] = None


class TopLogprob(BaseModel):
    token: str
    bytes: Optional[List[int]] = None
    logprob: float


class ChatCompletionTokenLogprob(BaseModel):
    token: str
    bytes: Optional[List[int]] = None
    logprob: float
    top_logprobs: List[TopLogprob]


class ChoiceLogprobs(BaseModel):
    content: Optional[List[ChatCompletionTokenLogprob]] = None


class ChatCompletionResponseChoice(BaseModel):
    """Chat completion response choices."""
    index: int
    message: ChatMessage
    logprobs: Optional[ChoiceLogprobs] = None
    finish_reason: Optional[Literal['stop', 'length', 'tool_calls',
                                    'error']] = None


class ChatCompletionResponse(BaseModel):
    """Chat completion response."""
    id: str = Field(default_factory=lambda: f'chatcmpl-{shortuuid.random()}')
    object: str = 'chat.completion'
    created: int = Field(default_factory=lambda: int(time.time()))
    model: str
    choices: List[ChatCompletionResponseChoice]
    usage: UsageInfo


class DeltaMessage(BaseModel):
    """Delta messages."""
    role: Optional[str] = None
    content: Optional[str] = None


class ChatCompletionResponseStreamChoice(BaseModel):
    """Chat completion response stream choice."""
    index: int
    delta: DeltaMessage
    logprobs: Optional[ChoiceLogprobs] = None
    finish_reason: Optional[Literal['stop', 'length']] = None


class ChatCompletionStreamResponse(BaseModel):
    """Chat completion stream response."""
    id: str = Field(default_factory=lambda: f'chatcmpl-{shortuuid.random()}')
    object: str = 'chat.completion.chunk'
    created: int = Field(default_factory=lambda: int(time.time()))
    model: str
    choices: List[ChatCompletionResponseStreamChoice]
    usage: Optional[UsageInfo] = None


class CompletionRequest(BaseModel):
    """Completion request."""

    model_config = ConfigDict(extra='allow')

    model: str
    prompt: Union[str, List[Any]]
    suffix: Optional[str] = None
    temperature: Optional[float] = 0.7
    n: Optional[int] = 1
    logprobs: Optional[int] = None
    max_tokens: Optional[int] = 16
    stop: Optional[Union[str, List[str]]] = Field(
        default=None,
        examples=[None]
    )
    stream: Optional[bool] = False
    stream_options: Optional[StreamOptions] = Field(
        default=None,
        examples=[None]
    )
    top_p: Optional[float] = 1.0
    echo: Optional[bool] = False
    presence_penalty: Optional[float] = 0.0
    frequency_penalty: Optional[float] = 0.0
    user: Optional[str] = None
    # additional argument of apiproxy
    repetition_penalty: Optional[float] = 1.0
    session_id: Optional[Union[int, str]] = None
    ignore_eos: Optional[bool] = False
    skip_special_tokens: Optional[bool] = True
    spaces_between_special_tokens: Optional[bool] = True
    top_k: Optional[int] = 40  # for opencompass
    seed: Optional[int] = None


class CompletionResponseChoice(BaseModel):
    """Completion response choices."""
    index: int
    text: str
    logprobs: Optional[LogProbs] = None
    finish_reason: Optional[Literal['stop', 'length']] = None


class CompletionResponse(BaseModel):
    """Completion response."""
    id: str = Field(default_factory=lambda: f'cmpl-{shortuuid.random()}')
    object: str = 'text_completion'
    created: int = Field(default_factory=lambda: int(time.time()))
    model: str
    choices: List[CompletionResponseChoice]
    usage: UsageInfo


class CompletionResponseStreamChoice(BaseModel):
    """Completion response stream choice."""
    index: int
    text: str
    logprobs: Optional[LogProbs] = None
    finish_reason: Optional[Literal['stop', 'length']] = None


class CompletionStreamResponse(BaseModel):
    """Completion stream response."""
    id: str = Field(default_factory=lambda: f'cmpl-{shortuuid.random()}')
    object: str = 'text_completion'
    created: int = Field(default_factory=lambda: int(time.time()))
    model: str
    choices: List[CompletionResponseStreamChoice]
    usage: Optional[UsageInfo] = None


class ResponsesRequest(BaseModel):
    """Responses API request compatible with OpenAI's schema."""

    model_config = ConfigDict(extra='allow')

    model: str
    input: Optional[Any] = None
    instructions: Optional[str] = None
    max_output_tokens: Optional[int] = None
    stream: Optional[bool] = False
    user: Optional[str] = None


class EmbeddingsRequest(BaseModel):
    """Embedding request."""
    model: str = None
    input: Union[str, List[str]]
    user: Optional[str] = None


class EmbeddingsResponse(BaseModel):
    """Embedding response."""
    object: str = 'list'
    data: List[Dict[str, Any]]
    model: str
    usage: UsageInfo


class AudioSpeechRequest(BaseModel):
    """Audio speech request compatible with OpenAI's schema."""

    model_config = ConfigDict(extra='allow')

    model: str
    input: str
    voice: str
    format: Optional[str] = None
    instructions: Optional[str] = None
    response_format: Optional[str] = None
    speed: Optional[float] = None
    user: Optional[str] = None


class ImageGenerationRequest(BaseModel):
    """Image generation request compatible with OpenAI's schema."""

    model_config = ConfigDict(extra='allow')

    model: str
    prompt: str
    background: Optional[str] = None
    moderation: Optional[str] = None
    n: Optional[int] = Field(default=None, ge=1)
    output_compression: Optional[int] = Field(default=None, ge=0, le=100)
    output_format: Optional[str] = None
    quality: Optional[str] = None
    response_format: Optional[str] = None
    size: Optional[str] = None
    style: Optional[str] = None
    user: Optional[str] = None


class VideoGenerationRequest(BaseModel):
    """Video generation request compatible with OpenAI-style schemas."""

    model_config = ConfigDict(extra='allow')

    model: str
    prompt: str
    user: Optional[str] = None


class RerankRequest(BaseModel):
    """Rerank request.

    This is a lightweight schema for rerank endpoints. It mirrors the common
    fields used by OpenAI-style rerank APIs: a `model` identifier, a
    `query` (string or list) and a list of `documents` to be reranked.
    """
    model: str = None
    query: Union[str, List[Any]]
    documents: Optional[List[Any]] = None
    user: Optional[str] = None


class JevDecisionRequest(BaseModel):
    """Jev System One decision request.

    Mirrors the TypeSafe System One contract: a `model` identifier
    (defaults to `jev-latest`), an application `state` (string, object or
    array) to evaluate, and a non-empty `questions` map of 1-8 named typed
    questions (choice / score / noul). Extra fields are allowed for
    forward compatibility with the evolving early-access schema.
    """
    model_config = ConfigDict(extra='allow')

    model: Optional[str] = 'jev-latest'
    state: Union[str, Dict[str, Any], List[Any]]
    questions: Dict[str, Any]
    user: Optional[str] = None

    @field_validator('questions')
    @classmethod
    def validate_questions(cls, value: Dict[str, Any]) -> Dict[str, Any]:
        """Ensure the questions map is non-empty and bounded (1-8 questions)."""
        if not value:
            raise ValueError('questions must contain at least one question')
        if len(value) > 8:
            raise ValueError('questions must contain at most 8 questions')
        return value


class EncodeRequest(BaseModel):
    """Encode request."""
    input: Union[str, List[str]]
    do_preprocess: Optional[bool] = False
    add_bos: Optional[bool] = True


class EncodeResponse(BaseModel):
    """Encode response."""
    input_ids: Union[List[int], List[List[int]]]
    length: Union[int, List[int]]


class GenerateRequest(BaseModel):
    """Generate request."""
    prompt: Union[str, List[Dict[str, Any]]]
    image_url: Optional[Union[str, List[str]]] = Field(
        default=None,
        examples=[None]
    )
    session_id: int = -1
    interactive_mode: bool = False
    stream: bool = False
    stop: Optional[Union[str, List[str]]] = Field(
        default=None,
        examples=[None]
    )
    request_output_len: Optional[int] = Field(
        default=None,
        examples=[None]
    )
    top_p: float = 0.8
    top_k: int = 40
    temperature: float = 0.8
    repetition_penalty: float = 1.0
    ignore_eos: bool = False
    skip_special_tokens: Optional[bool] = True
    cancel: Optional[bool] = False  # cancel a responding request
    adapter_name: Optional[str] = Field(default=None, examples=[None])
    seed: Optional[int] = None
    min_new_tokens: Optional[int] = Field(default=None, examples=[None])
    min_p: float = 0.0

class GenerateResponse(BaseModel):
    """Generate response."""
    text: str
    tokens: int
    input_tokens: int
    history_tokens: int
    finish_reason: Optional[Literal['stop', 'length']] = None

class PageResponse(BaseModel, Generic[T]):
    """分页响应"""
    offset: int = 0
    total: int = 0
    data: List[T] = Field(default_factory=list)

class OpenAINodeUpdate(BaseModel):
    """OpenAI兼容服务节点更新参数"""
    name: Optional[str] = None
    url: Optional[str] = None
    api_key: Optional[str] = None
    description: Optional[str] = None
    modify_user: Optional[str] = None
    enabled: Optional[bool] = None
    health_check: Optional[bool] = None
    trusted_without_models_endpoint: Optional[bool] = None
    anthropic_cache_enabled: Optional[bool] = None
    auto_v1_api: Optional[bool] = None
    protocol_type: Optional[ProtocolType] = None
    request_proxy_url: Optional[str] = None
    verify: Optional[bool] = True

class OpenAINodeModelUpdate(BaseModel):
    """OpenAI兼容服务节点模型更新参数"""
    enabled: Optional[bool] = None


class NodeModelWithNodeResponse(BaseModel):
    """跨节点模型查询响应参数。

    id 为节点模型ID（node_model_id），配额数据挂在该ID上；
    node_name 为所属节点名称，节点被删除时可能为空。
    """

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    node_id: UUID
    node_name: Optional[str] = None
    model_name: str
    model_type: ModelType
    enabled: Optional[bool] = None

class ApiKeyCreate(BaseModel):
    """API Key创建参数"""
    ownerapp_id: str
    name: str
    description: Optional[str] = None
    expires_at: Optional[datetime] = None
    allowed_models: Optional[List[str]] = None

    @field_validator('allowed_models', mode='before')
    @classmethod
    def validate_allowed_models(cls, value: Optional[List[str]]) -> Optional[List[str]]:
        """标准化模型白名单输入。"""
        return normalize_allowed_models(value)

class ApiKeyUpdate(BaseModel):
    """API Key更新参数"""
    name: Optional[str] = None
    description: Optional[str] = None
    expires_at: Optional[datetime] = None
    enabled: Optional[bool] = None
    allowed_models: Optional[List[str]] = None

    @field_validator('allowed_models', mode='before')
    @classmethod
    def validate_allowed_models(cls, value: Optional[List[str]]) -> Optional[List[str]]:
        """标准化模型白名单输入。"""
        return normalize_allowed_models(value)

class ApiKeyRead(BaseModel):
    """API Key读取参数"""
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    name: str
    enabled: Optional[bool] = None
    ownerapp_id: Optional[str]
    description: Optional[str]
    created_at: datetime
    expires_at: Optional[datetime]
    allowed_models: List[str] = Field(default_factory=list)

    @field_validator('allowed_models', mode='before')
    @classmethod
    def serialize_allowed_models(cls, value: Optional[List[str]]) -> List[str]:
        """将空白名单序列化为空列表。"""
        return normalize_allowed_models(value) or []


class ApiKeyCreateResponse(ApiKeyRead):
    """API Key创建响应，包含一次性返回的密钥令牌"""
    token: str


class AppModelAccessPolicyCreate(BaseModel):
    """应用模型访问策略创建参数。"""

    ownerapp_id: str
    allowed_models: Optional[List[str]] = None

    @field_validator('allowed_models', mode='before')
    @classmethod
    def validate_allowed_models(cls, value: Optional[List[str]]) -> Optional[List[str]]:
        """标准化模型白名单输入。"""
        return normalize_allowed_models(value)


class AppModelAccessPolicyUpdate(BaseModel):
    """应用模型访问策略更新参数。"""

    allowed_models: Optional[List[str]] = None

    @field_validator('allowed_models', mode='before')
    @classmethod
    def validate_allowed_models(cls, value: Optional[List[str]]) -> Optional[List[str]]:
        """标准化模型白名单输入。"""
        return normalize_allowed_models(value)


class AppModelAccessPolicyRead(BaseModel):
    """应用模型访问策略响应参数。"""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    ownerapp_id: str
    allowed_models: List[str] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime

    @field_validator('allowed_models', mode='before')
    @classmethod
    def serialize_allowed_models(cls, value: Optional[List[str]]) -> List[str]:
        """将空白名单序列化为空列表。"""
        return normalize_allowed_models(value) or []


class CreateOpenAINode(BaseModel):
    """OpenAI兼容服务节点创建参数"""
    model_config = ConfigDict(from_attributes=True)
    id: Optional[UUID] = None
    name: Optional[str] = None
    url: str
    api_key: Optional[str] = None
    description: Optional[str] = None
    created_at: Optional[datetime] = None
    create_user: Optional[str] = None
    updated_at: Optional[datetime] = None
    modify_user: Optional[str] = None
    enabled: Optional[bool] = True
    health_check: Optional[bool] = None
    trusted_without_models_endpoint: bool = False
    anthropic_cache_enabled: bool = False
    auto_v1_api: bool = True
    protocol_type: ProtocolType = ProtocolType.openai
    request_proxy_url: Optional[str] = None
    verify: Optional[bool] = True

class OpenAINodeReponse(BaseModel):
    """OpenAI兼容服务节点响应参数"""
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    name: Optional[str]
    url: str
    api_key: Optional[str] = None
    description: Optional[str]
    created_at: datetime
    create_user: Optional[str]
    updated_at: datetime
    modify_user: Optional[str]
    health_check: Optional[bool]
    trusted_without_models_endpoint: bool
    anthropic_cache_enabled: bool = False
    auto_v1_api: bool
    protocol_type: ProtocolType
    request_proxy_url: Optional[str]
    enabled: bool


class NodeModelQuotaCreate(BaseModel):
    """节点模型配额创建参数"""
    node_model_id: UUID
    order_id: Optional[str] = None
    call_limit: Optional[int] = Field(default=None, ge=0)
    call_used: int = Field(default=0, ge=0)
    prompt_tokens_limit: Optional[int] = Field(default=None, ge=0)
    prompt_tokens_used: int = Field(default=0, ge=0)
    completion_tokens_limit: Optional[int] = Field(default=None, ge=0)
    completion_tokens_used: int = Field(default=0, ge=0)
    total_tokens_limit: Optional[int] = Field(default=None, ge=0)
    total_tokens_used: int = Field(default=0, ge=0)
    last_reset_at: Optional[datetime] = None
    expired_at: Optional[datetime] = None


class NodeModelQuotaUpdate(BaseModel):
    """节点模型配额更新参数"""
    node_model_id: Optional[UUID] = None
    order_id: Optional[str] = None
    call_limit: Optional[int] = Field(default=None, ge=0)
    call_used: Optional[int] = Field(default=None, ge=0)
    prompt_tokens_limit: Optional[int] = Field(default=None, ge=0)
    prompt_tokens_used: Optional[int] = Field(default=None, ge=0)
    completion_tokens_limit: Optional[int] = Field(default=None, ge=0)
    completion_tokens_used: Optional[int] = Field(default=None, ge=0)
    total_tokens_limit: Optional[int] = Field(default=None, ge=0)
    total_tokens_used: Optional[int] = Field(default=None, ge=0)
    last_reset_at: Optional[datetime] = None
    expired_at: Optional[datetime] = None


class NodeModelQuotaResponse(BaseModel):
    """节点模型配额响应参数"""
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    node_model_id: UUID
    order_id: Optional[str]
    call_limit: Optional[int]
    call_used: int
    prompt_tokens_limit: Optional[int]
    prompt_tokens_used: int
    completion_tokens_limit: Optional[int]
    completion_tokens_used: int
    total_tokens_limit: Optional[int]
    total_tokens_used: int
    last_reset_at: Optional[datetime]
    created_at: datetime
    updated_at: datetime
    expired_at: Optional[datetime]


class NodeModelQuotaUsageResponse(BaseModel):
    """节点模型配额使用记录响应参数"""
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    quota_id: UUID
    node_id: UUID
    node_model_id: UUID
    proxy_id: Optional[UUID]
    nodelog_id: Optional[UUID]
    ownerapp_id: Optional[str]
    request_action: Optional[str]
    call_count: int
    request_tokens: int
    response_tokens: int
    total_tokens: int
    created_at: datetime
    updated_at: datetime


class ModelServiceRequestLogResponse(BaseModel):
    """模型服务接口请求记录响应参数"""
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    node_id: UUID
    proxy_id: UUID
    status_id: UUID
    ownerapp_id: Optional[str]
    request_protocol: Optional[str]
    action: str
    model_name: Optional[str]
    start_at: datetime
    end_at: Optional[datetime]
    first_response_at: Optional[datetime]
    latency: float
    stream: bool
    request_data: Optional[str]
    request_tokens: int
    response_data: Optional[str]
    response_tokens: int
    total_tokens: int
    cached_tokens: int
    error: bool
    abort: bool
    error_message: Optional[str]
    error_stack: Optional[str]
    process_id: Optional[str]
    client_ip: Optional[str]
    user_id: Optional[str] = None
    username: Optional[str] = None
    flow_id: Optional[str] = None
    session_id: Optional[str] = None
    run_id: Optional[str] = None
    request_id: Optional[str] = None
    node_api_key_id: Optional[UUID]
    prefix_fingerprint: Optional[str] = None
    affinity_key_hash: Optional[str] = None
    affinity_result: Optional[str] = None

    @field_validator('cached_tokens', mode='before')
    @classmethod
    def _cached_tokens_none_to_zero(cls, value):
        # 库内 NULL 表示后端未上报，对外响应保持 int 口径
        return 0 if value is None else value


class CacheHitStatsItem(BaseModel):
    """缓存命中率聚合项（按应用/节点/亲和键/路由结果）。"""

    group_key: Optional[str]
    request_count: int
    """上报了缓存命中数的请求数，不包含未上报请求（见 unreported_count），业务请求数 = request_count + unreported_count"""
    cached_tokens: int
    request_tokens: int
    hit_rate: float
    unreported_count: int = 0
    """未上报缓存命中数的业务请求数（不含健康探测，含失败请求），缓存上报率 = request_count / (request_count + unreported_count)"""
    node_name: Optional[str] = None
    """节点显示名称，仅 group_by=node 时返回"""
    group_label: Optional[str] = None
    """分组显示名称，仅 group_by=affinity_result 时返回，未知取值为空"""


class CacheHitStatsResponse(BaseModel):
    """缓存命中率统计响应参数。

    口径：仅统计后端上报了缓存命中数的请求，
    hit_rate = sum(cached_tokens) / sum(request_tokens)。
    """

    group_by: str
    items: list[CacheHitStatsItem]
    affinity_routing_enabled: bool = False
    """亲和路由是否开启，关闭时亲和键维度无数据，前端可据此隐藏该维度"""


class DailyCacheUsageItem(BaseModel):
    """按天汇总的缓存用量趋势项。"""

    date: str
    call_count: int
    """调用次数，口径与用量报表一致"""
    request_tokens: int
    cached_tokens: int
    uncached_tokens: int
    response_tokens: int
    total_tokens: int
    hit_rate: float


class DailyCacheUsageResponse(BaseModel):
    """按天汇总的缓存用量趋势响应参数。

    口径：与用量报表一致，输入 tokens 包含未上报缓存命中量的请求，
    hit_rate = Σcached_tokens / Σrequest_tokens。
    """

    items: list[DailyCacheUsageItem]


class AppMonthlyModelUsageResponse(BaseModel):
    """应用月度模型用量响应参数。"""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    ownerapp_id: str
    model_name: str
    month_start: datetime
    call_count: int
    request_tokens: int
    response_tokens: int
    total_tokens: int
    cached_tokens: int
    created_at: datetime
    updated_at: datetime


class AppDailyModelUsageResponse(BaseModel):
    """应用日度模型用量响应参数。"""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    ownerapp_id: str
    model_name: str
    day_start: datetime
    call_count: int
    request_tokens: int
    response_tokens: int
    total_tokens: int
    cached_tokens: int
    created_at: datetime
    updated_at: datetime


class AppWeeklyModelUsageResponse(BaseModel):
    """应用周度模型用量响应参数。"""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    ownerapp_id: str
    model_name: str
    week_start: datetime
    call_count: int
    request_tokens: int
    response_tokens: int
    total_tokens: int
    cached_tokens: int
    created_at: datetime
    updated_at: datetime


class AppYearlyModelUsageResponse(BaseModel):
    """应用年度模型用量响应参数。"""

    ownerapp_id: str
    model_name: str
    year: int
    call_count: int
    request_tokens: int
    response_tokens: int
    total_tokens: int
    cached_tokens: int


class AppYearlyUsageTotalResponse(BaseModel):
    """应用年度模型用量总计响应参数（不分模型）。"""

    ownerapp_id: str
    year: int
    call_count: int
    request_tokens: int
    response_tokens: int
    total_tokens: int
    cached_tokens: int


class AppMonthlyUsageTotalResponse(BaseModel):
    """应用月度模型用量总计响应参数（不分模型）。"""

    ownerapp_id: str
    month_start: datetime
    call_count: int
    request_tokens: int
    response_tokens: int
    total_tokens: int
    cached_tokens: int


# ── 北向配额 Schemas ──────────────────────────────────────────────

class ApiKeyQuotaCreate(BaseModel):
    """API 密钥配额创建参数"""
    api_key_id: UUID
    order_id: Optional[str] = None
    call_limit: Optional[int] = Field(default=None, ge=0)
    call_used: int = Field(default=0, ge=0)
    total_tokens_limit: Optional[int] = Field(default=None, ge=0)
    total_tokens_used: int = Field(default=0, ge=0)
    last_reset_at: Optional[datetime] = None
    expired_at: Optional[datetime] = None


class ApiKeyQuotaUpdate(BaseModel):
    """API 密钥配额更新参数"""
    api_key_id: Optional[UUID] = None
    order_id: Optional[str] = None
    call_limit: Optional[int] = Field(default=None, ge=0)
    call_used: Optional[int] = Field(default=None, ge=0)
    total_tokens_limit: Optional[int] = Field(default=None, ge=0)
    total_tokens_used: Optional[int] = Field(default=None, ge=0)
    last_reset_at: Optional[datetime] = None
    expired_at: Optional[datetime] = None


class ApiKeyQuotaResponse(BaseModel):
    """API 密钥配额响应参数"""
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    api_key_id: UUID
    order_id: Optional[str]
    call_limit: Optional[int]
    call_used: int
    total_tokens_limit: Optional[int]
    total_tokens_used: int
    last_reset_at: Optional[datetime]
    created_at: datetime
    updated_at: datetime
    expired_at: Optional[datetime]


class ApiKeyQuotaUsageResponse(BaseModel):
    """API 密钥配额使用记录响应参数"""
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    quota_id: UUID
    api_key_id: UUID
    proxy_id: Optional[UUID]
    nodelog_id: Optional[UUID]
    ownerapp_id: Optional[str]
    model_name: Optional[str]
    request_action: Optional[str]
    call_count: int
    total_tokens: int
    created_at: datetime
    updated_at: datetime


class AppQuotaCreate(BaseModel):
    """应用配额创建参数"""
    ownerapp_id: str
    order_id: Optional[str] = None
    call_limit: Optional[int] = Field(default=None, ge=0)
    call_used: int = Field(default=0, ge=0)
    total_tokens_limit: Optional[int] = Field(default=None, ge=0)
    total_tokens_used: int = Field(default=0, ge=0)
    last_reset_at: Optional[datetime] = None
    expired_at: Optional[datetime] = None


class AppQuotaUpdate(BaseModel):
    """应用配额更新参数"""
    ownerapp_id: Optional[str] = None
    order_id: Optional[str] = None
    call_limit: Optional[int] = Field(default=None, ge=0)
    call_used: Optional[int] = Field(default=None, ge=0)
    total_tokens_limit: Optional[int] = Field(default=None, ge=0)
    total_tokens_used: Optional[int] = Field(default=None, ge=0)
    last_reset_at: Optional[datetime] = None
    expired_at: Optional[datetime] = None


class AppQuotaResponse(BaseModel):
    """应用配额响应参数"""
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    ownerapp_id: str
    order_id: Optional[str]
    call_limit: Optional[int]
    call_used: int
    total_tokens_limit: Optional[int]
    total_tokens_used: int
    last_reset_at: Optional[datetime]
    created_at: datetime
    updated_at: datetime
    expired_at: Optional[datetime]


class AppQuotaUsageResponse(BaseModel):
    """应用配额使用记录响应参数"""
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    quota_id: UUID
    ownerapp_id: str
    api_key_id: Optional[UUID]
    proxy_id: Optional[UUID]
    nodelog_id: Optional[UUID]
    model_name: Optional[str]
    request_action: Optional[str]
    call_count: int
    total_tokens: int
    created_at: datetime
    updated_at: datetime


class CreateNodeApiKey(BaseModel):
    """创建/Upsert节点API密钥参数"""
    api_key: str = Field(min_length=1, description='明文密钥')
    name: Optional[str] = Field(default=None, description='密钥名称/备注')
    priority: int = Field(default=1, ge=0, description='优先级权重，0表示不参与选择')
    max_tokens: Optional[int] = Field(default=None, gt=0, description='最大使用Tokens数，NULL不限制')
    expires_at: Optional[datetime] = Field(default=None, description='到期时间，NULL永不过期')
    enabled: Optional[bool] = Field(default=True, description='是否启用')
    verify: Optional[bool] = Field(default=True, description='是否验证密钥可用性（按节点配置请求/v1/models）')
    quota_reset_cycle: Optional[QuotaResetCycle] = Field(default=None, description='配额重置周期；none/null表示限额即禁用，其余值限额后冻结至下次重置时间自动恢复')
    quota_next_reset_at: Optional[datetime] = Field(default=None, description='下一次配额重置时间（厂商控制台可见值）；quota_reset_cycle非none时必填且必须晚于当前时间')


class UpdateNodeApiKey(BaseModel):
    """更新节点API密钥参数"""
    api_key: Optional[str] = Field(default=None, min_length=1, description='新密钥值（可选）')
    name: Optional[str] = Field(default=None, description='名称')
    priority: Optional[int] = Field(default=None, ge=0, description='优先级权重')
    max_tokens: Optional[int] = Field(default=None, gt=0, description='最大使用Tokens数')
    expires_at: Optional[datetime] = Field(default=None, description='到期时间')
    enabled: Optional[bool] = Field(default=None, description='启用状态')
    verify: Optional[bool] = Field(default=True, description='更换密钥时是否验证可用性（按节点配置请求/v1/models）')
    quota_reset_cycle: Optional[QuotaResetCycle] = Field(default=None, description='配额重置周期')
    quota_next_reset_at: Optional[datetime] = Field(default=None, description='下一次配额重置时间；周期非none且库中值缺失/已过期时必填')


class NodeApiKeyResponse(BaseModel):
    """节点API密钥响应参数"""
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    node_id: UUID
    name: Optional[str]
    priority: int
    max_tokens: Optional[int]
    tokens_used: int
    enabled: bool
    expires_at: Optional[datetime]
    disabled_at: Optional[datetime]
    disable_reason: Optional[str]
    quota_reset_cycle: QuotaResetCycle
    quota_next_reset_at: Optional[datetime]
    frozen_until: Optional[datetime]
    frozen_at: Optional[datetime]
    freeze_reason: Optional[str]
    created_at: datetime
    updated_at: datetime


class NodeApiKeyWithNodeResponse(NodeApiKeyResponse):
    """节点API密钥响应参数（含关联节点名称，用于跨节点全局列表）"""
    node_name: Optional[str] = None
