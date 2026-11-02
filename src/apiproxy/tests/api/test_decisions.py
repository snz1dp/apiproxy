"""Jev System One 决策端点测试。

覆盖：
- JevDecisionRequest schema 校验（state 类型、问题数量边界、extra 透传）
- /v1/systemone 端点代理链路（模型类型路由、转发端点、token 只记输入）
- 后端 usage 回填与错误信息提取
"""
from __future__ import annotations

from http import HTTPStatus
from types import SimpleNamespace
from typing import Optional
from uuid import UUID

import orjson
import pytest
from httpx import ASGITransport, AsyncClient
from starlette.background import BackgroundTask

from openaiproxy.api.schemas import JevDecisionRequest
from openaiproxy.api.utils import AccessKeyContext, check_access_key
from openaiproxy.services.database.models.node.model import ModelType, ProtocolType
from openaiproxy.services.database.models.proxy.model import RequestAction
from openaiproxy.services.deps import get_node_proxy_service
from openaiproxy.services.nodeproxy.exceptions import NodeModelQuotaExceeded
from openaiproxy.services.nodeproxy.service import create_error_response


class DummyJevNodeProxyService:
    """轻量 Jev 代理桩，复刻 test_responses 的 stub 结构。"""

    def __init__(
        self,
        *,
        check_response=None,
        get_node_url_result: Optional[str] = 'http://node.example.com',
        get_node_url_exception: Optional[BaseException] = None,
        response_payload: Optional[dict] = None,
    ) -> None:
        self.check_response = check_response
        self.get_node_url_result = get_node_url_result
        self.get_node_url_exception = get_node_url_exception
        # TypeSafe System One 风格响应：answers 按问题名返回
        self.response_payload = response_payload or {
            'model': 'jev-latest',
            'answers': {
                'escalate': {
                    'type': 'noul',
                    'probability': 0.87,
                },
            },
            'usage': {
                'prompt_tokens': 9,
                'total_tokens': 9,
            },
        }
        self.check_request_calls: list[dict] = []
        self.get_node_url_calls: list[dict] = []
        self.pre_call_calls: list[dict] = []
        self.generate_calls: list[dict] = []
        self.post_call_calls: list[dict] = []
        self.cleanup_calls: list[dict] = []
        # 镜像生产服务的节点状态快照，供 _resolve_node_runtime_config 读取
        self.status = {
            'http://node.example.com': SimpleNamespace(
                protocol_type=ProtocolType.openai,
                api_key='backend-token',
                request_proxy_url=None,
            )
        }

    async def check_request_model(
        self,
        model_name: str,
        model_type: Optional[str] = None,
        *,
        request_protocol: ProtocolType = ProtocolType.openai,
        allow_cross_protocol: bool = False,
        effective_allowed_models: Optional[list[str]] = None,
    ):
        self.check_request_calls.append(
            {
                'model_name': model_name,
                'model_type': model_type,
                'request_protocol': request_protocol,
                'allow_cross_protocol': allow_cross_protocol,
                'effective_allowed_models': effective_allowed_models,
            }
        )
        return self.check_response

    def get_node_url(
        self,
        model_name: str,
        model_type: Optional[str] = None,
        *,
        request_protocol: ProtocolType = ProtocolType.openai,
        allow_cross_protocol: bool = False,
        exclude_node_urls: Optional[set[str]] = None,
    ) -> Optional[str]:
        self.get_node_url_calls.append(
            {
                'model_name': model_name,
                'model_type': model_type,
                'request_protocol': request_protocol,
                'allow_cross_protocol': allow_cross_protocol,
                'exclude_node_urls': set(exclude_node_urls or ()),
            }
        )
        if self.get_node_url_exception is not None:
            raise self.get_node_url_exception
        return self.get_node_url_result

    def handle_unavailable_model(self, model_name: str, model_type: Optional[str] = None):
        del model_type
        return create_error_response(
            HTTPStatus.NOT_FOUND,
            f'The model `{model_name}` does not exist.',
        )

    def pre_call(self, node_url: str, **kwargs):
        self.pre_call_calls.append({'node_url': node_url, **kwargs})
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
        return 'backend-token'

    async def generate(
        self,
        request_payload,
        node_url: str,
        endpoint: str,
        api_key: Optional[str],
        *,
        protocol_type: ProtocolType,
        request_proxy_url: Optional[str] = None,
    ):
        self.generate_calls.append(
            {
                'request_payload': request_payload,
                'node_url': node_url,
                'endpoint': endpoint,
                'api_key': api_key,
                'protocol_type': protocol_type,
                'request_proxy_url': request_proxy_url,
            }
        )
        return orjson.dumps(self.response_payload).decode('utf-8')

    def create_background_tasks(self, node_url: str, request_ctx):
        return BackgroundTask(self.post_call, node_url, request_ctx)

    def cleanup_backend_capacity_exhausted_attempt(self, node_url: str, request_ctx, payload) -> None:
        self.cleanup_calls.append(
            {
                'node_url': node_url,
                'request_ctx': request_ctx,
                'payload': payload,
            }
        )

    def post_call(self, node_url: str, request_ctx) -> None:
        self.post_call_calls.append(
            {
                'node_url': node_url,
                'request_ctx': request_ctx,
            }
        )


@pytest.fixture
def runtime_client_factory():
    """构造可注入 Jev 代理桩的运行时客户端。"""
    from openaiproxy.main import setup_app

    async def _build_client(*, nodeproxy: DummyJevNodeProxyService, effective_allowed_models: Optional[list[str]] = None):
        app = setup_app(backend_only=True)

        async def override_access_key() -> AccessKeyContext:
            return AccessKeyContext(
                ownerapp_id='runtime-app',
                api_key_id=str(UUID('00000000-0000-0000-0000-000000000001')),
                request_protocol=ProtocolType.openai,
                api_key_allowed_models=effective_allowed_models,
                app_allowed_models=effective_allowed_models,
                effective_allowed_models=effective_allowed_models,
            )

        app.dependency_overrides[get_node_proxy_service] = lambda: nodeproxy
        app.dependency_overrides[check_access_key] = override_access_key
        transport = ASGITransport(app=app)
        client = AsyncClient(transport=transport, base_url='http://testserver')
        return client, app

    return _build_client


def test_jev_request_defaults_and_state_types() -> None:
    """Jev schema 应支持字符串/对象/数组三种 state 并默认 jev-latest。"""
    text_request = JevDecisionRequest(
        state='ticket text',
        questions={'flag': {'type': 'noul', 'instructions': '是否紧急'}},
    )
    assert text_request.model == 'jev-latest'
    assert text_request.state == 'ticket text'

    object_request = JevDecisionRequest(
        state={'ticket_id': 42, 'body': 'charged twice'},
        questions={'flag': {'type': 'noul'}},
    )
    assert object_request.state['ticket_id'] == 42

    array_request = JevDecisionRequest(
        state=['a', 'b'],
        questions={'flag': {'type': 'noul'}},
    )
    assert array_request.state == ['a', 'b']


def test_jev_request_preserves_extra_fields() -> None:
    """Jev schema 应保留 provider 特有的透传字段（前向兼容）。"""
    request = JevDecisionRequest(
        state='ticket text',
        questions={'flag': {'type': 'noul'}},
        idempotency_key='ticket-4821-run-1',
    )

    payload = request.model_dump(exclude_none=True)

    assert payload['idempotency_key'] == 'ticket-4821-run-1'


def test_jev_request_question_bounds() -> None:
    """questions 必须为 1-8 个，空映射与超限应校验失败。"""
    with pytest.raises(ValueError):
        JevDecisionRequest(state='text', questions={})

    too_many = {f'q{i}': {'type': 'noul'} for i in range(9)}
    with pytest.raises(ValueError):
        JevDecisionRequest(state='text', questions=too_many)

    # 8 个问题为合法上界
    bounded = {f'q{i}': {'type': 'noul'} for i in range(8)}
    request = JevDecisionRequest(state='text', questions=bounded)
    assert len(request.questions) == 8


@pytest.mark.asyncio
async def test_systemone_proxies_request_and_records_input_tokens(runtime_client_factory):
    """/v1/systemone 应按 jev 类型路由、转发到 /v1/systemone 且只记输入 token。"""
    nodeproxy = DummyJevNodeProxyService()
    client, app = await runtime_client_factory(
        nodeproxy=nodeproxy,
        effective_allowed_models=['jev-latest'],
    )

    try:
        response = await client.post(
            '/v1/systemone',
            json={
                'model': 'jev-latest',
                'state': '客户被重复扣费，要求立即退款。',
                'questions': {
                    'escalate': {
                        'type': 'noul',
                        'instructions': '是否需要立即人工介入？',
                    },
                },
            },
        )
    finally:
        await client.aclose()
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()['answers']['escalate']['probability'] == 0.87

    # 模型类型路由到 jev，且禁止跨协议
    assert nodeproxy.check_request_calls[0]['model_type'] == ModelType.jev.value
    assert nodeproxy.check_request_calls[0]['allow_cross_protocol'] is False
    assert nodeproxy.get_node_url_calls[0]['model_type'] == ModelType.jev.value

    # 转发端点与请求体
    assert nodeproxy.generate_calls[0]['endpoint'] == '/v1/systemone'
    assert nodeproxy.generate_calls[0]['request_payload']['state'] == '客户被重复扣费，要求立即退款。'
    assert nodeproxy.generate_calls[0]['request_payload']['questions']['escalate']['type'] == 'noul'

    # 日志动作与 token 估算（只记输入）
    assert nodeproxy.pre_call_calls[0]['request_action'] == RequestAction.decisions
    assert nodeproxy.pre_call_calls[0]['request_count'] > 0
    assert nodeproxy.pre_call_calls[0]['estimated_total_tokens'] >= nodeproxy.pre_call_calls[0]['request_count']

    # usage 回填：后端返回 9 输入 token，输出恒为 0
    request_ctx = nodeproxy.post_call_calls[0]['request_ctx']
    assert request_ctx.request_tokens == 9
    assert request_ctx.response_tokens == 0
    assert request_ctx.total_tokens == 9


@pytest.mark.asyncio
async def test_systemone_defaults_model_when_missing(runtime_client_factory):
    """请求省略 model 时应默认 jev-latest 并正常转发。"""
    nodeproxy = DummyJevNodeProxyService()
    client, app = await runtime_client_factory(
        nodeproxy=nodeproxy,
        effective_allowed_models=['jev-latest'],
    )

    try:
        response = await client.post(
            '/v1/systemone',
            json={
                'state': 'plain text state',
                'questions': {'flag': {'type': 'noul'}},
            },
        )
    finally:
        await client.aclose()
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert nodeproxy.check_request_calls[0]['model_name'] == 'jev-latest'
    assert nodeproxy.generate_calls[0]['request_payload']['model'] == 'jev-latest'


@pytest.mark.asyncio
async def test_systemone_rejects_invalid_question_count(runtime_client_factory):
    """空 questions 应返回 422 校验错误。"""
    nodeproxy = DummyJevNodeProxyService()
    client, app = await runtime_client_factory(
        nodeproxy=nodeproxy,
        effective_allowed_models=['jev-latest'],
    )

    try:
        response = await client.post(
            '/v1/systemone',
            json={'state': 'text', 'questions': {}},
        )
    finally:
        await client.aclose()
        app.dependency_overrides.clear()

    assert response.status_code == 422
    assert nodeproxy.check_request_calls == []


@pytest.mark.asyncio
async def test_systemone_handles_node_quota_exceeded(runtime_client_factory):
    """节点模型配额耗尽时应返回 429。"""
    nodeproxy = DummyJevNodeProxyService(
        get_node_url_exception=NodeModelQuotaExceeded('quota exceeded', detail='模型配额已耗尽'),
    )
    client, app = await runtime_client_factory(
        nodeproxy=nodeproxy,
        effective_allowed_models=['jev-latest'],
    )

    try:
        response = await client.post(
            '/v1/systemone',
            json={
                'state': 'text',
                'questions': {'flag': {'type': 'noul'}},
            },
        )
    finally:
        await client.aclose()
        app.dependency_overrides.clear()

    assert response.status_code == 429
    assert nodeproxy.generate_calls == []


@pytest.mark.asyncio
async def test_systemone_handles_unavailable_model(runtime_client_factory):
    """无可用节点时应返回 404。"""
    nodeproxy = DummyJevNodeProxyService(get_node_url_result=None)
    client, app = await runtime_client_factory(
        nodeproxy=nodeproxy,
        effective_allowed_models=['jev-latest'],
    )

    try:
        response = await client.post(
            '/v1/systemone',
            json={
                'state': 'text',
                'questions': {'flag': {'type': 'noul'}},
            },
        )
    finally:
        await client.aclose()
        app.dependency_overrides.clear()

    assert response.status_code == 404
    assert nodeproxy.generate_calls == []


def test_request_logs_default_action_includes_decisions():
    """请求日志查询接口的默认 action 过滤列表应包含 decisions。

    否则 Jev 决策请求虽然落库，但默认查询条件下查不出来。
    """
    import inspect

    from openaiproxy.api import model_request_logs

    source = inspect.getsource(
        model_request_logs.list_model_service_request_logs
    )
    assert 'decisions' in source
    # 确认默认值确实包含 decisions 枚举值
    assert RequestAction.decisions.value in source
