"""批次1：提示词前缀亲和路由的单元测试与集成测试。"""

import threading
import time
from types import SimpleNamespace

from openaiproxy.services.database.models.node.model import ProtocolType
from openaiproxy.services.nodeproxy.affinity import (
    compute_affinity_key,
    consistent_hash_select,
)
from openaiproxy.services.nodeproxy.constants import Strategy
from openaiproxy.services.nodeproxy.schemas import Status
from openaiproxy.services.nodeproxy.service import NodeProxyService

PREFIX_LENGTH = 256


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


def _key(body, session_id=None, prefix_length=PREFIX_LENGTH):
    return compute_affinity_key(body, session_id, prefix_length)


# ---------------------------------------------------------------------------
# 亲和键计算
# ---------------------------------------------------------------------------

def test_system_prompt_change_after_prefix_keeps_key():
    base = 's' * PREFIX_LENGTH
    key_a = _key(_chat_body(system_text=base + 'tail-a'))
    key_b = _key(_chat_body(system_text=base + 'tail-b'))
    assert key_a == key_b


def test_system_prompt_head_change_changes_key():
    key_a = _key(_chat_body(system_text='alpha prompt'))
    key_b = _key(_chat_body(system_text='beta prompt'))
    assert key_a != key_b


def test_user_message_change_keeps_key():
    key_a = _key(_chat_body(user_text='first question'))
    key_b = _key(_chat_body(user_text='second question'))
    assert key_a == key_b


def test_tools_order_change_changes_key():
    tool_a = {'type': 'function', 'function': {'name': 'a'}}
    tool_b = {'type': 'function', 'function': {'name': 'b'}}
    key_a = _key(_chat_body(tools=[tool_a, tool_b]))
    key_b = _key(_chat_body(tools=[tool_b, tool_a]))
    assert key_a != key_b


def test_tools_dict_key_order_keeps_key():
    key_a = _key(_chat_body(tools=[{'type': 'function', 'function': {'name': 'a', 'description': 'd'}}]))
    key_b = _key(_chat_body(tools=[{'function': {'description': 'd', 'name': 'a'}, 'type': 'function'}]))
    assert key_a == key_b


def test_missing_tools_key_decided_by_remaining_parts():
    body = _chat_body()
    assert _key(body) == _key(_chat_body(tools=None))
    assert _key(body, session_id='s1') != _key(body)


def test_different_session_ids_produce_different_keys():
    body = _chat_body()
    assert _key(body, session_id='s1') != _key(body, session_id='s2')


def test_session_only_or_system_only_produces_key():
    assert _key({'model': 'm'}, session_id='s1') is not None
    assert _key(_chat_body()) is not None


def test_no_session_header_key_has_no_session_part():
    body = _chat_body()
    assert _key(body) != _key(body, session_id='s1')
    assert _key(body) == _key(body, session_id=None)
    assert _key(body) == _key(body, session_id='')


def test_all_parts_missing_returns_none():
    assert _key({'model': 'm', 'messages': [{'role': 'user', 'content': 'hi'}]}) is None
    assert _key({}) is None
    assert _key(None) is None


def test_anthropic_top_level_system_used():
    body = {'model': 'm', 'system': 'anthropic system', 'messages': [{'role': 'user', 'content': 'hi'}]}
    assert _key(body) == _key({'model': 'm', 'system': 'anthropic system'})
    assert _key(body) != _key({'model': 'm', 'system': 'other system'})


def test_anthropic_system_content_blocks_used():
    body = {'model': 'm', 'system': [{'type': 'text', 'text': 'block system'}]}
    assert _key(body) == _key({'model': 'm', 'system': 'block system'})


def test_responses_instructions_used():
    body = {'model': 'm', 'instructions': 'responses instructions', 'input': 'hi'}
    assert _key(body) == _key({'model': 'm', 'instructions': 'responses instructions'})
    assert _key(body) != _key({'model': 'm', 'instructions': 'different'})


def test_completions_prompt_head_used():
    base = 'p' * PREFIX_LENGTH
    assert _key({'model': 'm', 'prompt': base + 'a'}) == _key({'model': 'm', 'prompt': base + 'b'})
    assert _key({'model': 'm', 'prompt': 'alpha'}) != _key({'model': 'm', 'prompt': 'beta'})


def test_developer_message_used_as_system():
    body = {'model': 'm', 'messages': [
        {'role': 'developer', 'content': 'dev instructions'},
        {'role': 'user', 'content': 'hi'},
    ]}
    assert _key(body) == _key({'model': 'm', 'messages': [{'role': 'system', 'content': 'dev instructions'}]})


# ---------------------------------------------------------------------------
# 一致性哈希选节点
# ---------------------------------------------------------------------------

def _build_service(nodes, *, enabled=True, threshold=8, strategy=Strategy.MIN_EXPECTED_LATENCY):
    service = object.__new__(NodeProxyService)
    service._lock = threading.RLock()
    service.nodes = nodes
    service.snode = dict(nodes)
    service.strategy = strategy
    service._quota_exhausted_models = {}
    service._quota_exhaustion_ttl = 300
    service._settings_service = SimpleNamespace(settings=SimpleNamespace(
        affinity_routing_enabled=enabled,
        affinity_prefix_length=PREFIX_LENGTH,
        affinity_queue_threshold=threshold,
    ))
    return service


def _node(models=('demo-model',), unfinished=0, protocol=ProtocolType.openai):
    return Status(
        models=list(models),
        types=['chat'],
        unfinished=unfinished,
        protocol_type=protocol,
    )


def _select(service, key):
    return service.get_node_url(
        'demo-model', 'chat',
        request_protocol=ProtocolType.openai,
        allow_cross_protocol=True,
        affinity_key=key,
    )


def test_same_key_same_node_while_nodes_unchanged():
    service = _build_service({
        'http://node-a': _node(),
        'http://node-b': _node(),
        'http://node-c': _node(),
    })
    key = _key(_chat_body(), session_id='session-1')
    selections = {_select(service, key) for _ in range(20)}
    assert len(selections) == 1


def test_node_offline_only_its_keys_move():
    urls = ['http://node-a', 'http://node-b', 'http://node-c']
    service = _build_service({url: _node() for url in urls})
    keys = [f'key-{i}' for i in range(60)]
    before = {key: _select(service, key) for key in keys}

    del service.nodes['http://node-b']
    after = {key: _select(service, key) for key in keys}

    for key in keys:
        if before[key] != 'http://node-b':
            assert after[key] == before[key]
        else:
            assert after[key] in {'http://node-a', 'http://node-c'}


def test_busy_affinity_node_falls_back_to_strategy():
    key = _key(_chat_body(), session_id='session-busy')
    busy_service = _build_service({
        'http://node-a': _node(),
        'http://node-b': _node(),
        'http://node-c': _node(),
    })
    affinity_url = _select(busy_service, key)
    busy_service.nodes[affinity_url].unfinished = 100
    selected = _select(busy_service, key)
    assert selected != affinity_url


def test_no_affinity_key_result_matches_previous_behavior():
    nodes = {
        'http://node-idle': _node(unfinished=0),
        'http://node-busy': _node(unfinished=50),
    }
    service = _build_service(nodes)
    assert _select(service, None) == 'http://node-idle'
    disabled = _build_service(dict(nodes), enabled=False)
    assert _select(disabled, 'any-key') == 'http://node-idle'


def test_affinity_node_without_model_support_reselects():
    service = _build_service({
        'http://node-a': _node(models=('other-model',)),
        'http://node-b': _node(),
    })
    for i in range(20):
        assert _select(service, f'key-{i}') == 'http://node-b'


def test_affinity_node_quota_exhausted_reselects():
    service = _build_service({
        'http://node-a': _node(),
        'http://node-b': _node(),
    })
    key = _key(_chat_body(), session_id='session-quota')
    affinity_url = _select(service, key)
    marker_key = service._build_quota_marker_key(
        model_name='demo-model', model_type='chat')
    service._quota_exhausted_models[affinity_url] = {
        marker_key: time.time() + 300}
    selected = _select(service, key)
    assert selected != affinity_url


def test_build_affinity_key_respects_switch_and_prefix_length():
    service = _build_service({})
    body = _chat_body(system_text='x' * PREFIX_LENGTH + 'tail')
    assert service.build_affinity_key(body, 's1') == _key(body, 's1')
    disabled = _build_service({}, enabled=False)
    assert disabled.build_affinity_key(body, 's1') is None


# ---------------------------------------------------------------------------
# 集成：同一会话多轮同节点，不同会话分散
# ---------------------------------------------------------------------------

def test_multi_turn_same_session_stays_on_one_node():
    service = _build_service({
        'http://node-a': _node(),
        'http://node-b': _node(),
        'http://node-c': _node(),
    })
    system_text = 'you are a helpful assistant'
    history = [{'role': 'system', 'content': system_text}]
    selections = set()
    for turn in range(6):
        history.append({'role': 'user', 'content': f'question {turn}'})
        history.append({'role': 'assistant', 'content': f'answer {turn}'})
        body = {'model': 'demo-model', 'messages': list(history)}
        key = service.build_affinity_key(body, 'session-multi-turn')
        selections.add(_select(service, key))
    assert len(selections) == 1


def test_same_system_different_sessions_spread_across_nodes():
    service = _build_service({
        'http://node-a': _node(),
        'http://node-b': _node(),
        'http://node-c': _node(),
    })
    selected = set()
    for i in range(30):
        key = service.build_affinity_key(_chat_body(), f'session-{i}')
        selected.add(_select(service, key))
    assert len(selected) > 1


def test_consistent_hash_select_empty_candidates():
    assert consistent_hash_select('key', []) is None