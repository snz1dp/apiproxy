"""tiktoken 词表内置（离线估算）测试。

验证核心逻辑：
1. 导入 openaiproxy 后 TIKTOKEN_CACHE_DIR 强制指向包内 tiktoken 目录
2. 6 个按官方 blob URL 哈希命名的词表文件随包存在
3. 屏蔽网络后全部编码仍可加载并 encode（证明零外网依赖）
"""
from __future__ import annotations

import importlib
import os
import socket
from pathlib import Path

import pytest

EXPECTED_BLOBS = {
    "9b5ad71b2ce5302211f9c61530b329a4922fc6a4",  # cl100k_base
    "fb374d419588a4632f3f557e76b4b70aebbca790",  # o200k_base
    "ec7223a39ce59f226a68acc30dc1af2788490e15",  # p50k_base
    "0ea1e91bbb3a60f729a8dc8f777fd2fc07cd8df4",  # r50k_base
    "6d1cbeee0f20b3d9449abfede4726ed8212e3aee",  # gpt2 vocab.bpe
    "6c7ea1a7e38e3a7f062df639a5b80947f075ffe6",  # gpt2 encoder.json
}

ENCODING_NAMES = ("cl100k_base", "o200k_base", "p50k_base", "r50k_base", "gpt2")


def _bundle_dir() -> Path:
    import openaiproxy

    return Path(openaiproxy.__file__).resolve().parent / "tiktoken"


def test_cache_dir_forced_to_bundle(monkeypatch: pytest.MonkeyPatch) -> None:
    """导入期强制设置缓存目录，外部环境变量会被覆盖。"""
    import openaiproxy

    monkeypatch.setenv("TIKTOKEN_CACHE_DIR", os.path.join(os.sep, "tmp", "should-be-overridden"))
    importlib.reload(openaiproxy)
    assert os.environ["TIKTOKEN_CACHE_DIR"] == str(_bundle_dir())
    assert _bundle_dir().is_dir()


def test_bundle_files_present() -> None:
    """6 个词表文件随包存在。"""
    files = {p.name for p in _bundle_dir().iterdir() if p.is_file()}
    assert EXPECTED_BLOBS <= files


def test_all_encodings_load_without_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """禁用 socket 出网后，全部编码仍可加载并 encode。"""

    def _blocked(*args, **kwargs):
        raise RuntimeError("测试禁止网络访问")

    monkeypatch.setattr(socket.socket, "connect", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)

    import tiktoken

    for name in ENCODING_NAMES:
        encoder = tiktoken.get_encoding(name)
        assert encoder.encode("hello world")
    assert tiktoken.encoding_for_model("gpt-4o").encode("你好")
