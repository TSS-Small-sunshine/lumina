"""单课时真机验证 CLI（T12）：打开课程播放页 → 识别课型 → 采目录 → 选课时 → 播完这一节。

用法（在仓库根执行）::

    # 1) 先干跑：只激活课时、不碰播放器，验证「进得去、选得中」
    uv run python tools/learn_one.py --url "<课程播放页 URL>" --lesson 1.1.1 --dry-run

    # 2) 真播：静音 + 1.8 倍速把这节播到平台 100%
    uv run python tools/learn_one.py --url "<课程播放页 URL>" --lesson 1.1.1

    # 不给 --lesson：默认取第一节待学课时（都完成了就取第 0 节）
    uv run python tools/learn_one.py --url "<课程播放页 URL>"

本 CLI 只做**编排**：已冻结的能力直接复用，内核逻辑一行都不重写::

    会话/登录态  → core.session.BrowserSession + core.auth（probe_login / wait_for_login / save_login_state）
    课型/目录    → core.platform.registry.build_default_registry + adapter.catalog
    播完一节     → core.playback.lesson_runner.learn_lesson（事件走 core.events）

参数语义：

* ``--lesson`` 纯数字 = 目录内**扁平序号（0 起）**；含点号 = 平台 ``sort_no``（如 ``1.1.1``）；
* ``--dry-run`` 只做 ``adapter.activate`` + 轮询 ``adapter.is_active``（上限 15s），不碰播放器；
  输出会区分 **already-active**（点击前目标就是 current，没有点击）与 **activated**
  （点击后 current 真的移到目标）——旧版把前者报成「激活成功」是假阳性；
* ``--rate`` 交给 ``PlaybackConfig`` 夹进 0.5~1.8（需求 C1），超界不报错、只夹取并打印实际值；
* ``--no-mute`` 只影响播放期是否静音（默认静音，避免打扰）。

产物（``--out``，默认仓库下 ``_诊断/learn-<时间戳>/``）：

* ``events.jsonl`` —— 与 UI / 诊断包同一份事件契约（:mod:`core.events`，一行一条）；
  控制台同时打一份「简洁一行」的副本。dry-run 不播放，所以不写事件文件。

退出码：0 完成；1 其它错误（参数/浏览器/页面等）；2 需要登录但等待超时；
3 课型未识别；4 目录里找不到指定课时；5 学习失败（非 COMPLETED，含 dry-run 激活失败）。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Final, Protocol

_REPO_ROOT: Final = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from core.auth import (  # noqa: E402
    LoginState,
    LoginTimeoutError,
    probe_login,
    save_login_state,
    wait_for_login,
)
from core.diagnose.snapshot import redact_url  # noqa: E402
from core.events import CallbackSink, EventSink, EventUnion  # noqa: E402
from core.platform.adapters.wisdom import ActivateOutcome  # noqa: E402
from core.platform.base import Catalog, CourseAdapter, Lesson  # noqa: E402
from core.platform.registry import (  # noqa: E402
    DEFAULT_ADAPTER_IDS,
    Registry,
    build_default_registry,
)
from core.playback.lesson_runner import (  # noqa: E402
    LessonOutcome,
    LessonStatus,
    PlaybackConfig,
    learn_lesson,
)
from core.session import (  # noqa: E402
    DEFAULT_PROFILE_DIR,
    BrowserSession,
    SessionConfig,
    default_state_path,
)

__all__ = [
    "DRY_RUN_WAIT_S",
    "EVENTS_FILENAME",
    "EXIT_ERROR",
    "EXIT_LEARN_FAILED",
    "EXIT_LESSON_NOT_FOUND",
    "EXIT_LOGIN_TIMEOUT",
    "EXIT_OK",
    "EXIT_UNRECOGNIZED",
    "build_parser",
    "main",
    "run_learn",
]

#: 成功：课时激活成功（dry-run）或播到平台 100%。
EXIT_OK: Final = 0
#: 其它错误：参数非法、浏览器起不来、课程页打不开、目录采集失败等。
EXIT_ERROR: Final = 1
#: 需要登录但等待人工登录超时（含 --headless 下无法人工登录）。
EXIT_LOGIN_TIMEOUT: Final = 2
#: 课型未识别：URL 没命中任何已知课型。
EXIT_UNRECOGNIZED: Final = 3
#: 目录里找不到 --lesson 指定的课时。
EXIT_LESSON_NOT_FOUND: Final = 4
#: 学习失败：learn_lesson 结论非 COMPLETED，或 dry-run 没能激活课时。
EXIT_LEARN_FAILED: Final = 5

#: 人工登录等待上限（秒），与 core.auth.DEFAULT_LOGIN_TIMEOUT_S 对齐。
DEFAULT_LOGIN_TIMEOUT_S: Final = 300.0
#: 默认倍速（需求 C1：≤1.8；再大会被 PlaybackConfig 夹回去）。
#: 2026-12-16 真机结论：平台进度按**墙钟**计，1.8 下 lag 很快到 20% 触发降速、回退次数更多，
#: 总墙钟并不会比 1.5 快；默认改 1.5（`--rate` 可覆盖，自适应对齐仍会按 lag 降到 1.0）。
DEFAULT_RATE: Final = 1.5
#: dry-run 轮询 is_active 的上限（秒）。
DRY_RUN_WAIT_S: Final = 15.0
#: dry-run 轮询间隔（秒）。
DRY_RUN_POLL_S: Final = 0.25
#: 打开课程页的导航上限（毫秒；与 probe_catalog 的 COURSE_NAV_TIMEOUT_MS 一致）。
COURSE_NAV_TIMEOUT_MS: Final = 45_000

#: 打开课程页的最大尝试次数。登录探针把页面带到学生首页后，首页 SPA 有时还会再跳一次
#: （首页 → 登录域 → 首页），正好和我们的 goto 撞上，Playwright 会抛
#: `Navigation ... is interrupted by another navigation`；等它跳完再重试即可。
COURSE_NAV_ATTEMPTS: Final = 4

#: 被自身跳转打断后的基础等待（秒），按尝试次数线性放大。
COURSE_NAV_RETRY_S: Final = 1.5
#: 默认输出根目录（相对仓库根；``_诊断/`` 属于项目容器层，不进仓库）。
DEFAULT_OUT_ROOT: Final = _REPO_ROOT / "_诊断"
#: 事件文件名（与 UI / 诊断包同一份 JSONL 契约）。
EVENTS_FILENAME: Final = "events.jsonl"
#: 打开课程页后的稳定等待（秒）：等 SPA 目录渲染出来再采。
_PAGE_SETTLE_S: float = 2.5
#: 登录探针的稳定等待（秒）；单测把它 patch 成 0 提速。
_PROBE_SETTLE_S: float = 1.5
#: 结束时回显最后 N 条事件。
_TAIL_EVENTS: Final = 3
#: 找不到课时时最多回显多少个 sort_no。
_SORT_NO_PREVIEW: Final = 10
#: 目录采集的最多尝试次数（SPA 首屏慢时重试；每次都在上限内）。
CATALOG_ATTEMPTS: Final = 3
#: 目录采集失败后的重试间隔（秒）。
CATALOG_RETRY_S: float = 2.0


class _SessionLike(Protocol):
    """CLI 用到的会话能力（BrowserSession 与单测桩都满足）。"""

    @property
    def page(self) -> object:
        """主页面。"""

    @property
    def browser_version(self) -> str | None:
        """浏览器版本号。"""

    async def open(self) -> object:
        """打开浏览器。"""

    async def close(self) -> None:
        """关闭浏览器。"""

    async def save_state(self) -> int:
        """导出登录态（storage_state）。"""


#: 会话工厂：生产用 BrowserSession，单测注入假会话（不发真浏览器）。
SessionFactory = Callable[[SessionConfig], _SessionLike]
#: 单课时学习函数：生产用 core.playback.lesson_runner.learn_lesson，单测注入假实现。
LearnFn = Callable[
    [object, CourseAdapter, Lesson, PlaybackConfig, EventSink], Awaitable[LessonOutcome]
]


def _make_output_safe() -> None:
    """把 stdout/stderr 改成 errors=replace（Windows 控制台 GBK 不会打断流程）。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(errors="replace")
        except (ValueError, OSError):
            continue


def _print(message: str = "") -> None:
    """统一输出（flush，长时间步骤里也能及时看到进度）。"""
    print(message, flush=True)


def _page_url(page: object) -> str:
    """读页面 URL（异常时返回空串，不打断流程）。"""
    try:
        return str(getattr(page, "url", "") or "").strip()
    except Exception:
        return ""


def _injected_count(session: object) -> int:
    """读本次启动从 storage_state 注入的 cookie 条数（桩会话没有该属性时算 0）。"""
    value = getattr(session, "state_cookies_loaded", 0)
    return value if isinstance(value, int) else 0


def _resolve_path(raw: Path | None, default: Path) -> Path:
    """相对路径按仓库根解析（保证从任意 cwd 跑都落到同一处）。"""
    if raw is None:
        return default
    return raw if raw.is_absolute() else (_REPO_ROOT / raw)


def _resolve_output_dir(raw: Path | None) -> Path:
    """输出目录：默认仓库下 ``_诊断/learn-<时间戳>``。"""
    if raw is not None:
        return _resolve_path(raw, DEFAULT_OUT_ROOT)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return DEFAULT_OUT_ROOT / f"learn-{stamp}"


def _tick_printer(total_s: float) -> Callable[[float, str], None]:
    """wait_for_login 的进度回调：每约 10s 打一行剩余时间（等待上限一个都不省）。"""
    last = {"elapsed": -1.0}

    def tick(elapsed: float, current_url: str) -> None:
        if elapsed - last["elapsed"] < 10.0 and elapsed > 0:
            return
        last["elapsed"] = elapsed
        remaining = max(total_s - elapsed, 0.0)
        where = redact_url(current_url) or "未知地址"
        _print(f"    ... 等待登录中：已等 {elapsed:.0f}s / 剩余 {remaining:.0f}s（当前 {where}）")

    return tick


def build_parser() -> argparse.ArgumentParser:
    """CLI 参数定义（``--help`` 即验收项）。"""
    epilog = "\n".join(
        [
            "退出码：0=完成；1=其它错误；2=需要登录但等待超时；3=课型未识别；",
            "        4=课时未找到；5=学习失败（含 dry-run 激活失败）。",
            "示例：",
            "  uv run python tools/learn_one.py --url <课程播放页 URL> --lesson 1.1.1 --dry-run",
            "  uv run python tools/learn_one.py --url <课程播放页 URL> --lesson 1.1.1",
        ]
    )
    parser = argparse.ArgumentParser(
        prog="python tools/learn_one.py",
        description=(
            "单课时真机验证：开会话 → 登录探针 → 识别课型 → 采目录 → 选课时 → "
            "dry-run 只激活 / 真播用 learn_lesson 播到平台 100%。"
        ),
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--url", default=None, metavar="URL", help="课程播放页 URL（必填；缺了以退出码 1 结束）")
    parser.add_argument(
        "--profile",
        type=Path,
        default=None,
        help="用户数据目录（默认仓库下 userdata/browser-profile；相对路径按仓库根解析）",
    )
    parser.add_argument(
        "--state",
        type=Path,
        default=None,
        help="登录态文件（默认按 --profile 推导：userdata/<profile 目录名>-storage.json）",
    )
    parser.add_argument(
        "--lesson",
        default=None,
        metavar="序号|sort_no",
        help=(
            "目标课时：纯数字=目录内扁平序号（0 起）；含点号=平台 sort_no（如 1.1.1）；"
            "不给=第一节待学课时（都完成了就取第 0 节）"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只激活课时（activate + 轮询 is_active），不播放",
    )
    parser.add_argument(
        "--channel",
        choices=("msedge", "chrome"),
        default="msedge",
        help="浏览器通道（默认 msedge；也可 chrome）",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="无头模式；需要人工登录时不可用（会以退出码 2 退出）",
    )
    parser.add_argument(
        "--login-timeout",
        "--wait-login",
        dest="login_timeout",
        type=float,
        default=DEFAULT_LOGIN_TIMEOUT_S,
        metavar="SECONDS",
        help="等待人工登录的秒数上限（默认 300）",
    )
    parser.add_argument(
        "--rate",
        type=float,
        default=DEFAULT_RATE,
        help="倍速（默认 1.5；交给 PlaybackConfig 夹进 0.5~1.8；平台按墙钟计时，调高不会更省时间）",
    )
    parser.add_argument("--no-mute", action="store_true", help="不静音（默认静音播放）")
    parser.add_argument(
        "--log-level",
        default="INFO",
        metavar="LEVEL",
        help="日志级别（DEBUG/INFO/WARNING/ERROR，默认 INFO）；core 层诊断行（倍速/自愈/人工等待）靠它输出",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="输出目录（默认仓库下 _诊断/learn-<时间戳>）",
    )
    return parser


def _validate_args(args: argparse.Namespace) -> str | None:
    """参数校验：返回错误文案；``None`` 表示通过。"""
    raw_url = getattr(args, "url", None)
    if raw_url is None or not str(raw_url).strip():
        return "必须给 --url（课程播放页链接；示例见 --help 结尾）"
    url = str(raw_url).strip()
    if not url.lower().startswith(("http://", "https://")):
        return f"--url 不是合法 http(s) 链接：{raw_url}"
    if args.login_timeout <= 0:
        return f"--login-timeout 必须为正数：{args.login_timeout}"
    if args.rate <= 0:
        return f"--rate 必须为正数：{args.rate}"
    raw_lesson = getattr(args, "lesson", None)
    if raw_lesson is not None and not str(raw_lesson).strip():
        return "--lesson 不能是空字符串（纯数字=序号 0 起；含点号=sort_no，如 1.1.1）"
    return None


def _format_progress(value: float | None) -> str:
    """进度 → 人话（读不到就说读不到，绝不用 0 冒充：base.PlatformProgress 约定）。"""
    return "读不到" if value is None else f"{value:.1f}%"


def _format_lesson(lesson: Lesson) -> str:
    """课时 → 一行摘要（序号 / sort_no / 标题 / 时长 / 平台进度 / 完成标记）。"""
    parts = [f"#{lesson.index}"]
    if lesson.sort_no:
        parts.append(lesson.sort_no)
    parts.append(lesson.title)
    if lesson.duration_s is not None:
        parts.append(f"{lesson.duration_s / 60:.1f} 分钟")
    parts.append(f"平台 {_format_progress(lesson.platform_progress)}")
    if lesson.is_complete:
        parts.append("平台上已完成")
    return " · ".join(parts)


def _preview_sort_nos(lessons: Sequence[Lesson]) -> str:
    """可用 sort_no 预览（前 10 个；没有 sort_no 的用 ``#序号`` 占位）。"""
    shown = [lesson.sort_no or f"#{lesson.index}" for lesson in lessons[:_SORT_NO_PREVIEW]]
    return "、".join(shown) if shown else "（目录为空）"


def _select_lesson(lessons: Sequence[Lesson], raw: str | None) -> Lesson | None:
    """按 ``--lesson`` 选课时；返回 ``None`` 表示选不到（空目录也算选不到）。

    规则（与模块 docstring 的参数语义一致）：

    * 不给 ``--lesson``：第一节待学课时；都完成了就取第 0 节（复习单节也用得上）；
    * 纯数字：目录内扁平序号（0 起），越界返回 ``None``；
    * 含点号（或非纯数字）：平台 ``sort_no`` 精确匹配（如 ``1.1.1``）。
    """
    if not lessons:
        return None
    text = "" if raw is None else str(raw).strip()
    if not text:
        for lesson in lessons:
            if lesson.is_pending:
                return lesson
        return lessons[0]
    if text.isdigit():
        index = int(text)
        return lessons[index] if 0 <= index < len(lessons) else None
    for lesson in lessons:
        if lesson.sort_no == text:
            return lesson
    return None


def _describe_event(event: EventUnion) -> str:
    """事件 → 控制台一行摘要（字段按 kind 取，缺就省略，绝不抛）。"""
    kind = event.kind
    index = getattr(event, "lesson_index", None)
    where = f"#{index} " if isinstance(index, int) else ""
    title = getattr(event, "lesson_title", "") or ""
    if kind == "lesson.start":
        return f"lesson.start {where}{title}"
    if kind == "lesson.retry":
        attempt = getattr(event, "attempt", "?")
        budget = getattr(event, "budget_left", "?")
        reason = getattr(event, "reason", "")
        return f"lesson.retry {where}第 {attempt} 次（预算剩 {budget}）：{reason}"
    if kind == "lesson.done":
        percent = getattr(event, "platform_progress", None)
        duration = getattr(event, "duration_s", None)
        return f"lesson.done {where}{title} 平台 {_format_progress(percent)} 视频 {duration}s"
    if kind == "lesson.failed":
        reason = getattr(event, "reason", "")
        detail = getattr(event, "detail", "") or ""
        return f"lesson.failed {where}{reason} {detail}".rstrip()
    if kind == "overlay.detected":
        overlay_kind = getattr(event, "overlay_kind", "")
        action = getattr(event, "action", "")
        return f"overlay.detected {overlay_kind} action={action}"
    if kind == "human.required":
        reason = getattr(event, "reason", "")
        timeout_s = getattr(event, "timeout_s", None)
        return f"human.required {reason}（上限 {timeout_s}s）"
    if kind == "session.started":
        browser = getattr(event, "browser", "")
        return f"session.started {browser}"
    if kind == "auth.probe":
        valid = getattr(event, "valid", "?")
        return f"auth.probe valid={valid}"
    if kind == "catalog.detected":
        platform_id = getattr(event, "platform_id", "")
        count = getattr(event, "lesson_count", "?")
        return f"catalog.detected {platform_id} 课时 {count} 条"
    if kind == "course.done":
        completed = getattr(event, "completed", "?")
        total = getattr(event, "total", "?")
        return f"course.done 完成 {completed}/{total}"
    if kind == "run.finished":
        done = getattr(event, "lessons_done", "?")
        failed = getattr(event, "lessons_failed", "?")
        return f"run.finished 完成 {done} 失败 {failed}"
    return kind


class _EventLog:
    """把事件同时打到控制台（简洁一行）与 ``events.jsonl``（与 UI 同一份契约）。"""

    __slots__ = ("_events", "_handle", "path")

    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = path.open("w", encoding="utf-8", newline="\n")
        self._events: list[EventUnion] = []

    def emit(self, event: EventUnion) -> None:
        """落一行 JSONL + 打一行控制台（每行 flush，崩溃前的证据也已落盘）。"""
        self._events.append(event)
        self._handle.write(event.to_jsonl() + "\n")
        self._handle.flush()
        _print(f"  · {_describe_event(event)}")

    def sink(self) -> CallbackSink:
        """事件出口（传给 learn_lesson 的 EventSink）。"""
        return CallbackSink(self.emit)

    def tail(self, count: int = _TAIL_EVENTS) -> tuple[EventUnion, ...]:
        """最近 N 条事件（结束回显用）。"""
        return tuple(self._events[-count:]) if count > 0 else ()

    def close(self) -> None:
        """关闭文件（重复调用安全）。"""
        try:
            self._handle.close()
        except OSError:
            pass

    def __len__(self) -> int:
        return len(self._events)


def _print_catalog(catalog: Catalog) -> None:
    """打印目录概览：课时总数 + 前 3 条（真机验收第一眼就看这几行）。"""
    course = f"（课程：{catalog.course_title}）" if catalog.course_title else ""
    _print(f"  课时总数：{len(catalog.lessons)}{course}")
    for lesson in catalog.lessons[:3]:
        _print(f"    · {_format_lesson(lesson)}")
    if len(catalog.lessons) > 3:
        rest = len(catalog.lessons) - 3
        _print(f"    ...（其余 {rest} 条省略；用 --lesson 指定目标）")


def _detect_adapter(registry: Registry, urls: Sequence[str]) -> CourseAdapter | None:
    """按「当前页面 URL → 用户给的 URL」依次识别课型；都没命中返回 ``None``。

    先看页面当前 URL，是因为进课后可能落到播放域；再退回用户给的 URL，避免 SPA
    跳转把课型特征丢了就误判「未识别」。
    """
    for url in urls:
        if not url:
            continue
        adapter = registry.detect(url)
        if adapter is not None:
            return adapter
    return None


async def _collect_catalog(adapter: CourseAdapter, page: object) -> Catalog:
    """采目录：SPA 首屏没渲染好时有限重试（次数与间隔都有上限，需求 D3）。

    ``NotImplementedError`` 立刻上抛（适配器还没实现，重试没意义）。
    """
    for attempt in range(1, CATALOG_ATTEMPTS + 1):
        try:
            return await adapter.catalog(page)
        except NotImplementedError:
            raise
        except Exception as err:
            if attempt >= CATALOG_ATTEMPTS:
                raise
            _print(
                f"  ! 目录采集第 {attempt}/{CATALOG_ATTEMPTS} 次失败"
                f"（{type(err).__name__}），{CATALOG_RETRY_S:g}s 后重试"
            )
            await asyncio.sleep(CATALOG_RETRY_S)
    raise RuntimeError("目录采集重试次数非法：CATALOG_ATTEMPTS 必须 >= 1")


async def _ensure_login(
    page: object, session: _SessionLike, timeout_s: float, headless: bool
) -> int | None:
    """确保登录态可用：已登录直接返回；需要登录则提示人工登录并有限等待。

    Returns:
        ``None`` = 可以继续；否则是退出码（目前只有 :data:`EXIT_LOGIN_TIMEOUT`）。
    """
    probe = await probe_login(page, settle_s=_PROBE_SETTLE_S)
    _print(f"  登录态：{probe.state.value}（探针 {probe.elapsed_s:.1f}s）— {probe.evidence}")
    if probe.is_logged_in:
        return None
    if probe.state is LoginState.UNKNOWN:
        _print("  ! 登录态判不出来，先继续；若页面跳到登录页，会再给一次人工登录机会。")
        return None
    if headless:
        _print(f"  [X] 需要登录，但 --headless 模式没法人工登录（退出码 {EXIT_LOGIN_TIMEOUT}）。")
        _print("      去掉 --headless 重跑一次，在打开的浏览器窗口里手动完成登录。")
        return EXIT_LOGIN_TIMEOUT
    _print("  " + "=" * 64)
    _print("  需要人工登录智慧树（本工具不填账号密码、不点提交）：")
    _print("    1) 在刚打开的浏览器窗口里手动登录（推荐扫码）；")
    _print("    2) 登录成功后不用管，脚本会自动继续；")
    _print(f"    3) 最多等 {timeout_s:g} 秒，超时退出码={EXIT_LOGIN_TIMEOUT}。")
    _print("  " + "=" * 64)
    try:
        done = await wait_for_login(page, timeout_s, on_tick=_tick_printer(timeout_s))
    except LoginTimeoutError as err:
        _print(f"  [X] {err}")
        return EXIT_LOGIN_TIMEOUT
    _print(f"  [OK] {done.evidence}")
    saved = await save_login_state(session)
    _print(f"  登录态已保存（{saved} 条）：关键 cookie 是 session cookie，关窗即丢，已落 storage_state")
    return None


async def _settle_page(page: object, timeout_ms: int = 8000) -> None:
    """尽力等当前页把自身的跳转走完（失败忽略：页面可能已经在目标地址）。"""
    try:
        await page.wait_for_load_state("load", timeout=timeout_ms)  # type: ignore[attr-defined]
    except Exception:
        return


async def _open_course_page(page: object, url: str) -> bool:
    """直连课程播放页并等 SPA 渲染；失败返回 ``False``（调用方给退出码 1）。

    登录探针会把页面带到学生首页；首页 SPA 常在这之后**再跳一次**（首页 → 登录域 → 首页）。
    这次跳转如果正好和我们的 ``goto`` 撞上，Playwright 抛
    ``Navigation ... is interrupted by another navigation``（真机 2026-12-16 01:00 复现）。
    所以这里先等页面稳定，再重试若干次；只有非「被自身跳转打断」的错误才立即失败。
    """
    await _settle_page(page)
    last_error: BaseException | None = None
    for attempt in range(1, COURSE_NAV_ATTEMPTS + 1):
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=COURSE_NAV_TIMEOUT_MS)  # type: ignore[attr-defined]
        except Exception as err:
            last_error = err
            message = str(err)
            if "interrupted by another navigation" in message and attempt < COURSE_NAV_ATTEMPTS:
                delay = COURSE_NAV_RETRY_S * attempt
                _print(
                    f"  ! 第 {attempt}/{COURSE_NAV_ATTEMPTS} 次打开课程页被页面自身跳转打断，"
                    f"{delay:g}s 后重试（首页 SPA 还在跳）"
                )
                await asyncio.sleep(delay)
                await _settle_page(page)
                continue
            _print(f"  [X] 打开课程页失败：{type(err).__name__}: {err}")
            return False
        if last_error is not None:
            _print(f"  [OK] 第 {attempt} 次重试后成功打开课程页")
        last_error = None
        break
    if last_error is not None:
        _print(f"  [X] 打开课程页失败（已重试 {COURSE_NAV_ATTEMPTS} 次）：{last_error}")
        return False
    if _PAGE_SETTLE_S > 0:
        await asyncio.sleep(_PAGE_SETTLE_S)
    current = redact_url(_page_url(page)) or "未知地址"
    _print(f"  当前页面：{current}")
    return True


def _activation_label(result: object) -> str | None:
    """识破适配器 ``activate()`` 的返回值：wisdom 返回 :class:`ActivateOutcome`，其余返回 None。"""
    value = getattr(result, "value", None)
    if value == ActivateOutcome.ALREADY_ACTIVE.value:
        return ActivateOutcome.ALREADY_ACTIVE.value
    if value == ActivateOutcome.ACTIVATED.value:
        return ActivateOutcome.ACTIVATED.value
    return None


async def _dry_run(
    page: object, adapter: CourseAdapter, lesson: Lesson, wait_s: float = DRY_RUN_WAIT_S
) -> int:
    """只做 activate + 轮询 is_active（上限 ``wait_s`` 秒），不碰播放器。

    输出必须区分两种「成功」：

    * **already-active**：点击前目标就是 current —— 没有点击，也就没验证「点击→current 迁移」，
      旧版把这种情况报成「激活成功」是假阳性（1.1.1 的 0.1s「成功」就是这么来的）；
    * **activated**：点击后 current 真的移到了目标课时。
    """
    _print(f"[5/6] dry-run：只激活课时，不播放（先判是否本来就是当前课时，上限 {wait_s:g}s）")
    started = time.monotonic()
    already = False
    try:
        already = await adapter.is_active(page, lesson)
    except Exception as err:
        _print(f"  ! 点击前 is_active 读失败（按未激活继续）：{type(err).__name__}: {err}")
    if already:
        _print("  [OK] 目标课时在**点击前**就是当前课时（already-active）：本次没有点击，也没有验证点击链路。")
        _print("       （旧版本把这种情况报成『激活成功』是假阳性；要验证点击链路，请换一个不是当前课时的目标）")
        return EXIT_OK
    activate_error: BaseException | None = None
    label: str | None = None
    try:
        label = _activation_label(await adapter.activate(page, lesson))
    except Exception as err:
        activate_error = err
        _print(f"  ! activate 抛异常：{type(err).__name__}: {err}")
    elapsed = time.monotonic() - started
    if label == ActivateOutcome.ACTIVATED.value:
        _print(f"  [OK] 课时已激活（点击后 current 移到目标课时，用时 {elapsed:.1f}s）")
        _print("  dry-run 到此为止：没碰播放器；确认没问题就去掉 --dry-run 真播。")
        return EXIT_OK
    if label == ActivateOutcome.ALREADY_ACTIVE.value:
        _print("  [OK] 目标课时在点击前就是当前课时（already-active）：没有点击，也没有验证点击链路。")
        return EXIT_OK
    # 其它适配器没有返回激活结果（协议是 None）：沿用「轮询 is_active 确认」的老路径。
    deadline = started + max(wait_s, 0.0)
    active = False
    poll_error: BaseException | None = None
    while True:
        try:
            active = await adapter.is_active(page, lesson)
        except Exception as err:
            poll_error = err
            _print(f"  ! is_active 抛异常：{type(err).__name__}: {err}")
            break
        if active or activate_error is not None:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            break
        await asyncio.sleep(min(DRY_RUN_POLL_S, remaining))
    elapsed = time.monotonic() - started
    if active:
        _print(f"  [OK] 课时已激活（current 标记已出现，用时 {elapsed:.1f}s）")
        _print("  dry-run 到此为止：没碰播放器；确认没问题就去掉 --dry-run 真播。")
        return EXIT_OK
    if activate_error is not None:
        reason = f"activate 抛异常：{type(activate_error).__name__}"
    elif poll_error is not None:
        reason = f"is_active 读不到：{type(poll_error).__name__}"
    else:
        reason = f"{wait_s:g}s 内没有出现 active 标记（current）"
    _print(f"  [X] dry-run 失败（退出码 {EXIT_LEARN_FAILED}）：{reason}")
    return EXIT_LEARN_FAILED


def _print_outcome(outcome: LessonOutcome, log: _EventLog) -> None:
    """打印 LessonOutcome 全字段 + 最后 3 条事件（任务要求的收尾证据）。"""
    verdict = "成功" if outcome.ok else "失败"
    reason = outcome.reason or "（无）"
    _print("")
    _print(f"[6/6] 结论：{outcome.status.value}")
    _print(f"  成败：{verdict}")
    _print(f"  原因：{reason}")
    _print(f"  耗时：{outcome.elapsed_s:.1f}s")
    _print(f"  回退：{outcome.retries} 次")
    _print(f"  平台进度：{_format_progress(outcome.platform_progress)}")
    _print(f"  事件：{len(log)} 条 → {log.path}")
    tail = log.tail(_TAIL_EVENTS)
    if tail:
        _print(f"  最后 {len(tail)} 条事件：")
        for event in tail:
            _print(f"    {_describe_event(event)}")


async def _play_one(
    page: object,
    adapter: CourseAdapter,
    lesson: Lesson,
    args: argparse.Namespace,
    out_dir: Path,
    learner: LearnFn,
) -> int:
    """真播：learn_lesson 播到平台 100%，事件同时落 events.jsonl 与控制台。"""
    config = PlaybackConfig(mute=not args.no_mute, rate=args.rate)
    rate_note = ""
    if abs(config.rate - float(args.rate)) > 1e-9:
        rate_note = f"（--rate {args.rate:g} 已夹到 0.5~1.8）"
    _print(
        f"[5/6] 播放：mute={config.mute} rate={config.rate:g}{rate_note} "
        f"stall_s={config.stall_s:g} retry_budget={config.retry_budget}"
    )
    log = _EventLog(out_dir / EVENTS_FILENAME)
    try:
        try:
            outcome = await learner(page, adapter, lesson, config, log.sink())
        except Exception as err:
            _print(f"  [X] 播放期出现未分类异常：{type(err).__name__}: {err}")
            return EXIT_ERROR
        _print_outcome(outcome, log)
        return EXIT_OK if outcome.status is LessonStatus.COMPLETED else EXIT_LEARN_FAILED
    finally:
        log.close()


async def run_learn(
    args: argparse.Namespace,
    *,
    session_factory: SessionFactory | None = None,
    registry: Registry | None = None,
    learner: LearnFn | None = None,
) -> int:
    """主流程（返回退出码；所有异常都转成可读输出，不往上抛）。

    Args:
        args: CLI 解析出来的参数（:func:`build_parser`）。
        session_factory: 会话工厂（单测注入假会话，完全不启动浏览器）。
        registry: 课型注册表（单测注入假注册表 / 假适配器）。
        learner: 单课时学习函数（单测注入假 learn_lesson，不碰播放器）。
    """
    _make_output_safe()
    error = _validate_args(args)
    if error is not None:
        _print(f"[X] {error}")
        return EXIT_ERROR
    out_dir = _resolve_output_dir(args.out)
    # core 层的诊断（rate= / 播放自愈 / 人工等待）只走 LOGGER，先把它接出来（2026-12-16 真机反馈）。
    from core.run_logging import setup_logging

    setup_logging(out_dir / "run.log", level=str(getattr(args, "log_level", "INFO")))
    _print(f"  日志：{out_dir / 'run.log'}（level={getattr(args, 'log_level', 'INFO')}）")
    profile_dir = _resolve_path(args.profile, DEFAULT_PROFILE_DIR)
    state_path = _resolve_path(args.state, default_state_path(profile_dir))
    adapter_registry = registry or build_default_registry()
    learn = learner or learn_lesson
    factory: SessionFactory = session_factory or BrowserSession
    out_dir.mkdir(parents=True, exist_ok=True)
    _print(f"输出目录：{out_dir}")
    _print(f"用户数据目录：{profile_dir}")
    _print(f"登录态文件：{state_path}")
    session_config = SessionConfig(
        profile_dir=profile_dir,
        channel=args.channel,
        headless=args.headless,
        state_path=state_path,
    )
    try:
        session = factory(session_config)
    except Exception as err:
        _print(f"[X] 创建浏览器会话失败：{type(err).__name__}: {err}")
        return EXIT_ERROR
    try:
        await session.open()
        page = session.page
        version = session.browser_version or "未知"
        _print(
            f"[1/6] 浏览器已启动：channel={args.channel} headless={args.headless} "
            f"版本={version}"
        )
        injected = _injected_count(session)
        _print(f"  登录态注入 {injected} 条（{state_path}）")
        if injected == 0:
            _print("  （没有可复用的登录态：首次登录成功后会写入该文件）")
        _print("[2/6] 登录态探针（学生端首页）")
        login_code = await _ensure_login(page, session, args.login_timeout, args.headless)
        if login_code is not None:
            return login_code
        _print("[3/6] 打开课程播放页并识别课型")
        target_url = str(args.url).strip()
        _print(f"  目标：{redact_url(target_url)}")
        if not await _open_course_page(page, target_url):
            return EXIT_ERROR
        adapter = _detect_adapter(adapter_registry, (_page_url(page), target_url))
        if adapter is None:
            known = "、".join(DEFAULT_ADAPTER_IDS)
            _print(f"[X] 课型未识别（退出码 {EXIT_UNRECOGNIZED}）：URL 没命中任何已知课型。")
            _print(f"    已知课型：{known}")
            _print("    目前只有 wisdom（智慧共享课新版目录）打通了播放，其余适配器还是空实现。")
            return EXIT_UNRECOGNIZED
        _print(f"  课型：{adapter.id} · {adapter.display_name}")
        _print("[4/6] 采集目录并选课时")
        try:
            catalog = await _collect_catalog(adapter, page)
        except NotImplementedError as err:
            _print(f"[X] 该课型适配器还没实现（退出码 {EXIT_ERROR}）：{err}")
            _print("    首发只在 wisdom 上跑通；换一门共享课，或等适配器补齐。")
            return EXIT_ERROR
        except Exception as err:
            _print(f"[X] 目录采集失败（退出码 {EXIT_ERROR}）：{type(err).__name__}: {err}")
            return EXIT_ERROR
        _print_catalog(catalog)
        lesson = _select_lesson(catalog.lessons, args.lesson)
        if lesson is None:
            wanted = "(默认待学)" if args.lesson is None else str(args.lesson)
            preview = _preview_sort_nos(catalog.lessons)
            _print(f"[X] 目录里找不到课时 {wanted}（退出码 {EXIT_LESSON_NOT_FOUND}）。")
            _print(f"    可用 sort_no（前 {_SORT_NO_PREVIEW} 个）：{preview}")
            _print("    （--lesson 纯数字=扁平序号 0 起；含点号=sort_no，如 1.1.1）")
            return EXIT_LESSON_NOT_FOUND
        _print(f"  目标课时：{_format_lesson(lesson)}")
        if args.dry_run:
            return await _dry_run(page, adapter, lesson)
        return await _play_one(page, adapter, lesson, args, out_dir, learn)
    except Exception as err:
        _print(f"[X] 运行失败：{type(err).__name__}: {err}")
        return EXIT_ERROR
    finally:
        await session.close()


def main(argv: Sequence[str] | None = None) -> int:
    """CLI 入口：解析参数并跑一次单课时验证。"""
    _make_output_safe()
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        return asyncio.run(run_learn(args))
    except KeyboardInterrupt:
        _print("已取消。")
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
