"""批次2：缓存命中观测与统计的单元测试与集成测试。"""

import threading
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlmodel import delete
from sqlmodel.ext.asyncio.session import AsyncSession

from openaiproxy.api.model_request_logs import _aggregate_daily_cache_usage
from openaiproxy.api.v1.completions import (
    _apply_affinity_to_context,
    _apply_payload_token_counts,
    _apply_usage_to_context,
    extract_cached_tokens,
)
from openaiproxy.services.database.models.node.crud import (
    MonthlyUsageTotalAggregate,
    select_app_daily_model_usage_totals_by_range,
    select_realtime_model_usage_totals_by_day,
)
from openaiproxy.services.database.models.node.model import (
    AppDailyModelUsage,
    Node as OpenAINode,
    ProtocolType,
)
from openaiproxy.services.database.models.proxy.crud import (
    create_proxy_node_status_log_entry,
    select_cache_hit_stats,
    update_proxy_node_status_log_entry,
)
from openaiproxy.services.database.models.proxy.model import (
    ProxyInstance,
    ProxyNodeStatus,
    ProxyNodeStatusLog,
    RequestAction,
)
from openaiproxy.services.nodeproxy.affinity import (
    AffinityResult,
    affinity_key_hash,
    compute_prefix_fingerprint,
)
from openaiproxy.services.nodeproxy.constants import Strategy
from openaiproxy.services.nodeproxy.schemas import Status
from openaiproxy.services.nodeproxy.service import NodeProxyService
from openaiproxy.utils.timezone import current_time_in_timezone, current_timezone


def _ctx():
    return SimpleNamespace(
        request_tokens=None,
        response_tokens=None,
        total_tokens=None,
        cached_tokens=None,
        prefix_fingerprint=None,
        affinity_key_hash=None,
        affinity_result=None,
    )


# ---------------------------------------------------------------------------
# 多格式缓存命中量解析
# ---------------------------------------------------------------------------

def test_affinity_result_labels():
    """每个路由结果取值都有中文名称，空值和未知取值返回 None。"""
    assert AffinityResult.label_of('enabled') == '命中亲和节点'
    assert all(member.label for member in AffinityResult)
    assert AffinityResult.label_of('unknown_value') is None
    assert AffinityResult.label_of(None) is None


def test_llama_cpp_timings_cache_n_first():
    payload = {
        'timings': {'cache_n': 128, 'prompt_n': 10},
        'usage': {'prompt_tokens_details': {'cached_tokens': 64}},
    }
    assert extract_cached_tokens(payload) == 128


def test_anthropic_cache_read_input_tokens():
    assert extract_cached_tokens({'usage': {'cache_read_input_tokens': 90}}) == 90


def test_deepseek_prompt_cache_hit_tokens():
    assert extract_cached_tokens({'usage': {'prompt_cache_hit_tokens': 256}}) == 256


def test_openai_prompt_tokens_details_cached_tokens():
    assert extract_cached_tokens({'usage': {'prompt_tokens_details': {'cached_tokens': 42}}}) == 42


def test_reported_zero_is_kept():
    assert extract_cached_tokens({'usage': {'prompt_cache_hit_tokens': 0}}) == 0
    assert extract_cached_tokens({'timings': {'cache_n': 0, 'prompt_n': 10}}) == 0


def test_missing_hit_amount_returns_none():
    assert extract_cached_tokens({'usage': {'prompt_tokens': 10}}) is None
    assert extract_cached_tokens({}) is None
    assert extract_cached_tokens(None) is None
    assert extract_cached_tokens('text') is None


def test_apply_payload_keeps_none_when_unreported():
    ctx = _ctx()
    _apply_payload_token_counts(ctx, {'usage': {'prompt_tokens': 10}})
    assert ctx.cached_tokens is None
    _apply_payload_token_counts(ctx, {'usage': {'prompt_cache_hit_tokens': 0}})
    assert ctx.cached_tokens == 0


def test_llama_cpp_timings_replace_local_estimates():
    ctx = _ctx()
    ctx.request_tokens = 64374
    ctx.response_tokens = 400
    _apply_payload_token_counts(ctx, {
        'choices': [{'finish_reason': 'stop', 'index': 0, 'delta': {}}],
        'timings': {
            'cache_n': 86730,
            'prompt_n': 266,
            'predicted_n': 541,
        },
    })

    assert ctx.request_tokens == 86996
    assert ctx.cached_tokens == 86730
    assert ctx.response_tokens == 541
    assert ctx.total_tokens == 87537


@pytest.mark.parametrize('usage_first', [True, False])
def test_usage_has_priority_over_timings_regardless_of_chunk_order(usage_first):
    ctx = _ctx()
    ctx.request_tokens = 64374
    ctx.response_tokens = 400
    usage = {'prompt_tokens': 87000, 'completion_tokens': 550}
    payload = {'timings': {'cache_n': 86730, 'prompt_n': 266, 'predicted_n': 541}}

    if usage_first:
        _apply_usage_to_context(ctx, usage)
        _apply_payload_token_counts(ctx, payload)
    else:
        _apply_payload_token_counts(ctx, payload)
        _apply_usage_to_context(ctx, usage)

    assert ctx.request_tokens == 87000
    assert ctx.cached_tokens == 86730
    assert ctx.response_tokens == 550
    assert ctx.total_tokens == 87550


def test_llama_cpp_zero_counts_are_not_replaced_by_estimates():
    from openaiproxy.api.v1.completions import _finalize_token_counts

    ctx = _ctx()
    ctx.request_tokens = 100
    ctx.response_tokens = 50
    _apply_payload_token_counts(ctx, {
        'timings': {'cache_n': 0, 'prompt_n': 0, 'predicted_n': 0},
    })
    _finalize_token_counts(
        request_ctx=ctx,
        prompt_estimate=100,
        completion_segments=['local estimate'],
        model_name='Qwen4-35B-A3B',
    )

    assert ctx.request_tokens == 0
    assert ctx.cached_tokens == 0
    assert ctx.response_tokens == 0
    assert ctx.total_tokens == 0


def test_llama_cpp_missing_prompt_n_discards_cache_count():
    ctx = _ctx()
    ctx.request_tokens = 100
    ctx.response_tokens = 50
    _apply_payload_token_counts(ctx, {
        'timings': {'cache_n': 80, 'predicted_n': 60},
    })

    assert ctx.request_tokens == 100
    assert ctx.cached_tokens is None
    assert ctx.response_tokens == 60
    assert ctx.total_tokens == 160


def test_llama_cpp_incomplete_timings_falls_back_to_usage_cache_count():
    ctx = _ctx()
    _apply_payload_token_counts(ctx, {
        'timings': {'cache_n': 80},
        'usage': {'prompt_tokens_details': {'cached_tokens': 64}},
    })

    assert ctx.cached_tokens == 64


# ---------------------------------------------------------------------------
# Anthropic 输入 token 口径
# ---------------------------------------------------------------------------

def test_anthropic_input_total_includes_cache_read_and_creation():
    ctx = _ctx()
    _apply_usage_to_context(ctx, {
        'input_tokens': 10,
        'cache_read_input_tokens': 90,
        'cache_creation_input_tokens': 5,
        'output_tokens': 20,
    })
    assert ctx.request_tokens == 105
    assert ctx.response_tokens == 20
    assert ctx.total_tokens == 125
    assert ctx.cached_tokens == 90


def test_prompt_tokens_not_double_counted():
    ctx = _ctx()
    _apply_usage_to_context(ctx, {
        'prompt_tokens': 100,
        'cache_read_input_tokens': 90,
        'completion_tokens': 20,
    })
    assert ctx.request_tokens == 100


def test_anthropic_zero_cache_fields_do_not_change_input():
    ctx = _ctx()
    _apply_usage_to_context(ctx, {
        'input_tokens': 30,
        'cache_read_input_tokens': 0,
        'cache_creation_input_tokens': 0,
        'output_tokens': 5,
    })
    assert ctx.request_tokens == 30
    assert ctx.cached_tokens == 0


# ---------------------------------------------------------------------------
# 前缀指纹与亲和键哈希
# ---------------------------------------------------------------------------

def _chat_body(system_text='you are a helpful assistant', user_text='hello', tools=None):
    body = {
        'model': 'demo-model',
        'messages': [
            {'role': 'system', 'content': system_text},
            {'role': 'user', 'content': user_text},
        ],
    }
    if tools is not None:
        body['tools'] = tools
    return body


def test_fingerprint_ignores_last_message():
    fp_a = compute_prefix_fingerprint(_chat_body(user_text='first question'))
    fp_b = compute_prefix_fingerprint(_chat_body(user_text='second question'))
    assert fp_a == fp_b
    assert fp_a is not None and len(fp_a) == 32


def test_fingerprint_changes_with_system():
    assert compute_prefix_fingerprint(_chat_body(system_text='alpha')) != \
        compute_prefix_fingerprint(_chat_body(system_text='beta'))


def test_fingerprint_changes_with_tools():
    tool = {'type': 'function', 'function': {'name': 'a'}}
    assert compute_prefix_fingerprint(_chat_body()) != \
        compute_prefix_fingerprint(_chat_body(tools=[tool]))


def test_fingerprint_changes_when_history_grows():
    body_a = _chat_body(user_text='q1')
    body_b = _chat_body(user_text='q2')
    body_b['messages'].insert(1, {'role': 'user', 'content': 'q1'})
    body_b['messages'].insert(2, {'role': 'assistant', 'content': 'a1'})
    assert compute_prefix_fingerprint(body_a) != compute_prefix_fingerprint(body_b)


def test_fingerprint_responses_input_history():
    body_a = {'model': 'm', 'instructions': 'inst', 'input': ['q1']}
    body_b = {'model': 'm', 'instructions': 'inst', 'input': ['q2']}
    assert compute_prefix_fingerprint(body_a) == compute_prefix_fingerprint(body_b)
    body_c = {'model': 'm', 'instructions': 'inst', 'input': ['q1', 'a1', 'q2']}
    assert compute_prefix_fingerprint(body_a) != compute_prefix_fingerprint(body_c)


def test_fingerprint_anthropic_top_level_system():
    body = {'model': 'm', 'system': 'anthropic system', 'messages': [{'role': 'user', 'content': 'hi'}]}
    assert compute_prefix_fingerprint(body) is not None
    other = dict(body, system='other system')
    assert compute_prefix_fingerprint(body) != compute_prefix_fingerprint(other)


def test_fingerprint_empty_body_returns_none():
    assert compute_prefix_fingerprint({'model': 'm', 'messages': [{'role': 'user', 'content': 'hi'}]}) is None
    assert compute_prefix_fingerprint({}) is None
    assert compute_prefix_fingerprint(None) is None


def test_affinity_key_hash_short_and_stable():
    key = 'system-part\x1ftools-part\x1fsession-1'
    hashed = affinity_key_hash(key)
    assert hashed is not None and len(hashed) == 16
    assert hashed == affinity_key_hash(key)
    assert hashed != affinity_key_hash(key + 'x')
    assert affinity_key_hash(None) is None
    assert affinity_key_hash('') is None


# ---------------------------------------------------------------------------
# 亲和结果上报
# ---------------------------------------------------------------------------

def _build_service(nodes, *, enabled=True, threshold=8):
    service = object.__new__(NodeProxyService)
    service._lock = threading.RLock()
    service.nodes = nodes
    service.snode = dict(nodes)
    service.strategy = Strategy.MIN_EXPECTED_LATENCY
    service._quota_exhausted_models = {}
    service._quota_exhaustion_ttl = 300
    service._settings_service = SimpleNamespace(settings=SimpleNamespace(
        affinity_routing_enabled=enabled,
        affinity_prefix_length=256,
        affinity_queue_threshold=threshold,
    ))
    return service


def _node(models=('demo-model',), unfinished=0):
    return Status(
        models=list(models),
        types=['chat'],
        unfinished=unfinished,
        protocol_type=ProtocolType.openai,
    )


def _select_with_report(service, key):
    report = {}
    url = service.get_node_url(
        'demo-model', 'chat',
        request_protocol=ProtocolType.openai,
        allow_cross_protocol=True,
        affinity_key=key,
        affinity_report=report,
    )
    return url, report.get('result')


def test_affinity_report_enabled():
    service = _build_service({'http://node-a': _node(), 'http://node-b': _node()})
    url, result = _select_with_report(service, 'key-1')
    assert result == 'enabled'
    assert url in {'http://node-a', 'http://node-b'}


def test_affinity_report_queue_fallback():
    service = _build_service({'http://node-a': _node(), 'http://node-b': _node()})
    key = 'key-busy'
    affinity_url, _ = _select_with_report(service, key)
    service.nodes[affinity_url].unfinished = 100
    url, result = _select_with_report(service, key)
    assert result == 'queue_fallback'
    assert url != affinity_url


def test_affinity_report_disabled():
    service = _build_service({'http://node-a': _node()}, enabled=False)
    url, result = _select_with_report(service, 'key-1')
    assert result == 'disabled'
    assert url == 'http://node-a'


def test_affinity_report_no_affinity_key():
    service = _build_service({'http://node-a': _node()})
    url, result = _select_with_report(service, None)
    assert result == 'no_affinity_key'
    assert url == 'http://node-a'


def test_affinity_report_no_candidate():
    service = _build_service({'http://node-a': _node(models=('other-model',))})
    url, result = _select_with_report(service, 'key-1')
    assert result == 'no_candidate'
    assert url is None


def test_apply_affinity_to_context_fields():
    ctx = _ctx()
    _apply_affinity_to_context(
        ctx,
        prefix_fingerprint='fp' * 16,
        affinity_key='key-1',
        affinity_report={'result': 'enabled'},
    )
    assert ctx.prefix_fingerprint == 'fp' * 16
    assert ctx.affinity_key_hash == affinity_key_hash('key-1')
    assert ctx.affinity_result == 'enabled'
    _apply_affinity_to_context(None, prefix_fingerprint=None, affinity_key=None, affinity_report=None)


# ---------------------------------------------------------------------------
# 命中率统计口径（数据库集成）
# ---------------------------------------------------------------------------

async def _make_log_env(session: AsyncSession):
    node = OpenAINode(url=f'http://stats-node-{uuid4()}', name='stats-node')
    session.add(node)
    await session.flush()
    proxy = ProxyInstance(instance_name=f'stats-proxy-{uuid4()}', instance_ip='127.0.0.1')
    session.add(proxy)
    await session.flush()
    status = ProxyNodeStatus(node_id=node.id, proxy_id=proxy.id, avaiaible=True)
    session.add(status)
    await session.flush()
    return node, proxy, status


async def _cleanup_log_env(session: AsyncSession, node, proxy):
    await session.exec(delete(ProxyNodeStatusLog).where(ProxyNodeStatusLog.node_id == node.id))
    await session.exec(delete(ProxyNodeStatus).where(ProxyNodeStatus.node_id == node.id))
    await session.exec(delete(ProxyInstance).where(ProxyInstance.id == proxy.id))
    await session.exec(delete(OpenAINode).where(OpenAINode.id == node.id))
    await session.commit()


@pytest.mark.asyncio
async def test_cache_hit_stats_excludes_unreported(session: AsyncSession):
    node, proxy, status = await _make_log_env(session)
    app_id = f'app-stats-{uuid4().hex[:8]}'
    now = current_time_in_timezone()
    try:
        for cached, request_tokens in ((None, 1000), (0, 100), (50, 100)):
            session.add(ProxyNodeStatusLog(
                node_id=node.id,
                proxy_id=proxy.id,
                status_id=status.id,
                ownerapp_id=app_id,
                action=RequestAction.completions,
                model_name='demo-model',
                start_at=now - timedelta(minutes=5),
                end_at=now,
                request_tokens=request_tokens,
                response_tokens=10,
                total_tokens=request_tokens + 10,
                cached_tokens=cached,
            ))
        await session.commit()

        stats = await select_cache_hit_stats(
            session=session, group_by='app', ownerapp_ids=[app_id])
        assert len(stats) == 1
        item = stats[0]
        assert item['group_key'] == app_id
        assert item['request_count'] == 2
        assert item['request_tokens'] == 200
        assert item['cached_tokens'] == 50
        assert item['hit_rate'] == pytest.approx(0.25)
        assert item['unreported_count'] == 1
    finally:
        await _cleanup_log_env(session, node, proxy)


@pytest.mark.asyncio
async def test_cache_hit_stats_group_by_affinity_result(session: AsyncSession):
    node, proxy, status = await _make_log_env(session)
    app_id = f'app-stats-{uuid4().hex[:8]}'
    now = current_time_in_timezone()
    try:
        for affinity_result, cached in (
            ('enabled', 80),
            ('queue_fallback', None),
            ('queue_fallback', 20),
            (None, 0),
        ):
            session.add(ProxyNodeStatusLog(
                node_id=node.id,
                proxy_id=proxy.id,
                status_id=status.id,
                ownerapp_id=app_id,
                action=RequestAction.completions,
                model_name='demo-model',
                start_at=now - timedelta(minutes=5),
                end_at=now,
                request_tokens=100,
                response_tokens=10,
                total_tokens=110,
                cached_tokens=cached,
                affinity_result=affinity_result,
            ))
        await session.commit()

        stats = await select_cache_hit_stats(
            session=session, group_by='affinity_result', ownerapp_ids=[app_id])
        by_result = {item['group_key']: item for item in stats}
        assert set(by_result) == {'enabled', 'queue_fallback', None}
        assert by_result['enabled']['request_count'] == 1
        assert by_result['enabled']['hit_rate'] == pytest.approx(0.8)
        assert by_result['enabled']['unreported_count'] == 0
        # 未上报请求的输入词元不计入命中率分母，只计入未上报请求数
        assert by_result['queue_fallback']['request_count'] == 1
        assert by_result['queue_fallback']['request_tokens'] == 100
        assert by_result['queue_fallback']['hit_rate'] == pytest.approx(0.2)
        assert by_result['queue_fallback']['unreported_count'] == 1
        assert by_result[None]['request_count'] == 1
        assert by_result[None]['hit_rate'] == 0.0
    finally:
        await _cleanup_log_env(session, node, proxy)


@pytest.mark.asyncio
async def test_cache_hit_stats_counts_unreported_only_group(session: AsyncSession):
    node, proxy, status = await _make_log_env(session)
    app_id = f'app-stats-{uuid4().hex[:8]}'
    now = current_time_in_timezone()
    try:
        session.add(ProxyNodeStatusLog(
            node_id=node.id,
            proxy_id=proxy.id,
            status_id=status.id,
            ownerapp_id=app_id,
            action=RequestAction.embeddings,
            model_name='embed-model',
            start_at=now - timedelta(minutes=5),
            end_at=now,
            request_tokens=300,
            response_tokens=0,
            total_tokens=300,
            cached_tokens=None,
        ))
        # 失败请求与成功请求同样参与统计
        for cached in (None, 60):
            session.add(ProxyNodeStatusLog(
                node_id=node.id,
                proxy_id=proxy.id,
                status_id=status.id,
                ownerapp_id=app_id,
                action=RequestAction.completions,
                model_name='demo-model',
                start_at=now - timedelta(minutes=5),
                end_at=now,
                request_tokens=100,
                response_tokens=0,
                total_tokens=100,
                cached_tokens=cached,
                error=True,
            ))
        await session.commit()

        stats = await select_cache_hit_stats(
            session=session, group_by='app', ownerapp_ids=[app_id])
        assert len(stats) == 1
        assert stats[0]['request_count'] == 1
        assert stats[0]['request_tokens'] == 100
        assert stats[0]['cached_tokens'] == 60
        assert stats[0]['hit_rate'] == pytest.approx(0.6)
        assert stats[0]['unreported_count'] == 2
    finally:
        await _cleanup_log_env(session, node, proxy)


@pytest.mark.asyncio
async def test_cache_hit_stats_excludes_healthcheck(session: AsyncSession):
    node, proxy, status = await _make_log_env(session)
    now = current_time_in_timezone()
    try:
        session.add(ProxyNodeStatusLog(
            node_id=node.id,
            proxy_id=proxy.id,
            status_id=status.id,
            ownerapp_id='app-stats',
            action=RequestAction.completions,
            model_name='demo-model',
            start_at=now - timedelta(minutes=5),
            end_at=now,
            request_tokens=100,
            response_tokens=10,
            total_tokens=110,
            cached_tokens=50,
        ))
        session.add(ProxyNodeStatusLog(
            node_id=node.id,
            proxy_id=proxy.id,
            status_id=status.id,
            action=RequestAction.healthcheck,
            start_at=now - timedelta(minutes=5),
            end_at=now,
            request_tokens=0,
            response_tokens=0,
            total_tokens=0,
            cached_tokens=0,
        ))
        await session.commit()

        stats = await select_cache_hit_stats(
            session=session, group_by='node', node_ids=[node.id])

        assert len(stats) == 1
        assert stats[0]['request_count'] == 1
        assert stats[0]['request_tokens'] == 100
        assert stats[0]['cached_tokens'] == 50
        assert stats[0]['hit_rate'] == pytest.approx(0.5)
    finally:
        await _cleanup_log_env(session, node, proxy)


@pytest.mark.asyncio
async def test_cache_hit_stats_group_by_affinity_key(session: AsyncSession):
    node, proxy, status = await _make_log_env(session)
    app_id = f'app-stats-{uuid4().hex[:8]}'
    now = current_time_in_timezone()
    try:
        for key_hash, cached in (('a' * 16, 80), ('a' * 16, 20), ('b' * 16, 0)):
            session.add(ProxyNodeStatusLog(
                node_id=node.id,
                proxy_id=proxy.id,
                status_id=status.id,
                ownerapp_id=app_id,
                action=RequestAction.completions,
                model_name='demo-model',
                start_at=now - timedelta(minutes=5),
                end_at=now,
                request_tokens=100,
                response_tokens=10,
                total_tokens=110,
                cached_tokens=cached,
                affinity_key_hash=key_hash,
                affinity_result='enabled',
                prefix_fingerprint='f' * 32,
            ))
        await session.commit()

        stats = await select_cache_hit_stats(
            session=session, group_by='affinity_key', ownerapp_ids=[app_id])
        by_key = {item['group_key']: item for item in stats}
        assert by_key['a' * 16]['request_count'] == 2
        assert by_key['a' * 16]['hit_rate'] == pytest.approx(0.5)
        assert by_key['b' * 16]['hit_rate'] == 0.0

        node_stats = await select_cache_hit_stats(
            session=session, group_by='node', ownerapp_ids=[app_id])
        assert len(node_stats) == 1
        assert node_stats[0]['group_key'] == str(node.id)
        assert node_stats[0]['request_count'] == 3
    finally:
        await _cleanup_log_env(session, node, proxy)


@pytest.mark.asyncio
async def test_cache_hit_stats_invalid_group_by(session: AsyncSession):
    with pytest.raises(ValueError):
        await select_cache_hit_stats(session=session, group_by='model')


@pytest.mark.asyncio
async def test_log_crud_cached_tokens_none_and_zero(session: AsyncSession):
    node, proxy, status = await _make_log_env(session)
    now = current_time_in_timezone()
    try:
        entry = await create_proxy_node_status_log_entry(
            session=session,
            node_id=node.id,
            proxy_id=proxy.id,
            status_id=status.id,
            ownerapp_id=None,
            request_protocol=ProtocolType.openai,
            model_name='demo-model',
            action=RequestAction.completions,
            start_at=now,
            end_at=None,
            latency=0.0,
            request_tokens=10,
            response_tokens=0,
            prefix_fingerprint='f' * 32,
            affinity_key_hash='a' * 16,
            affinity_result='enabled',
        )
        assert entry.cached_tokens is None
        assert entry.prefix_fingerprint == 'f' * 32
        assert entry.affinity_key_hash == 'a' * 16
        assert entry.affinity_result == 'enabled'

        updated = await update_proxy_node_status_log_entry(
            session=session, log_id=entry.id, cached_tokens=0)
        assert updated is not None and updated.cached_tokens == 0

        updated = await update_proxy_node_status_log_entry(
            session=session, log_id=entry.id, cached_tokens=None)
        assert updated is not None and updated.cached_tokens == 0
        await session.commit()
    finally:
        await _cleanup_log_env(session, node, proxy)


# ---------------------------------------------------------------------------
# 每日缓存趋势（历史读日汇总表 + 当天查日志表）
# ---------------------------------------------------------------------------

def _day_start(offset: int = 0) -> datetime:
    now = current_time_in_timezone()
    return now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=offset)


@pytest.mark.asyncio
async def test_daily_cache_usage_totals_filter_by_apps(session: AsyncSession):
    node, proxy, status = await _make_log_env(session)
    app_a = f'app-trend-a-{uuid4().hex[:8]}'
    app_b = f'app-trend-b-{uuid4().hex[:8]}'
    now = current_time_in_timezone()
    try:
        for app_id, day_offset, request_tokens, cached_tokens in (
            (app_a, -3, 1000, 600),
            (app_b, -3, 1000, 900),
            (app_a, -2, 500, 250),
        ):
            session.add(AppDailyModelUsage(
                ownerapp_id=app_id,
                model_name='demo-model',
                day_start=_day_start(day_offset),
                call_count=1,
                request_tokens=request_tokens,
                total_tokens=request_tokens,
                cached_tokens=cached_tokens,
            ))
        session.add(ProxyNodeStatusLog(
            node_id=node.id,
            proxy_id=proxy.id,
            status_id=status.id,
            ownerapp_id=app_a,
            action=RequestAction.completions,
            model_name='demo-model',
            start_at=now,
            end_at=now,
            request_tokens=100,
            response_tokens=10,
            total_tokens=110,
            cached_tokens=50,
        ))
        await session.commit()

        history_rows = await select_app_daily_model_usage_totals_by_range(
            session=session, day_start=_day_start(-3), day_end=_day_start(0),
            ownerapp_ids=[app_a])
        assert {row.ownerapp_id for row in history_rows} == {app_a}
        assert sum(row.request_tokens for row in history_rows) == 1500
        assert sum(row.cached_tokens for row in history_rows) == 850
        assert len(history_rows) == 2

        realtime_rows = await select_realtime_model_usage_totals_by_day(
            session=session, day_start=_day_start(0), day_end=_day_start(1),
            ownerapp_ids=[app_a, app_b])
        assert [(row.ownerapp_id, row.request_tokens, row.cached_tokens)
                for row in realtime_rows] == [(app_a, 100, 50)]

        # 空集合表示无可见应用，不返回任何记录
        assert await select_app_daily_model_usage_totals_by_range(
            session=session, day_start=_day_start(-3), day_end=_day_start(0),
            ownerapp_ids=[]) == []
        assert await select_realtime_model_usage_totals_by_day(
            session=session, day_start=_day_start(0), day_end=_day_start(1),
            ownerapp_ids=[]) == []
    finally:
        await session.exec(
            delete(AppDailyModelUsage).where(AppDailyModelUsage.ownerapp_id.in_([app_a, app_b])))
        await _cleanup_log_env(session, node, proxy)


def test_aggregate_daily_cache_usage_merges_history_and_realtime():
    def row(app_id, period, request_tokens, cached_tokens, response_tokens=0):
        return MonthlyUsageTotalAggregate(
            ownerapp_id=app_id,
            month_start=period,
            call_count=1,
            request_tokens=request_tokens,
            response_tokens=response_tokens,
            total_tokens=request_tokens + response_tokens,
            cached_tokens=cached_tokens,
        )

    history = [
        row('a', datetime(2026, 12, 9, tzinfo=current_timezone()), 1000, 800, 100),
        row('b', datetime(2026, 12, 9, tzinfo=current_timezone()), 1000, 0),
        row('c', datetime(2026, 12, 7, tzinfo=current_timezone()), 50, 80),
    ]
    realtime = [row('a', date(2026, 12, 10), 100, 20, 10)]

    items = _aggregate_daily_cache_usage(history, realtime)

    assert [item['date'] for item in items] == ['2026-12-07', '2026-12-09', '2026-12-10']
    assert items[1] == {
        'date': '2026-12-09',
        'call_count': 2,
        'request_tokens': 2000,
        'cached_tokens': 800,
        'uncached_tokens': 1200,
        'response_tokens': 100,
        'total_tokens': 2100,
        'hit_rate': 0.4,
    }
    # 命中量超过输入量时，未缓存输入不出现负数
    assert items[0]['uncached_tokens'] == 0
    assert items[2]['hit_rate'] == pytest.approx(0.2)