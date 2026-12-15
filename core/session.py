"""浏览器会话：持久化 profile + 系统 Edge/Chrome 启动（需求 A3/A5/D03/D04）。

设计要点（对应 ``_方案/spec/auth.md`` 与 ``timing.yaml``）：

* 用 ``launch_persistent_context`` 而不是 cookies.json：登录一次长期有效，避免
  「19 次 Cookies 失效」（D04、auth.md §6.4）；
* **不打包浏览器内核**：``channel`` 只指向系统 Edge / Chrome（D03）；
* 页面默认超时显式设成**有限值**：上游把默认超时设成 24 小时（timing.yaml
  ``PAGE_DEFAULT_TIMEOUT_MS``），任何漏配的等待都可能挂一整天；
* ``close()`` 必须幂等并吞掉 ``TargetClosedError``：用户手动关窗、浏览器崩溃、
  程序退出三条路径都会走到 ``close()``，不能因为「已经关了」而抛异常盖住真实错误。

M0 只做生命周期，**不做登录自动化**（登录态判定见 :mod:`core.auth`）。
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext, Page, Playwright

    from core.events import EventSink

__all__ = [
    "DEFAULT_ARGS",
    "DEFAULT_PROFILE_DIR",
    "SUPPORTED_CHANNELS",
    "BrowserSession",
    "BrowserSessionError",
    "SessionConfig",
    "main",
]

LOGGER = logging.getLogger(__name__)

#: 仓库根（``core/session.py`` 的上两级）。所有相对路径都以它为基准，保证从任意 cwd 跑都一致。
REPO_ROOT: Final = Path(__file__).resolve().parent.parent
#: 运行期数据根（便携模式，D18；``.gitignore`` 已忽略 ``userdata/``）。
PROFILE_ROOT: Final = REPO_ROOT / "userdata"
#: 默认 profile 目录：登录态跟随程序目录走，拷走即用。
DEFAULT_PROFILE_DIR: Final = PROFILE_ROOT / "browser-profile"

#: 支持的浏览器通道。二者都用系统已安装的浏览器，**不下载 Chrome for Testing**。
SUPPORTED_CHANNELS: Final = ("msedge", "chrome")

#: 默认启动参数：去首次运行向导 / 关通知 / 让自动化标记不显眼 / 允许自动播放。
#: 说明：``--autoplay-policy`` 是 M1 播放的前置条件，放在会话层统一注入。
DEFAULT_ARGS: Final = (
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-blink-features=AutomationControlled",
    "--disable-notifications",
    "--autoplay-policy=no-user-gesture-required",
    "--lang=zh-CN",
)

#: 页面默认超时（ms）。用于 ``set_default_timeout``：不显式限时的等待继承它，
#: 所以必须是有限值；30s 与 timing.yaml ``LOGIN_CONTROL_TIMEOUT_MS`` 同量级。
DEFAULT_TIMEOUT_MS: Final = 30_000
#: 导航默认超时（ms）。慢网首屏留足余量，但仍有限。
DEFAULT_NAVIGATION_TIMEOUT_MS: Final = 45_000


class BrowserSessionError(RuntimeError):
    """浏览器启动 / 使用期的统一异常（带人话提示，UI 可直接展示）。"""


def _is_target_closed(err: BaseException) -> bool:
    """判断异常是不是「页面/上下文/浏览器已关闭」（跨 Playwright 版本兼容）。

    Playwright 的 ``TargetClosedError`` 在公开 API 里没有稳定导出，所以按类名 +
    文案双重判定，避免依赖私有模块路径。
    """
    if type(err).__name__ in {"TargetClosedError", "BrowserClosedError"}:
        return True
    message = str(err).lower()
    return "has been closed" in message or "target closed" in message


def _version_hint(err: BaseException) -> str:
    """启动失败时给用户的可操作提示（不猜具体系统路径）。"""
    message = str(err)
    hints = [
        f"启动浏览器失败：{message}",
        "确认已安装 Microsoft Edge 或 Google Chrome（本工具用系统浏览器，不下载内核）。",
        "也可以改用另一条通道：--channel chrome / --channel msedge。",
    ]
    return " ".join(hints)


@dataclass(frozen=True, slots=True)
class SessionConfig:
    """浏览器会话配置（可配项全部收在这里，UI 设置页以后直接映射）。

    Attributes:
        profile_dir: 持久化用户数据目录（默认 ``userdata/browser-profile``）。
        channel: 浏览器通道，``msedge``（默认）或 ``chrome``。
        headless: 是否无头。**需要人工登录时必须为 False**（M0 不做登录自动化）。
        window_size: 窗口尺寸 ``(宽, 高)``，同时写进 ``--window-size`` 与 viewport。
        args: 额外启动参数，默认 :data:`DEFAULT_ARGS`。
        timeout_ms: 页面操作默认超时（ms），必须 > 0。
        navigation_timeout_ms: 导航默认超时（ms），必须 > 0。
        locale: 浏览器语言（影响登录页/播放器文案）。
        slow_mo_ms: 每次操作的额外延迟（调试用，默认 0）。
    """

    profile_dir: Path = DEFAULT_PROFILE_DIR
    channel: str = "msedge"
    headless: bool = False
    window_size: tuple[int, int] = (1440, 900)
    args: tuple[str, ...] = DEFAULT_ARGS
    timeout_ms: int = DEFAULT_TIMEOUT_MS
    navigation_timeout_ms: int = DEFAULT_NAVIGATION_TIMEOUT_MS
    locale: str = "zh-CN"
    slow_mo_ms: int = 0

    def __post_init__(self) -> None:
        if not self.channel.strip():
            raise ValueError("channel 不能为空：msedge 或 chrome")
        width, height = self.window_size
        if width <= 0 or height <= 0:
            raise ValueError(f"window_size 必须为正：{self.window_size}")
        if self.timeout_ms <= 0:
            raise ValueError(f"timeout_ms 必须为正数：{self.timeout_ms}")
        if self.navigation_timeout_ms <= 0:
            raise ValueError(f"navigation_timeout_ms 必须为正数：{self.navigation_timeout_ms}")
        if self.slow_mo_ms < 0:
            raise ValueError(f"slow_mo_ms 不能为负：{self.slow_mo_ms}")

    def launch_args(self) -> list[str]:
        """最终传给 Chromium 的启动参数（自动补 ``--window-size``）。"""
        args = [arg for arg in self.args if arg.strip()]
        if not any(arg.startswith("--window-size") for arg in args):
            width, height = self.window_size
            args.append(f"--window-size={width},{height}")
        return args


class BrowserSession:
    """一个携带持久化 profile 的浏览器会话。

    典型用法::

        session = BrowserSession(SessionConfig(headless=False))
        async with session:
            page = session.page
            await page.goto("https://onlineweb.zhihuishu.com/onlinestuh5")

    ``open()`` 可重复调用（已打开时直接返回自身），``close()`` 可重复调用。
    """

    __slots__ = (
        "_browser_version",
        "_context",
        "_page",
        "_playwright",
        "_session_id",
        "_sink",
        "config",
    )

    def __init__(self, config: SessionConfig | None = None, *, sink: EventSink | None = None) -> None:
        """``sink`` 为空时不发事件（CLI / 单测）；UI 运行时传 JSONL 或 Qt 桥。"""
        self.config = config or SessionConfig()
        self._sink = sink
        self._playwright: Playwright | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self._browser_version: str | None = None
        self._session_id = f"session-{uuid.uuid4().hex[:12]}"

    @property
    def session_id(self) -> str:
        """本次会话标识（事件 ``session.started`` 用）。"""
        return self._session_id

    @property
    def is_open(self) -> bool:
        """会话是否处于打开状态。"""
        return self._context is not None

    @property
    def context(self) -> BrowserContext:
        """持久化浏览器上下文（未打开时抛 :class:`BrowserSessionError`）。"""
        if self._context is None:
            raise BrowserSessionError("浏览器会话尚未打开：请先 await session.open()")
        return self._context

    @property
    def page(self) -> Page:
        """会话的主页面（持久化上下文自带的那一页）。"""
        if self._page is None:
            raise BrowserSessionError("浏览器会话尚未打开：请先 await session.open()")
        return self._page

    @property
    def browser_version(self) -> str | None:
        """浏览器版本号（读不到返回 ``None``，不抛错，用于快照 meta）。"""
        return self._browser_version

    async def open(self) -> BrowserSession:
        """启动浏览器并复用/创建主页面。

        失败时抛 :class:`BrowserSessionError`，消息里带可操作提示（装 Edge 或换通道）。
        已经打开时直接返回 ``self``（幂等）。
        """
        if self._context is not None:
            return self
        width, height = self.config.window_size
        self.config.profile_dir.mkdir(parents=True, exist_ok=True)
        try:
            self._playwright = await async_playwright().start()
            self._context = await self._playwright.chromium.launch_persistent_context(
                user_data_dir=str(self.config.profile_dir),
                channel=self.config.channel,
                headless=self.config.headless,
                args=self.config.launch_args(),
                viewport={"width": width, "height": height},
                locale=self.config.locale,
                slow_mo=self.config.slow_mo_ms,
            )
        except PlaywrightError as err:
            await self._discard_started()
            raise BrowserSessionError(_version_hint(err)) from err
        context = self._context
        context.set_default_timeout(self.config.timeout_ms)
        context.set_default_navigation_timeout(self.config.navigation_timeout_ms)
        pages = list(context.pages)
        self._page = pages[0] if pages else await context.new_page()
        self._browser_version = self._read_browser_version()
        self._emit_started()
        return self

    async def close(self) -> None:
        """关闭上下文并停掉 Playwright；重复调用安全，已关闭不算错误。"""
        context, self._context = self._context, None
        self._page = None
        if context is not None:
            try:
                await context.close()
            except PlaywrightError as err:
                if not _is_target_closed(err):
                    LOGGER.warning("关闭浏览器上下文失败：%s", err)
        playwright, self._playwright = self._playwright, None
        if playwright is not None:
            try:
                await playwright.stop()
            except PlaywrightError as err:
                if not _is_target_closed(err):
                    LOGGER.warning("停止 Playwright 失败：%s", err)
        self._browser_version = None

    async def __aenter__(self) -> BrowserSession:
        return await self.open()

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()

    def _read_browser_version(self) -> str | None:
        """从持久化上下文反查浏览器版本；拿不到就返回 ``None``。"""
        if self._context is None:
            return None
        browser = getattr(self._context, "browser", None)
        version = getattr(browser, "version", None)
        return str(version) if version else None

    def _emit_started(self) -> None:
        """发 ``session.started``（sink 异常不影响启动）。"""
        if self._sink is None:
            return
        from core.events import SessionStarted

        event = SessionStarted(
            session_id=self._session_id,
            browser=self.config.channel,
            headless=self.config.headless,
            profile_dir=str(self.config.profile_dir),
        )
        try:
            self._sink.emit(event)
        except Exception as err:
            LOGGER.warning("投递 session.started 失败：%s", err)

    async def _discard_started(self) -> None:
        """启动失败后的清理：把已经起来的 Playwright 收掉，避免僵尸进程。"""
        context, self._context = self._context, None
        self._page = None
        if context is not None:
            try:
                await context.close()
            except PlaywrightError:
                pass
        playwright, self._playwright = self._playwright, None
        if playwright is not None:
            try:
                await playwright.stop()
            except PlaywrightError:
                pass


def build_parser() -> argparse.ArgumentParser:
    """``python -m core.session`` 的参数（只有自检入口）。"""
    parser = argparse.ArgumentParser(
        prog="python -m core.session",
        description="浏览器会话层：启动持久化 profile（系统 Edge/Chrome），或跑 headless 自检。",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="headless 打开 about:blank 再关闭，验证系统浏览器能被 Playwright 启动",
    )
    parser.add_argument(
        "--channel",
        choices=SUPPORTED_CHANNELS,
        default="msedge",
        help="浏览器通道（默认 msedge；也可 chrome）",
    )
    parser.add_argument(
        "--profile",
        type=Path,
        default=None,
        help="用户数据目录（默认仓库下 userdata/browser-profile）",
    )
    return parser


async def _run_self_test(channel: str, profile_dir: Path | None) -> int:
    """headless 冒烟：启动 → about:blank → 关闭；成功打印 ``ok``。"""
    config = SessionConfig(
        profile_dir=profile_dir or DEFAULT_PROFILE_DIR,
        channel=channel,
        headless=True,
        timeout_ms=20_000,
        navigation_timeout_ms=20_000,
    )
    session = BrowserSession(config)
    try:
        await session.open()
        page = session.page
        await page.goto("about:blank", wait_until="domcontentloaded", timeout=20_000)
        print("ok")
        print(
            f"  channel={config.channel} headless=True "
            f"browser_version={session.browser_version or 'unknown'} url={page.url}"
        )
        return 0
    except Exception as err:
        print(f"FAILED: {err}", file=sys.stderr)
        return 1
    finally:
        await session.close()


def main(argv: Sequence[str] | None = None) -> int:
    """CLI 入口：``python -m core.session --self-test``。"""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if not args.self_test:
        parser.print_help()
        return 0
    return asyncio.run(_run_self_test(args.channel, args.profile))


if __name__ == "__main__":
    raise SystemExit(main())
