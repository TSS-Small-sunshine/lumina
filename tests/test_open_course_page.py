"""``tools/learn_one._open_course_page`` 的回归测试：导航被页面自身跳转打断要重试。

真机 2026-12-16 01:00 复现：登录探针把页面带到学生首页后，首页 SPA 再跳一次，
正好和我们的 ``goto`` 撞上 → Playwright 抛
``Navigation ... is interrupted by another navigation``，旧实现直接退出码 1。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
if str(_REPO_ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "tools"))

import learn_one  # noqa: E402


class _FakePage:
    """只实现 goto / wait_for_load_state / url。"""

    INTERRUPTED = 'Navigation to "{url}" is interrupted by another navigation to '
    '  "https://onlineweb.zhihuishu.com/onlinestuh5"'

    def __init__(self, failures: int = 0, error: str | None = None) -> None:
        self.url = "https://onlineweb.zhihuishu.com/onlinestuh5"
        self.failures = failures
        self.error = error or self.INTERRUPTED
        self.goto_calls = 0
        self.load_state_calls = 0

    async def wait_for_load_state(self, state: str, timeout: int | None = None) -> None:
        self.load_state_calls += 1

    async def goto(self, url: str, wait_until: str | None = None, timeout: int | None = None) -> None:
        self.goto_calls += 1
        if self.goto_calls <= self.failures:
            raise RuntimeError("Page.goto: " + self.error.format(url=url))
        self.url = url


@pytest.mark.asyncio
async def test_open_course_page_retries_when_interrupted(monkeypatch: pytest.MonkeyPatch) -> None:
    """被自身跳转打断两次后第三次成功 → 返回 True，且确实重试了。"""
    monkeypatch.setattr(learn_one, "_PAGE_SETTLE_S", 0)
    monkeypatch.setattr(learn_one, "COURSE_NAV_RETRY_S", 0.0)
    page = _FakePage(failures=2)
    ok = await learn_one._open_course_page(page, "https://studywisdomh5.zhihuishu.com/study/index?x=1")
    assert ok is True
    assert page.goto_calls == 3
    assert page.url.startswith("https://studywisdomh5.zhihuishu.com/")


@pytest.mark.asyncio
async def test_open_course_page_other_error_fails_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    """非「被打断」的错误立即失败，不做无意义重试。"""
    monkeypatch.setattr(learn_one, "_PAGE_SETTLE_S", 0)
    monkeypatch.setattr(learn_one, "COURSE_NAV_RETRY_S", 0.0)
    page = _FakePage(failures=9, error="net::ERR_TIMED_OUT")
    ok = await learn_one._open_course_page(page, "https://studywisdomh5.zhihuishu.com/study/index?x=1")
    assert ok is False
    assert page.goto_calls == 1


@pytest.mark.asyncio
async def test_open_course_page_gives_up_after_attempt_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """一直被打断 → 用完尝试次数后返回 False（不会无限重试）。"""
    monkeypatch.setattr(learn_one, "_PAGE_SETTLE_S", 0)
    monkeypatch.setattr(learn_one, "COURSE_NAV_RETRY_S", 0.0)
    page = _FakePage(failures=99)
    ok = await learn_one._open_course_page(page, "https://studywisdomh5.zhihuishu.com/study/index?x=1")
    assert ok is False
    assert page.goto_calls == learn_one.COURSE_NAV_ATTEMPTS
