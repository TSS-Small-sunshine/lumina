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
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Final
from urllib.parse import urlsplit

__all__ = [
    "DEFAULT_LOGIN_POLL_S",
    "DEFAULT_LOGIN_TIMEOUT_S",
    "DEFAULT_PROBE_TIMEOUT_MS",
    "DEFAULT_SETTLE_S",
    "LOGIN_HOSTS",
    "STUDENT_HOME_URL",
    "LoginProbe",
    "LoginState",
    "LoginTimeoutError",
    "classify_login",
    "host_of",
    "is_login_url",
    "is_platform_url",
    "probe_login",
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


async def wait_for_login(
    page: object,
    timeout_s: float = DEFAULT_LOGIN_TIMEOUT_S,
    *,
    poll_s: float = DEFAULT_LOGIN_POLL_S,
    on_tick: TickCallback | None = None,
) -> LoginProbe:
    """轮询直到页面**离开登录域**（用户在浏览器里手动完成登录）。

    只判 URL hostname，不点任何控件；离开登录域即返回。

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
            return LoginProbe(
                state=state,
                url=current,
                evidence=f"已离开登录域（等待 {elapsed:.1f}s）：{evidence}",
                elapsed_s=elapsed,
            )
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
