"""F3 会话鲁棒性回归（R-07）：open() 后置步骤失败必须清理半开状态并允许重试。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from core.session import BrowserSession, BrowserSessionError, SessionConfig
from tests.test_session_state import (
    FakeContext,
    _config,
    _install_fake_browser,
)


class ExplodingContext(FakeContext):
    """可编排「启动后的哪一步失败」的假上下文（继承既有 FakeContext 的计数器）。"""

    def __init__(self, fail: str = "new_page") -> None:
        super().__init__()
        self.fail = fail
        if fail == "new_page":
            self.pages = []  # 没有初始页 → open() 会调 context.new_page()

    def set_default_timeout(self, timeout: float) -> None:
        if self.fail == "timeout":
            raise ValueError("非法 timeout（模拟后置步骤抛非 PlaywrightError）")
        super().set_default_timeout(timeout)

    async def new_page(self) -> Any:
        if self.fail == "new_page":
            raise RuntimeError("页创建失败（模拟 target closed）")
        return await super().new_page()


@pytest.mark.parametrize("fail", ["new_page", "timeout"])
async def test_open_post_launch_failure_cleans_up_half_open_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail: str
) -> None:
    """R-07：launch 成功后 new_page / set_default_timeout 抛错 → 全部归零、playwright 停掉。"""
    context = ExplodingContext(fail)
    playwright = _install_fake_browser(monkeypatch, context)
    session = BrowserSession(_config(tmp_path))

    with pytest.raises(BrowserSessionError):
        await session.open()

    # 旧行为：is_open=True / _page=None / pw.stopped=False / 重试 open() 直接 return self
    assert session.is_open is False
    assert session._context is None
    assert session._page is None
    assert session._playwright is None
    assert context.closed is True
    assert playwright.stopped is True


async def test_open_can_retry_after_failed_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R-07：失败后重试 open() 必须真的重新启动，而不是拿半开状态直接返回。"""
    broken = ExplodingContext("new_page")
    _install_fake_browser(monkeypatch, broken)
    session = BrowserSession(_config(tmp_path))
    with pytest.raises(BrowserSessionError):
        await session.open()
    assert session.is_open is False

    good = FakeContext()
    playwright = _install_fake_browser(monkeypatch, good)
    try:
        await session.open()
        assert session.is_open is True
        assert session.page is good.page
        assert session.browser_version == good.browser.version
    finally:
        await session.close()
    assert playwright.stopped is True
    assert good.closed is True


async def test_open_survives_bad_cookie_value_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """R-07：add_cookies 抛 ValueError（坏 cookie 字段）也按未登录继续，不毁掉 open()。"""
    state = tmp_path / "userdata" / "browser-profile-storage.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(
        json.dumps({"cookies": [{"name": "sid", "value": "x", "domain": ".zhihuishu.com"}]}),
        encoding="utf-8",
    )

    class BadCookieContext(FakeContext):
        async def add_cookies(self, cookies: list[dict[str, Any]]) -> None:
            raise ValueError("bad cookie field")

    context = BadCookieContext()
    playwright = _install_fake_browser(monkeypatch, context)
    session = BrowserSession(_config(tmp_path))
    try:
        await session.open()
        assert session.is_open is True
        assert session.state_cookies_loaded == 0
    finally:
        await session.close()
    assert playwright.stopped is True


def test_session_config_defaults_for_test_are_isolated(tmp_path: Path) -> None:
    """冒烟：临时 profile 的 state 路径仍在 tmp 下（不触碰仓库 userdata）。"""
    config = _config(tmp_path)
    assert isinstance(config, SessionConfig)
    assert str(config.profile_dir).startswith(str(tmp_path))
