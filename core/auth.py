"""登录态探针：修上游「10 秒超时误删有效凭证」的误判（需求 A2/A5/D6）。

上游有三处判据不一致的探针（见 ``_方案/spec/auth.md`` §5）：

* 启动校验：goto 登录页 → 等 10s 离开登录域 → 超时只是 ``pass``，再用 URL 判定，
  慢网/SPA 首屏慢时直接把**有效凭证判成失效**；
* 进课前后：URL 做子串匹配 ``login``，任何 ``?redirect=login`` 都会触发清 cookies；
* 体检命令：goto 学生端首页 → 固定等 1s → URL 是否含 ``passport.zhihuishu.com/login``。

本模块（M0）的做法：

* 统一用 **hostname** 判定（不是 URL 子串），登录域集合见 :data:`LOGIN_HOSTS`；
* 结果是结构化的 :class:`LoginProbe`：状态 + 当前 URL + 判定依据 + 耗时，日志/诊断包
  可以直接落库；拿不准就返回 ``UNKNOWN``，不猜「已登录」也不误判「凭证失效」；
* 人工登录等待**必须有上限**（默认 300s，需求 D6/A5 明确禁止无限等待），超时抛
  :class:`LoginTimeoutError`，不会出现上游那种 24 小时挂死。

M0 **不做登录自动化**（不填账号密码、不点提交）：只负责「判断要不要人工登录」和
「在有限时间内等用户登录完成」。

**登录成功后必须落盘**（2026-12-15 真机证据，见 ``spec/auth.md`` §8）：智慧树关键 cookie
是 session cookie（没有 ``expires``），Chromium 一关就丢，持久 profile 保不住。本模块
**自己不 import Playwright、也不自己写盘**（保持纯函数便于单测），只提供
:func:`save_login_state` 这个便利函数：调用方在 ``wait_for_login`` / ``probe_login``
判定已登录后，**立即** ``await save_login_state(session)``（等价于
``await session.save_state()``），把登录态导出成 ``storage_state`` JSON。

T28 追加**读账号**（界面至少要能显示「当前是谁」）：

* :func:`read_account` 是异步入口，先在页面里跑 :data:`ACCOUNT_JS`（真机主路径，
  1 MB 的首页 HTML 不用整份回 Python 再解析），脚本不可用/没命中时退回
  ``page.content()`` + :func:`parse_account_html`；
* 解析/归一化全是纯函数（:func:`normalize_account` / :func:`parse_account_html`），
  离线快照与单测走这条路；
* **读不到就是 ``None``**：不拿空串、不拿「同学」之类的兜底文案冒充真名；
* 昵称原文只给界面用，日志/诊断包一律用 :func:`mask_name` 脱敏后的 ``masked``。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from html import unescape
from html.parser import HTMLParser
from typing import Any, Final
from urllib.parse import urlsplit

__all__ = [
    "ACCOUNT_AVATAR_SELECTORS",
    "ACCOUNT_JS",
    "ACCOUNT_NAME_SELECTORS",
    "ACCOUNT_SCHOOL_SELECTORS",
    "DEFAULT_LOGIN_POLL_S",
    "DEFAULT_LOGIN_TIMEOUT_S",
    "DEFAULT_PROBE_TIMEOUT_MS",
    "DEFAULT_SETTLE_S",
    "LOGIN_HOSTS",
    "STUDENT_HOME_URL",
    "AccountInfo",
    "LoginProbe",
    "LoginState",
    "LoginTimeoutError",
    "classify_login",
    "host_of",
    "is_login_url",
    "is_platform_url",
    "mask_name",
    "normalize_account",
    "normalize_avatar_url",
    "parse_account_html",
    "probe_login",
    "read_account",
    "save_login_state",
    "wait_for_login",
]

#: 学生端首页：判断登录态的标准入口（与上游体检命令一致，spec/auth.md §1）。
STUDENT_HOME_URL: Final = "https://onlineweb.zhihuishu.com/onlinestuh5"

#: 登录域集合。只看 hostname，避免 ``?redirect=login`` 之类子串误判（auth.md A4）。
LOGIN_HOSTS: Final = frozenset({"login.zhihuishu.com", "passport.zhihuishu.com"})

#: 智慧树主域；落在它下面的子域都算「业务域」。
PLATFORM_DOMAIN: Final = "zhihuishu.com"

#: 探针里打开学生端首页的导航超时（ms）。上游只有 10s，慢网必误判（A2）；这里给 30s。
DEFAULT_PROBE_TIMEOUT_MS: Final = 30_000
#: domcontentloaded 之后的稳定等待（秒）：等 SPA 的客户端跳转真正落地，避免把
#: 「还在跳转中」当成「已登录」。
DEFAULT_SETTLE_S: Final = 1.5
#: 人工登录等待上限（秒）。需求 A5/D6：明确提示 + 有限等待，超时挂起而不是挂死。
DEFAULT_LOGIN_TIMEOUT_S: Final = 300.0
#: 人工登录轮询间隔（秒）。
DEFAULT_LOGIN_POLL_S: Final = 1.0

#: ``on_tick(已等待秒数, 当前 URL)``：CLI 用来打「还在等登录」的进度提示。
TickCallback = Callable[[float, str], None]

LOGGER = logging.getLogger(__name__)


class LoginState(StrEnum):
    """登录态三档（对应任务要求的 logged_in / login_required / unknown）。"""

    LOGGED_IN = "logged_in"
    LOGIN_REQUIRED = "login_required"
    UNKNOWN = "unknown"


class LoginTimeoutError(TimeoutError):
    """等待人工登录超时（继承 ``TimeoutError``，调用方可按超时统一处理）。"""

    def __init__(self, timeout_s: float, last_url: str) -> None:
        self.timeout_s = timeout_s
        self.last_url = last_url
        location = last_url or "未知地址"
        super().__init__(f"等待人工登录超时（{timeout_s:g}s）：页面仍停留在 {location}")


@dataclass(frozen=True, slots=True)
class LoginProbe:
    """一次登录态判定的完整证据（状态 + URL + 依据 + 耗时）。

    Attributes:
        state: 三档登录态。
        url: 判定时的页面 URL（原样保留，落日志前由调用方脱敏）。
        evidence: 判定依据（人话，直接进日志/诊断包）。
        elapsed_s: 这次探针耗时（秒），用于排查「慢网误判」。
        checked_at: 判定时刻（UTC）。
    """

    state: LoginState
    url: str
    evidence: str
    elapsed_s: float = 0.0
    checked_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    @property
    def is_logged_in(self) -> bool:
        """是否已登录。"""
        return self.state is LoginState.LOGGED_IN

    @property
    def needs_login(self) -> bool:
        """是否需要人工登录（只有明确落在登录域才算）。"""
        return self.state is LoginState.LOGIN_REQUIRED

    def describe(self) -> str:
        """一行摘要（日志/CLI 用）。"""
        return f"{self.state.value}：{self.evidence}（url={self.url}）"


def host_of(url: str) -> str | None:
    """取 URL 的 hostname（小写、去端口/凭证）；无 host 返回 ``None``。"""
    if not url or not url.strip():
        return None
    try:
        host = urlsplit(url.strip()).hostname
    except ValueError:
        return None
    return host.lower() if host else None


def is_login_url(url: str) -> bool:
    """URL 是否停在登录域（``login.`` / ``passport.``）。"""
    host = host_of(url)
    return host in LOGIN_HOSTS if host else False


def is_platform_url(url: str) -> bool:
    """URL 是否在智慧树业务域（含子域）。"""
    host = host_of(url)
    if not host:
        return False
    return host == PLATFORM_DOMAIN or host.endswith(f".{PLATFORM_DOMAIN}")


def classify_login(url: str) -> tuple[LoginState, str]:
    """纯函数：只按 URL 判登录态，返回 ``(状态, 判定依据)``。

    判据与 spec（auth.md §5）对齐：**登录完成 = 离开登录域**。

    * 登录域 → ``LOGIN_REQUIRED``；
    * 业务域（zhihuishu.com 及其子域）→ ``LOGGED_IN``；
    * 空白 / 非智慧树域名 → ``UNKNOWN``（中转页、网络错误页、about:blank 都落这里，
      不冒充已登录，也不判凭证失效）。
    """
    host = host_of(url)
    if not url or not url.strip():
        return LoginState.UNKNOWN, "页面 URL 为空（可能还在导航或标签页已关闭）"
    if host is None:
        return LoginState.UNKNOWN, f"URL 里解析不出域名：{url}"
    if host in LOGIN_HOSTS:
        return LoginState.LOGIN_REQUIRED, f"被重定向到登录域 {host}"
    if host == PLATFORM_DOMAIN or host.endswith(f".{PLATFORM_DOMAIN}"):
        return LoginState.LOGGED_IN, f"停留在智慧树业务域 {host}，未跳登录域"
    return LoginState.UNKNOWN, f"域名不在智慧树体系（{host}），无法判定登录态"


def _read_url(page: object) -> str:
    """读页面当前 URL（页面已关闭/对象异常时返回空串，不抛）。"""
    try:
        value = getattr(page, "url", "")
    except Exception:
        return ""
    return str(value or "").strip()


async def probe_login(
    page: object,
    *,
    url: str = STUDENT_HOME_URL,
    timeout_ms: int = DEFAULT_PROBE_TIMEOUT_MS,
    settle_s: float = DEFAULT_SETTLE_S,
) -> LoginProbe:
    """打开学生端首页并判定登录态（不删任何凭证、不填任何表单）。

    Args:
        page: Playwright ``Page``（单测可传只实现 ``url``/``goto`` 的假对象）。
        url: 探针入口，默认学生端首页。
        timeout_ms: 导航上限（必须 > 0），超时不抛错、按 URL 现状判定。
        settle_s: domcontentloaded 后的稳定等待秒数（>= 0；单测传 0）。

    Returns:
        :class:`LoginProbe`。导航失败也返回 ``UNKNOWN`` 或按 URL 落 ``LOGIN_REQUIRED``，
        绝不因为超时就把「凭证失效」当成结论（上游 A1 的教训）。
    """
    if timeout_ms <= 0:
        raise ValueError(f"timeout_ms 必须为正数：{timeout_ms}")
    if settle_s < 0:
        raise ValueError(f"settle_s 不能为负：{settle_s}")
    started = time.monotonic()
    goto_error: BaseException | None = None
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)  # type: ignore[attr-defined]
    except Exception as err:
        goto_error = err
    if settle_s > 0:
        await asyncio.sleep(settle_s)
    current = _read_url(page)
    elapsed = time.monotonic() - started
    state, evidence = classify_login(current)
    if goto_error is not None and state is not LoginState.LOGIN_REQUIRED:
        state = LoginState.UNKNOWN
        reason = f"打开 {url} 失败（{type(goto_error).__name__}: {goto_error}）"
        evidence = f"{reason}；{evidence}"
    return LoginProbe(state=state, url=current, evidence=evidence, elapsed_s=elapsed)

#: 账号昵称的 class 候选（**按优先级**排：真机 DOM 命中的排前面，其余是历史/兜底类名）。
#: 真机证据（2026-12-15 首页快照）：``<span class="user-logo_name">陈泽源</span>``。
ACCOUNT_NAME_SELECTORS: Final = (
    "user-logo_name",
    "userName",
    "user-name",
    "nickName",
    "nikeName",
    "screenName",
)
#: 学校名的 class 候选；真机：``<span class="header-content_schInfo">福建农业职业技术学院</span>``。
ACCOUNT_SCHOOL_SELECTORS: Final = (
    "header-content_schInfo",
    "schInfo",
    "schoolName",
    "school-name",
)
#: 头像的 class 候选（命中 ``<img>`` 后取 ``src``）；真机：``<img class="header-content_schImage">``。
ACCOUNT_AVATAR_SELECTORS: Final = (
    "header-content_schImage",
    "userLogo",
    "headImg",
    "avatar",
)

#: 浏览器里读账号的脚本（真机主路径：1 MB 的首页 HTML 不必整份回 Python）。
#: 返回 ``{display_name, school, avatar_url, source}``，任何一项没读到就是 ``null``。
ACCOUNT_JS: Final = """
() => {
  const groups = {
    name: [".user-logo_name", ".userName", ".user-name", ".nickName", ".nikeName",
           ".screenName", "[class*=userName]", "[class*=user-name]"],
    school: [".header-content_schInfo", ".schInfo", ".schoolName", ".school-name",
             "[class*=schInfo]", "[class*=schoolName]"],
    avatar: ["img.header-content_schImage", ".userLogo img", "img.headImg",
             "img[class*=avatar]"],
  };
  const clean = (value) => (value || "").replace(/\\s+/g, " ").trim();
  const pick = (selectors) => {
    for (const selector of selectors) {
      const node = document.querySelector(selector);
      if (node) return { node: node, selector: selector };
    }
    return null;
  };
  const name = pick(groups.name);
  const school = pick(groups.school);
  const avatar = pick(groups.avatar);
  const hits = [name, school, avatar].filter(Boolean).map((hit) => hit.selector);
  return {
    display_name: name ? clean(name.node.textContent) : null,
    school: school ? clean(school.node.textContent) : null,
    avatar_url: avatar ? (avatar.node.getAttribute("src") || "") : null,
    source: hits.length ? "js:" + hits.join("+") : null,
  };
}
"""

#: 自闭合标签（解析 HTML 片段时用来算元素深度；与 course_list 里的那份同语义）。
_VOID_TAGS: Final = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)


@dataclass(frozen=True, slots=True)
class AccountInfo:
    """首页上读到的当前账号（T28：界面上至少要能显示「当前是谁」）。

    每个字段都可能读不到，**读不到就是 ``None``**（不拿空串 / 「同学」这类兜底文案冒充）。

    Attributes:
        display_name: 昵称原文（只给界面用，落日志请用 :attr:`masked`）。
        school: 学校名（平台首页顶部那个 ``header-content_schInfo``）。
        avatar_url: 头像地址（http/https；``//image...`` 会补成 ``https:``）。
        masked: 昵称脱敏串（日志 / 诊断包用；构造时按 :func:`mask_name` 自动补）。
        source: 证据：哪个选择器命中的（``js:user-logo_name+...`` / ``html:...``）。
    """

    display_name: str | None = None
    school: str | None = None
    avatar_url: str | None = None
    masked: str | None = None
    source: str | None = None

    def __post_init__(self) -> None:
        """昵称在，脱敏串就顺手补上（frozen dataclass 只能这样改自己）。"""
        if self.masked is None and self.display_name:
            object.__setattr__(self, "masked", mask_name(self.display_name))

    @property
    def has_data(self) -> bool:
        """三件套里读到了任意一项（用于区分「读到了」和「什么都没读到」）。"""
        return any((self.display_name, self.school, self.avatar_url))

    @property
    def logged_in(self) -> bool:
        """读到昵称就算已登录（其余字段单独出现不足以证明登录态）。"""
        return bool(self.display_name)

    def describe(self) -> str:
        """一行摘要（**脱敏**：昵称用 ``masked``，可直接进日志/诊断包）。"""
        if not self.has_data:
            return "未读到账号信息"
        parts: list[str] = []
        if self.masked:
            parts.append(self.masked)
        if self.school:
            parts.append(self.school)
        if self.avatar_url:
            parts.append("有头像")
        return " · ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        """JSON 视图（``display_name`` 用脱敏串：这个字典会进诊断包）。"""
        return {
            "masked": self.masked,
            "school": self.school,
            "has_avatar": bool(self.avatar_url),
            "source": self.source,
        }


def mask_name(name: str | None) -> str | None:
    """昵称脱敏：留首字，其余换成 ``*``（``陈泽源`` → ``陈**``）；空值返回 ``None``。"""
    text = (name or "").strip()
    if not text:
        return None
    if len(text) == 1:
        return f"{text}*"
    return text[0] + "*" * (len(text) - 1)


def _clean_optional(value: object) -> str | None:
    """任意值 → 压空白后的非空字符串；不是字符串 / 空串返回 ``None``。"""
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    return text or None


def normalize_avatar_url(value: object) -> str | None:
    """头像地址归一：``//`` 补 ``https:``；只认 http(s)，其它（data:/相对路径）返回 ``None``。"""
    if not isinstance(value, str):
        return None
    text = unescape(value.strip())
    if not text:
        return None
    if text.startswith("//"):
        text = f"https:{text}"
    if not text.lower().startswith(("http://", "https://")):
        return None
    return text


def normalize_account(raw: object, *, source: str | None = None) -> AccountInfo:
    """把 ``ACCOUNT_JS`` / :class:`_AccountParser` 的原始字典收成 :class:`AccountInfo`。

    Args:
        raw: 形如 ``{"display_name": "陈泽源", "school": "...", "avatar_url": "..."}``；
            不是映射（``None``、字符串、页面返回的怪东西）一律当「什么都没读到」。
        source: 调用方给的证据串；``raw`` 里自带的 ``source`` 优先。

    Returns:
        归一化后的账号信息（字段读不到就是 ``None``）。
    """
    if not isinstance(raw, Mapping):
        return AccountInfo()
    return AccountInfo(
        display_name=_clean_optional(raw.get("display_name")),
        school=_clean_optional(raw.get("school")),
        avatar_url=normalize_avatar_url(raw.get("avatar_url")),
        source=_clean_optional(raw.get("source")) or _clean_optional(source),
    )


def _matched_token(classes: list[str], tokens: tuple[str, ...]) -> str | None:
    """命中的 class token（按 ``tokens`` 的**优先级**取第一个，不是文档顺序）。"""
    for token in tokens:
        if token in classes:
            return token
    return None


def _first_found(found: Mapping[str, str], tokens: tuple[str, ...]) -> str | None:
    """按优先级取第一个有值的 token。"""
    for token in tokens:
        value = found.get(token)
        if value:
            return value
    return None


class _AccountParser(HTMLParser):
    """从首页 HTML 片段里抠账号三件套（容错：标签不闭合也不崩）。

    只记录「命中的 token → 值」，最后再由调用方按优先级取；这样即使低优先级选择器
    在文档里更靠前，也不会顶掉真机那个 ``user-logo_name``。
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.found: dict[str, str] = {}
        self._stack: list[str] = []
        self._capture: tuple[str, int, str] | None = None
        self._parts: list[str] = []

    def _finish_capture(self) -> None:
        """收一段文本（空文本不落，避免把空 div 记成「读到了」）。"""
        capture, self._capture = self._capture, None
        if capture is None:
            return
        _kind, _depth, token = capture
        text = " ".join("".join(self._parts).split())
        self._parts = []
        if text and token not in self.found:
            self.found[token] = text

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {name: (value or "") for name, value in attrs}
        classes = attr_map.get("class", "").split()
        if tag not in _VOID_TAGS:
            self._stack.append(tag)
        depth = len(self._stack)
        if tag == "img":
            token = _matched_token(classes, ACCOUNT_AVATAR_SELECTORS)
            src = attr_map.get("src", "").strip()
            if token and src and token not in self.found:
                self.found[token] = src
        if self._capture is not None:
            return
        token = _matched_token(classes, ACCOUNT_NAME_SELECTORS)
        if token:
            self._capture = ("name", depth, token)
            return
        token = _matched_token(classes, ACCOUNT_SCHOOL_SELECTORS)
        if token:
            self._capture = ("school", depth, token)

    def close(self) -> None:
        """EOF 收尾：标签没闭合也把已经读到的文本收下来（不丢数据、也不抛错）。"""
        super().close()
        self._finish_capture()

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag in _VOID_TAGS:
            return
        self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag in _VOID_TAGS or tag not in self._stack:
            return
        while self._stack:
            popped = self._stack.pop()
            if self._capture is not None and len(self._stack) < self._capture[1]:
                self._finish_capture()
            if popped == tag:
                break

    def handle_data(self, data: str) -> None:
        if self._capture is not None:
            self._parts.append(data)


def parse_account_html(html: str) -> AccountInfo:
    """纯函数：首页 HTML → :class:`AccountInfo`（离线快照 / 回放 / 单测走这条路）。

    选择器优先级与 :data:`ACCOUNT_JS` 一致；三个字段都没命中时 ``source`` 也是 ``None``。

    Args:
        html: 学生端首页 HTML（``page.content()`` 或快照 ``page.html``）。

    Returns:
        账号信息；读不到就是全 ``None``（不抛错）。
    """
    parser = _AccountParser()
    parser.feed(html or "")
    parser.close()
    found = parser.found
    tokens = [
        token
        for token in (
            *ACCOUNT_NAME_SELECTORS,
            *ACCOUNT_SCHOOL_SELECTORS,
            *ACCOUNT_AVATAR_SELECTORS,
        )
        if token in found
    ]
    source = f"html:{'+'.join(tokens)}" if tokens else None
    return normalize_account(
        {
            "display_name": _first_found(found, ACCOUNT_NAME_SELECTORS),
            "school": _first_found(found, ACCOUNT_SCHOOL_SELECTORS),
            "avatar_url": _first_found(found, ACCOUNT_AVATAR_SELECTORS),
        },
        source=source,
    )


async def _read_account_js(page: object) -> AccountInfo:
    """在页面里跑 :data:`ACCOUNT_JS`（页面不支持 / 报错都只当「没读到」）。"""
    evaluator = getattr(page, "evaluate", None)
    if not callable(evaluator):
        return AccountInfo()
    try:
        raw = evaluator(ACCOUNT_JS)
        if inspect.isawaitable(raw):
            raw = await raw
    except Exception as err:
        LOGGER.debug("页面里读账号失败（改用 HTML 兜底）：%s", err)
        return AccountInfo()
    return normalize_account(raw)


async def _page_content(page: object) -> str:
    """读整页 HTML（读不到返回空串，不抛）。"""
    getter = getattr(page, "content", None)
    if not callable(getter):
        return ""
    try:
        html = getter()
        if inspect.isawaitable(html):
            html = await html
    except Exception as err:
        LOGGER.debug("读取页面 HTML 失败（忽略）：%s", err)
        return ""
    return html if isinstance(html, str) else ""


async def read_account(page: object) -> AccountInfo:
    """读当前登录账号（昵称 / 学校 / 头像）；读不到就是 ``None``，**不猜**。

    两条路（真机主路径优先）：

    1. ``page.evaluate(ACCOUNT_JS)``：页面里直接查，1 MB 的首页 HTML 不必回 Python；
    2. JS 不可用 / 没命中时，退回 ``page.content()`` + :func:`parse_account_html`。

    Args:
        page: Playwright ``Page``（单测可传只实现 ``evaluate`` / ``content`` 的假对象）。

    Returns:
        :class:`AccountInfo`（三件套都可能为 ``None``）；任何异常都不外抛。
    """
    js_info = await _read_account_js(page)
    if js_info.has_data:
        return js_info
    html = await _page_content(page)
    if not html:
        return js_info
    html_info = parse_account_html(html)
    return html_info if html_info.has_data else js_info


async def wait_for_login(
    page: object,
    timeout_s: float = DEFAULT_LOGIN_TIMEOUT_S,
    *,
    poll_s: float = DEFAULT_LOGIN_POLL_S,
    on_tick: TickCallback | None = None,
) -> LoginProbe:
    """轮询直到页面**离开登录域且被判为已登录**（用户在浏览器里手动完成登录）。

    只判 URL hostname，不点任何控件。离开登录域但 ``classify_login`` 给的是 ``UNKNOWN``
    （第三方拦截页 / 企业网络提示页等）时**不会返回**，而是继续轮询直到超时（R-10）。

    Args:
        page: Playwright ``Page``（单测可传假对象）。
        timeout_s: 等待上限（必须 > 0），超时抛 :class:`LoginTimeoutError`。
        poll_s: 轮询间隔（必须 > 0）。
        on_tick: 可选回调 ``(已等待秒数, 当前 URL)``，用于 CLI 打进度提示。

    Returns:
        登录完成后的 :class:`LoginProbe`（``evidence`` 里带等待耗时）。

    Note:
        本函数**不落盘**：登录跳转成功不等于 cookie 已保存。调用方拿到「已登录」
        后应立即 ``await save_login_state(session)``（见 ``spec/auth.md`` §8）。

    Raises:
        LoginTimeoutError: 超时仍停留在登录域。
        ValueError: 参数非法。
    """
    if timeout_s <= 0:
        raise ValueError(f"timeout_s 必须为正数：{timeout_s}")
    if poll_s <= 0:
        raise ValueError(f"poll_s 必须为正数：{poll_s}")
    started = time.monotonic()
    deadline = started + timeout_s
    last_url = ""
    while True:
        current = _read_url(page)
        if current:
            last_url = current
        host = host_of(current)
        if host is not None and host not in LOGIN_HOSTS:
            elapsed = time.monotonic() - started
            state, evidence = classify_login(current)
            if state is LoginState.LOGGED_IN:
                return LoginProbe(
                    state=state,
                    url=current,
                    evidence=f"已离开登录域（等待 {elapsed:.1f}s）：{evidence}",
                    elapsed_s=elapsed,
                )
            # R-10：离开登录域 ≠ 已登录。落到第三方拦截页 / 企业网络提示页时 classify_login
            # 会给 UNKNOWN；旧实现直接返回，调用方会把 UNKNOWN 当成功去保存登录态、采目录。
            # 这里继续轮询（等页面最终落到智慧树业务域），直到 deadline 抛 LoginTimeoutError。
            last_url = current or last_url
        now = time.monotonic()
        elapsed = now - started
        if on_tick is not None:
            try:
                on_tick(elapsed, current)
            except Exception:
                pass
        if now >= deadline:
            raise LoginTimeoutError(timeout_s, last_url)
        await asyncio.sleep(min(poll_s, max(deadline - now, 0.0)))


async def save_login_state(session: object) -> int:
    """登录成功后立刻把登录态导出成 ``storage_state``（失败只警告，不抛）。

    智慧树关键 cookie 是 **session cookie**（没有 ``expires``），Chromium 关闭即丢，
    持久 profile 保不住 → 登录跳转成功后必须马上导出一次（``spec/auth.md`` §8）。
    本模块不 import Playwright：这里只按鸭子类型调用 ``session.save_state()``，
    单测可传任何带该方法的桩。

    Args:
        session: 带 ``async save_state() -> int`` 的会话对象（通常是
            :class:`core.session.BrowserSession`）。

    Returns:
        导出的 cookie 条数；会话不支持保存 / 保存抛异常都返回 ``0``（不抛）。
    """
    saver = getattr(session, "save_state", None)
    if not callable(saver):
        return 0
    try:
        result = saver()
        if inspect.isawaitable(result):
            result = await result
    except Exception as err:
        LOGGER.warning("登录后保存登录态失败（下次启动可能需重新登录）：%s", err)
        return 0
    return result if isinstance(result, int) else 0
