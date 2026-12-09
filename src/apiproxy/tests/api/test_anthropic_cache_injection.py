"""Anthropic显式缓存断点注入的API集成测试（节点开关×协议×重试链路）。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Optional
from uuid import UUID

import orjson
import pytest
from httpx import ASGITransport, AsyncClient

from openaiproxy.api.utils import AccessKeyContext, check_access_key
from openaiproxy.services.database.models.node.model import ProtocolType
from openaiproxy.services.deps import get_node_proxy_service
from openaiproxy.services.nodeproxy.service import create_error_response


ANTHROPIC_SUCCESS_PAYLOAD = {
    'id': 'msg_1',
    'type': 'message',
    'role': 'assistant',
    'model': 'claude-sonnet-4-5',
    'content': [{'type': 'text', 'text': 'done'}],
    'usage': {'input_tokens': 10, 'output_tokens': 3},
}

ANTHROPIC_EXHAUSTED_PAYLOAD = {
    'type': 'error',
    'error': {
        'type': 'rate_limit_error',
        'message': 'credit_balance_too_low',
    },
    'code': 'insufficient_quota',
}


def _count_breakpoints(body) -> int:
    if isinstance(body, dict):
        return int('cache_control' in body) + sum(_count_breakpoints(v) for v in body.values())
    if isinstance(body, list):
        return sum(_count_breakpoints(item) for item in body)
    return 0


def _node_status(protocol: ProtocolType, *, cache_enabled: bool) -> SimpleNamespace:
    return SimpleNamespace(
        protocol_type=protocol,
        api_key='backend-token',
        request_proxy_url=None,
        anthropic_cache_enabled=cache_enabled,
    )


class DummyCacheInjectionNodeProxyService:
    """覆盖 chat/completions 与 messages 两条路由的轻量转发桩。"""

    def __init__(
        self,
        *,
        get_node_url_results: Optional[list[Optional[str]]] = None,
        response_payloads: Optional[list[dict]] = None,
        status: Optional[dict[str, SimpleNamespace]] = None,
    ) -> None:
        self.get_node_url_results = list(get_node_url_results or [])
        self.response_payloads = list(
            response_payloads or [ANTHROPIC_SUCCESS_PAYLOAD])
        self.status = status or {}
        self.generate_calls: list[dict] = []
        self.get_node_url_calls: list[dict] = []
        self.cleanup_calls: list[dict] = []
        self.post_call_calls: list[dict] = []

    async def check_request_model(self, model_name, model_type=None, **kwargs):
        return None

    def build_affinity_key(self, request_body, session_id):
        return None

    def get_node_url(
        self,
        model_name,
        model_type=None,
        *,
        request_protocol: ProtocolType = ProtocolType.openai,
        allow_cross_protocol: bool = False,
        exclude_node_urls: Optional[set[str]] = None,
        affinity_key: Optional[str] = None,
        affinity_report: Optional[dict] = None,
    ) -> Optional[str]:
        self.get_node_url_calls.append(
            {'exclude_node_urls': set(exclude_node_urls or ())})
        if self.get_node_url_results:
            return self.get_node_url_results.pop(0)
        return next(iter(self.status), None)

    def handle_unavailable_model(self, model_name, model_type=None):
        return create_error_response(
            404, f'The model `{model_name}` does not exist.')

    def pre_call(self, node_url: str, **kwargs):
        return SimpleNamespace(
            first_response_time=None,
            request_tokens=None,
            response_tokens=None,
            total_tokens=None,
            error=False,
            error_message=None,
            error_stack=None,
            response_data=None,
            abort=False,
            request_data=None,
            log_id=None,
        )

    def resolve_backend_api_key(self, node_url: str, *, selected_entry=None):
        if selected_entry is not None and getattr(selected_entry, 'api_key', None):
            return selected_entry.api_key
        node_status = self.status.get(node_url)
        return getattr(node_status, 'api_key', None) if node_status is not None else None

    async def generate(
        self,
        request_payload,
        node_url: str,
        endpoint: str,
        api_key: Optional[str],
        *,
        protocol_type: ProtocolType,
        request_proxy_url: Optional[str] = None,
        **kwargs,
    ) -> str:
        self.generate_calls.append(
            {
                'request_payload': request_payload,
                'node_url': node_url,
                'endpoint': endpoint,
                'protocol_type': protocol_type,
            }
        )
        payload = self.response_payloads.pop(0) if len(
            self.response_payloads) > 1 else self.response_payloads[0]
        return orjson.dumps(payload).decode('utf-8')

    def cleanup_backend_capacity_exhausted_attempt(self, node_url, request_ctx, payload) -> None:
        self.cleanup_calls.append({'node_url': node_url})

    def mark_backend_node_unavailable(self, node_url: str, *, reason: Optional[str] = None) -> bool:
        return True

    def post_call(self, node_url: str, request_ctx) -> None:
        self.post_call_calls.append({'node_url': node_url})


@pytest.fixture
def cache_client_factory():
    from openaiproxy.main import setup_app

    async def _build_client(
        *,
        nodeproxy: DummyCacheInjectionNodeProxyService,
        request_protocol: ProtocolType,
        model: str,
    ):
        app = setup_app(backend_only=True)

        async def override_access_key() -> AccessKeyContext:
            return AccessKeyContext(
                ownerapp_id='runtime-app',
                api_key_id=str(UUID('00000000-0000-0000-0000-000000000001')),
                request_protocol=request_protocol,
                api_key_allowed_models=[model],
                app_allowed_models=[model],
                effective_allowed_models=[model],
            )

        app.dependency_overrides[get_node_proxy_service] = lambda: nodeproxy
        app.dependency_overrides[check_access_key] = override_access_key
        transport = ASGITransport(app=app)
        client = AsyncClient(transport=transport, base_url='http://testserver')
        return client, app

    return _build_client


def _messages_body() -> dict:
    return {
        'model': 'claude-sonnet-4-5',
        'system': 'follow instructions',
        'tools': [{'name': 'tool_a', 'input_schema': {'type': 'object'}}],
        'messages': [{'role': 'user', 'content': 'hello'}],
        'max_tokens': 64,
    }


@pytest.mark.asyncio
async def test_messages_injects_breakpoints_when_node_switch_enabled(cache_client_factory):
    nodeproxy = DummyCacheInjectionNodeProxyService(
        status={'http://node.example.com': _node_status(
            ProtocolType.anthropic, cache_enabled=True)},
    )
    client, app = await cache_client_factory(
        nodeproxy=nodeproxy,
        request_protocol=ProtocolType.anthropic,
        model='claude-sonnet-4-5',
    )
    try:
        response = await client.post('/v1/messages', json=_messages_body())
    finally:
        await client.aclose()
        app.dependency_overrides.clear()

    assert response.status_code == 200
    backend_request = nodeproxy.generate_calls[0]['request_payload']
    assert nodeproxy.generate_calls[0]['endpoint'] == '/v1/messages'
    assert _count_breakpoints(backend_request) == 3
    assert backend_request['tools'][-1]['cache_control'] == {'type': 'ephemeral'}
    assert backend_request['system'][-1]['cache_control'] == {'type': 'ephemeral'}
    assert backend_request['messages'][-1]['content'][-1]['cache_control'] == {
        'type': 'ephemeral'}


@pytest.mark.asyncio
async def test_messages_no_injection_when_switch_disabled(cache_client_factory):
    nodeproxy = DummyCacheInjectionNodeProxyService(
        status={'http://node.example.com': _node_status(
            ProtocolType.anthropic, cache_enabled=False)},
    )
    client, app = await cache_client_factory(
        nodeproxy=nodeproxy,
        request_protocol=ProtocolType.anthropic,
        model='claude-sonnet-4-5',
    )
    body = _messages_body()
    try:
        response = await client.post('/v1/messages', json=body)
    finally:
        await client.aclose()
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert nodeproxy.generate_calls[0]['request_payload'] == body


@pytest.mark.asyncio
async def test_messages_no_injection_for_openai_target(cache_client_factory):
    openai_success = {
        'id': 'chatcmpl-1',
        'object': 'chat.completion',
        'model': 'gpt-4o-mini',
        'choices': [{
            'index': 0,
            'message': {'role': 'assistant', 'content': 'done'},
            'finish_reason': 'stop',
        }],
        'usage': {'prompt_tokens': 10, 'completion_tokens': 3, 'total_tokens': 13},
    }
    nodeproxy = DummyCacheInjectionNodeProxyService(
        response_payloads=[openai_success],
        status={'http://node.example.com': _node_status(
            ProtocolType.openai, cache_enabled=True)},
    )
    client, app = await cache_client_factory(
        nodeproxy=nodeproxy,
        request_protocol=ProtocolType.anthropic,
        model='gpt-4o-mini',
    )
    body = _messages_body() | {'model': 'gpt-4o-mini'}
    try:
        response = await client.post('/v1/messages', json=body)
    finally:
        await client.aclose()
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert nodeproxy.generate_calls[0]['endpoint'] == '/v1/chat/completions'
    assert _count_breakpoints(nodeproxy.generate_calls[0]['request_payload']) == 0


@pytest.mark.asyncio
async def test_messages_respects_client_cache_control(cache_client_factory):
    nodeproxy = DummyCacheInjectionNodeProxyService(
        status={'http://node.example.com': _node_status(
            ProtocolType.anthropic, cache_enabled=True)},
    )
    client, app = await cache_client_factory(
        nodeproxy=nodeproxy,
        request_protocol=ProtocolType.anthropic,
        model='claude-sonnet-4-5',
    )
    body = _messages_body()
    body['system'] = [{
        'type': 'text',
        'text': 'follow instructions',
        'cache_control': {'type': 'ephemeral', 'ttl': '1h'},
    }]
    try:
        response = await client.post('/v1/messages', json=body)
    finally:
        await client.aclose()
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert nodeproxy.generate_calls[0]['request_payload'] == body


@pytest.mark.asyncio
async def test_messages_retry_switch_follows_selected_node(cache_client_factory):
    """开关状态取自本次实际选中的节点：重试到关闭开关的节点不得携带断点。"""
    nodeproxy = DummyCacheInjectionNodeProxyService(
        get_node_url_results=[
            'http://node-a.example.com',
            'http://node-b.example.com',
        ],
        response_payloads=[ANTHROPIC_EXHAUSTED_PAYLOAD, ANTHROPIC_SUCCESS_PAYLOAD],
        status={
            'http://node-a.example.com': _node_status(
                ProtocolType.anthropic, cache_enabled=True),
            'http://node-b.example.com': _node_status(
                ProtocolType.anthropic, cache_enabled=False),
        },
    )
    client, app = await cache_client_factory(
        nodeproxy=nodeproxy,
        request_protocol=ProtocolType.anthropic,
        model='claude-sonnet-4-5',
    )
    body = _messages_body()
    try:
        response = await client.post('/v1/messages', json=body)
    finally:
        await client.aclose()
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert len(nodeproxy.generate_calls) == 2
    first = nodeproxy.generate_calls[0]
    second = nodeproxy.generate_calls[1]
    assert first['node_url'] == 'http://node-a.example.com'
    assert _count_breakpoints(first['request_payload']) == 3
    assert second['node_url'] == 'http://node-b.example.com'
    assert second['request_payload'] == body


@pytest.mark.asyncio
async def test_chat_completions_injects_breakpoints_for_anthropic_node(cache_client_factory):
    nodeproxy = DummyCacheInjectionNodeProxyService(
        status={'http://node.example.com': _node_status(
            ProtocolType.anthropic, cache_enabled=True)},
    )
    client, app = await cache_client_factory(
        nodeproxy=nodeproxy,
        request_protocol=ProtocolType.openai,
        model='claude-sonnet-4-5',
    )
    try:
        response = await client.post(
            '/v1/chat/completions',
            json={
                'model': 'claude-sonnet-4-5',
                'messages': [
                    {'role': 'system', 'content': 'follow instructions'},
                    {'role': 'user', 'content': 'hello'},
                ],
                'tools': [{
                    'type': 'function',
                    'function': {
                        'name': 'tool_a',
                        'parameters': {'type': 'object'},
                    },
                }],
            },
        )
    finally:
        await client.aclose()
        app.dependency_overrides.clear()

    assert response.status_code == 200
    backend_request = nodeproxy.generate_calls[0]['request_payload']
    assert nodeproxy.generate_calls[0]['endpoint'] == '/v1/messages'
    assert _count_breakpoints(backend_request) == 3
    assert backend_request['tools'][-1]['cache_control'] == {'type': 'ephemeral'}
    assert backend_request['system'][-1]['cache_control'] == {'type': 'ephemeral'}
    assert backend_request['messages'][-1]['content'][-1]['cache_control'] == {
        'type': 'ephemeral'}


@pytest.mark.asyncio
async def test_chat_completions_no_injection_when_switch_disabled(cache_client_factory):
    nodeproxy = DummyCacheInjectionNodeProxyService(
        status={'http://node.example.com': _node_status(
            ProtocolType.anthropic, cache_enabled=False)},
    )
    client, app = await cache_client_factory(
        nodeproxy=nodeproxy,
        request_protocol=ProtocolType.openai,
        model='claude-sonnet-4-5',
    )
    try:
        response = await client.post(
            '/v1/chat/completions',
            json={
                'model': 'claude-sonnet-4-5',
                'messages': [
                    {'role': 'system', 'content': 'follow instructions'},
                    {'role': 'user', 'content': 'hello'},
                ],
            },
        )
    finally:
        await client.aclose()
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert _count_breakpoints(nodeproxy.generate_calls[0]['request_payload']) == 0