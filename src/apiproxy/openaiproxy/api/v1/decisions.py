# /*********************************************
#                    _ooOoo_
#                   o8888888o
#                   88" . "88
#                   (| -_- |)
#                   O\  =  /O
#                ____/`---'\____
#              .'  \\|     |//  `.
#             /  \\|||  :  |||//  \
#            /  _||||| -:- |||||- \
#            |   | \\\  -  /// |   |
#            | \_|  ''\---/''  |   |
#            \  .-\__  `-`  ___/-. /
#          ___`. .'  /--.--\  `. . __
#       ."" '<  `.___\_<|>_/___.'  >'"".
#      | | :  `- \`.;`\ _ /`;.`/ - ` : | |
#      \  \ `-.   \_ __\ /__ _/   .-` /  /
# ======`-.____`-.___\_____/___.-`____.-'======
#                    `=---='
#
# ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
#            佛祖保佑       永无BUG
#            心外无法       法外无心
#            三宝弟子       三德子宏愿
# *********************************************/

from http import HTTPStatus
import traceback
from typing import Any, Optional

import orjson
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from openaiproxy.api.schemas import JevDecisionRequest
from openaiproxy.api.utils import AccessKeyContext, check_access_key
from openaiproxy.api.v1.completions import (
    _build_openai_quota_exceeded_response,
    _build_openai_service_unavailable_response,
    _prepare_proxy_attempt,
    _resolve_default_target_protocol,
    _retry_proxy_attempt_after_capacity_exhausted,
)
from openaiproxy.api.v1.rerank import (
    _apply_backend_error_info,
    _estimate_tokens,
    _extract_backend_error,
    _finalize_embedding_usage,
)
from openaiproxy.logging import logger
from openaiproxy.services.database.models.proxy.model import RequestAction
from openaiproxy.services.deps import get_node_proxy_service
from openaiproxy.services.database.models.node.model import ModelType, ProtocolType
from openaiproxy.services.nodeproxy.exceptions import NodeModelQuotaExceeded
from openaiproxy.services.nodeproxy.service import NodeProxyService, create_error_response
from openaiproxy.utils.viagateway import get_client_real_ip_via_gateway


router = APIRouter(tags=["OpenAI兼容接口"])

# Jev System One 决策端点：与 TypeSafe 原生 API 一致，官方 SDK 换 base_url 即可用。
JEV_SYSTEMONE_ENDPOINT = '/v1/systemone'


def _serialize_state_for_estimate(state: Any) -> str:
    """Serialize the decision state (str/dict/list) into text for token estimation."""
    if isinstance(state, str):
        return state
    try:
        return orjson.dumps(state).decode('utf-8', errors='ignore')
    except (TypeError, ValueError):  # noqa: BLE001 - defensive
        return str(state)


def _estimate_decision_input_tokens(request: JevDecisionRequest) -> int:
    """Estimate input tokens for a Jev decision request.

    Jev bills input tokens only (output is free), so the estimate covers
    the serialized state plus the question definitions.
    """
    total = _estimate_tokens(
        _serialize_state_for_estimate(request.state), request.model
    )
    for question in (request.questions or {}).values():
        try:
            question_text = orjson.dumps(question).decode('utf-8', errors='ignore')
        except (TypeError, ValueError):  # noqa: BLE001 - defensive
            question_text = str(question)
        total += _estimate_tokens(question_text, request.model)
    return total


@router.post('/systemone')
async def systemone_v1(
    request: JevDecisionRequest,
    raw_request: Request = None,
    nodeproxy_service: NodeProxyService = Depends(get_node_proxy_service),
    access_ctx: AccessKeyContext = Depends(check_access_key),
):
    """Jev System One decision API compatible with TypeSafe's contract.

    The endpoint forwards the request to a selected node that exposes a
    jev-capable decision model and records input-token usage estimates
    (Jev bills input tokens only).
    """
    model_type = ModelType.jev.value
    check_response = await nodeproxy_service.check_request_model(
        request.model,
        model_type,
        request_protocol=ProtocolType.openai,
        allow_cross_protocol=False,
        effective_allowed_models=access_ctx.effective_allowed_models,
    )
    if check_response is not None:
        return check_response

    try:
        node_url = nodeproxy_service.get_node_url(
            request.model,
            model_type,
            request_protocol=ProtocolType.openai,
            allow_cross_protocol=False,
        )
    except NodeModelQuotaExceeded as exc:
        message = exc.detail or str(exc) or '模型配额已耗尽'
        logger.warning('节点模型配额不足: {}', message)
        return create_error_response(HTTPStatus.TOO_MANY_REQUESTS, message, error_type='quota_exceeded')
    if not node_url:
        return nodeproxy_service.handle_unavailable_model(request.model, model_type)

    logger.debug('应用 {} 将请求转发到节点 {}', access_ctx.ownerapp_id, node_url)

    request_dict = request.model_dump(exclude_none=True)
    request_payload = orjson.dumps(request_dict).decode('utf-8', errors='ignore')
    prompt_token_estimate = _estimate_decision_input_tokens(request)
    total_token_estimate = prompt_token_estimate
    client_ip = get_client_real_ip_via_gateway(raw_request)
    error_response, attempt = _prepare_proxy_attempt(
        nodeproxy_service=nodeproxy_service,
        node_url=node_url,
        model_name=request.model,
        model_type=model_type,
        request_protocol=ProtocolType.openai,
        ownerapp_id=access_ctx.ownerapp_id,
        request_action=RequestAction.decisions,
        request_count=prompt_token_estimate,
        estimated_total_tokens=total_token_estimate,
        stream=False,
        request_data=request_payload,
        client_ip=client_ip,
        api_key_id=access_ctx.api_key_id,
        protocol_resolver=_resolve_default_target_protocol,
        quota_error_builder=_build_openai_quota_exceeded_response,
        service_unavailable_builder=_build_openai_service_unavailable_response,
    )
    if error_response is not None:
        return error_response
    assert attempt is not None

    attempted_node_urls: set[str] = set()
    while True:
        response = await nodeproxy_service.generate(
            request_dict,
            attempt.node_url,
            JEV_SYSTEMONE_ENDPOINT,
            attempt.api_key,
            protocol_type=attempt.target_protocol,
            request_proxy_url=attempt.request_proxy_url,
        )

        try:
            payload = orjson.loads(response)
        except Exception:  # noqa: BLE001
            error_message = f'Failed to decode backend decision response: {response!r}'
            stack = traceback.format_exc()
            _apply_backend_error_info(attempt.request_ctx, error_message, stack)
            nodeproxy_service.post_call(attempt.node_url, attempt.request_ctx)
            raise

        if NodeProxyService.is_backend_capacity_exhausted_error(payload):
            error_response, next_attempt = _retry_proxy_attempt_after_capacity_exhausted(
                nodeproxy_service=nodeproxy_service,
                current_attempt=attempt,
                payload=payload,
                attempted_node_urls=attempted_node_urls,
                model_name=request.model,
                model_type=model_type,
                request_protocol=ProtocolType.openai,
                allow_cross_protocol=False,
                ownerapp_id=access_ctx.ownerapp_id,
                request_action=RequestAction.decisions,
                request_count=prompt_token_estimate,
                estimated_total_tokens=total_token_estimate,
                stream=False,
                request_data=request_payload,
                client_ip=client_ip,
                api_key_id=access_ctx.api_key_id,
                protocol_resolver=_resolve_default_target_protocol,
                quota_error_builder=_build_openai_quota_exceeded_response,
                service_unavailable_builder=_build_openai_service_unavailable_response,
                request_label='Jev 决策请求',
            )
            if error_response is not None:
                return error_response
            assert next_attempt is not None
            attempt = next_attempt
            continue

        attempt.request_ctx.response_data = response
        message, stack = _extract_backend_error(payload)
        _apply_backend_error_info(attempt.request_ctx, message, stack)
        # Jev 只计输入 token：复用 embedding 的 usage 回填逻辑，
        # 后端返回 usage 则优先采用，否则用估算值，输出恒为 0。
        _finalize_embedding_usage(
            payload=payload,
            request_ctx=attempt.request_ctx,
            prompt_estimate=prompt_token_estimate,
        )

        nodeproxy_service.post_call(attempt.node_url, attempt.request_ctx)
        return JSONResponse(payload)
