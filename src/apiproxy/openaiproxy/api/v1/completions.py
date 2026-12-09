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

from dataclasses import dataclass
import asyncio
from http import HTTPStatus
import math
import orjson
import time
import traceback
from typing import Any, Callable, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from openaiproxy.api.schemas import (
    ChatCompletionRequest,
    CompletionRequest,
    DisconnectHandlerStreamingResponse,
)
from openaiproxy.api.utils import AccessKeyContext, check_access_key
from openaiproxy.api.v1.protocol_adapters import (
    anthropic_response_to_openai_payload,
    inject_anthropic_cache_breakpoints,
    iter_openai_sse_from_anthropic,
    openai_chat_request_to_anthropic_request,
    openai_completion_request_to_anthropic_request,
)
from openaiproxy.logging import logger
from openaiproxy.services.database.models.proxy.model import RequestAction
from openaiproxy.services.deps import get_node_proxy_service
from openaiproxy.services.database.models.node.model import ModelType, ProtocolType
from openaiproxy.services.nodeproxy.affinity import (
    affinity_key_hash,
    compute_prefix_fingerprint,
)
from openaiproxy.services.nodeproxy.constants import ErrorCodes
from openaiproxy.services.nodeproxy.exceptions import (
    ApiKeyQuotaExceeded,
    AppQuotaExceeded,
    NorthboundQuotaProcessingError,
    NodeModelQuotaExceeded,
)
from openaiproxy.services.nodeproxy.service import NodeProxyService, create_error_response
from openaiproxy.utils.viagateway import (
    extract_taiyi_user_identity,
    get_client_real_ip_via_gateway,
    get_taiyi_session_id,
)

try:  # pragma: no cover - optional dependency
    import tiktoken  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - tiktoken is optional
    tiktoken = None

_ENCODING_CACHE: Dict[str, Any] = {}


def _extract_request_extra_parameters(request: Any) -> Dict[str, Any]:
    """提取客户端额外请求参数，并展开显式传入的 extra_body。"""
    request_extra = getattr(request, 'model_extra', None) or {}
    extra_parameters: Dict[str, Any] = {}
    extra_body_payload: Optional[Dict[str, Any]] = None

    for parameter_name, parameter_value in request_extra.items():
        if parameter_name == 'extra_body' and isinstance(parameter_value, dict):
            extra_body_payload = parameter_value
            continue
        extra_parameters[parameter_name] = parameter_value

    if extra_body_payload is not None:
        extra_parameters.update(extra_body_payload)
    return extra_parameters


def _merge_backend_extra_parameters(
    backend_request: Dict[str, Any],
    extra_parameters: Dict[str, Any],
) -> Dict[str, Any]:
    """把客户端额外参数合并到最终发送给后端模型服务的请求体。"""
    if not extra_parameters:
        return backend_request

    merged_request = dict(backend_request)
    if isinstance(merged_request.get('extra_body'), dict):
        merged_request.pop('extra_body', None)
    merged_request.update(extra_parameters)
    return merged_request


def _normalize_content_to_text(content: Any) -> str:
    if content is None:
        return ''
    if isinstance(content, str):
        return content
    if isinstance(content, bytes):
        try:
            return content.decode('utf-8', errors='ignore')
        except Exception:  # noqa: BLE001 - defensive
            return ''
    if isinstance(content, (int, float, bool)):
        return str(content)
    if isinstance(content, list):
        return ''.join(_normalize_content_to_text(item) for item in content)
    if isinstance(content, dict):
        parts: List[str] = []
        for key in ('text', 'content', 'value'):
            if key in content:
                parts.append(_normalize_content_to_text(content[key]))
        if not parts and 'message' in content:
            parts.append(_normalize_content_to_text(content['message']))
        if not parts and 'arguments' in content:
            parts.append(_normalize_content_to_text(content['arguments']))
        return ''.join(parts)
    return str(content)


def _get_tiktoken_encoding(model: Optional[str]) -> Any:
    if tiktoken is None:
        return None
    cache_key = model or 'default'
    if cache_key in _ENCODING_CACHE:
        return _ENCODING_CACHE[cache_key]
    encoding = None
    try:
        encoding = tiktoken.encoding_for_model(
            model) if model else tiktoken.get_encoding('cl100k_base')
    except Exception:  # noqa: BLE001 - fall back to default encoding
        try:
            encoding = tiktoken.get_encoding('cl100k_base')
        except Exception:  # noqa: BLE001 - optional dependency
            encoding = None
    if encoding is not None:
        _ENCODING_CACHE[cache_key] = encoding
    return encoding


def _estimate_tokens(text: str, model: Optional[str]) -> int:
    if not text:
        return 0
    encoding = _get_tiktoken_encoding(model)
    if encoding is not None:
        try:
            return len(encoding.encode(text))
        except Exception:  # noqa: BLE001 - fallback to heuristic
            pass
    approx = len(text) // 4
    if approx == 0:
        return len(text.split()) or 0
    return approx


def _estimate_chat_prompt_tokens(request: ChatCompletionRequest) -> int:
    messages = request.messages
    if isinstance(messages, str):
        text = messages
    elif isinstance(messages, list):
        parts: List[str] = []
        for item in messages:
            if isinstance(item, dict):
                parts.append(_normalize_content_to_text(item.get('content')))
            else:
                parts.append(_normalize_content_to_text(item))
        text = ''.join(parts)
    else:
        text = _normalize_content_to_text(messages)
    return _estimate_tokens(text, request.model)


def _estimate_completion_prompt_tokens(request: CompletionRequest) -> int:
    prompt = request.prompt
    if isinstance(prompt, str):
        text = prompt
    elif isinstance(prompt, list):
        text = ''.join(_normalize_content_to_text(item) for item in prompt)
    else:
        text = _normalize_content_to_text(prompt)
    return _estimate_tokens(text, request.model)


def _estimate_completion_total_tokens(request: CompletionRequest) -> int:
    """估算 completions 请求可能占用的 token 上限。"""
    prompt_tokens = _estimate_completion_prompt_tokens(request)
    completion_limit = max(int(request.max_tokens or 0), 0)
    return prompt_tokens + completion_limit


def _estimate_chat_total_tokens(request: ChatCompletionRequest) -> int:
    """估算 chat completions 请求可能占用的 token 上限。"""
    prompt_tokens = _estimate_chat_prompt_tokens(request)
    completion_limit = max(int(request.max_tokens or 0), 0)
    return prompt_tokens + completion_limit


def _append_response_text(container: Dict[str, Any], acc: List[str], *, is_chat: bool) -> None:
    choices = container.get('choices') if isinstance(container, dict) else None
    if not isinstance(choices, list):
        return
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        if is_chat:
            delta = choice.get('delta')
            if isinstance(delta, dict):
                if 'content' in delta:
                    acc.append(_normalize_content_to_text(
                        delta.get('content')))
                if 'reasoning_content' in delta:
                    acc.append(_normalize_content_to_text(
                        delta.get('reasoning_content')))
                if 'tool_calls' in delta:
                    acc.append(_normalize_content_to_text(
                        delta.get('tool_calls')))
            message = choice.get('message')
            if isinstance(message, dict):
                acc.append(_normalize_content_to_text(message.get('content')))
                if 'reasoning_content' in message:
                    acc.append(_normalize_content_to_text(
                        message.get('reasoning_content')))
        else:
            text = choice.get('text')
            if isinstance(text, str):
                acc.append(text)
        if not is_chat and 'content' in choice:
            acc.append(_normalize_content_to_text(choice['content']))


def _finalize_token_counts(
    *,
    request_ctx,
    prompt_estimate: int,
    completion_segments: List[str],
    model_name: Optional[str],
) -> None:
    if completion_segments:
        completion_text = ''.join(completion_segments).strip()
    else:
        completion_text = ''
    completion_tokens = _estimate_tokens(completion_text, model_name)
    existing_response = request_ctx.response_tokens if isinstance(
        getattr(request_ctx, 'response_tokens', None), int) else None
    if completion_tokens > 0 and existing_response is None:
        request_ctx.response_tokens = completion_tokens
        existing_response = completion_tokens

    prompt_tokens = request_ctx.request_tokens if isinstance(
        getattr(request_ctx, 'request_tokens', None), int) else None
    if prompt_tokens is None and prompt_estimate > 0:
        request_ctx.request_tokens = prompt_estimate
        prompt_tokens = prompt_estimate

    current_total = getattr(request_ctx, 'total_tokens', None)
    # 始终通过 request + response 计算 total_tokens，保证恒等式
    total_components: List[int] = []
    if prompt_tokens is not None:
        total_components.append(prompt_tokens)
    if existing_response is not None:
        total_components.append(existing_response)
    elif completion_tokens > 0:
        total_components.append(completion_tokens)
    if total_components:
        request_ctx.total_tokens = sum(total_components)


def _to_error_text(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        return text or None
    if isinstance(value, (int, float, bool)):
        return str(value)
    try:
        serialized = orjson.dumps(value).decode('utf-8')
    except (TypeError, ValueError):  # noqa: BLE001 - defensive
        serialized = str(value)
    serialized = serialized.strip()
    return serialized or None


def _to_error_stack(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        return text or value
    if isinstance(value, list):
        parts = [str(item).rstrip() for item in value if item is not None]
        joined = '\n'.join(parts).strip()
        return joined or None
    return _to_error_text(value)


def _extract_backend_error(payload: Any) -> Tuple[Optional[str], Optional[str]]:
    message: Optional[str] = None
    stack: Optional[str] = None

    if isinstance(payload, dict):
        error_obj = payload.get('error')
        if isinstance(error_obj, dict):
            message = (
                _to_error_text(error_obj.get('message'))
                or _to_error_text(error_obj.get('text'))
                or _to_error_text(error_obj.get('detail'))
                or _to_error_text(error_obj.get('code'))
            )
            stack = (
                _to_error_stack(error_obj.get('stack'))
                or _to_error_stack(error_obj.get('stack_trace'))
                or _to_error_stack(error_obj.get('traceback'))
            )
            data_obj = error_obj.get('data') if isinstance(
                error_obj.get('data'), dict) else None
            if stack is None and data_obj is not None:
                stack = (
                    _to_error_stack(data_obj.get('stack'))
                    or _to_error_stack(data_obj.get('stack_trace'))
                    or _to_error_stack(data_obj.get('traceback'))
                )
        elif isinstance(error_obj, str):
            message = _to_error_text(error_obj)
        elif error_obj is not None:
            message = _to_error_text(error_obj)

        if message is None:
            for key in ('message', 'text', 'detail', 'error_message', 'errorDescription'):
                candidate = _to_error_text(payload.get(key))
                if candidate:
                    message = candidate
                    break

        if stack is None:
            for key in ('error_stack', 'stack', 'stack_trace', 'traceback'):
                candidate = _to_error_stack(payload.get(key))
                if candidate:
                    stack = candidate
                    break

        if message is None and payload.get('error_code') is not None:
            message = _to_error_text(payload.get(
                'text') or payload.get('message'))
            if message is None:
                message = f'error_code={payload.get("error_code")}'
    elif isinstance(payload, str):
        stripped = payload.strip()
        message = stripped or payload

    return message, stack


def _apply_backend_error_info(request_ctx, message: Optional[str], stack: Optional[str]) -> None:
    if not message and not stack:
        return
    if message and not request_ctx.error_message:
        request_ctx.error_message = message
    if stack and not request_ctx.error_stack:
        request_ctx.error_stack = stack
    request_ctx.error = True


def _try_loads_json(data: str) -> Optional[Any]:
    if not data:
        return None
    try:
        return orjson.loads(data)
    except Exception:  # noqa: BLE001 - streaming payload may not be JSON
        return None


def _merge_error_info(store: Dict[str, Optional[str]], message: Optional[str], stack: Optional[str]) -> None:
    if message and not store.get('message'):
        store['message'] = message
    if stack and not store.get('stack'):
        store['stack'] = stack


def _build_backend_json_response(payload: Any) -> JSONResponse:
    """Build an HTTP response for backend payloads.

    Args:
        payload (Any): Parsed backend response payload.

    Returns:
        JSONResponse: HTTP response with mapped status code.
    """

    status_code = HTTPStatus.OK
    if isinstance(payload, dict):
        error_code = payload.get('error_code')
        if error_code == ErrorCodes.API_TIMEOUT.value:
            status_code = HTTPStatus.GATEWAY_TIMEOUT
        elif error_code == ErrorCodes.SERVICE_UNAVAILABLE.value:
            status_code = HTTPStatus.SERVICE_UNAVAILABLE

    return JSONResponse(payload, status_code=int(status_code))


def _safe_int(value: Any) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value) or not value.is_integer():
            return None
        return int(value)
    if isinstance(value, str):
        candidate = value.strip()
        if not candidate:
            return None
        try:
            return int(candidate)
        except ValueError:
            return None
    try:
        converted = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return converted


def _extract_usage_cached_tokens(usage: Dict[str, Any]) -> Optional[int]:
    """从 usage 中依次识别多种后端的缓存命中量字段。"""
    for key in ('cache_read_input_tokens', 'prompt_cache_hit_tokens'):
        value = _safe_int(usage.get(key))
        if value is not None:
            return value
    prompt_details = usage.get('prompt_tokens_details')
    if isinstance(prompt_details, dict):
        value = _safe_int(prompt_details.get('cached_tokens'))
        if value is not None:
            return value
    return None


def extract_cached_tokens(payload: Any) -> Optional[int]:
    """从响应 payload 中提取缓存命中量。

    依次识别 timings.cache_n + prompt_n（llama.cpp，二者齐全才采用 cache_n）、
    usage.cache_read_input_tokens（Anthropic）、usage.prompt_cache_hit_tokens（DeepSeek）、
    usage.prompt_tokens_details.cached_tokens（OpenAI）。
    后端未返回命中量时返回 None。
    """
    if not isinstance(payload, dict):
        return None
    timings = payload.get('timings')
    if isinstance(timings, dict):
        cache_n = _safe_int(timings.get('cache_n'))
        prompt_n = _safe_int(timings.get('prompt_n'))
        if (cache_n is not None and cache_n >= 0
                and prompt_n is not None and prompt_n >= 0):
            return cache_n
    usage = payload.get('usage')
    if isinstance(usage, dict):
        return _extract_usage_cached_tokens(usage)
    return None


def _apply_payload_token_counts(request_ctx: Any, payload: Any) -> None:
    """llama.cpp timings 仅在 usage 未上报时覆盖本地 token 估算。"""
    cached_tokens = extract_cached_tokens(payload)
    if cached_tokens is not None:
        request_ctx.cached_tokens = cached_tokens

    if not isinstance(payload, dict):
        return
    timings = payload.get('timings')
    if not isinstance(timings, dict):
        return

    prompt_n = _safe_int(timings.get('prompt_n'))
    cache_n = _safe_int(timings.get('cache_n'))
    if (prompt_n is not None and prompt_n >= 0
            and not getattr(request_ctx, 'request_tokens_from_usage', False)):
        cached_prompt_n = cache_n if cache_n is not None and cache_n > 0 else 0
        request_ctx.request_tokens = cached_prompt_n + prompt_n

    predicted_n = _safe_int(timings.get('predicted_n'))
    if (predicted_n is not None and predicted_n >= 0
            and not getattr(request_ctx, 'response_tokens_from_usage', False)):
        request_ctx.response_tokens = predicted_n

    req_tokens = request_ctx.request_tokens if isinstance(
        request_ctx.request_tokens, int) else 0
    resp_tokens = request_ctx.response_tokens if isinstance(
        request_ctx.response_tokens, int) else 0
    request_ctx.total_tokens = req_tokens + resp_tokens


def _apply_affinity_to_context(
    request_ctx: Any,
    *,
    prefix_fingerprint: Optional[str],
    affinity_key: Optional[str],
    affinity_report: Optional[dict],
) -> None:
    """把前缀指纹、亲和键哈希与亲和结果写入请求上下文（供请求日志记录）。"""
    if request_ctx is None:
        return
    request_ctx.prefix_fingerprint = prefix_fingerprint
    request_ctx.affinity_key_hash = affinity_key_hash(affinity_key)
    request_ctx.affinity_result = (affinity_report or {}).get('result')


def _apply_usage_to_context(request_ctx: Any, usage: Dict[str, Any]) -> None:
    """从上游 API 响应的 usage 字段中解析 token 用量并写入请求上下文。

    处理规则：
    - prompt_tokens / input_tokens → request_tokens；Anthropic 格式的
      input_tokens 不含缓存读写部分，需加上 cache_read_input_tokens 与
      cache_creation_input_tokens 才是输入总量
    - 缓存命中量兼容多种格式，独立存储到 request_ctx.cached_tokens，
      后端报告 0 也记录（区别于未报告的 None）
    - completion_tokens / output_tokens → response_tokens（追加 reasoning_tokens）
    - total_tokens 始终通过 request_tokens + response_tokens 计算，不再取上游值

    Args:
        request_ctx: 请求上下文对象，需有 request_tokens / response_tokens /
            total_tokens / cached_tokens 属性。
        usage: 上游响应中的 usage 字典。
    """
    if not isinstance(usage, dict):
        return

    prompt_value = _safe_int(usage.get('prompt_tokens'))
    if prompt_value is None:
        prompt_value = _safe_int(usage.get('input_tokens'))
        if prompt_value is not None:
            for key in ('cache_read_input_tokens', 'cache_creation_input_tokens'):
                cache_value = _safe_int(usage.get(key))
                if cache_value is not None and cache_value > 0:
                    prompt_value += cache_value
    cached_tokens = _extract_usage_cached_tokens(usage)
    if cached_tokens is not None:
        request_ctx.cached_tokens = cached_tokens
    if prompt_value is not None and prompt_value >= 0:
        request_ctx.request_tokens = prompt_value
        request_ctx.request_tokens_from_usage = True

    response_value: Optional[int] = None
    response_source: Optional[str] = None
    for key in ('response_tokens', 'output_tokens', 'completion_tokens'):
        candidate = _safe_int(usage.get(key))
        if candidate is not None:
            response_value = candidate
            response_source = key
            break

    details = usage.get('completion_tokens_details')
    extra_tokens = 0
    if isinstance(details, dict):
        reasoning_tokens = _safe_int(details.get('reasoning_tokens'))
        if reasoning_tokens is not None and response_source != 'response_tokens':
            extra_tokens += reasoning_tokens

        if response_value is None:
            fallback_sum = 0
            for detail_value in details.values():
                detail_int = _safe_int(detail_value)
                if detail_int is not None and detail_int >= 0:
                    fallback_sum += detail_int
            if fallback_sum > 0:
                response_value = fallback_sum
        elif extra_tokens > 0:
            response_value += extra_tokens

    if response_value is not None and response_value >= 0:
        request_ctx.response_tokens = response_value
        request_ctx.response_tokens_from_usage = True

    # total_tokens 始终通过 request + response 计算，保证恒等式
    req_tokens = request_ctx.request_tokens if isinstance(
        request_ctx.request_tokens, int) else 0
    resp_tokens = request_ctx.response_tokens if isinstance(
        request_ctx.response_tokens, int) else 0
    request_ctx.total_tokens = req_tokens + resp_tokens


@dataclass
class _PreparedProxyAttempt:
    node_url: str
    request_ctx: Any
    api_key: Optional[str]
    request_proxy_url: Optional[str]
    target_protocol: ProtocolType
    anthropic_cache_enabled: bool = False


def _build_openai_quota_exceeded_response(message: str):
    return create_error_response(
        HTTPStatus.TOO_MANY_REQUESTS,
        message,
        error_type='quota_exceeded',
    )


def _build_openai_service_unavailable_response(message: str):
    return create_error_response(
        HTTPStatus.SERVICE_UNAVAILABLE,
        message,
        error_type='service_unavailable_error',
    )


def _resolve_openai_target_protocol(node_status: Any) -> ProtocolType:
    protocol_type = getattr(node_status, 'protocol_type', ProtocolType.openai)
    if protocol_type == ProtocolType.anthropic:
        return ProtocolType.anthropic
    return ProtocolType.openai


def _resolve_default_target_protocol(node_status: Any) -> ProtocolType:
    protocol_type = getattr(node_status, 'protocol_type', ProtocolType.openai)
    if isinstance(protocol_type, ProtocolType):
        return protocol_type
    try:
        return ProtocolType(str(protocol_type))
    except ValueError:
        return ProtocolType.openai


def _resolve_node_runtime_config(
    nodeproxy_service: NodeProxyService,
    node_url: str,
    *,
    protocol_resolver: Callable[[Any], ProtocolType],
) -> tuple[Optional[str], ProtocolType, Optional[str], bool]:
    status_snapshot = nodeproxy_service.status
    node_status = status_snapshot.get(node_url) if isinstance(
        status_snapshot, dict) else None
    api_key = getattr(node_status, 'api_key',
                      None) if node_status is not None else None
    request_proxy_url = getattr(
        node_status, 'request_proxy_url', None) if node_status is not None else None
    target_protocol = protocol_resolver(node_status)
    anthropic_cache_enabled = bool(getattr(
        node_status, 'anthropic_cache_enabled', False)) if node_status is not None else False
    return api_key, target_protocol, request_proxy_url, anthropic_cache_enabled


def _prepare_proxy_attempt(
    *,
    nodeproxy_service: NodeProxyService,
    node_url: str,
    model_name: str,
    model_type: str,
    request_protocol: ProtocolType,
    ownerapp_id: Optional[str],
    request_action: RequestAction,
    request_count: Optional[int],
    estimated_total_tokens: Optional[int],
    stream: bool,
    request_data: Optional[str],
    client_ip: Optional[str],
    api_key_id: Optional[str],
    protocol_resolver: Callable[[Any], ProtocolType],
    quota_error_builder: Callable[[str], Any],
    service_unavailable_builder: Callable[[str], Any],
    attempted_api_key_ids: Optional[set] = None,
    node_excluded_api_key_ids: Optional[set] = None,
    taiyi_user_identity: Optional[dict] = None,
) -> tuple[Optional[Any], Optional[_PreparedProxyAttempt]]:
    """Prepare a proxy attempt (pre_call bookkeeping + runtime config).

    Args:
        attempted_api_key_ids: 本请求内已失败的密钥ID集合（跨尝试保持）。
        node_excluded_api_key_ids: 本次选密钥需额外排除的密钥ID集合。
    """
    try:
        request_ctx = nodeproxy_service.pre_call(
            node_url,
            model_name=model_name,
            model_type=model_type,
            request_protocol=request_protocol,
            ownerapp_id=ownerapp_id,
            request_action=request_action,
            request_count=request_count,
            estimated_total_tokens=estimated_total_tokens,
            stream=stream,
            request_data=request_data,
            client_ip=client_ip,
            api_key_id=api_key_id,
            exclude_api_key_ids=node_excluded_api_key_ids,
            attempted_api_key_ids=attempted_api_key_ids,
            taiyi_user_identity=taiyi_user_identity,
        )
    except (NodeModelQuotaExceeded, ApiKeyQuotaExceeded, AppQuotaExceeded) as exc:
        message = str(exc) or '配额已耗尽'
        logger.warning('配额不足: {}', message)
        return quota_error_builder(message), None
    except NorthboundQuotaProcessingError as exc:
        message = exc.detail or str(exc) or '北向配额处理失败'
        logger.warning('北向配额处理异常: {}', message)
        return service_unavailable_builder(message), None

    _, target_protocol, request_proxy_url, anthropic_cache_enabled = _resolve_node_runtime_config(
        nodeproxy_service,
        node_url,
        protocol_resolver=protocol_resolver,
    )
    # 统一密钥解析：优先复用 pre_call 记账选中的独立密钥，保证转发密钥
    # 与日志/配额记账一致；无独立密钥时回退节点默认 api_key（向后兼容）
    api_key = nodeproxy_service.resolve_backend_api_key(
        node_url,
        selected_entry=getattr(request_ctx, 'node_api_key_entry', None),
    )
    return None, _PreparedProxyAttempt(
        node_url=node_url,
        request_ctx=request_ctx,
        api_key=api_key,
        request_proxy_url=request_proxy_url,
        target_protocol=target_protocol,
        anthropic_cache_enabled=anthropic_cache_enabled,
    )


def _retry_proxy_attempt_after_capacity_exhausted(
    *,
    nodeproxy_service: NodeProxyService,
    current_attempt: _PreparedProxyAttempt,
    payload: Any,
    attempted_node_urls: set[str],
    model_name: str,
    model_type: str,
    request_protocol: ProtocolType,
    allow_cross_protocol: bool,
    ownerapp_id: Optional[str],
    request_action: RequestAction,
    request_count: Optional[int],
    estimated_total_tokens: Optional[int],
    stream: bool,
    request_data: Optional[str],
    client_ip: Optional[str],
    api_key_id: Optional[str],
    protocol_resolver: Callable[[Any], ProtocolType],
    quota_error_builder: Callable[[str], Any],
    service_unavailable_builder: Callable[[str], Any],
    request_label: str,
    unavailable_message: str = '所有可用节点暂时不可用，请稍后重试',
    taiyi_user_identity: Optional[dict] = None,
    affinity_key: Optional[str] = None,
    prefix_fingerprint: Optional[str] = None,
    affinity_report: Optional[dict] = None,
) -> tuple[Optional[Any], Optional[_PreparedProxyAttempt]]:
    """容量耗尽后的三级重试：先同节点换密钥，再换节点，最后返回错误。

    重试层级：
    1. 同节点换密钥：节点仍有健康密钥且未全部尝试过时，排除已失败
       密钥后重新发起（避免不必要的节点切换）；
    2. 换节点：同节点密钥耗尽时走 get_node_url(exclude_node_urls=...)；
    3. 返回错误：无节点可用时返回 service_unavailable 响应。
    """
    cleanup_attempt = getattr(
        nodeproxy_service, 'cleanup_backend_capacity_exhausted_attempt', None)
    if callable(cleanup_attempt):
        try:
            cleanup_attempt(current_attempt.node_url,
                            current_attempt.request_ctx, payload)
        except NorthboundQuotaProcessingError as exc:
            message = exc.detail or str(exc) or '北向配额处理失败'
            logger.warning('北向配额处理异常: {}', message)
            return service_unavailable_builder(message), None

    # 层级1：同节点换密钥重试（未把节点加入排除集，保持节点可用）
    attempted_api_key_ids = set(
        getattr(current_attempt.request_ctx, 'attempted_api_key_ids', None) or ())
    failed_entry = getattr(
        current_attempt.request_ctx, 'node_api_key_entry', None)
    if failed_entry is not None:
        attempted_api_key_ids.add(failed_entry.api_key_id)

    if current_attempt.node_url not in attempted_node_urls:
        has_healthy_keys = getattr(
            nodeproxy_service, '_node_has_healthy_api_keys', None)
        node_has_healthy_keys = callable(has_healthy_keys) and has_healthy_keys(
            current_attempt.node_url, exclude_entry=failed_entry)
        if node_has_healthy_keys:
            logger.warning(
                '{}命中后端容量限制，同节点换密钥重试 {} (已失败密钥数: {})',
                request_label, current_attempt.node_url,
                len(attempted_api_key_ids),
            )
            error_response, next_attempt = _prepare_proxy_attempt(
                nodeproxy_service=nodeproxy_service,
                node_url=current_attempt.node_url,
                model_name=model_name,
                model_type=model_type,
                request_protocol=request_protocol,
                ownerapp_id=ownerapp_id,
                request_action=request_action,
                request_count=request_count,
                estimated_total_tokens=estimated_total_tokens,
                stream=stream,
                request_data=request_data,
                client_ip=client_ip,
                api_key_id=api_key_id,
                protocol_resolver=protocol_resolver,
                quota_error_builder=quota_error_builder,
                service_unavailable_builder=service_unavailable_builder,
                attempted_api_key_ids=attempted_api_key_ids,
                node_excluded_api_key_ids=attempted_api_key_ids,
                taiyi_user_identity=taiyi_user_identity,
            )
            if next_attempt is not None:
                _apply_affinity_to_context(
                    next_attempt.request_ctx,
                    prefix_fingerprint=prefix_fingerprint,
                    affinity_key=affinity_key,
                    affinity_report=affinity_report,
                )
            return error_response, next_attempt

    # 层级2：同节点密钥耗尽，切换节点
    attempted_node_urls.add(current_attempt.node_url)
    try:
        next_node_url = nodeproxy_service.get_node_url(
            model_name,
            model_type,
            request_protocol=request_protocol,
            allow_cross_protocol=allow_cross_protocol,
            exclude_node_urls=attempted_node_urls,
            affinity_key=affinity_key,
            affinity_report=affinity_report,
        )
    except NodeModelQuotaExceeded as exc:
        message = exc.detail or str(exc) or '模型配额已耗尽'
        logger.warning('节点模型配额不足: {}', message)
        return quota_error_builder(message), None

    if not next_node_url:
        return service_unavailable_builder(unavailable_message), None

    logger.warning('{}命中后端容量限制，切换节点 {} -> {}', request_label,
                   current_attempt.node_url, next_node_url)
    error_response, next_attempt = _prepare_proxy_attempt(
        nodeproxy_service=nodeproxy_service,
        node_url=next_node_url,
        model_name=model_name,
        model_type=model_type,
        request_protocol=request_protocol,
        ownerapp_id=ownerapp_id,
        request_action=request_action,
        request_count=request_count,
        estimated_total_tokens=estimated_total_tokens,
        stream=stream,
        request_data=request_data,
        client_ip=client_ip,
        api_key_id=api_key_id,
        protocol_resolver=protocol_resolver,
        quota_error_builder=quota_error_builder,
        service_unavailable_builder=service_unavailable_builder,
        taiyi_user_identity=taiyi_user_identity,
    )
    if next_attempt is not None:
        _apply_affinity_to_context(
            next_attempt.request_ctx,
            prefix_fingerprint=prefix_fingerprint,
            affinity_key=affinity_key,
            affinity_report=affinity_report,
        )
    return error_response, next_attempt


router = APIRouter(tags=["OpenAI兼容接口"])


@router.post('/chat/completions')
async def chat_completions_v1(
    request: ChatCompletionRequest,
    raw_request: Request = None,
    nodeproxy_service: NodeProxyService = Depends(get_node_proxy_service),
    access_ctx: AccessKeyContext = Depends(check_access_key),
):
    """Completion API similar to OpenAI's API.

    Refer to  `https://platform.openai.com/docs/api-reference/chat/create`
    for the API specification.

    The request should be a JSON object with the following fields:
    - model: model name. Available from /v1/models.
    - messages: string prompt or chat history in OpenAI format. Chat history
        example: `[{"role": "user", "content": "hi"}]`.
    - temperature (float): to modulate the next token probability
    - top_p (float): If set to float < 1, only the smallest set of most
        probable tokens with probabilities that add up to top_p or higher
        are kept for generation.
    - n (int): How many chat completion choices to generate for each input
        message. **Only support one here**.
    - stream: whether to stream the results or not. Default to false.
    - max_tokens (int | None): output token nums. Default to None.
    - repetition_penalty (float): The parameter for repetition penalty.
        1.0 means no penalty
    - stop (str | List[str] | None): To stop generating further
        tokens. Only accept stop words that's encoded to one token idex.
    - response_format (Dict | None): Only pytorch backend support formatting
        response. Examples: `{"type": "json_schema", "json_schema": {"name":
        "test","schema": {"properties": {"name": {"type": "string"}},
        "required": ["name"], "type": "object"}}}`
        or `{"type": "regex_schema", "regex_schema": "call me [A-Za-z]{1,10}"}`
    - logit_bias (Dict): Bias to logits. Only supported in pytorch engine.
    - tools (List): A list of tools the model may call. Currently, only
        internlm2 functions are supported as a tool. Use this to specify a
        list of functions for which the model can generate JSON inputs.
    - tool_choice (str | object): Controls which (if any) tool is called by
        the model. `none` means the model will not call any tool and instead
        generates a message. Specifying a particular tool via {"type":
        "function", "function": {"name": "my_function"}} forces the model to
        call that tool. `auto` or `required` will put all the tools information
        to the model.

    Additional arguments supported by ApiProxy:
    - top_k (int): The number of the highest probability vocabulary
        tokens to keep for top-k-filtering
    - ignore_eos (bool): indicator for ignoring eos
    - skip_special_tokens (bool): Whether or not to remove special tokens
        in the decoding. Default to be True.
    - min_new_tokens (int): To generate at least numbers of tokens.
    - min_p (float): Minimum token probability, which will be scaled by the
        probability of the most likely token. It must be a value between
        0 and 1. Typical values are in the 0.01-0.2 range, comparably
        selective as setting `top_p` in the 0.99-0.8 range (use the
        opposite of normal `top_p` values)

    Currently we do not support the following features:
    - presence_penalty (replaced with repetition_penalty)
    - frequency_penalty (replaced with repetition_penalty)
    """

    model_type = ModelType.chat.value
    check_response = await nodeproxy_service.check_request_model(
        request.model,
        model_type,
        request_protocol=ProtocolType.openai,
        allow_cross_protocol=True,
        effective_allowed_models=access_ctx.effective_allowed_models,
    )
    if check_response is not None:
        return check_response

    request_dict = request.model_dump(exclude_none=True)
    session_id = get_taiyi_session_id(
        raw_request) if raw_request is not None else None
    affinity_key = nodeproxy_service.build_affinity_key(
        request_dict, session_id)
    prefix_fingerprint = compute_prefix_fingerprint(request_dict)
    affinity_report: dict = {}
    try:
        node_url = nodeproxy_service.get_node_url(
            request.model,
            model_type,
            request_protocol=ProtocolType.openai,
            allow_cross_protocol=True,
            affinity_key=affinity_key,
            affinity_report=affinity_report,
        )
    except NodeModelQuotaExceeded as exc:
        message = exc.detail or str(exc) or '模型配额已耗尽'
        logger.warning('节点模型配额不足: {}', message)
        return create_error_response(HTTPStatus.TOO_MANY_REQUESTS, message, error_type='quota_exceeded')

    if not node_url:
        return nodeproxy_service.handle_unavailable_model(request.model, model_type)

    logger.debug('应用 {} 将请求转发到节点 {}', access_ctx.ownerapp_id, node_url)
    extra_parameters = _extract_request_extra_parameters(request)
    request_payload = orjson.dumps(
        request_dict).decode('utf-8', errors='ignore')
    prompt_token_estimate = _estimate_chat_prompt_tokens(request)
    total_token_estimate = _estimate_chat_total_tokens(request)
    client_ip = get_client_real_ip_via_gateway(raw_request)
    taiyi_user_identity = extract_taiyi_user_identity(raw_request)
    error_response, attempt = _prepare_proxy_attempt(
        nodeproxy_service=nodeproxy_service,
        node_url=node_url,
        model_name=request.model,
        model_type=model_type,
        request_protocol=ProtocolType.openai,
        ownerapp_id=access_ctx.ownerapp_id,
        request_action=RequestAction.completions,
        request_count=prompt_token_estimate,
        estimated_total_tokens=total_token_estimate,
        stream=request.stream,
        request_data=request_payload,
        client_ip=client_ip,
        api_key_id=access_ctx.api_key_id,
        protocol_resolver=_resolve_openai_target_protocol,
        quota_error_builder=_build_openai_quota_exceeded_response,
        service_unavailable_builder=_build_openai_service_unavailable_response,
        taiyi_user_identity=taiyi_user_identity,
    )
    if error_response is not None:
        return error_response
    assert attempt is not None
    _apply_affinity_to_context(
        attempt.request_ctx,
        prefix_fingerprint=prefix_fingerprint,
        affinity_key=affinity_key,
        affinity_report=affinity_report,
    )

    backend_request = (
        openai_chat_request_to_anthropic_request(request_dict)
        if attempt.target_protocol == ProtocolType.anthropic
        else request_dict
    )
    backend_request = _merge_backend_extra_parameters(
        backend_request, extra_parameters)
    if attempt.target_protocol == ProtocolType.anthropic and attempt.anthropic_cache_enabled:
        backend_request = inject_anthropic_cache_breakpoints(backend_request)
    backend_endpoint = '/v1/messages' if attempt.target_protocol == ProtocolType.anthropic else '/v1/chat/completions'

    if request.stream is True:
        raw_stream = nodeproxy_service.stream_generate(
            backend_request,
            attempt.node_url,
            backend_endpoint,
            attempt.api_key,
            request_context=attempt.request_ctx,
            protocol_type=attempt.target_protocol,
            request_proxy_url=attempt.request_proxy_url,
        )
        if attempt.target_protocol == ProtocolType.anthropic:
            raw_stream = iter_openai_sse_from_anthropic(
                raw_stream, model_name=request.model)

        completion_segments: List[str] = []
        raw_response_chunks: List[str] = []
        backend_error: Dict[str, Optional[str]] = {
            'message': None, 'stack': None}
        client_disconnected = False
        stream_completed = False
        first_token_recorded = False

        def _mark_client_disconnect() -> None:
            nonlocal client_disconnected, stream_completed
            if stream_completed or client_disconnected:
                return
            client_disconnected = True
            attempt.request_ctx.abort = True
            _merge_error_info(
                backend_error, 'Client disconnected during streaming', None)

        def stream_with_usage_logging():
            nonlocal stream_completed, first_token_recorded
            try:
                for chunk in raw_stream:
                    logger.debug('流式数据片段: {}', chunk)
                    if isinstance(chunk, (bytes, bytearray)):
                        try:
                            text = chunk.decode('utf-8', errors='ignore')
                        except Exception:  # noqa: BLE001
                            text = ''
                    elif isinstance(chunk, str):
                        text = chunk
                    else:
                        text = str(chunk)
                    if text:
                        raw_response_chunks.append(text)
                        for line in text.splitlines():
                            stripped = line.strip()
                            if not stripped:
                                continue
                            payload_obj: Optional[Any] = None
                            is_data_line = stripped.startswith('data:')
                            if is_data_line:
                                payload = stripped[5:].strip()
                                if not payload or payload == '[DONE]':
                                    continue
                                if attempt.request_ctx.first_response_time is None and not first_token_recorded:
                                    attempt.request_ctx.first_response_time = time.time()
                                    first_token_recorded = True
                                payload_obj = _try_loads_json(payload)
                                if isinstance(payload_obj, dict):
                                    _append_response_text(
                                        payload_obj, completion_segments, is_chat=True)
                            elif stripped.startswith('event:') or stripped.startswith(':'):
                                continue
                            else:
                                payload_obj = _try_loads_json(stripped)

                            if payload_obj is not None:
                                if isinstance(payload_obj, dict):
                                    usage_payload = payload_obj.get('usage')
                                    if isinstance(usage_payload, dict):
                                        _apply_usage_to_context(
                                            attempt.request_ctx, usage_payload)
                                    _apply_payload_token_counts(
                                        attempt.request_ctx, payload_obj)
                                message, stack = _extract_backend_error(
                                    payload_obj)
                                _merge_error_info(
                                    backend_error, message, stack)
                            elif not is_data_line:
                                fallback_msg = _to_error_text(stripped)
                                if fallback_msg:
                                    _merge_error_info(
                                        backend_error, fallback_msg, None)
                    yield chunk
                stream_completed = True
            except GeneratorExit:
                _mark_client_disconnect()
                raise
            except Exception as exc:  # noqa: BLE001
                if isinstance(exc, asyncio.CancelledError) or bool(
                    exc.__class__.__name__ in {
                        'ClientDisconnect', 'ClientDisconnectError'}
                ):
                    _mark_client_disconnect()
                raise
            finally:
                if backend_error['message'] or backend_error['stack']:
                    _apply_backend_error_info(
                        attempt.request_ctx,
                        backend_error.get('message'),
                        backend_error.get('stack'),
                    )
                if raw_response_chunks:
                    attempt.request_ctx.response_data = ''.join(
                        raw_response_chunks)
                _finalize_token_counts(
                    request_ctx=attempt.request_ctx,
                    prompt_estimate=prompt_token_estimate,
                    completion_segments=completion_segments,
                    model_name=request.model,
                )

        background_task = nodeproxy_service.create_background_tasks(
            attempt.node_url, attempt.request_ctx)
        return DisconnectHandlerStreamingResponse(
            stream_with_usage_logging(),
            background=background_task,
            on_disconnect=_mark_client_disconnect,
        )
    else:
        attempted_node_urls: set[str] = set()
        while True:
            backend_request = (
                openai_chat_request_to_anthropic_request(request_dict)
                if attempt.target_protocol == ProtocolType.anthropic
                else request_dict
            )
            backend_request = _merge_backend_extra_parameters(
                backend_request, extra_parameters)
            if attempt.target_protocol == ProtocolType.anthropic and attempt.anthropic_cache_enabled:
                backend_request = inject_anthropic_cache_breakpoints(
                    backend_request)
            backend_endpoint = '/v1/messages' if attempt.target_protocol == ProtocolType.anthropic else '/v1/chat/completions'
            response = await nodeproxy_service.generate(
                backend_request,
                attempt.node_url,
                backend_endpoint,
                attempt.api_key,
                protocol_type=attempt.target_protocol,
                request_proxy_url=attempt.request_proxy_url,
            )
            try:
                raw_payload = orjson.loads(response)
            except Exception:  # noqa: BLE001
                error_message = f'Failed to decode backend response: {response!r}'
                stack = traceback.format_exc()
                _apply_backend_error_info(
                    attempt.request_ctx, error_message, stack)
                nodeproxy_service.post_call(
                    attempt.node_url, attempt.request_ctx)
                raise

            if NodeProxyService.is_backend_capacity_exhausted_error(raw_payload):
                error_response, next_attempt = _retry_proxy_attempt_after_capacity_exhausted(
                    nodeproxy_service=nodeproxy_service,
                    current_attempt=attempt,
                    payload=raw_payload,
                    attempted_node_urls=attempted_node_urls,
                    model_name=request.model,
                    model_type=model_type,
                    request_protocol=ProtocolType.openai,
                    allow_cross_protocol=True,
                    ownerapp_id=access_ctx.ownerapp_id,
                    request_action=RequestAction.completions,
                    request_count=prompt_token_estimate,
                    estimated_total_tokens=total_token_estimate,
                    stream=request.stream,
                    request_data=request_payload,
                    client_ip=client_ip,
                    api_key_id=access_ctx.api_key_id,
                    protocol_resolver=_resolve_openai_target_protocol,
                    quota_error_builder=_build_openai_quota_exceeded_response,
                    service_unavailable_builder=_build_openai_service_unavailable_response,
                    request_label='Chat completions 请求',
                    taiyi_user_identity=taiyi_user_identity,
                    affinity_key=affinity_key,
                    prefix_fingerprint=prefix_fingerprint,
                    affinity_report=affinity_report,
                )
                if error_response is not None:
                    return error_response
                assert next_attempt is not None
                attempt = next_attempt
                continue

            payload = raw_payload
            if attempt.target_protocol == ProtocolType.anthropic:
                payload = anthropic_response_to_openai_payload(
                    payload, request.model)
                response = orjson.dumps(payload).decode(
                    'utf-8', errors='ignore')
            attempt.request_ctx.response_data = response
            message, stack = _extract_backend_error(payload)
            _apply_backend_error_info(attempt.request_ctx, message, stack)
            usage = payload.get('usage') if isinstance(payload, dict) else None
            if isinstance(usage, dict):
                _apply_usage_to_context(attempt.request_ctx, usage)
            if isinstance(payload, dict):
                if usage is None:
                    _apply_usage_to_context(attempt.request_ctx, payload)
                _apply_payload_token_counts(attempt.request_ctx, payload)
                completion_segments: List[str] = []
                _append_response_text(
                    payload, completion_segments, is_chat=True)
                _finalize_token_counts(
                    request_ctx=attempt.request_ctx,
                    prompt_estimate=prompt_token_estimate,
                    completion_segments=completion_segments,
                    model_name=request.model,
                )
            nodeproxy_service.post_call(attempt.node_url, attempt.request_ctx)
            return _build_backend_json_response(payload)


@router.post('/completions')
async def completions_v1(
    request: CompletionRequest,
    raw_request: Request = None,
    nodeproxy_service: NodeProxyService = Depends(get_node_proxy_service),
    access_ctx: AccessKeyContext = Depends(check_access_key),
):
    """Completion API similar to OpenAI's API.

    Go to `https://platform.openai.com/docs/api-reference/completions/create`
    for the API specification.

    The request should be a JSON object with the following fields:
    - model (str): model name. Available from /v1/models.
    - prompt (str): the input prompt.
    - suffix (str): The suffix that comes after a completion of inserted text.
    - max_tokens (int): output token nums. Default to 16.
    - temperature (float): to modulate the next token probability
    - top_p (float): If set to float < 1, only the smallest set of most
        probable tokens with probabilities that add up to top_p or higher
        are kept for generation.
    - n (int): How many chat completion choices to generate for each input
        message. **Only support one here**.
    - stream: whether to stream the results or not. Default to false.
    - repetition_penalty (float): The parameter for repetition penalty.
        1.0 means no penalty
    - user (str): A unique identifier representing your end-user.
    - stop (str | List[str] | None): To stop generating further
        tokens. Only accept stop words that's encoded to one token idex.

    Additional arguments supported by ApiProxy:
    - ignore_eos (bool): indicator for ignoring eos
    - skip_special_tokens (bool): Whether or not to remove special tokens
        in the decoding. Default to be True.
    - top_k (int): The number of the highest probability vocabulary
        tokens to keep for top-k-filtering

    Currently we do not support the following features:
    - logprobs (not supported yet)
    - presence_penalty (replaced with repetition_penalty)
    - frequency_penalty (replaced with repetition_penalty)
    """
    model_type = ModelType.chat.value
    check_response = await nodeproxy_service.check_request_model(
        request.model,
        model_type,
        request_protocol=ProtocolType.openai,
        allow_cross_protocol=True,
        effective_allowed_models=access_ctx.effective_allowed_models,
    )
    if check_response is not None:
        return check_response
    request_dict = request.model_dump(exclude_none=True)
    session_id = get_taiyi_session_id(
        raw_request) if raw_request is not None else None
    affinity_key = nodeproxy_service.build_affinity_key(
        request_dict, session_id)
    prefix_fingerprint = compute_prefix_fingerprint(request_dict)
    affinity_report: dict = {}
    try:
        node_url = nodeproxy_service.get_node_url(
            request.model,
            model_type,
            request_protocol=ProtocolType.openai,
            allow_cross_protocol=True,
            affinity_key=affinity_key,
            affinity_report=affinity_report,
        )
    except NodeModelQuotaExceeded as exc:
        message = exc.detail or str(exc) or '模型配额已耗尽'
        logger.warning('节点模型配额不足: {}', message)
        return create_error_response(HTTPStatus.TOO_MANY_REQUESTS, message, error_type='quota_exceeded')
    if not node_url:
        return nodeproxy_service.handle_unavailable_model(request.model, model_type)

    logger.debug('应用 {} 将请求转发到节点 {}', access_ctx.ownerapp_id, node_url)
    extra_parameters = _extract_request_extra_parameters(request)
    request_payload = orjson.dumps(
        request_dict).decode('utf-8', errors='ignore')
    prompt_token_estimate = _estimate_completion_prompt_tokens(request)
    total_token_estimate = _estimate_completion_total_tokens(request)
    client_ip = get_client_real_ip_via_gateway(raw_request)
    taiyi_user_identity = extract_taiyi_user_identity(raw_request)
    error_response, attempt = _prepare_proxy_attempt(
        nodeproxy_service=nodeproxy_service,
        node_url=node_url,
        model_name=request.model,
        model_type=model_type,
        request_protocol=ProtocolType.openai,
        ownerapp_id=access_ctx.ownerapp_id,
        request_action=RequestAction.completions,
        request_count=prompt_token_estimate,
        estimated_total_tokens=total_token_estimate,
        stream=request.stream,
        request_data=request_payload,
        client_ip=client_ip,
        api_key_id=access_ctx.api_key_id,
        protocol_resolver=_resolve_openai_target_protocol,
        quota_error_builder=_build_openai_quota_exceeded_response,
        service_unavailable_builder=_build_openai_service_unavailable_response,
        taiyi_user_identity=taiyi_user_identity,
    )
    if error_response is not None:
        return error_response
    assert attempt is not None
    _apply_affinity_to_context(
        attempt.request_ctx,
        prefix_fingerprint=prefix_fingerprint,
        affinity_key=affinity_key,
        affinity_report=affinity_report,
    )

    backend_request = (
        openai_completion_request_to_anthropic_request(request_dict)
        if attempt.target_protocol == ProtocolType.anthropic
        else request_dict
    )
    backend_request = _merge_backend_extra_parameters(
        backend_request, extra_parameters)
    backend_endpoint = '/v1/messages' if attempt.target_protocol == ProtocolType.anthropic else '/v1/completions'

    if request.stream is True:
        raw_stream = nodeproxy_service.stream_generate(
            backend_request,
            attempt.node_url,
            backend_endpoint,
            attempt.api_key,
            request_context=attempt.request_ctx,
            protocol_type=attempt.target_protocol,
            request_proxy_url=attempt.request_proxy_url,
        )
        if attempt.target_protocol == ProtocolType.anthropic:
            raw_stream = iter_openai_sse_from_anthropic(
                raw_stream, model_name=request.model)

        completion_segments: List[str] = []
        raw_response_chunks: List[str] = []
        backend_error: Dict[str, Optional[str]] = {
            'message': None, 'stack': None}
        client_disconnected = False
        stream_completed = False
        first_token_recorded = False

        def _mark_client_disconnect() -> None:
            nonlocal client_disconnected, stream_completed
            if stream_completed or client_disconnected:
                return
            client_disconnected = True
            attempt.request_ctx.abort = True
            _merge_error_info(
                backend_error, 'Client disconnected during streaming', None)

        def stream_with_usage_logging():
            nonlocal stream_completed, first_token_recorded
            try:
                for chunk in raw_stream:
                    logger.debug('流式数据片段: {}', chunk)
                    if isinstance(chunk, (bytes, bytearray)):
                        try:
                            text = chunk.decode('utf-8', errors='ignore')
                        except Exception:  # noqa: BLE001
                            text = ''
                    elif isinstance(chunk, str):
                        text = chunk
                    else:
                        text = str(chunk)
                    if text:
                        raw_response_chunks.append(text)
                        for line in text.splitlines():
                            stripped = line.strip()
                            if not stripped:
                                continue
                            payload_obj: Optional[Any] = None
                            is_data_line = stripped.startswith('data:')
                            if is_data_line:
                                payload = stripped[5:].strip()
                                if not payload or payload == '[DONE]':
                                    continue
                                if attempt.request_ctx.first_response_time is None and not first_token_recorded:
                                    attempt.request_ctx.first_response_time = time.time()
                                    first_token_recorded = True
                                payload_obj = _try_loads_json(payload)
                                if isinstance(payload_obj, dict):
                                    _append_response_text(
                                        payload_obj, completion_segments, is_chat=False)
                            elif stripped.startswith('event:') or stripped.startswith(':'):
                                continue
                            else:
                                payload_obj = _try_loads_json(stripped)

                            if payload_obj is not None:
                                if isinstance(payload_obj, dict):
                                    usage_payload = payload_obj.get('usage')
                                    if isinstance(usage_payload, dict):
                                        _apply_usage_to_context(
                                            attempt.request_ctx, usage_payload)
                                    _apply_payload_token_counts(
                                        attempt.request_ctx, payload_obj)
                                message, stack = _extract_backend_error(
                                    payload_obj)
                                _merge_error_info(
                                    backend_error, message, stack)
                            elif not is_data_line:
                                fallback_msg = _to_error_text(stripped)
                                if fallback_msg:
                                    _merge_error_info(
                                        backend_error, fallback_msg, None)
                    yield chunk
                stream_completed = True
            except GeneratorExit:
                _mark_client_disconnect()
                raise
            except Exception as exc:  # noqa: BLE001
                if isinstance(exc, asyncio.CancelledError) or exc.__class__.__name__ in {'ClientDisconnect', 'ClientDisconnectError'}:
                    _mark_client_disconnect()
                raise
            finally:
                if backend_error['message'] or backend_error['stack']:
                    _apply_backend_error_info(
                        attempt.request_ctx,
                        backend_error.get('message'),
                        backend_error.get('stack'),
                    )
                if raw_response_chunks:
                    attempt.request_ctx.response_data = ''.join(
                        raw_response_chunks)
                _finalize_token_counts(
                    request_ctx=attempt.request_ctx,
                    prompt_estimate=prompt_token_estimate,
                    completion_segments=completion_segments,
                    model_name=request.model,
                )

        background_task = nodeproxy_service.create_background_tasks(
            attempt.node_url, attempt.request_ctx)
        return DisconnectHandlerStreamingResponse(
            stream_with_usage_logging(),
            background=background_task,
            on_disconnect=_mark_client_disconnect,
        )
    else:
        attempted_node_urls: set[str] = set()
        while True:
            backend_request = (
                openai_completion_request_to_anthropic_request(request_dict)
                if attempt.target_protocol == ProtocolType.anthropic
                else request_dict
            )
            backend_request = _merge_backend_extra_parameters(
                backend_request, extra_parameters)
            backend_endpoint = '/v1/messages' if attempt.target_protocol == ProtocolType.anthropic else '/v1/completions'
            response = await nodeproxy_service.generate(
                backend_request,
                attempt.node_url,
                backend_endpoint,
                attempt.api_key,
                protocol_type=attempt.target_protocol,
                request_proxy_url=attempt.request_proxy_url,
            )
            try:
                raw_payload = orjson.loads(response)
            except Exception:  # noqa: BLE001
                error_message = f'Failed to decode backend response: {response!r}'
                stack = traceback.format_exc()
                _apply_backend_error_info(
                    attempt.request_ctx, error_message, stack)
                nodeproxy_service.post_call(
                    attempt.node_url, attempt.request_ctx)
                raise

            if NodeProxyService.is_backend_capacity_exhausted_error(raw_payload):
                error_response, next_attempt = _retry_proxy_attempt_after_capacity_exhausted(
                    nodeproxy_service=nodeproxy_service,
                    current_attempt=attempt,
                    payload=raw_payload,
                    attempted_node_urls=attempted_node_urls,
                    model_name=request.model,
                    model_type=model_type,
                    request_protocol=ProtocolType.openai,
                    allow_cross_protocol=True,
                    ownerapp_id=access_ctx.ownerapp_id,
                    request_action=RequestAction.completions,
                    request_count=prompt_token_estimate,
                    estimated_total_tokens=total_token_estimate,
                    stream=request.stream,
                    request_data=request_payload,
                    client_ip=client_ip,
                    api_key_id=access_ctx.api_key_id,
                    protocol_resolver=_resolve_openai_target_protocol,
                    quota_error_builder=_build_openai_quota_exceeded_response,
                    service_unavailable_builder=_build_openai_service_unavailable_response,
                    request_label='Completions 请求',
                    taiyi_user_identity=taiyi_user_identity,
                    affinity_key=affinity_key,
                    prefix_fingerprint=prefix_fingerprint,
                    affinity_report=affinity_report,
                )
                if error_response is not None:
                    return error_response
                assert next_attempt is not None
                attempt = next_attempt
                continue

            payload = raw_payload
            if attempt.target_protocol == ProtocolType.anthropic:
                payload = anthropic_response_to_openai_payload(
                    payload, request.model)
                response = orjson.dumps(payload).decode(
                    'utf-8', errors='ignore')
            attempt.request_ctx.response_data = response
            message, stack = _extract_backend_error(payload)
            _apply_backend_error_info(attempt.request_ctx, message, stack)
            usage = payload.get('usage') if isinstance(payload, dict) else None
            if isinstance(usage, dict):
                _apply_usage_to_context(attempt.request_ctx, usage)
            if isinstance(payload, dict):
                if usage is None:
                    _apply_usage_to_context(attempt.request_ctx, payload)
                _apply_payload_token_counts(attempt.request_ctx, payload)
                completion_segments: List[str] = []
                _append_response_text(
                    payload, completion_segments, is_chat=False)
                _finalize_token_counts(
                    request_ctx=attempt.request_ctx,
                    prompt_estimate=prompt_token_estimate,
                    completion_segments=completion_segments,
                    model_name=request.model,
                )
            nodeproxy_service.post_call(attempt.node_url, attempt.request_ctx)
            return _build_backend_json_response(payload)
