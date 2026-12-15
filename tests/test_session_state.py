"""登录态持久化（storage_state）单测：用假 context 验证注入/导出，不碰真浏览器。

对应 _方案/spec/auth.md §8：智慧树关键 cookie 是 session cookie（没有 expires），
持久 profile 保不住，必须在 open() 时注入 storage_state、close()/登录成功后导出。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import pytest

import core.session as session_module
from core.auth import save_login_state
from core.session import (
    BrowserSession,
    SessionConfig,
    default_state_path,
)


def _cookie(name: str, *, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """一条 storage_state 格式的 cookie（expires=-1 就是 session cookie）。"""
    cookie: dict[str, Any] = {
        "name": name,
        "value": f"value-{name}",
        "domain": ".zhihuishu.com",
        "path": "/",
        "expires": -1,
        "httpOnly": True,
        "secure": True,
        "sameSite": "Lax",
    }
    if extra:
        cookie.update(extra)
    return cookie


class FakePage:
    """最小页面桩（open() 只需要一个能当主页面返回的对象）。"""

    url = "about:blank"


class FakeBrowser:
    version = "159.0.4402.55"


class FakeContext:
    """假浏览器上下文：记录 add_cookies / storage_state 调用，模拟落盘与抛错。"""

    def __init__(
        self,
        cookies: list[dict[str, Any]] | None = None,
        *,
        state_error: Exception | None = None,
    ) -> None:
        self.cookies = cookies if cookies is not None else [_cookie("session-id")]
        self.state_error = state_error
        self.add_cookies_calls: list[list[dict[str, Any]]] = []
        self.storage_state_calls: list[str | None] = []
        self.events: list[str] = []
        self.page = FakePage()
        self.pages = [self.page]
        self.browser = FakeBrowser()
        self.closed = False
        self.default_timeout: float | None = None
        self.navigation_timeout: float | None = None

    def set_default_timeout(self, timeout: float) -> None:
        self.default_timeout = timeout

    def set_default_navigation_timeout(self, timeout: float) -> None:
        self.navigation_timeout = timeout

    async def new_page(self) -> FakePage:
        return self.page

    async def add_cookies(self, cookies: list[dict[str, Any]]) -> None:
        self.add_cookies_calls.append([dict(cookie) for cookie in cookies])

    async def storage_state(
        self, *, path: str | None = None, indexed_db: bool = False
    ) -> dict[str, Any]:
        self.events.append("storage_state")
        self.storage_state_calls.append(path)
        if self.state_error is not None:
            raise self.state_error
        payload = {"cookies": self.cookies, "origins": []}
        if path is not None:
            Path(path).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return payload

    async def close(self) -> None:
        self.events.append("close")
        self.closed = True


class FakeChromium:
    def __init__(self, context: FakeContext) -> None:
        self._context = context
        self.launches: list[dict[str, Any]] = []

    async def launch_persistent_context(self, **kwargs: Any) -> FakeContext:
        self.launches.append(kwargs)
        return self._context


class FakePlaywright:
    def __init__(self, context: FakeContext) -> None:
        self.chromium = FakeChromium(context)
        self.stopped = False

    async def stop(self) -> None:
        self.stopped = True


class FakePlaywrightManager:
    def __init__(self, playwright: FakePlaywright) -> None:
        self._playwright = playwright

    async def start(self) -> FakePlaywright:
        return self._playwright


def _install_fake_browser(
    monkeypatch: pytest.MonkeyPatch, context: FakeContext
) -> FakePlaywright:
    """把 core.session.async_playwright 换成假实现（open() 不碰真浏览器）。"""
    playwright = FakePlaywright(context)
    monkeypatch.setattr(
        session_module, "async_playwright", lambda: FakePlaywrightManager(playwright)
    )
    return playwright


def _config(tmp_path: Path, state_path: Path | None = None) -> SessionConfig:
    """临时 profile 的会话配置（state 路径不传就按 profile 目录推导）。"""
    profile_dir = tmp_path / "userdata" / "browser-profile"
    return SessionConfig(profile_dir=profile_dir, headless=True, state_path=state_path)


def _state_file(tmp_path: Path, cookies: list[dict[str, Any]]) -> Path:
    """写一份 state 文件并返回路径（父目录 = 推导出来的 userdata）。"""
    path = tmp_path / "userdata" / "browser-profile-storage.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"cookies": cookies, "origins": []}, ensure_ascii=False), encoding="utf-8"
    )
    return path


async def test_open_injects_state_cookies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """有 state 文件 → open() 在取页面之前把 cookies 注入上下文（N 条）。"""
    state_path = _state_file(
        tmp_path,
        [
            _cookie("session-id"),
            _cookie("SERVERID", extra={"partitionKey": {"topLevelSite": "x"}}),
            _cookie("route"),
        ],
    )
    context = FakeContext()
    _install_fake_browser(monkeypatch, context)
    session = BrowserSession(_config(tmp_path))
    try:
        await session.open()
        assert session.state_cookies_loaded == 3
        assert len(context.add_cookies_calls) == 1
        injected = context.add_cookies_calls[0]
        assert [cookie["name"] for cookie in injected] == ["session-id", "SERVERID", "route"]
        # 未知/新版字段被收窄，避免「一条不合法整批注入失败」
        assert all("partitionKey" not in cookie for cookie in injected)
        assert injected[0]["expires"] == -1
        assert injected[0]["sameSite"] == "Lax"
        assert session.page is context.page
        assert context.default_timeout == session.config.timeout_ms
        assert state_path.exists()
    finally:
        await session.close()


@pytest.mark.parametrize(
    "payload",
    [
        "{ 这不是 JSON",
        json.dumps({"origins": []}),
        json.dumps({"cookies": "not-a-list"}),
    ],
)
async def test_open_with_corrupt_state_warns_and_continues(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    payload: str,
) -> None:
    """state 文件损坏 → 只警告，不中断启动（按未登录继续）。"""
    state_path = tmp_path / "userdata" / "browser-profile-storage.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(payload, encoding="utf-8")
    context = FakeContext()
    _install_fake_browser(monkeypatch, context)
    session = BrowserSession(_config(tmp_path))
    try:
        with caplog.at_level(logging.WARNING, logger="core.session"):
            await session.open()
        assert session.state_cookies_loaded == 0
        assert context.add_cookies_calls == []
        assert session.page is context.page
        assert any("登录态文件" in record.getMessage() for record in caplog.records)
    finally:
        await session.close()


async def test_open_without_state_injects_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """没有 state 文件（首次运行）→ 注入 0 条，仍能正常启动。"""
    context = FakeContext()
    _install_fake_browser(monkeypatch, context)
    session = BrowserSession(_config(tmp_path))
    try:
        await session.open()
        assert session.state_cookies_loaded == 0
        assert context.add_cookies_calls == []
        assert session.page is context.page
    finally:
        await session.close()


async def test_close_saves_state_before_closing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """close() 先导出 storage_state 再关上下文，且原子写不残留 .tmp。"""
    config = _config(tmp_path)
    context = FakeContext(cookies=[_cookie("session-id"), _cookie("SERVERID")])
    _install_fake_browser(monkeypatch, context)
    session = BrowserSession(config)
    await session.open()
    await session.close()
    assert context.events == ["storage_state", "close"]  # 先保存，后关闭
    assert context.closed is True
    assert context.storage_state_calls and context.storage_state_calls[0] is not None
    assert config.state_path is not None
    payload = json.loads(config.state_path.read_text(encoding="utf-8"))
    assert [cookie["name"] for cookie in payload["cookies"]] == ["session-id", "SERVERID"]
    assert not Path(f"{config.state_path}.tmp").exists()
    # 幂等：第二次 close 不再保存、不再关闭
    await session.close()
    assert context.events == ["storage_state", "close"]


async def test_save_state_failure_only_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """导出抛异常 → save_state() 返回 0 不向上抛；close() 也照常关掉。"""
    config = _config(tmp_path)
    context = FakeContext(state_error=RuntimeError("disk full"))
    _install_fake_browser(monkeypatch, context)
    session = BrowserSession(config)
    await session.open()
    with caplog.at_level(logging.WARNING, logger="core.session"):
        count = await session.save_state()
    assert count == 0
    assert config.state_path is not None
    assert not config.state_path.exists()
    assert not Path(f"{config.state_path}.tmp").exists()
    assert any("保存登录态失败" in record.getMessage() for record in caplog.records)
    with caplog.at_level(logging.WARNING, logger="core.session"):
        await session.close()  # 不抛
    assert context.closed is True


def test_default_state_path_follows_profile_dir() -> None:
    """默认 state 路径 = userdata/<profile 目录名>-storage.json；显式给就尊重。"""
    profile_dir = Path("userdata") / "browser-profile-borrowed"
    expected = Path("userdata") / "browser-profile-borrowed-storage.json"
    assert default_state_path(profile_dir) == expected
    assert SessionConfig(profile_dir=profile_dir).state_path == expected
    explicit = Path("D:/tmp/custom-storage.json")
    assert SessionConfig(profile_dir=profile_dir, state_path=explicit).state_path == explicit
    default_config = SessionConfig()
    assert default_config.state_path == default_state_path(default_config.profile_dir)
    # 默认 profile 就在仓库 userdata/ 下（便携模式，D18）
    assert default_config.state_path is not None
    assert default_config.state_path.parent.name == "userdata"
    assert default_config.state_path.name.endswith("-storage.json")


async def test_save_login_state_delegates_and_swallows() -> None:
    """core.auth.save_login_state 幂等调用 save_state()，异常只警告不抛。"""

    class StubSession:
        def __init__(self, result: object) -> None:
            self.result = result
            self.calls = 0

        async def save_state(self) -> int:
            self.calls += 1
            if isinstance(self.result, Exception):
                raise self.result
            assert isinstance(self.result, int)
            return self.result

    ok = StubSession(7)
    assert await save_login_state(ok) == 7
    assert ok.calls == 1
    broken = StubSession(RuntimeError("boom"))
    assert await save_login_state(broken) == 0
    assert await save_login_state(object()) == 0  # 桩会话没有 save_state
