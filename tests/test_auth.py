"""登录态探针 + 账号读取单测：假 Page 验证判定/超时/账号解析（不碰浏览器、不联网）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from core.auth import (
    ACCOUNT_JS,
    DEFAULT_LOGIN_TIMEOUT_S,
    LOGIN_HOSTS,
    STUDENT_HOME_URL,
    AccountInfo,
    LoginProbe,
    LoginState,
    LoginTimeoutError,
    classify_login,
    host_of,
    is_login_url,
    is_platform_url,
    mask_name,
    normalize_account,
    normalize_avatar_url,
    parse_account_html,
    probe_login,
    read_account,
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


async def test_wait_for_login_ignores_unknown_domain_and_keeps_waiting() -> None:
    """R-10：离开登录域但 classify_login 是 UNKNOWN（第三方拦截页）→ 不能当成功返回。"""
    page = ChangingPage([LOGIN_PAGE, "https://example.com/blocked", STUDENT_HOME])
    probe = await wait_for_login(page, timeout_s=2.0, poll_s=0.001)
    assert probe.state is LoginState.LOGGED_IN
    assert probe.is_logged_in is True
    assert page.reads >= 3  # 中间那次 UNKNOWN 只是继续等，没有提前返回


async def test_wait_for_login_times_out_instead_of_returning_unknown() -> None:
    """始终停在第三方域（UNKNOWN）→ 超时抛 LoginTimeoutError，绝不返回 UNKNOWN 当成功。"""
    page = ChangingPage(["https://example.com/blocked"])
    with pytest.raises(LoginTimeoutError) as err_info:
        await wait_for_login(page, timeout_s=0.05, poll_s=0.005)
    assert "example.com" in err_info.value.last_url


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
#: 真机首页快照（截自 _诊断/probe-20261215-205132/page.html）：顶部账号区 + 课程分区。
HOMEPAGE_FIXTURE = Path(__file__).parent / "fixtures" / "homepage_20261215.html"


# ---------- 账号读取（T28：界面至少要能显示「当前是谁」）----------


def test_mask_name_keeps_first_char_only() -> None:
    """昵称脱敏：留首字，其余换 *（日志/诊断包只用这份）。"""
    assert mask_name("陈泽源") == "陈**"
    assert mask_name("陈泽") == "陈*"
    assert mask_name("陈") == "陈*"
    assert mask_name("  ") is None
    assert mask_name(None) is None


def test_normalize_avatar_url_accepts_only_http_images() -> None:
    """头像地址：``//`` 补 https；data:/相对路径/空值都返回 None。"""
    assert normalize_avatar_url("//image.zhihuishu.com/a.png") == "https://image.zhihuishu.com/a.png"
    assert normalize_avatar_url("https://image.zhihuishu.com/a.png") == (
        "https://image.zhihuishu.com/a.png"
    )
    assert normalize_avatar_url("data:image/png;base64,AAA") is None
    assert normalize_avatar_url("/static/a.png") is None
    assert normalize_avatar_url("") is None
    assert normalize_avatar_url(None) is None
    assert normalize_avatar_url(42) is None


def test_normalize_account_strips_and_keeps_none_for_missing() -> None:
    """归一化：压空白、空串当「读不到」、非字符串字段丢弃（不拿空串冒充）。"""
    info = normalize_account(
        {
            "display_name": "  陈泽源 ",
            "school": " 福建农业职业技术学院  ",
            "avatar_url": "https://image.zhihuishu.com/a.png",
            "source": "js:user-logo_name",
        }
    )
    assert info.display_name == "陈泽源"
    assert info.school == "福建农业职业技术学院"
    assert info.avatar_url == "https://image.zhihuishu.com/a.png"
    assert info.masked == "陈**"  # 构造时自动脱敏
    assert info.source == "js:user-logo_name"
    assert info.has_data and info.logged_in

    empty = normalize_account({"display_name": "   ", "school": "", "avatar_url": None})
    assert (empty.display_name, empty.school, empty.avatar_url) == (None, None, None)
    assert empty.has_data is False and empty.logged_in is False
    assert empty.masked is None
    # 页面返回怪值（None / 字符串 / 数字）一律当「什么都没读到」
    for weird in (None, "oops", 42, []):
        assert normalize_account(weird).has_data is False


def test_parse_account_html_real_markup() -> None:
    """真机标记：昵称 / 学校 / 头像三件套按选择器优先级解析出来。"""
    info = parse_account_html(ACCOUNT_HTML)
    assert info.display_name == "陈泽源"
    assert info.school == "福建农业职业技术学院"
    assert info.avatar_url == "https://image.zhihuishu.com/zhs/zd/avatar/202611/x_s2.png"
    assert info.source == (
        "html:user-logo_name+header-content_schInfo+header-content_schImage"
    )
    assert info.describe() == "陈** · 福建农业职业技术学院 · 有头像"
    assert info.to_dict()["school"] == "福建农业职业技术学院"
    assert info.to_dict()["masked"] == "陈**"


def test_parse_account_html_priority_beats_document_order() -> None:
    """低优先级类名在文档里更靠前，也不能顶掉真机的 user-logo_name。"""
    html = (
        '<span class="userName">旧版昵称</span>'
        '<span class="user-logo_name">陈泽源</span>'
    )
    assert parse_account_html(html).display_name == "陈泽源"
    # 只命中低优先级时才用它
    assert parse_account_html('<span class="userName">旧版昵称</span>').display_name == "旧版昵称"


def test_parse_account_html_empty_and_broken() -> None:
    """空 HTML / 只有空标签 / 标签不闭合：不抛错，读不到就是 None。"""
    for html in ("", "<html><body>没有账号</body></html>", '<span class="user-logo_name"></span>'):
        info = parse_account_html(html)
        assert info.has_data is False
        assert info.source is None
        assert info.describe() == "未读到账号信息"
    # 标签不闭合也照样读到文本（容错解析）
    assert parse_account_html('<div><span class="user-logo_name">陈泽源').display_name == "陈泽源"


def test_parse_account_html_on_real_homepage_fixture() -> None:
    """真机首页快照（1.2 MB 截出来的片段）：昵称与学校都解析正确。"""
    html = HOMEPAGE_FIXTURE.read_text(encoding="utf-8")
    info = parse_account_html(html)
    assert info.display_name == "陈泽源"
    assert info.school == "福建农业职业技术学院"
    assert info.avatar_url is not None and info.avatar_url.endswith("_s2.png")


class AccountPage:
    """假 Page：``evaluate`` 返回固定值（或抛错），``content`` 返回整页 HTML。"""

    def __init__(
        self,
        *,
        evaluated: Any = None,
        html: str = "",
        evaluate_error: Exception | None = None,
        content_error: Exception | None = None,
    ) -> None:
        self.evaluated = evaluated
        self.html = html
        self.evaluate_error = evaluate_error
        self.content_error = content_error
        self.evaluate_calls: list[str] = []
        self.content_calls = 0

    async def evaluate(self, script: str) -> Any:
        self.evaluate_calls.append(script)
        if self.evaluate_error is not None:
            raise self.evaluate_error
        return self.evaluated

    async def content(self) -> str:
        self.content_calls += 1
        if self.content_error is not None:
            raise self.content_error
        return self.html


async def test_read_account_uses_page_script() -> None:
    """主路径：``page.evaluate(ACCOUNT_JS)`` 直接拿三件套，不读整页 HTML。"""
    page = AccountPage(
        evaluated={
            "display_name": " 陈泽源 ",
            "school": "福建农业职业技术学院",
            "avatar_url": "https://image.zhihuishu.com/a.png",
            "source": "js:user-logo_name+header-content_schInfo",
        },
        html="<html>不该被读</html>",
    )
    info = await read_account(page)
    assert info == AccountInfo(
        display_name="陈泽源",
        school="福建农业职业技术学院",
        avatar_url="https://image.zhihuishu.com/a.png",
        masked="陈**",
        source="js:user-logo_name+header-content_schInfo",
    )
    assert page.evaluate_calls == [ACCOUNT_JS]
    assert page.content_calls == 0


async def test_read_account_falls_back_to_html() -> None:
    """脚本不可用（页面被关）→ 退回 content() 解析，真机快照照样读得出昵称与学校。"""
    page = AccountPage(
        html=HOMEPAGE_FIXTURE.read_text(encoding="utf-8"),
        evaluate_error=RuntimeError("页面已关闭"),
    )
    info = await read_account(page)
    assert info.display_name == "陈泽源"
    assert info.school == "福建农业职业技术学院"
    assert info.source is not None and info.source.startswith("html:")
    assert page.content_calls == 1


async def test_read_account_returns_empty_when_nothing_found() -> None:
    """两条路都读不到：所有字段 None（界面显示「未登录 / 未检测」），不抛错。"""
    # JS 返回空字典 + HTML 里没有账号区
    info = await read_account(AccountPage(evaluated={}, html="<html><body>空</body></html>"))
    assert info == AccountInfo()
    assert info.has_data is False
    # 连 content 都读不到 / 页面对象已经什么都不支持
    assert await read_account(AccountPage(content_error=RuntimeError("boom"))) == AccountInfo()
    assert await read_account(object()) == AccountInfo()

#: 真机账号区原文（2026-12-15 学生首页）：昵称 span + 学校 span + 头像 img。
ACCOUNT_HTML = (
    '<div class="header-content_leftBox">'
    '<div class="home_table"><span class="header-content_schInfo">福建农业职业技术学院</span></div>'
    "</div>"
    '<div class="header-content_rightBox">'
    '<span class="el-popover__reference-wrapper"><div class="poper_style el-popover__reference">'
    '<img class="header-content_schImage" src="//image.zhihuishu.com/zhs/zd/avatar/202611/x_s2.png">'
    '<span class="user-logo_name">陈泽源</span></div></span>'
    "</div>"
)
