"""Anthropic显式缓存断点注入函数的单元测试。"""

from __future__ import annotations

import copy

from openaiproxy.api.v1.protocol_adapters import inject_anthropic_cache_breakpoints


def _full_body() -> dict:
    return {
        'model': 'claude-sonnet-4-5',
        'max_tokens': 128,
        'system': [
            {'type': 'text', 'text': 'part one'},
            {'type': 'text', 'text': 'part two'},
        ],
        'tools': [
            {'name': 'tool_a', 'input_schema': {'type': 'object'}},
            {'name': 'tool_b', 'input_schema': {'type': 'object'}},
        ],
        'messages': [
            {'role': 'user', 'content': [{'type': 'text', 'text': 'earlier'}]},
            {'role': 'user', 'content': [
                {'type': 'text', 'text': 'hello'},
                {'type': 'text', 'text': 'world'},
            ]},
        ],
    }


def _count_breakpoints(body: dict) -> int:
    def walk(value):
        if isinstance(value, dict):
            return int('cache_control' in value) + sum(walk(v) for v in value.values())
        if isinstance(value, list):
            return sum(walk(item) for item in value)
        return 0
    return walk(body)


def test_injects_three_breakpoints_at_expected_positions():
    result = inject_anthropic_cache_breakpoints(_full_body())
    assert _count_breakpoints(result) == 3
    assert result['tools'][-1]['cache_control'] == {'type': 'ephemeral'}
    assert 'cache_control' not in result['tools'][0]
    assert result['system'][-1]['cache_control'] == {'type': 'ephemeral'}
    assert 'cache_control' not in result['system'][0]
    last_content = result['messages'][-1]['content']
    assert last_content[-1]['cache_control'] == {'type': 'ephemeral'}
    assert 'cache_control' not in last_content[0]
    assert 'cache_control' not in result['messages'][0]['content'][0]


def test_does_not_mutate_original_body():
    body = _full_body()
    snapshot = copy.deepcopy(body)
    result = inject_anthropic_cache_breakpoints(body)
    assert body == snapshot
    assert result is not body


def test_string_system_and_content_become_text_blocks():
    body = {
        'model': 'claude-sonnet-4-5',
        'system': 'follow instructions',
        'messages': [{'role': 'user', 'content': 'hello'}],
    }
    result = inject_anthropic_cache_breakpoints(body)
    assert result['system'] == [{
        'type': 'text',
        'text': 'follow instructions',
        'cache_control': {'type': 'ephemeral'},
    }]
    assert result['messages'][-1]['content'] == [{
        'type': 'text',
        'text': 'hello',
        'cache_control': {'type': 'ephemeral'},
    }]
    assert _count_breakpoints(result) == 2


def test_missing_tools_and_system_only_marks_message():
    body = {'messages': [{'role': 'user', 'content': 'hello'}]}
    result = inject_anthropic_cache_breakpoints(body)
    assert _count_breakpoints(result) == 1
    assert 'tools' not in result
    assert 'system' not in result


def test_empty_body_unchanged():
    body = {'model': 'claude-sonnet-4-5', 'system': '', 'tools': [], 'messages': []}
    result = inject_anthropic_cache_breakpoints(body)
    assert result == body
    assert _count_breakpoints(result) == 0


def test_client_cache_control_anywhere_returns_same_object():
    body = _full_body()
    body['messages'][0]['content'][0]['cache_control'] = {'type': 'ephemeral'}
    result = inject_anthropic_cache_breakpoints(body)
    assert result is body


def test_client_cache_control_in_tools_returns_same_object():
    body = _full_body()
    body['tools'][0]['cache_control'] = {'type': 'ephemeral', 'ttl': '1h'}
    result = inject_anthropic_cache_breakpoints(body)
    assert result is body


def test_empty_string_content_skips_message_breakpoint():
    body = {
        'system': 'instructions',
        'messages': [{'role': 'user', 'content': ''}],
    }
    result = inject_anthropic_cache_breakpoints(body)
    assert result['messages'][-1]['content'] == ''
    assert _count_breakpoints(result) == 1


def test_non_dict_tail_block_skipped():
    body = {'messages': [{'role': 'user', 'content': ['raw', 'text']}]}
    result = inject_anthropic_cache_breakpoints(body)
    assert result == body


def test_non_dict_input_returned_as_is():
    assert inject_anthropic_cache_breakpoints(None) is None