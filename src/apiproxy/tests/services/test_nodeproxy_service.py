import asyncio
from contextlib import asynccontextmanager
import time
import threading
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
import orjson
import pytest
import requests

from openaiproxy.services.settings.base import Settings
from openaiproxy.services.database.models.node.model import ModelType, Node, NodeModel, ProtocolType
from openaiproxy.services.nodeproxy.constants import ErrorCodes
from openaiproxy.services.nodeproxy.exceptions import NorthboundQuotaProcessingError
from openaiproxy.services.database.models.proxy.model import RequestAction
from openaiproxy.services.nodeproxy.schemas import NodeApiKeyEntry, Status
from openaiproxy.services.nodeproxy import service as nodeproxy_service_module
from openaiproxy.services.nodeproxy.service import NodeProxyService, _NodeMetadata, _RequestContext
from openaiproxy.utils.timezone import current_timezone


class _FakeStreamingResponse:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False

    def iter_lines(self, decode_unicode=False, delimiter=b'\n'):
        del decode_unicode, delimiter
        yield b'data: {"ok": true}'
        yield b'data: {"ok": false}'


class _FakeSseEventStreamingResponse:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False

    def iter_lines(self, decode_unicode=False, delimiter=b'\n'):
        del decode_unicode
        if delimiter == b'\n\n':
            yield b'event: response.created\ndata: {"type":"response.created"}'
            yield b'event: response.completed\ndata: {"type":"response.completed"}'
            return
        yield b'event: response.created'
        yield b'data: {"type":"response.created"}'
        yield b'event: response.completed'
        yield b'data: {"type":"response.completed"}'


class _TimeoutAsyncClient:
    def __init__(self, *args, **kwargs):
        del args, kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        return False

    async def post(self, *args, **kwargs):
        del args, kwargs
        raise httpx.TimeoutException('timeout')

    async def request(self, method, url, **kwargs):
        del method, url, kwargs
        raise httpx.TimeoutException('timeout')


class _CancelledAsyncClient:
    def __init__(self, *args, **kwargs):
        del args, kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        return False

    async def post(self, *args, **kwargs):
        del args, kwargs
        raise asyncio.CancelledError()

    async def request(self, method, url, **kwargs):
        del method, url, kwargs
        raise asyncio.CancelledError()


class _HttpErrorAsyncClient:
    def __init__(self, *args, **kwargs):
        del args, kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        return False

    async def post(self, *args, **kwargs):
        del args, kwargs
        raise httpx.ConnectError('connect failed')

    async def request(self, method, url, **kwargs):
        del method, url, kwargs
        raise httpx.ConnectError('connect failed')


class _CaptureAsyncClient:
    last_url: str | None = None

    def __init__(self, *args, **kwargs):
        del args, kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        return False

    async def post(self, url, *args, **kwargs):
        del args, kwargs
        _CaptureAsyncClient.last_url = url

        class _Response:
            text = '{"ok": true}'

        return _Response()

    async def request(self, method, url, **kwargs):
        del method, kwargs
        return await self.post(url)


class _CaptureTimeoutAsyncClient:
    last_timeout: float | None = None

    def __init__(self, *args, **kwargs):
        del args, kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        return False

    async def post(self, *args, **kwargs):
        del args
        _CaptureTimeoutAsyncClient.last_timeout = kwargs.get('timeout')

        class _Response:
            text = '{"ok": true}'

        return _Response()

    async def request(self, method, url, **kwargs):
        del method, url
        return await self.post(timeout=kwargs.get('timeout'))


class _CaptureRawAsyncClient:
    last_url: str | None = None
    last_headers: dict | None = None
    last_content: bytes | None = None

    def __init__(self, *args, **kwargs):
        del args, kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        return False

    async def post(self, url, *args, **kwargs):
        del args
        _CaptureRawAsyncClient.last_url = url
        _CaptureRawAsyncClient.last_headers = kwargs.get('headers')
        _CaptureRawAsyncClient.last_content = kwargs.get('content')

        class _Response:
            text = '{"ok": true}'

        return _Response()

    async def request(self, method, url, **kwargs):
        del method
        return await self.post(url, headers=kwargs.get('headers'), content=kwargs.get('content'))


class _CaptureRequestAsyncClient:
    last_method: str | None = None
    last_url: str | None = None
    last_kwargs: dict | None = None

    def __init__(self, *args, **kwargs):
        del args, kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        return False

    async def request(self, method, url, **kwargs):
        _CaptureRequestAsyncClient.last_method = method
        _CaptureRequestAsyncClient.last_url = url
        _CaptureRequestAsyncClient.last_kwargs = kwargs

        class _Response:
            text = '{"ok": true}'
            content = b'binary-video-bytes'

        return _Response()


def _build_service() -> NodeProxyService:
    service = object.__new__(NodeProxyService)
    service._lock = threading.RLock()
    service.nodes = {}
    service.snode = {}
    service._offline_nodes = {}
    service._active_request_leases = {}
    service._proxy_request_timeout = 600
    service._proxy_stream_connect_timeout = 60
    service._proxy_stream_read_timeout = 1800
    return service


def _build_refresh_service() -> NodeProxyService:
    service = _build_service()
    service._lock = threading.RLock()
    service.nodes = {}
    service.snode = {}
    service._offline_nodes = {}
    service._node_metadata = {}
    service._node_model_quota_state = {}
    service._active_request_leases = {}
    service._quota_exhausted_models = {}
    service._quota_exhaustion_ttl = 300
    service.proxy_instance_id = None
    service._set_config = lambda node_url, status: service.nodes.__setitem__(node_url, status)
    service._delete_config = lambda node_url: service.nodes.pop(node_url, None)
    service._clear_node_model_quota_mark = lambda node_url, model_name, model_type: service._node_model_quota_state.pop((node_url, model_name, model_type), None)
    return service


class _FakeAsyncSession:
    def __init__(self):
        self.commit_calls = 0
        self.rollback_calls = 0

    async def commit(self):
        self.commit_calls += 1

    async def rollback(self):
        self.rollback_calls += 1


def test_stream_generate_close_does_not_raise_runtime_error(monkeypatch):
    service = _build_service()

    def fake_post(*args, **kwargs):
        del args, kwargs
        return _FakeStreamingResponse()

    monkeypatch.setattr(requests, 'post', fake_post)

    generator = service.stream_generate(
        request={'stream': True},
        node_url='http://node.example.com',
        endpoint='/v1/chat/completions',
    )

    first_chunk = next(generator)
    assert first_chunk == b'data: {"ok": true}\n\n'

    generator.close()


def test_build_backend_request_url_avoids_duplicate_v1_prefix():
    assert NodeProxyService._build_backend_request_url(
        'http://node.example.com/v1',
        '/v1/chat/completions',
    ) == 'http://node.example.com/v1/chat/completions'
    assert NodeProxyService._build_backend_request_url(
        'http://node.example.com',
        '/v1/chat/completions',
    ) == 'http://node.example.com/v1/chat/completions'
    assert NodeProxyService._build_models_url(
        'http://node.example.com/v1',
    ) == 'http://node.example.com/v1/models'
    assert NodeProxyService._build_backend_request_url(
        'http://node.example.com',
        '/v1/chat/completions',
        auto_v1_api=False,
    ) == 'http://node.example.com/chat/completions'
    assert NodeProxyService._build_models_url(
        'http://node.example.com',
        auto_v1_api=False,
    ) == 'http://node.example.com/models'


def test_stream_generate_uses_single_v1_prefix(monkeypatch):
    service = _build_service()
    captured: dict[str, str] = {}

    def fake_post(url, *args, **kwargs):
        del args, kwargs
        captured['url'] = url
        return _FakeStreamingResponse()

    monkeypatch.setattr(requests, 'post', fake_post)

    generator = service.stream_generate(
        request={'stream': True},
        node_url='http://node.example.com/v1',
        endpoint='/v1/chat/completions',
    )

    first_chunk = next(generator)
    assert first_chunk == b'data: {"ok": true}\n\n'
    assert captured['url'] == 'http://node.example.com/v1/chat/completions'
    generator.close()


def test_stream_generate_omits_v1_prefix_when_node_disables_auto_v1(monkeypatch):
    service = _build_service()
    service.snode['http://node.example.com'] = Status(auto_v1_api=False)
    captured: dict[str, str] = {}

    def fake_post(url, *args, **kwargs):
        del args, kwargs
        captured['url'] = url
        return _FakeStreamingResponse()

    monkeypatch.setattr(requests, 'post', fake_post)

    generator = service.stream_generate(
        request={'stream': True},
        node_url='http://node.example.com',
        endpoint='/v1/chat/completions',
    )

    first_chunk = next(generator)
    assert first_chunk == b'data: {"ok": true}\n\n'
    assert captured['url'] == 'http://node.example.com/chat/completions'
    generator.close()


def test_stream_generate_preserves_complete_sse_events(monkeypatch):
    service = _build_service()

    def fake_post(*args, **kwargs):
        del args, kwargs
        return _FakeSseEventStreamingResponse()

    monkeypatch.setattr(requests, 'post', fake_post)

    generator = service.stream_generate(
        request={'stream': True},
        node_url='http://node.example.com',
        endpoint='/v1/responses',
    )

    first_chunk = next(generator)
    second_chunk = next(generator)

    assert first_chunk == b'event: response.created\ndata: {"type":"response.created"}\n\n'
    assert second_chunk == b'event: response.completed\ndata: {"type":"response.completed"}\n\n'
    generator.close()


def test_stream_generate_uses_configured_timeout(monkeypatch):
    service = _build_service()
    service._proxy_stream_connect_timeout = 90
    service._proxy_stream_read_timeout = 2400
    captured: dict[str, tuple[int, int]] = {}

    def fake_post(url, *args, **kwargs):
        del url, args
        captured['timeout'] = kwargs['timeout']
        return _FakeStreamingResponse()

    monkeypatch.setattr(requests, 'post', fake_post)

    generator = service.stream_generate(
        request={'stream': True},
        node_url='http://node.example.com',
        endpoint='/v1/chat/completions',
    )

    assert next(generator) == b'data: {"ok": true}\n\n'
    assert captured['timeout'] == (90, 2400)
    generator.close()


def test_stream_generate_timeout_returns_timeout_payload(monkeypatch):
    service = _build_service()

    def fake_post(*args, **kwargs):
        del args, kwargs
        raise requests.Timeout('timeout')

    monkeypatch.setattr(requests, 'post', fake_post)

    chunks = list(
        service.stream_generate(
            request={'stream': True},
            node_url='http://node.example.com',
            endpoint='/v1/chat/completions',
        )
    )

    assert len(chunks) == 1
    payload = orjson.loads(chunks[0].strip())
    assert payload['error_code'] == ErrorCodes.API_TIMEOUT.value


def test_stream_generate_request_failure_returns_service_unavailable(monkeypatch):
    service = _build_service()

    def fake_post(*args, **kwargs):
        del args, kwargs
        raise requests.ConnectionError('connection failed')

    monkeypatch.setattr(requests, 'post', fake_post)

    chunks = list(
        service.stream_generate(
            request={'stream': True},
            node_url='http://node.example.com',
            endpoint='/v1/chat/completions',
        )
    )

    assert len(chunks) == 1
    payload = orjson.loads(chunks[0].strip())
    assert payload['error_code'] == ErrorCodes.SERVICE_UNAVAILABLE.value


@pytest.mark.asyncio
async def test_generate_timeout_returns_timeout_payload(monkeypatch):
    service = _build_service()

    monkeypatch.setattr(httpx, 'AsyncClient', _TimeoutAsyncClient)

    payload = await service.generate(
        request={'stream': False},
        node_url='http://node.example.com',
        endpoint='/v1/chat/completions',
    )

    body = orjson.loads(payload.strip())
    assert body['error_code'] == ErrorCodes.API_TIMEOUT.value


@pytest.mark.asyncio
async def test_generate_request_failure_returns_service_unavailable(monkeypatch):
    service = _build_service()

    monkeypatch.setattr(httpx, 'AsyncClient', _HttpErrorAsyncClient)

    payload = await service.generate(
        request={'stream': False},
        node_url='http://node.example.com',
        endpoint='/v1/chat/completions',
    )

    body = orjson.loads(payload.strip())
    assert body['error_code'] == ErrorCodes.SERVICE_UNAVAILABLE.value


@pytest.mark.asyncio
async def test_generate_cancellation_is_reraised(monkeypatch):
    service = _build_service()

    monkeypatch.setattr(httpx, 'AsyncClient', _CancelledAsyncClient)

    with pytest.raises(asyncio.CancelledError):
        await service.generate(
            request={'stream': False},
            node_url='http://node.example.com',
            endpoint='/v1/chat/completions',
        )


@pytest.mark.asyncio
async def test_generate_uses_single_v1_prefix(monkeypatch):
    service = _build_service()
    _CaptureAsyncClient.last_url = None

    monkeypatch.setattr(httpx, 'AsyncClient', _CaptureAsyncClient)

    payload = await service.generate(
        request={'stream': False},
        node_url='http://node.example.com/v1',
        endpoint='/v1/chat/completions',
    )

    assert payload == '{"ok": true}'
    assert _CaptureAsyncClient.last_url == 'http://node.example.com/v1/chat/completions'


@pytest.mark.asyncio
async def test_generate_omits_v1_prefix_when_node_disables_auto_v1(monkeypatch):
    service = _build_service()
    service.snode['http://node.example.com'] = Status(auto_v1_api=False)
    _CaptureAsyncClient.last_url = None

    monkeypatch.setattr(httpx, 'AsyncClient', _CaptureAsyncClient)

    payload = await service.generate(
        request={'stream': False},
        node_url='http://node.example.com',
        endpoint='/v1/chat/completions',
    )

    assert payload == '{"ok": true}'
    assert _CaptureAsyncClient.last_url == 'http://node.example.com/chat/completions'


@pytest.mark.asyncio
async def test_generate_uses_configured_timeout(monkeypatch):
    service = _build_service()
    service._proxy_request_timeout = 1200
    _CaptureTimeoutAsyncClient.last_timeout = None

    monkeypatch.setattr(httpx, 'AsyncClient', _CaptureTimeoutAsyncClient)

    payload = await service.generate(
        request={'stream': False},
        node_url='http://node.example.com',
        endpoint='/v1/chat/completions',
    )

    assert payload == '{"ok": true}'
    assert _CaptureTimeoutAsyncClient.last_timeout == 1200


@pytest.mark.asyncio
async def test_generate_supports_raw_request_content_and_extra_headers(monkeypatch):
    service = _build_service()
    _CaptureRawAsyncClient.last_url = None
    _CaptureRawAsyncClient.last_headers = None
    _CaptureRawAsyncClient.last_content = None

    monkeypatch.setattr(httpx, 'AsyncClient', _CaptureRawAsyncClient)

    payload = await service.generate(
        request=None,
        node_url='http://node.example.com',
        endpoint='/v1/images/edits',
        api_key='backend-token',
        request_content=b'raw-multipart-body',
        extra_headers={'Content-Type': 'multipart/form-data; boundary=test-boundary'},
    )

    assert payload == '{"ok": true}'
    assert _CaptureRawAsyncClient.last_url == 'http://node.example.com/v1/images/edits'
    assert _CaptureRawAsyncClient.last_headers == {
        'Authorization': 'Bearer backend-token',
        'Content-Type': 'multipart/form-data; boundary=test-boundary',
    }
    assert _CaptureRawAsyncClient.last_content == b'raw-multipart-body'


@pytest.mark.asyncio
async def test_generate_supports_get_method_without_json_body(monkeypatch):
    service = _build_service()
    _CaptureRequestAsyncClient.last_method = None
    _CaptureRequestAsyncClient.last_url = None
    _CaptureRequestAsyncClient.last_kwargs = None

    monkeypatch.setattr(httpx, 'AsyncClient', _CaptureRequestAsyncClient)

    payload = await service.generate(
        request={'unused': True},
        node_url='http://node.example.com',
        endpoint='/v1/videos/video_123',
        method='GET',
    )

    assert payload == '{"ok": true}'
    assert _CaptureRequestAsyncClient.last_method == 'GET'
    assert _CaptureRequestAsyncClient.last_url == 'http://node.example.com/v1/videos/video_123'
    assert 'json' not in _CaptureRequestAsyncClient.last_kwargs


@pytest.mark.asyncio
async def test_generate_supports_binary_response_mode(monkeypatch):
    service = _build_service()
    _CaptureRequestAsyncClient.last_method = None
    _CaptureRequestAsyncClient.last_url = None
    _CaptureRequestAsyncClient.last_kwargs = None

    monkeypatch.setattr(httpx, 'AsyncClient', _CaptureRequestAsyncClient)

    payload = await service.generate(
        request=None,
        node_url='http://node.example.com',
        endpoint='/v1/videos/video_123/content',
        method='GET',
        response_mode='bytes',
    )

    assert payload == b'binary-video-bytes'
    assert _CaptureRequestAsyncClient.last_method == 'GET'
    assert _CaptureRequestAsyncClient.last_url == 'http://node.example.com/v1/videos/video_123/content'


def test_settings_reads_proxy_timeouts_from_env(monkeypatch):
    monkeypatch.setenv('APIPROXY_PROXY_REQUEST_TIMEOUT', '900')
    monkeypatch.setenv('APIPROXY_PROXY_STREAM_CONNECT_TIMEOUT', '45')
    monkeypatch.setenv('APIPROXY_PROXY_STREAM_READ_TIMEOUT', '2700')

    settings = Settings()

    assert settings.proxy_request_timeout == 900
    assert settings.proxy_stream_connect_timeout == 45
    assert settings.proxy_stream_read_timeout == 2700


def test_pre_call_propagates_northbound_quota_processing_error(monkeypatch):
    service = _build_service()

    monkeypatch.setattr(service, '_normalize_model_type', lambda model_type: model_type)
    monkeypatch.setattr(
        service,
        '_reserve_northbound_quota',
        lambda **kwargs: (_ for _ in ()).throw(NorthboundQuotaProcessingError('quota reserve failed')),
    )

    with pytest.raises(NorthboundQuotaProcessingError):
        service.pre_call(
            'http://node.example.com',
            RequestAction.completions,
            model_name='gpt-4',
            ownerapp_id='app-test',
            request_count=10,
            estimated_total_tokens=20,
            api_key_id='00000000-0000-0000-0000-000000000001',
        )


def test_post_call_updates_log_when_northbound_quota_finalize_fails(monkeypatch):
    service = _build_service()
    context = _RequestContext(
        start_time=0.0,
        ownerapp_id='app-test',
        request_action=RequestAction.completions,
        request_tokens=10,
        response_tokens=5,
        total_tokens=15,
    )

    finalize_calls: list[tuple[str, bool, str | None]] = []

    monkeypatch.setattr(service, '_finalize_request_log', lambda node_url, ctx, elapsed: finalize_calls.append((node_url, ctx.error, ctx.error_message)))
    monkeypatch.setattr(service, '_apply_node_model_quota', lambda node_url, ctx: None)
    monkeypatch.setattr(service, '_apply_northbound_quota', lambda ctx: (_ for _ in ()).throw(NorthboundQuotaProcessingError('quota finalize failed')))
    monkeypatch.setattr(service, '_refresh_node_metrics', lambda node_url: None)
    monkeypatch.setattr(time, 'time', lambda: 1.0)

    service.post_call('http://node.example.com', context)

    assert len(finalize_calls) == 2
    assert finalize_calls[0][1] is False
    assert finalize_calls[1][1] is True
    assert finalize_calls[1][2] == 'quota finalize failed'


def test_resolve_node_availability_keeps_trusted_node_available():
    assert NodeProxyService._resolve_node_availability(
        enabled_flag=True,
        persisted_available=False,
        trusted_without_models_endpoint=True,
    ) is True


def test_backend_capacity_exhausted_error_detects_quota_and_rate_limit_payloads():
    insufficient_quota_payload = {
        'error': {
            'message': 'You exceeded your current quota, please check your plan and billing details.',
            'type': 'invalid_request_error',
            'code': 'insufficient_quota',
        }
    }
    rate_limit_payload = {
        'type': 'error',
        'error': {
            'type': 'rate_limit_error',
            'message': 'This request would exceed your organization rate limit.',
        },
    }
    unrelated_payload = {
        'error': {
            'message': 'The model does not exist.',
            'type': 'invalid_request_error',
            'code': 'model_not_found',
        }
    }

    # 中文余额不足 / 资源包 / 充值提示也应识别为容量耗尽
    insufficient_balance_payload = {
        'error': {
            'message': '余额不足，请充值后使用',
            'type': 'invalid_request_error',
            'code': 'insufficient_balance',
        }
    }
    no_resource_pack_payload = {
        'error': {
            'message': '无可用资源包，请购买资源包后重试',
        }
    }
    please_recharge_payload = {
        'error': {
            'message': '您的账户余额已耗尽，请充值',
        }
    }

    assert NodeProxyService.is_backend_capacity_exhausted_error(insufficient_quota_payload) is True
    assert NodeProxyService.is_backend_capacity_exhausted_error(rate_limit_payload) is True
    assert NodeProxyService.is_backend_capacity_exhausted_error(unrelated_payload) is False
    assert NodeProxyService.is_backend_capacity_exhausted_error(insufficient_balance_payload) is True
    assert NodeProxyService.is_backend_capacity_exhausted_error(no_resource_pack_payload) is True
    assert NodeProxyService.is_backend_capacity_exhausted_error(please_recharge_payload) is True


def test_mark_backend_node_unavailable_removes_node_from_active_pool(monkeypatch):
    service = _build_refresh_service()
    node_url = 'http://node.example.com'
    status = Status(
        models=['gpt-4'],
        types=['chat'],
        avaiaible=True,
    )
    service.nodes = {node_url: status}
    service.snode = {node_url: status}
    persisted_reasons: list[tuple[str, Any]] = []

    monkeypatch.setattr(
        service,
        '_persist_node_reason',
        lambda persisted_node_url, reason: persisted_reasons.append((persisted_node_url, reason)),
    )

    changed = service.mark_backend_node_unavailable(
        node_url,
        reason='insufficient_quota',
    )

    assert changed is True
    assert node_url not in service.nodes
    assert service.snode[node_url].avaiaible is False
    assert service._offline_nodes[node_url].avaiaible is False
    assert persisted_reasons == [(node_url, 'insufficient_quota')]


def test_restore_backend_node_availability_re_enables_disabled_node(monkeypatch):
    """API Key 变更后调用 restore 应将被临时禁用的节点重新加入可用池。"""
    service = _build_refresh_service()
    node_url = 'http://node.example.com'
    status = Status(
        models=['gpt-4'],
        types=['chat'],
        avaiaible=True,
    )
    service.nodes = {node_url: status}
    service.snode = {node_url: status}
    persisted_reasons: list[tuple[str, Any]] = []

    monkeypatch.setattr(
        service,
        '_persist_node_reason',
        lambda persisted_node_url, reason: persisted_reasons.append((persisted_node_url, reason)),
    )

    # 先禁用
    service.mark_backend_node_unavailable(node_url, reason='余额不足')
    assert node_url not in service.nodes
    assert service.snode[node_url].avaiaible is False

    # 再恢复
    restored = service.restore_backend_node_availability(node_url)

    assert restored is True
    assert node_url in service.nodes
    assert service.snode[node_url].avaiaible is True
    assert node_url not in service._offline_nodes
    # 最后一次持久化应清除原因
    assert persisted_reasons[-1] == (node_url, None)


def test_restore_backend_node_availability_noop_when_already_available(monkeypatch):
    """节点本身可用时调用 restore 应返回 False 且不做任何变更。"""
    service = _build_refresh_service()
    node_url = 'http://node.example.com'
    status = Status(
        models=['gpt-4'],
        types=['chat'],
        avaiaible=True,
    )
    service.nodes = {node_url: status}
    service.snode = {node_url: status}
    persisted_reasons: list[tuple[str, Any]] = []

    monkeypatch.setattr(
        service,
        '_persist_node_reason',
        lambda persisted_node_url, reason: persisted_reasons.append((persisted_node_url, reason)),
    )

    restored = service.restore_backend_node_availability(node_url)

    assert restored is False
    assert persisted_reasons == []

def test_restore_node_availability_after_key_recovery_restores_unavailable_node():
    """密钥恢复后，节点不可用且存在健康密钥时应联动恢复节点。"""
    service = _build_refresh_service()
    node_url = 'http://node.example.com'
    api_key_id = uuid4()
    status = Status(
        models=['gpt-4'],
        types=['chat'],
        avaiaible=False,
        api_keys=[
            NodeApiKeyEntry(
                api_key_id=api_key_id,
                api_key='sk-restored',
                priority=1,
                max_tokens=None,
                tokens_used=0,
            ),
        ],
    )
    service.snode = {node_url: status}
    service._node_metadata = {
        node_url: _NodeMetadata(
            node_id=uuid4(),
            config_version='',
            api_key_ids=[api_key_id],
        ),
    }

    restore_calls: list[str] = []
    service.restore_backend_node_availability = (
        lambda restored_url: restore_calls.append(restored_url) or True
    )

    service._restore_node_availability_after_key_recovery(api_key_id)

    assert restore_calls == [node_url]

def test_restore_node_availability_after_key_recovery_skips_available_node():
    """节点本身可用时密钥恢复不触发节点级恢复。"""
    service = _build_refresh_service()
    node_url = 'http://node.example.com'
    api_key_id = uuid4()
    status = Status(
        models=['gpt-4'],
        types=['chat'],
        avaiaible=True,
        api_keys=[
            NodeApiKeyEntry(
                api_key_id=api_key_id,
                api_key='sk-restored',
                priority=1,
                max_tokens=None,
                tokens_used=0,
            ),
        ],
    )
    service.snode = {node_url: status}
    service.nodes = {node_url: status}
    service._node_metadata = {
        node_url: _NodeMetadata(
            node_id=uuid4(),
            config_version='',
            api_key_ids=[api_key_id],
        ),
    }

    restore_calls: list[str] = []
    service.restore_backend_node_availability = (
        lambda restored_url: restore_calls.append(restored_url) or True
    )

    service._restore_node_availability_after_key_recovery(api_key_id)

    assert restore_calls == []

def test_restore_node_availability_after_key_recovery_skips_when_no_healthy_keys():
    """节点不可用但无健康密钥时不触发节点级恢复。"""
    service = _build_refresh_service()
    node_url = 'http://node.example.com'
    api_key_id = uuid4()
    status = Status(
        models=['gpt-4'],
        types=['chat'],
        avaiaible=False,
        api_keys=[],
    )
    service.snode = {node_url: status}
    service._node_metadata = {
        node_url: _NodeMetadata(
            node_id=uuid4(),
            config_version='',
            api_key_ids=[api_key_id],
        ),
    }

    restore_calls: list[str] = []
    service.restore_backend_node_availability = (
        lambda restored_url: restore_calls.append(restored_url) or True
    )

    service._restore_node_availability_after_key_recovery(api_key_id)

    assert restore_calls == []


def test_cleanup_backend_capacity_exhausted_attempt_rolls_back_and_finalizes(monkeypatch):
    service = _build_service()
    context = _RequestContext(
        start_time=0.0,
        model_name='gpt-4',
        model_type='chat',
        request_tokens=12,
    )
    calls: list[tuple[Any, ...]] = []

    monkeypatch.setattr(
        service,
        'mark_backend_node_unavailable',
        lambda node_url, reason=None: calls.append(('mark', node_url, reason)) or True,
    )
    monkeypatch.setattr(
        service,
        '_rollback_northbound_quota',
        lambda request_context: calls.append(('rollback', request_context.model_name)),
    )
    monkeypatch.setattr(
        service,
        '_finalize_backend_capacity_exhausted_attempt',
        lambda node_url, request_context: calls.append(
            ('finalize', node_url, request_context.error_message, request_context.response_data)
        ),
    )

    payload = {
        'error': {
            'message': 'You exceeded your current quota.',
            'code': 'insufficient_quota',
        }
    }

    service.cleanup_backend_capacity_exhausted_attempt(
        'http://node.example.com',
        context,
        payload,
    )

    assert context.error is True
    assert context.backend_capacity_exhausted is True
    assert context.error_message == 'You exceeded your current quota.'
    assert orjson.loads(context.response_data)['error']['code'] == 'insufficient_quota'
    assert calls == [
        ('mark', 'http://node.example.com', 'You exceeded your current quota.'),
        ('rollback', 'gpt-4'),
        (
            'finalize',
            'http://node.example.com',
            'You exceeded your current quota.',
            context.response_data,
        ),
    ]


def test_reclaim_expired_request_leases_rolls_back_expired_reservations(monkeypatch):
    service = _build_refresh_service()
    context = _RequestContext(
        start_time=10.0,
        stream=False,
        apikey_quota_id=uuid4(),
        apikey_quota_usage_id=uuid4(),
        app_quota_id=uuid4(),
        app_quota_usage_id=uuid4(),
        quota_id=uuid4(),
        quota_usage_id=uuid4(),
    )
    service._register_request_lease('http://node.example.com', context)

    calls: list[tuple[str, UUID]] = []
    monkeypatch.setattr(nodeproxy_service_module.time, 'time', lambda: context.lease_expires_at + 1)
    monkeypatch.setattr(
        service,
        '_rollback_node_model_quota',
        lambda request_context: calls.append(('node', request_context.request_id)),
    )
    monkeypatch.setattr(
        service,
        '_rollback_northbound_quota',
        lambda request_context: calls.append(('northbound', request_context.request_id)),
    )

    service._reclaim_expired_request_leases()

    assert context.lease_reclaimed is True
    assert context.abort is True
    assert context.error is True
    assert context.error_message == '请求租约超时，已回收预占配额'
    assert context.request_id not in service._active_request_leases
    assert calls == [('node', context.request_id), ('northbound', context.request_id)]


def test_post_call_skips_quota_finalize_after_lease_reclaimed(monkeypatch):
    service = _build_refresh_service()
    context = _RequestContext(
        start_time=0.0,
        lease_reclaimed=True,
        request_tokens=3,
        response_tokens=2,
        total_tokens=5,
    )
    finalize_calls: list[str] = []

    monkeypatch.setattr(service, '_release_request_lease', lambda request_context: finalize_calls.append('release'))
    monkeypatch.setattr(service, '_finalize_request_log', lambda node_url, request_context, elapsed: finalize_calls.append('log'))
    monkeypatch.setattr(service, '_apply_node_model_quota', lambda node_url, request_context: finalize_calls.append('node'))
    monkeypatch.setattr(service, '_apply_northbound_quota', lambda request_context: finalize_calls.append('northbound'))
    monkeypatch.setattr(service, '_refresh_node_metrics', lambda node_url: finalize_calls.append('metrics'))
    monkeypatch.setattr(time, 'time', lambda: 1.0)

    service.post_call('http://node.example.com', context)

    assert finalize_calls == ['release', 'log', 'metrics']


def test_apply_health_check_result_clears_persisted_reason_on_recovery(monkeypatch):
    service = _build_refresh_service()
    node_url = 'http://node.example.com'
    status = Status(
        models=['gpt-4'],
        types=['chat'],
        avaiaible=False,
    )
    service.snode = {node_url: status}
    service._offline_nodes = {node_url: status}
    persisted_reasons: list[tuple[str, Any]] = []

    monkeypatch.setattr(
        service,
        '_persist_node_reason',
        lambda persisted_node_url, reason: persisted_reasons.append((persisted_node_url, reason)),
    )

    service._apply_health_check_result(
        node_url=node_url,
        available=True,
        latency=0.01,
        started_at=time.time(),
        error_message=None,
    )

    assert service.snode[node_url].avaiaible is True
    assert service.nodes[node_url] is status
    assert node_url not in service._offline_nodes
    assert persisted_reasons == [(node_url, None)]


def test_get_node_url_skips_previously_attempted_nodes():
    service = _build_refresh_service()
    service.strategy = nodeproxy_service_module.Strategy.RANDOM
    service.nodes = {
        'http://node-a.example.com': Status(
            models=['gpt-4'],
            types=['chat'],
            avaiaible=True,
        ),
        'http://node-b.example.com': Status(
            models=['gpt-4'],
            types=['chat'],
            avaiaible=True,
        ),
    }
    service.snode = dict(service.nodes)

    selected_node = service.get_node_url(
        'gpt-4',
        'chat',
        exclude_node_urls={'http://node-a.example.com'},
    )

    assert selected_node == 'http://node-b.example.com'


def test_perform_node_health_checks_skips_trusted_nodes(monkeypatch):
    service = _build_service()
    service._lock = threading.RLock()
    service.snode = {
        'http://trusted-node.example.com': Status(
            models=['gpt-4'],
            avaiaible=True,
            trusted_without_models_endpoint=True,
        ),
        'http://normal-node.example.com': Status(
            models=['gpt-4'],
            avaiaible=True,
            trusted_without_models_endpoint=False,
        ),
    }

    checked_nodes: list[str] = []
    monkeypatch.setattr(
        service,
        '_check_single_node',
        lambda node_url, api_key, protocol_type=None, auto_v1_api=True, request_proxy_url=None: checked_nodes.append(node_url),
    )

    service.perform_node_health_checks()

    assert checked_nodes == ['http://normal-node.example.com']


# ── D4：健康检查密钥降级重试 ─────────────────────────────

def test_check_single_node_falls_back_to_next_key_on_failure(monkeypatch):
    """首选密钥健康检查失败时降级用次优密钥重试成功（D4 核心场景）"""
    service = _build_service()
    service._lock = threading.RLock()
    node_url = 'http://node.example.com'
    service.snode = {
        node_url: Status(
            models=['gpt-4'],
            avaiaible=True,
            api_keys=[
                NodeApiKeyEntry(api_key_id=uuid4(), api_key='sk-bad', priority=10),
                NodeApiKeyEntry(api_key_id=uuid4(), api_key='sk-good', priority=5),
            ],
        ),
    }

    probe_calls: list[Optional[str]] = []

    def _fake_probe(*, node_url, api_key, protocol_type, auto_v1_api,
                    request_proxy_url):
        probe_calls.append(api_key)
        # 首选密钥失败，次优密钥成功
        if api_key == 'sk-bad':
            return False, 0.1, 'HTTP 401'
        return True, 0.2, None

    monkeypatch.setattr(service, '_probe_node_health', _fake_probe)
    applied_results = []
    monkeypatch.setattr(
        service, '_apply_health_check_result',
        lambda **kwargs: applied_results.append(kwargs),
    )

    service._check_single_node(
        node_url=node_url,
        api_key='sk-bad',
        protocol_type=ProtocolType.openai,
        auto_v1_api=True,
        request_proxy_url=None,
    )

    # 首选失败后降级用次优密钥重试
    assert probe_calls == ['sk-bad', 'sk-good']
    # 最终判定节点可用
    assert len(applied_results) == 1
    assert applied_results[0]['available'] is True
    assert applied_results[0]['error_message'] is None


def test_check_single_node_marks_unavailable_when_all_keys_fail(monkeypatch):
    """所有密钥都失败时节点判为不可用，错误信息合并两次探测结果"""
    service = _build_service()
    service._lock = threading.RLock()
    node_url = 'http://node.example.com'
    service.snode = {
        node_url: Status(
            models=['gpt-4'],
            avaiaible=True,
            api_keys=[
                NodeApiKeyEntry(api_key_id=uuid4(), api_key='sk-a', priority=10),
                NodeApiKeyEntry(api_key_id=uuid4(), api_key='sk-b', priority=5),
            ],
        ),
    }

    probe_calls: list[Optional[str]] = []

    def _fake_probe(*, node_url, api_key, protocol_type, auto_v1_api,
                    request_proxy_url):
        probe_calls.append(api_key)
        return False, 0.1, 'HTTP 403'

    monkeypatch.setattr(service, '_probe_node_health', _fake_probe)
    applied_results = []
    monkeypatch.setattr(
        service, '_apply_health_check_result',
        lambda **kwargs: applied_results.append(kwargs),
    )

    service._check_single_node(
        node_url=node_url,
        api_key='sk-a',
        protocol_type=ProtocolType.openai,
        auto_v1_api=True,
        request_proxy_url=None,
    )

    assert probe_calls == ['sk-a', 'sk-b']
    assert len(applied_results) == 1
    assert applied_results[0]['available'] is False
    assert '首选密钥' in applied_results[0]['error_message']
    assert '次优密钥' in applied_results[0]['error_message']


def test_check_single_node_no_retry_without_fallback_key(monkeypatch):
    """无次优密钥时不降级重试，直接判定不可用"""
    service = _build_service()
    service._lock = threading.RLock()
    node_url = 'http://node.example.com'
    service.snode = {
        node_url: Status(
            models=['gpt-4'],
            avaiaible=True,
            api_key='sk-primary',
            api_keys=[],
        ),
    }

    probe_calls: list[Optional[str]] = []

    def _fake_probe(*, node_url, api_key, protocol_type, auto_v1_api,
                    request_proxy_url):
        probe_calls.append(api_key)
        return False, 0.1, 'HTTP 500'

    monkeypatch.setattr(service, '_probe_node_health', _fake_probe)
    applied_results = []
    monkeypatch.setattr(
        service, '_apply_health_check_result',
        lambda **kwargs: applied_results.append(kwargs),
    )

    service._check_single_node(
        node_url=node_url,
        api_key='sk-primary',
        protocol_type=ProtocolType.openai,
        auto_v1_api=True,
        request_proxy_url=None,
    )

    # 只探测一次，无降级重试
    assert probe_calls == ['sk-primary']
    assert applied_results[0]['available'] is False
    assert applied_results[0]['error_message'] == 'HTTP 500'


def test_check_single_node_success_skips_fallback(monkeypatch):
    """首次检查成功时不做降级重试"""
    service = _build_service()
    service._lock = threading.RLock()
    node_url = 'http://node.example.com'
    service.snode = {
        node_url: Status(
            models=['gpt-4'],
            avaiaible=True,
            api_keys=[
                NodeApiKeyEntry(api_key_id=uuid4(), api_key='sk-a', priority=10),
                NodeApiKeyEntry(api_key_id=uuid4(), api_key='sk-b', priority=5),
            ],
        ),
    }

    probe_calls: list[Optional[str]] = []

    def _fake_probe(*, node_url, api_key, protocol_type, auto_v1_api,
                    request_proxy_url):
        probe_calls.append(api_key)
        return True, 0.05, None

    monkeypatch.setattr(service, '_probe_node_health', _fake_probe)
    applied_results = []
    monkeypatch.setattr(
        service, '_apply_health_check_result',
        lambda **kwargs: applied_results.append(kwargs),
    )

    service._check_single_node(
        node_url=node_url,
        api_key='sk-a',
        protocol_type=ProtocolType.openai,
        auto_v1_api=True,
        request_proxy_url=None,
    )

    assert probe_calls == ['sk-a']
    assert applied_results[0]['available'] is True


@pytest.mark.asyncio
async def test_refresh_nodes_from_database_loads_configured_nodes_and_models(monkeypatch):
    service = _build_refresh_service()
    now = datetime.now(current_timezone())
    node_id = uuid4()
    model_id = uuid4()
    db_node = Node(
        id=node_id,
        url='http://configured-node.example.com',
        name='configured-node',
        enabled=True,
        health_check=False,
        trusted_without_models_endpoint=False,
        updated_at=now,
    )
    db_model = NodeModel(
        id=model_id,
        node_id=node_id,
        model_name='gpt-4o-mini',
        model_type=ModelType.chat,
        enabled=True,
    )

    @asynccontextmanager
    async def fake_async_session_scope():
        yield object()

    async def fake_select_nodes(*, enabled, expired, session):
        del enabled, expired, session
        return [db_node]

    async def fake_select_node_models(*, node_ids, session):
        del session
        assert node_ids == [node_id]
        return [db_model]

    async def fake_select_node_model_quotas(*, node_model_ids, session):
        del node_model_ids, session
        return []

    async def fake_select_node_api_keys_by_node_ids(*, node_ids, session):
        del node_ids, session
        return []

    async def fake_select_proxy_node_status(*, proxy_instance_ids, node_ids, session):
        del proxy_instance_ids, node_ids, session
        return []

    async def fake_fetch_proxy_node_metrics(*, session, node_id, proxy_id, history_limit):
        del session, node_id, proxy_id, history_limit
        return 0, None, None, []

    monkeypatch.setattr(nodeproxy_service_module, 'async_session_scope', fake_async_session_scope)
    monkeypatch.setattr(nodeproxy_service_module, 'select_nodes', fake_select_nodes)
    monkeypatch.setattr(nodeproxy_service_module, 'select_node_models', fake_select_node_models)
    monkeypatch.setattr(nodeproxy_service_module, 'select_node_model_quotas', fake_select_node_model_quotas)
    monkeypatch.setattr(nodeproxy_service_module, 'select_node_api_keys_by_node_ids', fake_select_node_api_keys_by_node_ids)
    monkeypatch.setattr(nodeproxy_service_module, 'select_proxy_node_status', fake_select_proxy_node_status)
    monkeypatch.setattr(nodeproxy_service_module, 'fetch_proxy_node_metrics', fake_fetch_proxy_node_metrics)

    await service._refresh_nodes_from_database(initial_load=True)

    assert list(service.snode.keys()) == ['http://configured-node.example.com']
    status = service.snode['http://configured-node.example.com']
    assert isinstance(status, Status)
    assert status.models == ['gpt-4o-mini']
    assert status.health_check is False
    assert status.types == ['chat']


@pytest.mark.asyncio
async def test_refresh_nodes_from_database_keeps_image_generation_model_type(monkeypatch):
    service = _build_refresh_service()
    now = datetime.now(current_timezone())
    node_id = uuid4()
    model_id = uuid4()
    db_node = Node(
        id=node_id,
        url='http://configured-image-node.example.com',
        name='configured-image-node',
        enabled=True,
        health_check=False,
        trusted_without_models_endpoint=False,
        updated_at=now,
    )
    db_model = NodeModel(
        id=model_id,
        node_id=node_id,
        model_name='gpt-image-1',
        model_type=ModelType.image_generation,
        enabled=True,
    )

    @asynccontextmanager
    async def fake_async_session_scope():
        yield object()

    async def fake_select_nodes(*, enabled, expired, session):
        del enabled, expired, session
        return [db_node]

    async def fake_select_node_models(*, node_ids, session):
        del session
        assert node_ids == [node_id]
        return [db_model]

    async def fake_select_node_model_quotas(*, node_model_ids, session):
        del node_model_ids, session
        return []

    async def fake_select_node_api_keys_by_node_ids(*, node_ids, session):
        del node_ids, session
        return []

    async def fake_select_proxy_node_status(*, proxy_instance_ids, node_ids, session):
        del proxy_instance_ids, node_ids, session
        return []

    async def fake_fetch_proxy_node_metrics(*, session, node_id, proxy_id, history_limit):
        del session, node_id, proxy_id, history_limit
        return 0, None, None, []

    monkeypatch.setattr(nodeproxy_service_module, 'async_session_scope', fake_async_session_scope)
    monkeypatch.setattr(nodeproxy_service_module, 'select_nodes', fake_select_nodes)
    monkeypatch.setattr(nodeproxy_service_module, 'select_node_models', fake_select_node_models)
    monkeypatch.setattr(nodeproxy_service_module, 'select_node_model_quotas', fake_select_node_model_quotas)
    monkeypatch.setattr(nodeproxy_service_module, 'select_node_api_keys_by_node_ids', fake_select_node_api_keys_by_node_ids)
    monkeypatch.setattr(nodeproxy_service_module, 'select_proxy_node_status', fake_select_proxy_node_status)
    monkeypatch.setattr(nodeproxy_service_module, 'fetch_proxy_node_metrics', fake_fetch_proxy_node_metrics)

    await service._refresh_nodes_from_database(initial_load=True)

    assert list(service.snode.keys()) == ['http://configured-image-node.example.com']
    status = service.snode['http://configured-image-node.example.com']
    assert isinstance(status, Status)
    assert status.models == ['gpt-image-1']
    assert status.types == [ModelType.image_generation.value]


@pytest.mark.asyncio
async def test_refresh_nodes_from_database_keeps_video_generation_model_type(monkeypatch):
    service = _build_refresh_service()
    now = datetime.now(current_timezone())
    node_id = uuid4()
    model_id = uuid4()
    db_node = Node(
        id=node_id,
        url='http://configured-video-node.example.com',
        name='configured-video-node',
        enabled=True,
        health_check=False,
        trusted_without_models_endpoint=False,
        updated_at=now,
    )
    db_model = NodeModel(
        id=model_id,
        node_id=node_id,
        model_name='gpt-video-1',
        model_type=ModelType.video_generation,
        enabled=True,
    )

    @asynccontextmanager
    async def fake_async_session_scope():
        yield object()

    async def fake_select_nodes(*, enabled, expired, session):
        del enabled, expired, session
        return [db_node]

    async def fake_select_node_models(*, node_ids, session):
        del session
        assert node_ids == [node_id]
        return [db_model]

    async def fake_select_node_model_quotas(*, node_model_ids, session):
        del node_model_ids, session
        return []

    async def fake_select_node_api_keys_by_node_ids(*, node_ids, session):
        del node_ids, session
        return []

    async def fake_select_proxy_node_status(*, proxy_instance_ids, node_ids, session):
        del proxy_instance_ids, node_ids, session
        return []

    async def fake_fetch_proxy_node_metrics(*, session, node_id, proxy_id, history_limit):
        del session, node_id, proxy_id, history_limit
        return 0, None, None, []

    monkeypatch.setattr(nodeproxy_service_module, 'async_session_scope', fake_async_session_scope)
    monkeypatch.setattr(nodeproxy_service_module, 'select_nodes', fake_select_nodes)
    monkeypatch.setattr(nodeproxy_service_module, 'select_node_models', fake_select_node_models)
    monkeypatch.setattr(nodeproxy_service_module, 'select_node_model_quotas', fake_select_node_model_quotas)
    monkeypatch.setattr(nodeproxy_service_module, 'select_node_api_keys_by_node_ids', fake_select_node_api_keys_by_node_ids)
    monkeypatch.setattr(nodeproxy_service_module, 'select_proxy_node_status', fake_select_proxy_node_status)
    monkeypatch.setattr(nodeproxy_service_module, 'fetch_proxy_node_metrics', fake_fetch_proxy_node_metrics)

    await service._refresh_nodes_from_database(initial_load=True)

    assert list(service.snode.keys()) == ['http://configured-video-node.example.com']
    status = service.snode['http://configured-video-node.example.com']
    assert isinstance(status, Status)
    assert status.models == ['gpt-video-1']
    assert status.types == [ModelType.video_generation.value]


@pytest.mark.asyncio
async def test_persist_health_check_result_skips_when_status_upsert_returns_none(monkeypatch):
    service = _build_service()
    service.proxy_instance_id = uuid4()

    @asynccontextmanager
    async def fake_async_session_scope():
        yield object()

    async def fake_upsert_proxy_node_status(**kwargs):
        del kwargs
        return None

    async def fake_create_proxy_node_status_log_entry(**kwargs):
        raise AssertionError('status row missing 时不应继续写节点日志')

    monkeypatch.setattr(nodeproxy_service_module, 'async_session_scope', fake_async_session_scope)
    monkeypatch.setattr(nodeproxy_service_module, 'upsert_proxy_node_status', fake_upsert_proxy_node_status)
    monkeypatch.setattr(nodeproxy_service_module, 'create_proxy_node_status_log_entry', fake_create_proxy_node_status_log_entry)

    result = await NodeProxyService._persist_health_check_result_async(
        service,
        node_id=uuid4(),
        status_id=None,
        available=False,
        latency=0.5,
        started_at=0.0,
        previous_available=True,
        error_message='node missing',
    )

    assert result is None


@pytest.mark.asyncio
async def test_persist_health_check_result_logs_with_openai_request_protocol(monkeypatch):
    service = _build_service()
    service.proxy_instance_id = uuid4()
    status_id = uuid4()
    captured_kwargs: dict[str, object] = {}

    @asynccontextmanager
    async def fake_async_session_scope():
        yield object()

    class _StatusRow:
        id = status_id

    async def fake_upsert_proxy_node_status(**kwargs):
        del kwargs
        return _StatusRow()

    async def fake_create_proxy_node_status_log_entry(**kwargs):
        captured_kwargs.update(kwargs)
        return None

    monkeypatch.setattr(nodeproxy_service_module, 'async_session_scope', fake_async_session_scope)
    monkeypatch.setattr(nodeproxy_service_module, 'upsert_proxy_node_status', fake_upsert_proxy_node_status)
    monkeypatch.setattr(nodeproxy_service_module, 'create_proxy_node_status_log_entry', fake_create_proxy_node_status_log_entry)

    result = await NodeProxyService._persist_health_check_result_async(
        service,
        node_id=uuid4(),
        status_id=None,
        available=False,
        latency=0.5,
        started_at=0.0,
        previous_available=True,
        error_message='health check failed',
    )

    assert result == status_id
    assert captured_kwargs['request_protocol'] == ProtocolType.openai
    assert captured_kwargs['action'] == RequestAction.healthcheck


@pytest.mark.asyncio
async def test_acquire_rollup_task_lock_logs_skip_when_locked(monkeypatch):
    service = _build_service()
    info_messages: list[str] = []

    async def fake_acquire_database_task_lock_transactionally(**kwargs):
        del kwargs
        return False

    monkeypatch.setattr(service, '_build_rollup_task_owner_token', lambda: 'worker-a')
    monkeypatch.setattr(
        nodeproxy_service_module,
        'acquire_database_task_lock_transactionally',
        fake_acquire_database_task_lock_transactionally,
    )
    monkeypatch.setattr(nodeproxy_service_module.logger, 'info', lambda message, *args: info_messages.append(message.format(*args) if args else message))

    owner_token = await NodeProxyService._acquire_rollup_task_lock(
        service,
        task_name='daily_usage_rollup',
        task_label='昨日应用模型用量汇总',
    )

    assert owner_token is None
    assert info_messages == ['昨日应用模型用量汇总已有任务在执行，忽略本次调度']


@pytest.mark.asyncio
async def test_rollup_previous_day_usage_returns_none_when_lock_not_acquired(monkeypatch):
    service = _build_service()

    async def fake_acquire_rollup_task_lock(**kwargs):
        del kwargs
        return None

    monkeypatch.setattr(service, '_acquire_rollup_task_lock', fake_acquire_rollup_task_lock)

    result = await NodeProxyService._rollup_previous_day_usage(service)

    assert result is None


def test_status_preserves_alive_state_for_unroutable_trusted_node():
    service = _build_service()
    service._lock = threading.Lock()
    service.snode = {
        'http://trusted-node.example.com': Status(
            models=[],
            avaiaible=True,
            trusted_without_models_endpoint=True,
        )
    }
    service.nodes = {}

    snapshot = service.status

    assert snapshot['http://trusted-node.example.com'].avaiaible is True