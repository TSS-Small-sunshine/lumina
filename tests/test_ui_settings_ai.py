"""设置页「AI 服务」分组（T32）离屏单测：落盘 ai.json / 脱敏 / 测试连接（假客户端）。

五条硬要求：

1. 开关 + 接口 + 密钥 + 模型 + 超时 + 上下文上限都在界面上；
2. 改动**即时写入** ``userdata/ai.json``（测试注入临时路径）；
3. 密钥只显示 ``masked()``，输入框留空表示不修改；
4. 「测试连接」成功 / 失败都有明确文案，失败要带错误分类；
5. AI 关闭时字段不可用（D07），开关本身永远可点。
"""

from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from app.pages.settings_page import SettingsPage
from core.ai import AiConfig, load_ai_config, save_ai_config
from core.ai.client import AiAuthError
from core.ai.config import DEFAULT_BASE_URL, DEFAULT_MAX_CONTEXT_CHARS, DEFAULT_TIMEOUT_S

#: 测试用明文密钥（只写进临时 ai.json，不联网）
PLAIN_KEY = "sk-abcdefghijklmnop"


class FakeClient:
    """假的 AiClient：「测试连接」只发一次最小请求，这里连请求都不发。"""

    def __init__(self, reply: str = "pong", error: Exception | None = None) -> None:
        self.reply = reply
        self.error = error
        self.chat_calls = 0
        self.closed = False

    async def chat(self, messages, *, model=None, temperature=0.0) -> str:
        """记录调用次数；配了 error 就抛（验证错误分类文案）。"""
        self.chat_calls += 1
        if self.error is not None:
            raise self.error
        return self.reply

    async def aclose(self) -> None:
        """页面用完会关客户端。"""
        self.closed = True


@pytest.fixture()
def ai_path(tmp_path: Path) -> Path:
    """临时 ai.json 路径（不存在 = 默认配置）。"""
    return tmp_path / "ai.json"


def _page(tmp_path: Path, ai_path: Path, factory=None) -> SettingsPage:
    """建设置页：运行配置与 AI 配置都进临时目录。"""
    return SettingsPage(
        config_path=tmp_path / "config.json",
        ai_config_path=ai_path,
        ai_client_factory=factory,
    )


def test_ai_group_has_all_fields(qapp: QApplication, tmp_path: Path, ai_path: Path) -> None:
    """控件齐全、默认关闭、字段不可用（D07）。"""
    page = _page(tmp_path, ai_path)
    assert page.ai_switch.isChecked() is False
    assert page.chat_base_input.text() == DEFAULT_BASE_URL
    assert page.chat_model_input.text()
    assert page.embedding_model_input.text()
    assert page.ai_timeout_spin.value() == int(DEFAULT_TIMEOUT_S)
    assert page.ai_context_spin.value() == DEFAULT_MAX_CONTEXT_CHARS
    assert page.ai_key_state.text() == "未配置"
    assert not page.chat_key_input.isEnabled()
    assert not page.ai_test_button.isEnabled()
    assert page.ai_config.enabled is False
    page.close()


def test_switch_on_persists_enabled(qapp: QApplication, tmp_path: Path, ai_path: Path) -> None:
    """打开开关立刻写 ai.json（不用再点保存）。"""
    page = _page(tmp_path, ai_path)
    page.ai_switch.setChecked(True)
    assert ai_path.exists()
    assert load_ai_config(ai_path).enabled is True
    assert page.chat_key_input.isEnabled()
    page.close()


def test_fields_persist_to_ai_json(qapp: QApplication, tmp_path: Path, ai_path: Path) -> None:
    """接口地址 / 模型 / 超时 / 上下文上限都落盘。"""
    page = _page(tmp_path, ai_path)
    page.ai_switch.setChecked(True)
    page.chat_base_input.setText("https://api.example.test/v1")
    page.chat_model_input.setText("my-model")
    page.embedding_model_input.setText("my-embed")
    page.ai_timeout_spin.setValue(12)
    page.ai_context_spin.setValue(800)
    page.save_ai_config()
    saved = load_ai_config(ai_path)
    assert saved.base_url == "https://api.example.test/v1"
    assert saved.chat_model == "my-model"
    assert saved.embedding_model == "my-embed"
    assert saved.timeout_s == 12
    assert saved.max_context_chars == 800
    page.close()


def test_api_key_is_saved_obfuscated_and_shown_masked(
    qapp: QApplication, tmp_path: Path, ai_path: Path
) -> None:
    """密钥落盘不是明文、界面只显示 masked()、输入框清空。"""
    page = _page(tmp_path, ai_path)
    page.ai_switch.setChecked(True)
    page.chat_key_input.setText(PLAIN_KEY)
    page.chat_key_input.editingFinished.emit()
    raw = ai_path.read_text(encoding="utf-8")
    assert PLAIN_KEY not in raw
    saved = load_ai_config(ai_path)
    assert saved.api_key == PLAIN_KEY
    assert page.chat_key_input.text() == ""
    assert page.ai_key_state.text() == AiConfig(api_key=PLAIN_KEY).masked()
    assert PLAIN_KEY not in page.ai_key_state.text()
    page.close()


def test_blank_key_keeps_saved_key(qapp: QApplication, tmp_path: Path, ai_path: Path) -> None:
    """密钥输入框留空 = 不修改（保存其它字段不会把密钥抹掉）。"""
    save_ai_config(AiConfig(api_key=PLAIN_KEY), ai_path)
    page = _page(tmp_path, ai_path)
    page.ai_switch.setChecked(True)
    page.chat_model_input.setText("another-model")
    page.save_ai_config()
    saved = load_ai_config(ai_path)
    assert saved.api_key == PLAIN_KEY
    assert saved.chat_model == "another-model"
    page.close()


def test_existing_key_is_shown_masked_on_load(
    qapp: QApplication, tmp_path: Path, ai_path: Path
) -> None:
    """已有密钥：载入即显示脱敏值，占位提示「留空表示不修改」。"""
    save_ai_config(AiConfig(enabled=True, api_key=PLAIN_KEY), ai_path)
    page = _page(tmp_path, ai_path)
    assert page.ai_switch.isChecked() is True
    assert page.ai_key_state.text() == AiConfig(api_key=PLAIN_KEY).masked()
    assert "留空表示不修改" in page.chat_key_input.placeholderText()
    page.close()


def test_test_connection_success(
    qapp: QApplication, qtbot, tmp_path: Path, ai_path: Path
) -> None:
    """「测试连接」成功：显示连接成功与返回字数。"""
    fake = FakeClient()
    page = _page(tmp_path, ai_path, lambda config: fake)
    page.ai_switch.setChecked(True)
    assert page.test_ai_connection() is True
    qtbot.waitUntil(lambda: "连接成功" in page.ai_test_result.text(), timeout=3000)
    assert fake.chat_calls == 1
    assert fake.closed is True
    page.close()


def test_test_connection_auth_error_shows_cause(
    qapp: QApplication, qtbot, tmp_path: Path, ai_path: Path
) -> None:
    """「测试连接」失败：错误分类 + 下一步建议（检查密钥）。"""
    fake = FakeClient(error=AiAuthError("401 未授权"))
    page = _page(tmp_path, ai_path, lambda config: fake)
    page.ai_switch.setChecked(True)
    page.test_ai_connection()
    qtbot.waitUntil(lambda: "连接失败" in page.ai_test_result.text(), timeout=3000)
    assert "检查密钥" in page.ai_test_result.text()
    page.close()


def test_save_emits_signal_for_library_page(
    qapp: QApplication, qtbot, tmp_path: Path, ai_path: Path
) -> None:
    """保存后发信号（主窗口据此让资料页重读配置）。"""
    page = _page(tmp_path, ai_path)
    with qtbot.waitSignal(page.ai_config_saved, timeout=2000):
        page.save_ai_config()
    page.close()

