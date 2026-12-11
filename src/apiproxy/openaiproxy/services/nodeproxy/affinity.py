"""提示词前缀亲和路由：亲和键计算与一致性哈希选节点。

亲和键 = 系统提示词前 N 个字 + 工具定义前 N 个字 + 会话标识，
只在内存中计算，不落库；同一请求体必须每次算出同一个亲和键。
"""

import bisect
import hashlib
from enum import Enum
from typing import Any, Optional

import orjson

_PART_SEPARATOR = '\x1f'
_RING_REPLICAS = 64


class AffinityResult(str, Enum):
    """亲和选点结果，全链路统一取值，写入请求日志 affinity_result 列。"""

    ENABLED = 'enabled'
    """按亲和键命中节点且未过载，直接使用亲和节点"""
    DISABLED = 'disabled'
    """有亲和键但亲和路由开关关闭"""
    NO_AFFINITY_KEY = 'no_affinity_key'
    """无亲和键（开关关闭或无系统/工具前缀且会话标识缺失）"""
    NO_CANDIDATE = 'no_candidate'
    """亲和开启但同协议与跨协议候选节点集均为空"""
    QUEUE_FALLBACK = 'queue_fallback'
    """亲和节点在途请求数超过阈值，放弃亲和走原选点策略"""

    @property
    def label(self) -> str:
        """界面展示用的中文名称。"""
        return _AFFINITY_RESULT_LABELS[self.value]

    @classmethod
    def label_of(cls, value: Optional[str]) -> Optional[str]:
        """按取值取中文名称，空值或未知取值返回 None。"""
        if value is None:
            return None
        try:
            return cls(value).label
        except ValueError:
            return None


_AFFINITY_RESULT_LABELS = {
    AffinityResult.ENABLED.value: '命中亲和节点',
    AffinityResult.DISABLED.value: '亲和路由未开启',
    AffinityResult.NO_AFFINITY_KEY.value: '无亲和键',
    AffinityResult.NO_CANDIDATE.value: '无候选节点',
    AffinityResult.QUEUE_FALLBACK.value: '亲和节点过载回退',
}


def _content_text(content: Any) -> str:
    """把字符串或内容块列表中的文本拼接出来，其余形态视为无文本。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                text = block.get('text')
                if isinstance(text, str):
                    parts.append(text)
        return ''.join(parts)
    return ''


def _system_prefix(request_body: dict) -> str:
    """按请求格式提取系统提示词文本。

    Anthropic 取顶层 system；Responses 取 instructions；
    OpenAI 对话取第一条 system/developer 消息；文本补全取 prompt 开头。
    """
    system = request_body.get('system')
    if system is not None:
        return _content_text(system)

    instructions = request_body.get('instructions')
    if isinstance(instructions, str) and instructions:
        return instructions

    messages = request_body.get('messages')
    if isinstance(messages, str):
        return messages
    if isinstance(messages, list):
        for message in messages:
            if isinstance(message, dict) and message.get('role') in ('system', 'developer'):
                return _content_text(message.get('content'))
        return ''

    prompt = request_body.get('prompt')
    if isinstance(prompt, str):
        return prompt
    if isinstance(prompt, list) and prompt:
        return orjson.dumps(prompt).decode('utf-8', errors='ignore')
    return ''


def compute_affinity_key(
    request_body: Optional[dict],
    session_id: Optional[str],
    prefix_length: int,
) -> Optional[str]:
    """从客户端原始请求体和会话标识计算亲和键，三部分都缺失时返回 None。"""
    if not isinstance(request_body, dict):
        request_body = {}

    parts = []
    system_text = _system_prefix(request_body)[:prefix_length]
    if system_text:
        parts.append(system_text)

    tools = request_body.get('tools')
    if tools:
        # 键排序保证同一工具集合的序列化结果稳定
        tools_text = orjson.dumps(
            tools, option=orjson.OPT_SORT_KEYS).decode('utf-8', errors='ignore')[:prefix_length]
        if tools_text:
            parts.append(tools_text)

    if session_id:
        parts.append(str(session_id))

    if not parts:
        return None
    return _PART_SEPARATOR.join(parts)


def _hash_int(value: str) -> int:
    return int.from_bytes(hashlib.md5(value.encode('utf-8')).digest()[:8], 'big')


def affinity_key_hash(affinity_key: Optional[str]) -> Optional[str]:
    """亲和键的短哈希，用于请求日志，不记录亲和键原文。"""
    if not affinity_key:
        return None
    return hashlib.sha256(affinity_key.encode('utf-8')).hexdigest()[:16]


def compute_prefix_fingerprint(request_body: Optional[dict]) -> Optional[str]:
    """前缀指纹：系统提示词、工具定义、除最后一条以外的消息的哈希。

    仅最后一条消息变化时指纹不变；用于区分"没有路由回原节点"和
    "前缀本身变了"两种未命中。三部分都没有时返回 None。
    """
    if not isinstance(request_body, dict):
        return None

    system: Any = request_body.get('system')
    if system is None:
        instructions = request_body.get('instructions')
        if isinstance(instructions, str) and instructions:
            system = instructions
    if system is None:
        messages = request_body.get('messages')
        if isinstance(messages, list):
            for message in messages:
                if isinstance(message, dict) and message.get('role') in ('system', 'developer'):
                    system = message.get('content')
                    break

    messages = request_body.get('messages')
    if isinstance(messages, list):
        history: Any = messages[:-1]
    else:
        input_value = request_body.get('input')
        history = input_value[:-1] if isinstance(input_value, list) else []

    tools = request_body.get('tools')
    if system is None and not tools and not history:
        return None

    serialized = orjson.dumps(
        {'system': system, 'tools': tools, 'history': history},
        option=orjson.OPT_SORT_KEYS,
        default=str,
    )
    return hashlib.sha256(serialized).hexdigest()[:32]


def consistent_hash_select(affinity_key: str, node_urls: list[str]) -> Optional[str]:
    """在候选节点中按一致性哈希选出亲和键对应的节点。

    环只由候选节点集合决定，不依赖进程状态；节点集合不变时同一亲和键
    始终选到同一节点，节点下线只影响原本落在该节点上的亲和键。
    """
    if not node_urls:
        return None
    ring: list[tuple[int, str]] = []
    for url in sorted(set(node_urls)):
        for replica in range(_RING_REPLICAS):
            ring.append((_hash_int(f'{url}#{replica}'), url))
    ring.sort()
    hashes = [point for point, _ in ring]
    index = bisect.bisect_right(hashes, _hash_int(affinity_key)) % len(ring)
    return ring[index][1]