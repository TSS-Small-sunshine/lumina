"""浏览器会话：持久化 profile + 系统 Edge/Chrome 启动（需求 A3/A5/D03/D04）。

设计要点（对应 ``_方案/spec/auth.md`` 与 ``timing.yaml``）：

* 用 ``launch_persistent_context`` 而不是 cookies.json：登录一次长期有效，避免
  「19 次 Cookies 失效」（D04、auth.md §6.4）；
* **不打包浏览器内核**：``channel`` 只指向系统 Edge / Chrome（D03）；
* 页面默认超时显式设成**有限值**：上游把默认超时设成 24 小时（timing.yaml
  ``PAGE_DEFAULT_TIMEOUT_MS``），任何漏配的等待都可能挂一整天；
* ``close()`` 必须幂等并吞掉 ``TargetClosedError``：用户手动关窗、浏览器崩溃、
  程序退出三条路径都会走到 ``close()``，不能因为「已经关了」而抛异常盖住真实错误；
* **登录态双保险**（2026-12-15 真机证据，见 ``spec/auth.md`` §8）：智慧树关键 cookie
  是 **session cookie**（没有 ``expires``），Chromium 一关就丢，持久 profile 只能保住
  localStorage / 普通 cookie。所以 ``open()`` 启动后先把 storage_state 里的 cookies
  注入上下文，``save_state()`` / ``close()`` 再导出；导出走「临时文件 + ``Path.replace``
  原子替换」，失败只警告绝不抛。

M0 只做生命周期，**不做登录自动化**（登录态判定见 :mod:`core.auth`）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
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
    "default_state_path",
    "main",
]

LOGGER = logging.getLogger(__name__)

#: 仓库根（``core/session.py`` 的上两级）。所有相对路径都以它为基准，保证从任意 cwd 跑都一致。
REPO_ROOT: Final = Path(__file__).resolve().parent.parent
#: 运行期数据根（便携模式，D18；``.gitignore`` 已忽略 ``userdata/``）。
PROFILE_ROOT: Final = REPO_ROOT / "userdata"
#: 默认 profile 目录：登录态跟随程序目录走，拷走即用。
DEFAULT_PROFILE_DIR: Final = PROFILE_ROOT / "browser-profile"
#: 登录态快照（Playwright ``storage_state``）文件名后缀：``<profile 目录名>-storage.json``。
STATE_FILE_SUFFIX: Final = "-storage.json"


def default_state_path(profile_dir: Path) -> Path:
    """由 profile 目录推导默认登录态快照路径：``userdata/<profile 目录名>-storage.json``。

    state 文件必须和 profile 目录分开：profile 里的 ``Network/Cookies`` 是 Chromium
    私有格式，且**不保证**落 session cookie；导出成 JSON 才能稳定复用（spec/auth.md §8）。
    """
    directory = Path(profile_dir)
    return directory.parent / f"{directory.name}{STATE_FILE_SUFFIX}"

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


#: ``add_cookies`` 能吃、且 ``storage_state`` 会导出的 cookie 字段。其余字段（如新版才有的
#: ``partitionKey``）在这里丢掉：整批 cookie 里只要有一条字段不被当前 Playwright 接受，
#: 注入就会整批失败，宁可少带不可全废。
_ADD_COOKIE_KEYS: Final = frozenset(
    {"name", "value", "domain", "path", "expires", "httpOnly", "secure", "sameSite", "url"}
)


def _cookie_for_add(raw: dict[str, object]) -> dict[str, object] | None:
    """把 ``storage_state`` 的一条 cookie 收窄成 ``add_cookies`` 能吃的字段。

    返回 ``None`` 表示这条不合法（没有名字 / 既没 url 也没 domain），调用方丢弃。
    """
    name = raw.get("name")
    if not isinstance(name, str) or not name:
        return None
    if not raw.get("url") and not raw.get("domain"):
        return None
    return {key: raw[key] for key in _ADD_COOKIE_KEYS if key in raw}


def _count_state_cookies(path: Path, state: object) -> int:
    """数一下导出的 cookie 条数：优先用 ``storage_state`` 返回值，拿不到就回读文件。"""
    if isinstance(state, dict):
        cookies = state.get("cookies")
        if isinstance(cookies, list):
            return len(cookies)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    cookies = payload.get("cookies") if isinstance(payload, dict) else None
    return len(cookies) if isinstance(cookies, list) else 0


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
        state_path: 登录态快照（Playwright ``storage_state`` JSON）路径；``None`` 时
            按 profile 目录推导成 ``userdata/<profile 目录名>-storage.json``。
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
    state_path: Path | None = None

    def __post_init__(self) -> None:
        # frozen dataclass：默认值依赖 profile_dir，只能在 __post_init__ 里补回去。
        if not isinstance(self.profile_dir, Path):
            object.__setattr__(self, "profile_dir", Path(self.profile_dir))
        if self.state_path is None:
            object.__setattr__(self, "state_path", default_state_path(self.profile_dir))
        elif not isinstance(self.state_path, Path):
            object.__setattr__(self, "state_path", Path(self.state_path))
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

    登录态用「持久 profile + ``storage_state``」双保险：``open()`` 自动注入
    :attr:`SessionConfig.state_path` 里的 cookies，``close()`` 前自动导出；登录成功后
    调用方应立即 ``await session.save_state()``（见 :func:`core.auth.save_login_state`
    与 ``spec/auth.md`` §8）。
    """

    __slots__ = (
        "_browser_version",
        "_context",
        "_page",
        "_playwright",
        "_session_id",
        "_sink",
        "_state_cookies_loaded",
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
        self._state_cookies_loaded = 0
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

    @property
    def state_cookies_loaded(self) -> int:
        """本次启动从 ``storage_state`` 注入的 cookie 条数（0 = 没有可复用登录态）。"""
        return self._state_cookies_loaded

    async def open(self) -> BrowserSession:
        """启动浏览器并复用/创建主页面。

        启动成功后、取页面之前先注入 ``state_path`` 里的登录态 cookies（session
        cookie 的兜底，见 ``spec/auth.md`` §8）；注入条数见 :attr:`state_cookies_loaded`。
        失败时抛 :class:`BrowserSessionError`，消息里带可操作提示（装 Edge 或换通道）。
        已经打开时直接返回 ``self``（幂等）。
        """
        if self._context is not None and self._page is not None:
            return self
        if self._context is not None or self._playwright is not None:
            # R-07：万一残留了半开状态（旧版本/异常路径），先清理干净再重开
            await self._discard_started()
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
            context = self._context
            context.set_default_timeout(self.config.timeout_ms)
            context.set_default_navigation_timeout(self.config.navigation_timeout_ms)
            # 必须在取页面之前注入：第一页导航出去时 cookies 就得带着，否则会被弹登录页。
            self._state_cookies_loaded = await self._inject_state_cookies(context)
            pages = list(context.pages)
            self._page = pages[0] if pages else await context.new_page()
            self._browser_version = self._read_browser_version()
        except PlaywrightError as err:
            await self._discard_started()
            raise BrowserSessionError(_version_hint(err)) from err
        except Exception as err:
            # R-07：启动成功后置步骤（设超时 / 注入 cookie / new_page / 读版本）失败也必须
            # 清理半开状态（context / page / playwright 全部归零），调用方 catch 后可重试 open()。
            await self._discard_started()
            raise BrowserSessionError(
                f"启动浏览器会话后置步骤失败：{type(err).__name__}: {err}"
            ) from err
        self._emit_started()
        return self

    async def save_state(self) -> int:
        """把当前登录态导出成 ``storage_state`` JSON（原子写，失败只警告不抛）。

        先写同目录临时文件再 :meth:`Path.replace` 原子替换，避免崩溃/断电留下半个
        JSON；``storage_state`` 会把 **session cookie**（没有 ``expires``）一并写进
        JSON，这是持久 profile 之外的第二道保险（spec/auth.md §8）。

        Returns:
            导出的 cookie 条数；未打开 / 没有 state 路径 / 导出失败都返回 ``0``（不抛）。
        """
        context = self._context
        path = self.config.state_path
        if context is None or path is None:
            return 0
        tmp_path: Path | None = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = path.with_name(f"{path.name}.tmp")
            state = await context.storage_state(path=str(tmp_path))
            tmp_path.replace(path)
        except Exception as err:
            self._cleanup_tmp(tmp_path)
            if _is_target_closed(err):
                LOGGER.debug("上下文已关闭，跳过保存登录态：%s", err)
            else:
                LOGGER.warning("保存登录态失败（下次启动可能需重新登录）：%s", err)
            return 0
        count = _count_state_cookies(path, state)
        LOGGER.debug("登录态已保存到 %s（%d 条 cookie）", path, count)
        return count

    async def close(self) -> None:
        """关闭上下文并停掉 Playwright；重复调用安全，已关闭不算错误。

        关闭前 best-effort 导出登录态（用户手动关窗 / 异常退出也走这里）；
        :meth:`save_state` 自己吞异常，绝不因保存失败把关闭流程带崩。
        """
        if self._context is not None:
            try:
                await self.save_state()
            except Exception as err:
                LOGGER.warning("关闭前保存登录态失败：%s", err)
        context, self._context = self._context, None
        self._page = None
        if context is not None:
            try:
                await context.close()
            except Exception as err:  # noqa: BLE001 - 清理路径必须吞掉一切，不能盖住真实错误
                if not _is_target_closed(err):
                    LOGGER.warning("关闭浏览器上下文失败：%s", err)
        playwright, self._playwright = self._playwright, None
        if playwright is not None:
            try:
                await playwright.stop()
            except Exception as err:  # noqa: BLE001 - 同上：清理失败只告警
                if not _is_target_closed(err):
                    LOGGER.warning("停止 Playwright 失败：%s", err)
        self._browser_version = None
        self._state_cookies_loaded = 0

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
            except Exception as err:  # noqa: BLE001 - R-07：清理路径吞掉一切异常
                LOGGER.debug("丢弃半开上下文时关闭失败（忽略）：%s", err)
        playwright, self._playwright = self._playwright, None
        if playwright is not None:
            try:
                await playwright.stop()
            except Exception as err:  # noqa: BLE001 - R-07：清理路径吞掉一切异常
                LOGGER.debug("丢弃半开 Playwright 时停止失败（忽略）：%s", err)

    async def _inject_state_cookies(self, context: BrowserContext) -> int:
        """把 ``storage_state`` 里的 cookies 注入新上下文（坏文件只警告，按未登录继续）。

        Args:
            context: 刚启动好的持久化上下文。

        Returns:
            实际注入条数；没有 state 文件 / 文件损坏 / 注入失败都返回 ``0``。
        """
        path = self.config.state_path
        if path is None or not path.is_file():
            return 0
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as err:
            LOGGER.warning("登录态文件读取失败，按未登录继续（%s）：%s", path, err)
            return 0
        raw_cookies = payload.get("cookies") if isinstance(payload, dict) else payload
        if not isinstance(raw_cookies, list):
            LOGGER.warning("登录态文件格式不认识（没有 cookies 数组），按未登录继续：%s", path)
            return 0
        cookies = [
            cookie
            for cookie in (
                _cookie_for_add(raw) for raw in raw_cookies if isinstance(raw, dict)
            )
            if cookie is not None
        ]
        if not cookies:
            return 0
        try:
            await context.add_cookies(cookies)  # type: ignore[arg-type]
        except Exception as err:  # noqa: BLE001 - 坏 cookie 字段（ValueError）也按未登录继续
            LOGGER.warning("注入登录态 cookie 失败（按未登录继续）：%s", err)
            return 0
        LOGGER.debug("已注入登录态 cookie %d 条（%s）", len(cookies), path)
        return len(cookies)

    @staticmethod
    def _cleanup_tmp(tmp_path: Path | None) -> None:
        """删掉导出失败的临时文件（删不掉也不影响主流程）。"""
        if tmp_path is None:
            return
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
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
