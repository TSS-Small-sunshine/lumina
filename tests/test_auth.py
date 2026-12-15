"""登录态探针单测：用假 Page 验证三种判定与有限等待超时（不碰浏览器、不联网）。"""

from __future__ import annotations

import pytest

from core.auth import (
    DEFAULT_LOGIN_TIMEOUT_S,
    LOGIN_HOSTS,
    STUDENT_HOME_URL,
    LoginProbe,
    LoginState,
    LoginTimeoutError,
    classify_login,
    host_of,
    is_login_url,
    is_platform_url,
    probe_login,
    wait_for_login,
)

STUDENT_HOME = "https://onlineweb.zhihuishu.com/onlinestuh5"
LOGIN_PAGE = (
    "https://passport.zhihuishu.com/login?service=https%3A%2F%2Fonlineweb.zhihuishu.com%2Fonlinestuh5"
)


class FakePage:
    """最小 Page 桩：只实现 url / goto（探针只依赖这两个能力）。"""

    def __init__(
        self,
        url: str = "about:blank",
        *,
        after_goto: str | None = None,
        goto_error: Exception | None = None,
    ) -> None:
        self.url = url
        self.after_goto = after_goto
        self.goto_error = goto_error
        self.goto_calls: list[tuple[str, dict]] = []

    async def goto(self, url: str, **kwargs: object) -> None:
        self.goto_calls.append((url, dict(kwargs)))
        if self.goto_error is not None:
            raise self.goto_error
        if self.after_goto is not None:
            self.url = self.after_goto


class ChangingPage:
    """url 每次访问都取序列里的下一个（模拟「用户登录后页面跳走」）。"""

    def __init__(self, urls: list[str]) -> None:
        self._urls = list(urls)
        self._index = 0
        self.reads = 0

    @property
    def url(self) -> str:
        self.reads += 1
        index = min(self._index, len(self._urls) - 1)
        self._index += 1
        return self._urls[index]


class BrokenPage:
    """读 url 就抛异常的页面（模拟页面已关闭）。"""

    @property
    def url(self) -> str:
        raise RuntimeError("target closed")


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (STUDENT_HOME, LoginState.LOGGED_IN),
        (LOGIN_PAGE, LoginState.LOGIN_REQUIRED),
        ("https://login.zhihuishu.com/login", LoginState.LOGIN_REQUIRED),
        ("https://example.com/blocked", LoginState.UNKNOWN),
        ("", LoginState.UNKNOWN),
        ("about:blank", LoginState.UNKNOWN),
        ("https://onlineweb.zhihuishu.com/?redirect=login", LoginState.LOGGED_IN),
    ],
)
def test_classify_login_by_hostname(url: str, expected: LoginState) -> None:
    """判据只看 hostname：URL 里出现 login 子串不影响判定（修上游 A4）。"""
    state, evidence = classify_login(url)
    assert state is expected
    assert evidence


def test_host_helpers() -> None:
    """host 解析与登录域/业务域判定。"""
    assert host_of(STUDENT_HOME) == "onlineweb.zhihuishu.com"
    assert host_of("HTTPS://Passport.ZhiHuiShu.com:443/login") == "passport.zhihuishu.com"
    assert host_of("") is None
    assert host_of("not a url") is None
    assert is_login_url(LOGIN_PAGE)
    assert not is_login_url(STUDENT_HOME)
    assert is_platform_url(STUDENT_HOME)
    assert is_platform_url("https://zhihuishu.com/")
    assert not is_platform_url("https://example.com/")
    assert "passport.zhihuishu.com" in LOGIN_HOSTS


def test_student_home_url_is_student_portal() -> None:
    """探针入口与 spec/auth.md §1 一致（学生端首页）。"""
    assert STUDENT_HOME_URL == "https://onlineweb.zhihuishu.com/onlinestuh5"


async def test_probe_login_logged_in() -> None:
    """学生端首页判定为已登录，且探针带着 URL 与判定依据。"""
    page = FakePage(after_goto=STUDENT_HOME)
    probe = await probe_login(page, settle_s=0)
    assert isinstance(probe, LoginProbe)
    assert probe.state is LoginState.LOGGED_IN
    assert probe.is_logged_in
    assert not probe.needs_login
    assert probe.url == STUDENT_HOME
    assert "业务域" in probe.evidence
    assert probe.elapsed_s >= 0
    assert page.goto_calls[0][0] == STUDENT_HOME_URL
    assert page.goto_calls[0][1]["wait_until"] == "domcontentloaded"
    assert page.goto_calls[0][1]["timeout"] > 0


async def test_probe_login_redirected_to_passport() -> None:
    """被 302 到 passport 登录域 → login_required。"""
    page = FakePage(after_goto=LOGIN_PAGE)
    probe = await probe_login(page, settle_s=0)
    assert probe.state is LoginState.LOGIN_REQUIRED
    assert probe.needs_login
    assert not probe.is_logged_in
    assert "passport.zhihuishu.com" in probe.evidence
    assert probe.url == LOGIN_PAGE


async def test_probe_login_unknown_domain() -> None:
    """跑到非智慧树域名 → unknown（不冒充已登录，也不判凭证失效）。"""
    page = FakePage(after_goto="https://example.com/blocked")
    probe = await probe_login(page, settle_s=0)
    assert probe.state is LoginState.UNKNOWN
    assert not probe.is_logged_in
    assert not probe.needs_login
    assert "不在智慧树体系" in probe.evidence


async def test_probe_login_goto_error_returns_unknown() -> None:
    """导航超时/失败不抛异常（上游 A1 的教训），按现状给 unknown。"""
    page = FakePage(goto_error=TimeoutError("domcontentloaded timeout"))
    probe = await probe_login(page, settle_s=0, timeout_ms=1234)
    assert probe.state is LoginState.UNKNOWN
    assert "TimeoutError" in probe.evidence
    assert page.goto_calls[0][1]["timeout"] == 1234


async def test_probe_login_goto_error_keeps_login_domain_verdict() -> None:
    """导航失败但 URL 已落在登录域：仍判 login_required（登录页 302 很常见）。"""
    page = FakePage(url=LOGIN_PAGE, goto_error=TimeoutError("slow"))
    probe = await probe_login(page, settle_s=0)
    assert probe.state is LoginState.LOGIN_REQUIRED
    assert "失败" not in probe.evidence


async def test_probe_login_rejects_bad_arguments() -> None:
    """参数非法立刻报错（不静默用默认值）。"""
    page = FakePage(after_goto=STUDENT_HOME)
    with pytest.raises(ValueError):
        await probe_login(page, timeout_ms=0)
    with pytest.raises(ValueError):
        await probe_login(page, settle_s=-1)


async def test_wait_for_login_returns_after_leaving_login_domain() -> None:
    """轮询到离开登录域即返回，不无限等。"""
    page = ChangingPage([LOGIN_PAGE, LOGIN_PAGE, STUDENT_HOME])
    probe = await wait_for_login(page, timeout_s=2.0, poll_s=0.001)
    assert probe.state is LoginState.LOGGED_IN
    assert "已离开登录域" in probe.evidence
    assert page.reads >= 3


async def test_wait_for_login_timeout_raises_clear_error() -> None:
    """超时抛 LoginTimeoutError（TimeoutError 子类），消息里带超时与最后 URL。"""
    page = ChangingPage([LOGIN_PAGE])
    with pytest.raises(LoginTimeoutError) as err_info:
        await wait_for_login(page, timeout_s=0.05, poll_s=0.005)
    err = err_info.value
    assert isinstance(err, TimeoutError)
    assert err.timeout_s == pytest.approx(0.05)
    assert err.last_url == LOGIN_PAGE
    assert "等待人工登录超时" in str(err)
    assert "passport.zhihuishu.com" in str(err)


async def test_wait_for_login_ticks_and_validates_arguments() -> None:
    """on_tick 会收到 (已等待秒数, URL)；参数非法直接 ValueError。"""
    ticks: list[tuple[float, str]] = []
    page = ChangingPage([LOGIN_PAGE, STUDENT_HOME])
    await wait_for_login(
        page,
        timeout_s=2.0,
        poll_s=0.001,
        on_tick=lambda elapsed, url: ticks.append((elapsed, url)),
    )
    assert ticks
    assert ticks[0][1] == LOGIN_PAGE
    with pytest.raises(ValueError):
        await wait_for_login(page, timeout_s=0, poll_s=0.001)
    with pytest.raises(ValueError):
        await wait_for_login(page, timeout_s=1.0, poll_s=0)


async def test_wait_for_login_timeout_constant_is_bounded() -> None:
    """默认等待上限有限（需求 D6：不允许上游那种 24h 无上限等待）。"""
    assert 0 < DEFAULT_LOGIN_TIMEOUT_S <= 600


def test_login_probe_describe_and_properties() -> None:
    """LoginProbe 的属性与 describe() 摘要。"""
    probe = LoginProbe(state=LoginState.LOGIN_REQUIRED, url=LOGIN_PAGE, evidence="被重定向到登录域")
    assert probe.needs_login
    assert not probe.is_logged_in
    text = probe.describe()
    assert "login_required" in text
    assert "被重定向到登录域" in text
    assert LOGIN_PAGE in text


async def test_broken_page_does_not_crash_probe() -> None:
    """页面已关闭（读 url 抛异常）时按空 URL 处理，不向上抛。"""
    probe = await probe_login(BrokenPage(), settle_s=0)
    assert probe.state is LoginState.UNKNOWN
    assert probe.url == ""
