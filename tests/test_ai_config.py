"""AI 配置单测：默认值、落盘/读取、api_key 混淆与脱敏、字段归一化。

密钥相关的用例只关心「**文件里没有明文** + 读回来是原文 + 界面只露尾 4 位」这三件事，
不假装混淆等于加密（模块 docstring 已写明口径）。
"""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from core.ai.config import (
    DEFAULT_BASE_URL,
    DEFAULT_CHAT_MODEL,
    DEFAULT_EMBEDDING_MODEL,
    DEFAULT_MAX_CONTEXT_CHARS,
    DEFAULT_TIMEOUT_S,
    AiConfig,
    deobfuscate_api_key,
    load_ai_config,
    obfuscate_api_key,
    save_ai_config,
)

PLAIN_KEY = "sk-test-1234567890abcd"


def test_defaults_are_safe() -> None:
    """默认不启用、不填密钥、指向 OpenAI 兼容地址。"""
    config = AiConfig()
    assert config.enabled is False
    assert config.api_key == ""
    assert config.base_url == DEFAULT_BASE_URL
    assert config.chat_model == DEFAULT_CHAT_MODEL
    assert config.embedding_model == DEFAULT_EMBEDDING_MODEL
    assert config.timeout_s == DEFAULT_TIMEOUT_S
    assert config.max_context_chars == DEFAULT_MAX_CONTEXT_CHARS
    assert config.has_api_key is False
    assert config.is_ready is False
    assert config.masked() == ""


def test_masked_shows_only_tail() -> None:
    """脱敏：OpenAI 系露 ``sk-`` 前缀 + 尾 4 位；太短的密钥只显示四个星号。"""
    assert AiConfig(api_key=PLAIN_KEY).masked() == "sk-****abcd"
    assert AiConfig(api_key="sk-123").masked() == "****"
    assert AiConfig(api_key="plain-key-without-prefix").masked() == "****efix"


def test_obfuscate_roundtrip_and_empty() -> None:
    """混淆是双向的；空串不动。"""
    encoded = obfuscate_api_key(PLAIN_KEY)
    assert encoded.startswith("enc:")
    assert PLAIN_KEY not in encoded
    assert deobfuscate_api_key(encoded) == PLAIN_KEY
    assert obfuscate_api_key("") == ""
    assert deobfuscate_api_key("") == ""


def test_deobfuscate_accepts_plain_and_garbage() -> None:
    """手填明文原样接受；坏串返回空串（不抛错，等于没配）。"""
    assert deobfuscate_api_key("sk-handwritten") == "sk-handwritten"
    assert deobfuscate_api_key("enc:%%%") == ""


def test_save_and_load_roundtrip(tmp_path) -> None:
    """落盘不写明文，读回来还是原文；其它字段也一致。"""
    path = tmp_path / "ai.json"
    config = AiConfig(
        enabled=True,
        base_url="https://api.example.com/v1",
        api_key=PLAIN_KEY,
        chat_model="my-model",
        timeout_s=12.5,
        max_context_chars=1234,
    )
    assert save_ai_config(config, path) is True
    raw = path.read_text(encoding="utf-8")
    assert PLAIN_KEY not in raw
    assert "enc:" in raw
    payload = json.loads(raw)
    assert "不是加密" in payload["_note"]
    assert load_ai_config(path) == config


def test_load_missing_file_returns_defaults(tmp_path) -> None:
    """配置文件还不存在是常态（首启），不是错误。"""
    assert load_ai_config(tmp_path / "nope.json") == AiConfig()


def test_load_corrupt_json_falls_back(tmp_path) -> None:
    """手改坏的 JSON 不能把启动流程带崩。"""
    path = tmp_path / "ai.json"
    path.write_text("{这里不是合法 JSON", encoding="utf-8")
    assert load_ai_config(path) == AiConfig()


def test_load_handwritten_plaintext_key(tmp_path) -> None:
    """用户手填明文（不加 enc:）也要认。"""
    path = tmp_path / "ai.json"
    path.write_text(json.dumps({"enabled": True, "api_key": PLAIN_KEY}), encoding="utf-8")
    config = load_ai_config(path)
    assert config.enabled is True
    assert config.api_key == PLAIN_KEY


def test_base_url_is_trimmed_and_validated() -> None:
    """尾部斜杠去掉；不是 http(s) 就回默认（不拦启动）。"""
    assert AiConfig(base_url="https://api.example.com/v1/").base_url == "https://api.example.com/v1"
    assert AiConfig(base_url="不是地址").base_url == DEFAULT_BASE_URL
    assert AiConfig(base_url="").base_url == DEFAULT_BASE_URL


def test_numeric_fields_are_clamped() -> None:
    """超时与上下文上限夹到安全区间，非法值回默认。"""
    assert AiConfig(timeout_s=0).timeout_s == 1.0
    assert AiConfig(timeout_s=99999).timeout_s == 600.0
    assert AiConfig(timeout_s="abc").timeout_s == DEFAULT_TIMEOUT_S
    assert AiConfig(max_context_chars=10).max_context_chars == 200
    assert AiConfig(max_context_chars=10**9).max_context_chars == 20_000
    assert AiConfig(max_context_chars=True).max_context_chars == DEFAULT_MAX_CONTEXT_CHARS


def test_enabled_accepts_json_strings() -> None:
    """手改配置写成 ``"true"`` 也要当开启（不能把字符串直接 bool）。"""
    assert AiConfig(enabled="true").enabled is True
    assert AiConfig(enabled="on").enabled is True
    assert AiConfig(enabled="false").enabled is False
    assert AiConfig(enabled=0).enabled is False


def test_model_names_fall_back_to_defaults() -> None:
    """空模型名回默认，避免请求体里出现 ``model: ""``。"""
    assert AiConfig(chat_model="  ").chat_model == DEFAULT_CHAT_MODEL
    assert AiConfig(embedding_model="").embedding_model == DEFAULT_EMBEDDING_MODEL


def test_config_is_frozen() -> None:
    """配置是值对象：改字段要显式换新对象（避免 UI 线程与后台线程读到半更新状态）。"""
    config = AiConfig()
    with pytest.raises(ValidationError):
        config.enabled = True  # type: ignore[misc]


def test_is_ready_requires_enabled() -> None:
    """``is_ready`` 只看「开关 + 地址」，密钥可选（本地 Ollama 无密钥）。"""
    assert AiConfig(enabled=True).is_ready is True
    assert AiConfig(enabled=False).is_ready is False

