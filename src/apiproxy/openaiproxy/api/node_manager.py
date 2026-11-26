from typing import Annotated, Any, Optional
from urllib.parse import urlparse
from uuid import UUID, uuid4

import httpx
from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, status
from fastapi.concurrency import run_in_threadpool

from openaiproxy.api.schemas import (
    CreateOpenAINode,
    NodeModelWithNodeResponse,
    OpenAINodeModelUpdate,
    OpenAINodeReponse,
    OpenAINodeUpdate,
    PageResponse,
    normalize_allowed_models,
)
from openaiproxy.api.utils import AsyncDbSession, check_api_key
from openaiproxy.logging import logger
from openaiproxy.services.database.models import (
    Node as OpenAINode,
    NodeModel as OpenAINodeModel,
)
from openaiproxy.services.database.models.app.crud import (
    select_app_model_access_policies_by_ownerapp_ids,
)
from openaiproxy.services.database.models.node.crud import (
    count_node_model_catalog,
    count_node_models,
    count_nodes,
    create_node_model_record,
    create_node_record,
    delete_node_model_record,
    delete_node_record,
    disable_node_and_models_by_url,
    select_node_by_id,
    select_node_by_url,
    select_node_model_catalog,
    select_node_model_by_id,
    select_node_model_by_unique,
    select_node_models,
    select_nodes,
    update_node_model_record,
    update_node_record,
    upsert_legacy_node_with_models,
)
from openaiproxy.services.database.models.node.model import ModelType, ProtocolType
from openaiproxy.services.database.models.proxy.crud import (
    count_proxy_node_status_logs,
    delete_proxy_node_status_by_node_ids,
    delete_proxy_node_status_logs_by_node_ids,
)
from openaiproxy.services.database.models.proxy.model import RequestAction
from openaiproxy.services.deps import get_node_proxy_service
from openaiproxy.services.nodeproxy.schemas import Node, Status
from openaiproxy.services.nodeproxy.service import NodeProxyService
from openaiproxy.utils.apikey import (
    ApiKeyEncryptionError,
    decrypt_api_key,
    encrypt_api_key,
)
from openaiproxy.utils.timezone import current_time_in_timezone

MODELS_ENDPOINT = '/v1/models'
MODELS_VERIFY_TIMEOUT = httpx.Timeout(5.0, connect=5.0, read=10.0)
ANTHROPIC_VERSION = '2023-06-01'

router = APIRouter(tags=['大模型节点管理'])


def _normalize_api_key(api_key: Optional[str]) -> Optional[str]:
    """Normalize a node api key value."""
    if api_key is None:
        return None
    stripped = api_key.strip()
    return stripped or None


def _normalize_request_proxy_url(request_proxy_url: Optional[str]) -> Optional[str]:
    """Normalize a node-level outbound proxy URL."""
    if request_proxy_url is None:
        return None
    stripped = request_proxy_url.strip()
    return stripped or None


def _validate_request_proxy_url(request_proxy_url: Optional[str]) -> Optional[str]:
    """Validate a node-level outbound proxy URL."""
    normalized = _normalize_request_proxy_url(request_proxy_url)
    if normalized is None:
        return None

    parsed_url = urlparse(normalized)
    if parsed_url.scheme not in {'http', 'https'} or not parsed_url.netloc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='节点代理地址仅支持 http/https 协议，且必须包含主机信息',
        )
    return normalized


def _build_node_request_headers(
    *,
    api_key: Optional[str],
    protocol_type: ProtocolType,
) -> dict[str, str] | None:
    """Build request headers for probing a node."""
    normalized_api_key = _normalize_api_key(api_key)
    if protocol_type == ProtocolType.anthropic:
        headers = {'anthropic-version': ANTHROPIC_VERSION}
        if normalized_api_key:
            headers['x-api-key'] = normalized_api_key
        return headers
    if normalized_api_key:
        return {'Authorization': f'Bearer {normalized_api_key}'}
    return None


def _encrypt_node_api_key(api_key: Optional[str], *, context: str | None = None) -> Optional[str]:
    """Encrypt node api key before persistence."""
    normalized = _normalize_api_key(api_key)
    if normalized is None:
        return None
    try:
        return encrypt_api_key(normalized)
    except ApiKeyEncryptionError as exc:  # noqa: BLE001
        label = context or 'unknown'
        logger.exception(f'节点 {label} API密钥加密失败')
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail='节点API密钥加密失败',
        ) from exc


def _decrypt_node_api_key(
    api_key: Optional[str],
    *,
    context: str | None = None,
    raise_on_error: bool = False,
) -> Optional[str]:
    """Decrypt node api key when exposing or probing a node."""
    if api_key is None:
        return None
    try:
        return decrypt_api_key(api_key)
    except ApiKeyEncryptionError as exc:  # noqa: BLE001
        label = context or 'unknown'
        if raise_on_error:
            logger.error(f'节点 {label} API密钥解密失败')
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail='节点API密钥不可用',
            ) from exc
        logger.warning(f'节点 {label} API密钥解密失败，已忽略')
        return None


def _clone_node_with_plain_api_key(node: OpenAINode) -> OpenAINodeReponse:
    """Return a node response payload with decrypted API key when possible."""
    node_payload = node.model_dump()
    node_payload['api_key'] = _decrypt_node_api_key(
        node.api_key,
        context=node.url or str(node.id),
        raise_on_error=False,
    )
    return OpenAINodeReponse.model_validate(node_payload)


def _should_verify_models_endpoint(
    *,
    verify: Optional[bool],
    trusted_without_models_endpoint: bool,
) -> bool:
    """Return whether the node should be verified through `/v1/models`."""
    if verify is False:
        return False
    if trusted_without_models_endpoint:
        return False
    return True


async def _request_node_models_payload(
    node_url: str,
    api_key: Optional[str],
    *,
    protocol_type: ProtocolType,
    auto_v1_api: bool,
    request_proxy_url: Optional[str],
    error_status: int,
    error_prefix: str,
) -> dict[str, Any]:
    """Fetch a node's `/v1/models` response with protocol-aware headers."""
    if not node_url:
        raise HTTPException(
            status_code=error_status,
            detail=f'{error_prefix}，节点地址不能为空',
        )

    headers = _build_node_request_headers(
        api_key=api_key,
        protocol_type=protocol_type,
    )
    models_url = NodeProxyService._build_backend_request_url(
        node_url,
        MODELS_ENDPOINT,
        auto_v1_api=auto_v1_api,
    )

    try:
        async with httpx.AsyncClient(
            timeout=MODELS_VERIFY_TIMEOUT,
            follow_redirects=True,
            proxy=request_proxy_url,
        ) as client:
            response = await client.get(models_url, headers=headers)
    except httpx.HTTPError as exc:  # noqa: BLE001
        logger.warning('节点 {} 请求/v1/models失败: {}', node_url, exc)
        raise HTTPException(
            status_code=error_status,
            detail=f'{error_prefix}，无法访问/v1/models接口',
        ) from exc

    if response.status_code != status.HTTP_200_OK:
        logger.warning('节点 {} 请求/v1/models失败，状态码: {}', node_url, response.status_code)
        raise HTTPException(
            status_code=error_status,
            detail=f'{error_prefix}，/v1/models返回状态码{response.status_code}',
        )

    try:
        payload = response.json()
    except ValueError as exc:  # noqa: BLE001
        logger.warning('节点 {} 请求/v1/models失败，响应不是有效JSON', node_url)
        raise HTTPException(
            status_code=error_status,
            detail=f'{error_prefix}，/v1/models返回非JSON响应',
        ) from exc

    if not isinstance(payload, dict):
        logger.warning('节点 {} 请求/v1/models失败，响应格式不是对象', node_url)
        raise HTTPException(
            status_code=error_status,
            detail=f'{error_prefix}，/v1/models返回格式异常',
        )
    return payload


async def _verify_node_protocols(
    *,
    node_url: str,
    api_key: Optional[str],
    protocol_type: ProtocolType,
    auto_v1_api: bool,
    request_proxy_url: Optional[str],
    verify: Optional[bool],
    trusted_without_models_endpoint: bool,
) -> None:
    """Verify a node according to its configured protocol capability."""
    if not _should_verify_models_endpoint(
        verify=verify,
        trusted_without_models_endpoint=trusted_without_models_endpoint,
    ):
        return

    protocols = (
        (ProtocolType.openai, ProtocolType.anthropic)
        if protocol_type == ProtocolType.both
        else (protocol_type,)
    )
    for verify_protocol in protocols:
        await _request_node_models_payload(
            node_url,
            api_key,
            protocol_type=verify_protocol,
            auto_v1_api=auto_v1_api,
            request_proxy_url=request_proxy_url,
            error_status=status.HTTP_400_BAD_REQUEST,
            error_prefix=f'节点验证失败（{verify_protocol.value}）' if protocol_type == ProtocolType.both else '节点验证失败',
        )


# 以下部分为遗留接口先不动
@router.get('/nodes/status', dependencies=[Depends(check_api_key)], deprecated=True)
def node_status(nodeproxy_service: NodeProxyService = Depends(get_node_proxy_service)):
    """Show nodes status."""
    try:
        raw_status = nodeproxy_service.status
    except Exception:  # noqa: BLE001
        return False
    sanitized_status: dict[str, Any] = {}
    for node_url, status_value in raw_status.items():
        if isinstance(status_value, Status):
            sanitized_status[node_url] = status_value.model_copy(
                deep=True,
                update={'api_key': None},
            )
        elif isinstance(status_value, dict):
            status_copy = dict(status_value)
            status_copy.pop('api_key', None)
            sanitized_status[node_url] = status_copy
        else:
            sanitized_status[node_url] = status_value
    return sanitized_status


@router.post('/nodes/add', dependencies=[Depends(check_api_key)], deprecated=True)
async def add_node(
    node: Node,
    session: AsyncDbSession,
    raw_request: Request = None,
    nodeproxy_service: NodeProxyService = Depends(get_node_proxy_service),
):
    """Add a node to the manager using the legacy payload format."""
    del raw_request
    status_payload = node.status or Status()
    node_type = status_payload.types[0] if status_payload.types else None

    def resolve_model_type(value: str | None) -> ModelType:
        try:
            return ModelType(value) if value is not None else ModelType.chat
        except ValueError:
            return ModelType.chat

    try:
        if nodeproxy_service is not None:
            result = await run_in_threadpool(nodeproxy_service.add, node.url, node.status)
            if result is not None:
                logger.error(f'节点 {node.url} 添加失败，原因: {result}')
                return result
    except Exception:  # noqa: BLE001
        logger.exception('通过节点代理服务添加节点时发生异常')
        return 'Failed to add, please check the input url.'

    now = current_time_in_timezone()
    try:
        try:
            encrypted_api_key = _encrypt_node_api_key(status_payload.api_key, context=node.url)
        except HTTPException:
            return 'Failed to add, please check the input url.'

        normalized_proxy_url = _validate_request_proxy_url(status_payload.request_proxy_url)
        await upsert_legacy_node_with_models(
            session=session,
            node_url=node.url,
            node_type=node_type,
            encrypted_api_key=encrypted_api_key,
            health_check=status_payload.health_check,
            trusted_without_models_endpoint=status_payload.trusted_without_models_endpoint,
            auto_v1_api=status_payload.auto_v1_api,
            protocol_type=status_payload.protocol_type,
            request_proxy_url=normalized_proxy_url,
            available=status_payload.avaiaible,
            updated_at=now,
            model_names=status_payload.models or [],
            model_type=resolve_model_type(node_type),
        )
        logger.info(f'节点 {node.url} 添加成功')
        return 'Added successfully'
    except Exception:  # noqa: BLE001
        logger.exception('保存节点信息到数据库失败')
        return 'Failed to add, please check the input url.'


@router.post('/nodes/remove', dependencies=[Depends(check_api_key)], deprecated=True)
async def remove_node(
    node_url: str,
    session: AsyncDbSession,
    nodeproxy_service: NodeProxyService = Depends(get_node_proxy_service),
):
    """Disable a node using the legacy payload format."""
    try:
        if nodeproxy_service is not None:
            await run_in_threadpool(nodeproxy_service.remove, node_url)
    except Exception:  # noqa: BLE001
        logger.exception('通过节点代理服务移除节点时发生异常')
        return 'Failed to delete, please check the input url.'

    try:
        await disable_node_and_models_by_url(
            session=session,
            node_url=node_url,
            updated_at=current_time_in_timezone(),
        )
        logger.info(f'节点 {node_url} 删除成功')
        return 'Deleted successfully'
    except Exception:  # noqa: BLE001
        logger.exception('保存节点删除信息失败')
        return 'Failed to delete, please check the input url.'


# 以下部分为新的节点管理接口

@router.get(
    '/nodes',
    dependencies=[Depends(check_api_key)],
    summary='获取OpenAI兼容服务节点',
)
async def get_openaiapi_nodes(
    enabled: Optional[bool] = None,
    expired: Optional[bool] = None,
    orderby: Optional[str] = None,
    offset: int = 0,
    limit: int = 20,
    *,
    session: AsyncDbSession,
) -> PageResponse[OpenAINodeReponse]:
    """获取OpenAI兼容服务节点。"""
    safe_offset = max(offset, 0)
    safe_limit = max(limit, 0) if limit is not None else None

    nodes = await select_nodes(
        enabled=enabled,
        expired=expired,
        orderby=orderby,
        offset=safe_offset,
        limit=safe_limit,
        session=session,
    )
    raw_total = await count_nodes(enabled=enabled, expired=expired, session=session)
    total = raw_total if isinstance(raw_total, int) else raw_total[0]

    response_nodes = [_clone_node_with_plain_api_key(node) for node in nodes]
    return PageResponse[OpenAINodeReponse](
        offset=safe_offset,
        total=int(total),
        data=response_nodes,
    )


@router.post(
    '/nodes',
    dependencies=[Depends(check_api_key)],
    summary='创建OpenAI兼容服务节点',
)
async def create_openaiapi_node(
    input: CreateOpenAINode,
    *,
    session: AsyncDbSession,
) -> OpenAINodeReponse:
    """Create a node record and verify its configured protocol capability."""
    existed = await select_node_by_url(input.url, session=session)
    if existed:
        return _clone_node_with_plain_api_key(existed)
    if input.id:
        existed = await select_node_by_id(input.id, session=session)
        if existed:
            return _clone_node_with_plain_api_key(existed)
    else:
        input.id = uuid4()

    normalized_proxy_url = _validate_request_proxy_url(input.request_proxy_url)
    await _verify_node_protocols(
        node_url=input.url,
        api_key=input.api_key,
        protocol_type=input.protocol_type,
        auto_v1_api=input.auto_v1_api,
        request_proxy_url=normalized_proxy_url,
        verify=input.verify,
        trusted_without_models_endpoint=input.trusted_without_models_endpoint,
    )

    current_time = current_time_in_timezone()
    input.created_at = current_time
    input.updated_at = current_time
    input.enabled = True
    node_payload = input.model_dump(exclude={'verify'})
    node_payload['api_key'] = _encrypt_node_api_key(input.api_key, context=input.url)
    node_payload['request_proxy_url'] = normalized_proxy_url
    node = await create_node_record(session=session, node_payload=node_payload)
    return _clone_node_with_plain_api_key(node)


@router.post(
    '/nodes/query',
    dependencies=[Depends(check_api_key)],
    summary='通过URL查询OpenAI兼容服务节点',
)
async def query_openaiapi_node_by_url(
    url: Optional[str] = None,
    *,
    session: AsyncDbSession,
) -> Optional[OpenAINodeReponse]:
    """Query a node by URL."""
    existed = await select_node_by_url(url, session=session)
    if not existed:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='节点不存在')
    return _clone_node_with_plain_api_key(existed)


@router.post(
    '/nodes/models',
    dependencies=[Depends(check_api_key)],
    summary='查询OpenAI兼容节点的模型',
)
async def fetch_openaiapi_node_models(
    node_id: UUID | None = Form(None),
    url: Optional[str] = Form(None),
    api_key: Optional[str] = Form(None),
    protocol_type: ProtocolType = Form(ProtocolType.openai),
    auto_v1_api: bool = Form(True),
    request_proxy_url: Optional[str] = Form(None),
    *,
    session: AsyncDbSession,
):
    """Fetch a node's advertised models using either stored or supplied config."""
    node_url = url
    node_api_key = api_key
    node_protocol_type = protocol_type
    node_auto_v1_api = auto_v1_api
    node_request_proxy_url = _validate_request_proxy_url(request_proxy_url)

    if node_id is not None:
        node = await select_node_by_id(node_id, session=session)
        if not node:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='节点不存在')
        node_url = node.url
        node_protocol_type = node.protocol_type
        node_auto_v1_api = bool(node.auto_v1_api)
        node_request_proxy_url = node.request_proxy_url
        if node_api_key is None:
            node_api_key = _decrypt_node_api_key(
                node.api_key,
                context=node.url or str(node_id),
                raise_on_error=False,
            )

    if not node_url:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='请提供节点ID或节点URL')

    payload = await _request_node_models_payload(
        node_url,
        node_api_key,
        protocol_type=node_protocol_type,
        auto_v1_api=node_auto_v1_api,
        request_proxy_url=node_request_proxy_url,
        error_status=status.HTTP_502_BAD_GATEWAY,
        error_prefix='获取节点模型失败',
    )

    models = payload.get('data') if isinstance(payload, dict) else None
    if not isinstance(models, list):
        logger.warning('节点 {} /v1/models 响应缺少有效的 data 列表', node_url)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail='获取节点模型失败，返回数据格式异常',
        )
    return payload


@router.get(
    '/models',
    dependencies=[Depends(check_api_key)],
    summary='跨节点分页查询模型目录',
)
async def get_openaiapi_models(
    model_name: Optional[str] = None,
    ownerapp_id: Annotated[
        Optional[list[str]],
        Query(description='应用ID，可重复传参多选，返回多应用准入模型并集'),
    ] = None,
    model_type: Optional[ModelType] = None,
    enabled: Optional[bool] = None,
    orderby: Optional[str] = None,
    offset: int = 0,
    limit: int = 20,
    *,
    session: AsyncDbSession,
) -> PageResponse[NodeModelWithNodeResponse]:
    """跨节点分页查询模型目录（服务端分页）。

    Args:
        model_name: 模型名称关键字，按包含关系模糊匹配。
        ownerapp_id: 应用ID列表（可重复传参多选）。先查询各应用的模型准入策略，
            取准入模型的并集作为可用模型范围，再在其中做其它条件过滤；
            任一应用无策略或白名单为空视为该应用不限制，整体即不限制。
            与调用记录无关。
        model_type: 模型类型过滤。
        enabled: 启用状态过滤。
        orderby: 排序表达式（如 "model_name desc"）。
        offset: 分页偏移。
        limit: 分页大小。
        session: 异步数据库会话。

    Returns:
        PageResponse，total 为过滤后的总数；每条记录 id 为节点模型ID
        （node_model_id，配额数据挂在该ID上），并携带所属节点名称 node_name。
    """
    safe_offset = max(offset, 0)
    safe_limit = max(limit, 0) if limit is not None else None
    normalized_keyword = model_name.strip() if model_name else None
    normalized_keyword = normalized_keyword or None
    # 归一化多选应用ID：去空白、去重、保持传参顺序
    normalized_ownerapp_ids: list[str] = []
    seen_ownerapp_ids: set[str] = set()
    for raw_ownerapp_id in ownerapp_id or []:
        stripped_ownerapp_id = raw_ownerapp_id.strip()
        if stripped_ownerapp_id and stripped_ownerapp_id not in seen_ownerapp_ids:
            seen_ownerapp_ids.add(stripped_ownerapp_id)
            normalized_ownerapp_ids.append(stripped_ownerapp_id)

    allowed_model_names: Optional[list[str]] = None
    if normalized_ownerapp_ids:
        # 批量取各应用准入策略，聚合语义为并集：模型只要被任一应用准入即可见；
        # 任一应用不限制（无策略或白名单为空）则整体不限制
        policies = await select_app_model_access_policies_by_ownerapp_ids(
            normalized_ownerapp_ids,
            session=session,
        )
        policy_by_ownerapp_id = {policy.ownerapp_id: policy for policy in policies}
        merged_model_names: list[str] = []
        seen_model_names: set[str] = set()
        for requested_ownerapp_id in normalized_ownerapp_ids:
            policy = policy_by_ownerapp_id.get(requested_ownerapp_id)
            policy_allowed_models = (
                normalize_allowed_models(policy.allowed_models) if policy is not None else None
            )
            if not policy_allowed_models:
                # 该应用不限制 → 并集为全集，无需白名单过滤
                merged_model_names = []
                break
            for allowed_model_name in policy_allowed_models:
                if allowed_model_name not in seen_model_names:
                    seen_model_names.add(allowed_model_name)
                    merged_model_names.append(allowed_model_name)
        allowed_model_names = merged_model_names or None

    catalog_rows = await select_node_model_catalog(
        model_name=normalized_keyword,
        model_names=allowed_model_names,
        model_type=model_type,
        enabled=enabled,
        orderby=orderby,
        offset=safe_offset,
        limit=safe_limit,
        session=session,
    )
    total = await count_node_model_catalog(
        model_name=normalized_keyword,
        model_names=allowed_model_names,
        model_type=model_type,
        enabled=enabled,
        session=session,
    )

    response_models = [
        NodeModelWithNodeResponse(
            id=node_model.id,
            node_id=node_model.node_id,
            node_name=node_name,
            model_name=node_model.model_name,
            model_type=node_model.model_type,
            enabled=node_model.enabled,
        )
        for node_model, node_name in catalog_rows
    ]
    return PageResponse[NodeModelWithNodeResponse](
        offset=safe_offset,
        total=int(total),
        data=response_models,
    )


@router.get(
    '/nodes/{node_id}',
    dependencies=[Depends(check_api_key)],
    summary='获取指定ID的OpenAI兼容服务节点',
)
async def get_openaiapi_node(
    node_id: UUID,
    *,
    session: AsyncDbSession,
) -> Optional[OpenAINodeReponse]:
    """Get a node by id."""
    existed = await select_node_by_id(node_id, session=session)
    if not existed:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='节点不存在')
    return _clone_node_with_plain_api_key(existed)


@router.post(
    '/nodes/{node_id}',
    dependencies=[Depends(check_api_key)],
    summary='更新OpenAI兼容服务节点',
)
async def update_openaiapi_node(
    node_id: UUID,
    update: OpenAINodeUpdate,
    *,
    session: AsyncDbSession,
    nodeproxy_service: NodeProxyService = Depends(get_node_proxy_service),
) -> OpenAINodeReponse:
    """Update a node and re-verify when connection-affecting fields change."""
    existed = await select_node_by_id(node_id, session=session)
    if not existed:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='节点不存在')

    update_payload = update.model_dump(exclude_unset=True)
    verify_flag = update_payload.pop('verify', update.verify)
    if not update_payload:
        return _clone_node_with_plain_api_key(existed)

    target_url = update_payload.get('url', existed.url)
    target_protocol_type = update_payload.get('protocol_type', existed.protocol_type)
    target_request_proxy_url = _validate_request_proxy_url(
        update_payload.get('request_proxy_url', existed.request_proxy_url)
    )

    if target_url and target_url != existed.url:
        duplicated = await select_node_by_url(target_url, session=session)
        if duplicated and duplicated.id != existed.id:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='节点地址已存在')

    effective_trusted_without_models_endpoint = bool(
        update_payload.get(
            'trusted_without_models_endpoint',
            existed.trusted_without_models_endpoint,
        )
    )
    effective_auto_v1_api = bool(
        update_payload.get(
            'auto_v1_api',
            existed.auto_v1_api,
        )
    )

    if 'api_key' in update_payload:
        normalized_api_key = _normalize_api_key(update_payload['api_key'])
        update_payload['api_key'] = normalized_api_key
    else:
        normalized_api_key = _decrypt_node_api_key(
            existed.api_key,
            context=existed.url or str(node_id),
            raise_on_error=False,
        )

    should_verify_update = (
        target_url != existed.url
        or ('api_key' in update_payload and normalized_api_key is not None)
        or target_protocol_type != existed.protocol_type
        or effective_auto_v1_api != existed.auto_v1_api
        or target_request_proxy_url != existed.request_proxy_url
    )
    if should_verify_update:
        await _verify_node_protocols(
            node_url=target_url,
            api_key=normalized_api_key,
            protocol_type=target_protocol_type,
            auto_v1_api=effective_auto_v1_api,
            request_proxy_url=target_request_proxy_url,
            verify=verify_flag,
            trusted_without_models_endpoint=effective_trusted_without_models_endpoint,
        )

    if 'api_key' in update_payload:
        update_payload['api_key'] = _encrypt_node_api_key(
            normalized_api_key,
            context=target_url or existed.url or str(node_id),
        )
    if 'request_proxy_url' in update_payload:
        update_payload['request_proxy_url'] = target_request_proxy_url

    # 记录更新前的明文 API Key，用于判断是否发生变更
    previous_plain_api_key = _decrypt_node_api_key(
        existed.api_key,
        context=existed.url or str(node_id),
        raise_on_error=False,
    )
    # 记录更新前的启用状态：禁用→启用切换需要触发节点可用性恢复
    was_enabled = bool(existed.enabled)

    existed = await update_node_record(
        session=session,
        node=existed,
        update_payload=update_payload,
        updated_at=current_time_in_timezone(),
    )

    # API Key 变更时，若节点曾因余额不足等原因被临时禁用，则立即恢复可用
    if (
        'api_key' in update_payload
        and nodeproxy_service is not None
        and normalized_api_key != previous_plain_api_key
    ):
        nodeproxy_service.restore_backend_node_availability(existed.url)

    # 重新启用节点（enabled False→True）时同步恢复节点可用状态：
    # 持久化的 ProxyNodeStatus.avaiaible=False 不会因启用而自动清除，
    # 刷新循环会继续信任该 False，导致节点启用后仍不可用，需显式恢复
    if (
        update_payload.get('enabled') is True
        and not was_enabled
        and nodeproxy_service is not None
    ):
        nodeproxy_service.restore_backend_node_availability(existed.url)

    return _clone_node_with_plain_api_key(existed)


@router.post(
    '/nodes/{node_id}/availability',
    dependencies=[Depends(check_api_key)],
    summary='手动恢复节点可用状态',
)
async def restore_openaiapi_node_availability(
    node_id: UUID,
    *,
    session: AsyncDbSession,
    nodeproxy_service: NodeProxyService = Depends(get_node_proxy_service),
) -> dict:
    """手动将持久化不可用的节点恢复为可用状态。

    适用场景：节点因密钥全部失效或心跳检查失败被标记为不可用后，
    密钥已重新配置但节点级 avaiaible 标志无法自动恢复
    （如 health_check 关闭、节点 /v1/models 接口异常等）。

    恢复动作复用 restore_backend_node_availability：
    本实例内存恢复 + 跨实例 ProxyNodeStatus.avaiaible 置 True + 清除不可用原因。
    """
    existed = await select_node_by_id(node_id, session=session)
    if not existed:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='节点不存在')
    if not existed.enabled:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='节点处于禁用状态，请先启用节点',
        )

    restored = False
    if nodeproxy_service is not None:
        restored = nodeproxy_service.restore_backend_node_availability(existed.url)

    return {
        'code': 0,
        'message': '节点已恢复可用' if restored else '节点当前已可用，无需恢复',
        'restored': restored,
    }


async def _cleanup_node_runtime_healthcheck_records(
    *,
    node_id: UUID,
    session: AsyncDbSession,
) -> None:
    """Delete runtime records when a disabled node only has heartbeat logs."""
    total_log_count = await count_proxy_node_status_logs(
        node_ids=[node_id],
        session=session,
    )
    if total_log_count > 0:
        healthcheck_log_count = await count_proxy_node_status_logs(
            node_ids=[node_id],
            actions=[RequestAction.healthcheck],
            session=session,
        )
        if healthcheck_log_count != total_log_count:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail='节点存在非心跳检查日志，请先清理日志后再删除',
            )
        await delete_proxy_node_status_logs_by_node_ids(
            session=session,
            node_ids=[node_id],
        )

    await delete_proxy_node_status_by_node_ids(
        session=session,
        node_ids=[node_id],
    )

@router.delete(
    '/nodes/{node_id}',
    dependencies=[Depends(check_api_key)],
    summary="删除OpenAI兼容服务节点"
)
async def delete_openaiapi_node(
    node_id: UUID,
    *,
    session: AsyncDbSession,
):
    existed = await select_node_by_id(node_id, session=session)
    if existed:
        if existed.enabled:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="请先禁用节点后再删除",
            )
        await _cleanup_node_runtime_healthcheck_records(
            node_id=node_id,
            session=session,
        )
        await delete_node_record(session=session, node=existed)
    return {
        "code": 0,
        "message": "删除成功",
    }


@router.get(
    '/nodes/{node_id}/models',
    dependencies=[Depends(check_api_key)],
    summary="获取OpenAI兼容服务节点模型"
)
async def get_openaiapi_node_models(
    node_id: UUID,
    model_type: Optional[ModelType] = None,
    enabled: Optional[bool] = None,
    orderby: Optional[str] = None,
    offset: int = 0,
    limit: int = 20,
    *,
    session: AsyncDbSession,
) -> PageResponse[OpenAINodeModel]:
    """获取节点模型列表"""
    safe_offset = max(offset, 0)
    safe_limit = max(limit, 0) if limit is not None else None

    node = await select_node_by_id(node_id, session=session)
    if not node:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="节点不存在",
        )

    models = await select_node_models(
        node_ids=node_id,
        model_type=model_type,
        enabled=enabled,
        orderby=orderby,
        offset=safe_offset,
        limit=safe_limit,
        session=session,
    )
    raw_total = await count_node_models(
        node_ids=node_id,
        model_type=model_type,
        enabled=enabled,
        session=session,
    )
    total = raw_total if isinstance(raw_total, int) else raw_total[0]

    return PageResponse[OpenAINodeModel](
        offset=safe_offset,
        total=int(total),
        data=models,
    )


@router.post(
    '/nodes/{node_id}/models', dependencies=[Depends(check_api_key)],
    summary="创建OpenAI兼容服务节点模型"
)
async def create_openaiapi_node_model(
    node_id: UUID,
    input: OpenAINodeModel,
    *,
    session: AsyncDbSession,
) -> OpenAINodeModel:
    if input.node_id and str(input.node_id) != str(node_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="节点ID与路径参数不一致",
        )

    if not input.model_name:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="模型名称不能为空",
        )

    if input.model_type is None:
        input.model_type = ModelType.chat
    elif isinstance(input.model_type, str):
        input.model_type = ModelType(input.model_type)

    existed_node = await select_node_by_id(node_id, session=session)
    if not existed_node:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="节点不存在",
        )

    input.node_id = node_id

    existed_model = await select_node_model_by_unique(
        node_id=node_id,
        model_name=input.model_name,
        model_type=input.model_type,
        session=session,
    )
    if existed_model:
        return existed_model

    if input.id:
        existed = await select_node_model_by_id(input.id, session=session)
        if existed:
            return existed
    else:
        input.id = uuid4()

    return await create_node_model_record(
        session=session,
        model_payload=input.model_dump(),
    )


@router.post(
    '/nodes/{node_id}/models/query',
    dependencies=[Depends(check_api_key)],
    summary="通过节点与名称查询OpenAI兼容服务节点模型"
)
async def query_openaiapi_node_model(
    node_id: UUID,
    model_name: str,
    model_type: Optional[ModelType] = ModelType.chat,
    *,
    session: AsyncDbSession,
) -> OpenAINodeModel:
    node = await select_node_by_id(node_id, session=session)
    if not node:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="节点不存在",
        )

    if model_type is None:
        model_type = ModelType.chat

    existed = await select_node_model_by_unique(
        node_id=node_id,
        model_name=model_name,
        model_type=model_type,
        session=session,
    )
    if not existed:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="节点模型不存在",
        )
    return existed


@router.get(
    '/nodes/{node_id}/models/{model_id}',
    dependencies=[Depends(check_api_key)],
    summary="获取指定ID的OpenAI兼容服务节点模型"
)
async def get_openaiapi_node_model(
    node_id: UUID,
    model_id: UUID,
    *,
    session: AsyncDbSession,
) -> Optional[OpenAINodeModel]:
    node = await select_node_by_id(node_id, session=session)
    if not node:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="节点不存在",
        )

    existed = await select_node_model_by_id(model_id, session=session)
    if not existed or existed.node_id != node_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="节点模型不存在",
        )
    return existed


@router.post(
    '/nodes/{node_id}/models/{model_id}',
    dependencies=[Depends(check_api_key)],
    summary="更新OpenAI兼容服务节点模型"
)
async def update_openaiapi_node_model(
    node_id: UUID,
    model_id: UUID,
    update: OpenAINodeModelUpdate,
    *,
    session: AsyncDbSession,
) -> OpenAINodeModel:
    existed_node = await select_node_by_id(node_id, session=session)
    if not existed_node:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="节点不存在",
        )

    existed = await select_node_model_by_id(model_id, session=session)
    if not existed or existed.node_id != node_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="节点模型不存在",
        )

    update_payload = update.model_dump(exclude_unset=True)
    if not update_payload:
        return existed

    return await update_node_model_record(
        session=session,
        node_model=existed,
        update_payload=update_payload,
    )

@router.delete(
    '/nodes/{node_id}/models/{model_id}',
    dependencies=[Depends(check_api_key)],
    summary="删除OpenAI兼容服务节点模型"
)
async def delete_openaiapi_node_model(
    node_id: UUID,
    model_id: UUID,
    *,
    session: AsyncDbSession,
):
    node = await select_node_by_id(node_id, session=session)
    if not node:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="节点不存在",
        )

    existed = await select_node_model_by_id(model_id, session=session)
    if existed and existed.node_id == node_id:
        if existed.enabled:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="请先禁用节点模型后再删除",
            )
        await delete_node_model_record(session=session, node_model=existed)
    return {
        "code": 0,
        "message": "删除成功",
    }
