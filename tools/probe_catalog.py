"""课程页探测 CLI（v2：从首页按名进入 + 导航校验 + iframe 遍历 + DOM 候选导出）。

用法（在仓库根执行）::

    # 从学生端首页按课程名进入（推荐；会打印首页课程列表）
    uv run python tools/probe_catalog.py --enter-by-name "舌尖上的云南"

    # 不知道名字时按序号进入（--course-index 对应列表里的 #N）
    uv run python tools/probe_catalog.py --course-index 0

    # 直连课程页（保留旧行为；仍做导航校验，被弹回首页/登录页会以退出码 4 结束）
    uv run python tools/probe_catalog.py --url "<课程页 URL>"

v3 修的两件事（2026-12-15 第二轮真机证据 ``_诊断/probe-20261215-215302``）：
选中共享课「舌尖上的云南」后连点 3 次都没离开首页（每次约 15s）——点击可能在新
标签页打开播放页，也可能落点不是可点区域。这一版：

1. **双跳转监听**：点击后同时看同页 URL 与 ``context.pages`` 新增页（新页先等
   ``domcontentloaded``），任一页落进课程域都算进入成功，并把那个 page 作为后续
   探测的 target（``navigation.attempts[].new_page`` 记录是否走了新标签页）；
2. **点击策略退避**：点课程名 → hover 卡片点「继续学习/进入课程」按钮 → 双击封面 →
   直跳 href 的 ``fromUrl`` 入口；每次尝试的 ``strategy`` / URL / 耗时 / 结论都进
   ``navigation.attempts``，全部失败退出码 4 并打印策略清单。

另：新增 ``--popup-wait`` 可调「等新标签页」的毫秒数（默认 3000）。

v2 相比 v1 修的三件事（2026-12-15 第一轮真机事故）：

1. **导航校验**：点击/跳转后必须验证 ``page.url`` 的 host 在课程/播放域；
   不是首页、不是登录域。不满足就重试（最多 3 次尝试），每次 URL/耗时/结论
   都写进 ``catalog.json`` 的 ``navigation.attempts``；最终失败退出码 4。
2. **iframe 遍历**：进入课程页后枚举 ``page.frames``，逐帧跑 5 类课型选择器，
   取命中最多的一帧的结果（融合/共享课目录常在 iframe 里，只看主帧必然 0 命中）。
3. **DOM 候选导出**：写 ``dom_candidates.json``（class 频次 top 80 +
   chapter/lesson/item/study/video/section 关键字 class 的 CSS 路径），供人工定选择器。

产物（输出目录默认 ``_诊断/probe-<时间戳>``）：

* ``homepage.html/.png`` + ``homepage.meta.json`` —— 学生端首页快照（登录后、进课前）；
* ``course.html/.png`` + ``course.meta.json`` —— 课程页快照（进入成功后**立刻**抓，
  避免等到 20 秒超时后页面已经被弹回首页）；内容在 iframe 时另存
  ``course-frame.html``；
* ``catalog.json`` —— 只描述课程页结果（含 frames/navigation/快照索引）；
* ``courses.json`` —— 仅进入模式：首页解析到的分区/课程卡/选中项；
* ``dom_candidates.json`` —— class 频次与关键字 class 的 CSS 路径；
* ``last-attempt.html/.png`` —— 进入失败时最后停在的页面（便于解释退出码 4）。

注意：``*.html`` 是页面原始 DOM，可能含用户名、课程名等个人信息（不含 cookie/密码）；
外发诊断包前请人工过一眼。URL 一律由 :func:`core.diagnose.snapshot.redact_url` 脱敏。

登录态用「持久 profile + storage_state」双保险（``spec/auth.md`` §8）：启动时把
``--state``（默认 ``userdata/<profile 目录名>-storage.json``）里的 cookies 注入，
登录成功后与退出前各导出一次——智慧树关键 cookie 是 session cookie，Chromium
一关就丢，只靠持久 profile 会反复被弹回登录页。

退出码：0 成功；1 其它错误（参数/浏览器等）；2 需要登录但等待超时；
3 已进课程页但 5 类课型一个都没命中；4 没能进入课程页（导航校验失败/被弹回首页）；
5 首页没找到指定课程（--enter-by-name/--course-index 选不中）。
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Protocol

_REPO_ROOT: Final = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from core.auth import (  # noqa: E402
    STUDENT_HOME_URL,
    LoginProbe,
    LoginState,
    LoginTimeoutError,
    classify_login,
    probe_login,
    wait_for_login,
)
from core.diagnose.catalog_spec import (  # noqa: E402
    CATALOG_SPECS,
    DETECT_TIMEOUT_MS,
    detect_catalog,
    resolve_candidate_order,
)
from core.diagnose.course_list import (  # noqa: E402
    COURSE_LIST_JS,
    ENTRY_BUTTON_JS,
    ENTRY_BUTTON_TEXTS,
    ENTRY_MARK_SELECTOR,
    PARTITION_IDS,
    CourseCard,
    CourseList,
    CourseSelectionError,
    PartitionSummary,
    normalize_course_rows,
    parse_course_list,
    select_course,
)
from core.diagnose.course_nav import (  # noqa: E402
    CLICK_STRATEGIES,
    STRATEGY_CLICK_NAME,
    STRATEGY_DBLCLICK_COVER,
    STRATEGY_GOTO_ENTRY,
    STRATEGY_GOTO_URL,
    STRATEGY_HOVER_BUTTON,
    NavAttempt,
    NavVerdict,
    card_selector,
    classify_course_nav,
    describe_strategies,
    describe_strategy,
    strategy_plan,
    summarize_attempts,
)
from core.diagnose.course_probe import (  # noqa: E402
    build_course_document,
    choose_best_frame,
    frames_of,
    poll_catalog_items,
    probe_catalogs_in_frame,
    probe_frames,
)
from core.diagnose.dom_candidates import build_dom_candidates_document  # noqa: E402
from core.diagnose.snapshot import capture, redact_url  # noqa: E402
from core.session import (  # noqa: E402
    DEFAULT_PROFILE_DIR,
    BrowserSession,
    SessionConfig,
    default_state_path,
)

__all__ = [
    "EXIT_COURSE_NOT_FOUND",
    "EXIT_ERROR",
    "EXIT_LOGIN_TIMEOUT",
    "EXIT_NAV_FAILED",
    "EXIT_OK",
    "EXIT_UNRECOGNIZED",
    "EntryOutcome",
    "build_parser",
    "main",
    "run_probe",
]

#: 成功：进入课程页并识别到课型，写出 catalog.json。
EXIT_OK: Final = 0
#: 其它错误（参数非法、浏览器起不来、页面异常等）。
EXIT_ERROR: Final = 1
#: 需要登录但等待超时（或 headless 下无法人工登录）。
EXIT_LOGIN_TIMEOUT: Final = 2
#: 已进课程页，但 5 类课型的选择器一个都没命中。
EXIT_UNRECOGNIZED: Final = 3
#: 没能进入课程页：导航校验失败 / 被弹回首页或登录页 / 重试耗尽。
EXIT_NAV_FAILED: Final = 4
#: 首页里找不到指定课程（--enter-by-name 匹配不到或 --course-index 越界）。
EXIT_COURSE_NOT_FOUND: Final = 5

#: 人工登录等待上限（秒），与 core.auth.DEFAULT_LOGIN_TIMEOUT_S 对齐。
DEFAULT_LOGIN_TIMEOUT_S: Final = 300.0
#: 进课后固定稳定等待（秒）：spec 说上游固定 1500ms 偏激进（timing.yaml SPA_READY_WAIT_MS）。
DEFAULT_PAGE_SETTLE_S: Final = 2.5
#: 进入课程页后观察「有没有被弹回」的时长（秒）。
DEFAULT_HOLD_AFTER_NAV_S: Final = 6.0
#: 等首页课程卡渲染出来的上限（秒；首页列表是异步拉的）。
DEFAULT_CARD_WAIT_S: Final = 15.0
#: 点击/跳转后等 URL 变成课程页的上限（毫秒）。
DEFAULT_NAV_WAIT_MS: Final = 15_000
#: 进入课程页的最多尝试次数（首次 + 2 次重试，任务要求）。
NAV_ATTEMPTS: Final = 3
#: 两次尝试之间的退避（秒）。
NAV_RETRY_BACKOFF_S: Final = 0.5
#: 一次 run 里导航尝试总上限（含探测中被弹回后的重进，防止无限重试）。
NAV_MAX_ATTEMPTS: Final = 12
#: 点击后等新标签页出现的上限（毫秒）：智慧树「进课」常开新标签页（window.open 同步触发，
#: 通常 1s 内就出现；这里留 3s 余量，没等到就交给同页导航校验继续轮询）。
DEFAULT_POPUP_WAIT_MS: Final = 3_000
#: hover 课程卡后等前端渲染出「继续学习」按钮的时间（秒）。
HOVER_SETTLE_S: Final = 0.4
#: 单击卡片的单次超时（毫秒）。
CLICK_TIMEOUT_MS: Final = 5_000
#: 打开课程页/首页的导航上限（毫秒）。
COURSE_NAV_TIMEOUT_MS: Final = 45_000
#: 默认输出根目录（相对仓库根；_诊断/ 属于项目容器层，不进仓库）。
DEFAULT_OUT_ROOT: Final = _REPO_ROOT / "_诊断"
#: 登录探针的稳定等待（秒）；单测把它 patch 成 0 提速。
_PROBE_SETTLE_S: Final = 1.5

_MODE_ENTER_BY_NAME: Final = "enter-by-name"
_MODE_COURSE_INDEX: Final = "course-index"
_MODE_DIRECT_URL: Final = "direct-url"


class _SessionLike(Protocol):
    """CLI 用到的会话能力（BrowserSession 与单测桩都满足）。"""

    @property
    def page(self) -> object:
        """主页面。"""

    @property
    def browser_version(self) -> str | None:
        """浏览器版本。"""

    async def open(self) -> object:
        """打开浏览器。"""

    async def close(self) -> None:
        """关闭浏览器。"""


SessionFactory = Callable[[SessionConfig], _SessionLike]


@dataclass(frozen=True, slots=True)
class EntryOutcome:
    """一次「进入课程页」的结果。"""

    entered: bool
    page: object
    attempts: tuple[NavAttempt, ...]
    selected: CourseCard | None
    final_url: str
    reason: str
    login_required: bool = False


def _make_output_safe() -> None:
    """把 stdout/stderr 改成 errors=replace（Windows 控制台 GBK 不会打断探测）。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(errors="replace")
        except (ValueError, OSError):
            continue


def _print(message: str = "") -> None:
    """统一输出（flush，后台任务里也能及时看到进度）。"""
    print(message, flush=True)


def build_parser() -> argparse.ArgumentParser:
    """CLI 参数定义（--help 即验收项）。"""
    parser = argparse.ArgumentParser(
        prog="python tools/probe_catalog.py",
        description=(
            "课程页探测 v3：从学生端首页进入（点课程名/hover 按钮/双击封面/入口直跳，同步监听新标签页）"
            "或直连 URL → 导航校验 → iframe 遍历探测 5 类课型 → 写 catalog.json / 两份快照 / DOM 候选。"
        ),
        epilog=(
            "退出码：0=成功；1=其它错误；2=需要登录但等待超时；3=已进课程页但课型未命中；"
            "4=没能进入课程页（导航校验失败/被弹回首页）；5=首页没找到指定课程。\n"
            "示例：\n"
            '  uv run python tools/probe_catalog.py --enter-by-name "舌尖上的云南"\n'
            "  uv run python tools/probe_catalog.py --course-index 0\n"
            "  uv run python tools/probe_catalog.py --url <课程页 URL>"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--url", default=None, help="课程播放页 URL（直连模式；与进入模式二选一）")
    parser.add_argument(
        "--enter-by-name",
        default=None,
        metavar="课程名",
        help="从学生端首页按课程名进入（推荐；课程名来自 --help 打印的首页课程列表）",
    )
    parser.add_argument(
        "--course-index",
        type=int,
        default=None,
        metavar="N",
        help="从学生端首页按课程卡序号进入（0 起；对应列表里的 #N）",
    )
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
        help=(
            "登录态 storage_state 文件（默认按 --profile 推导："
            "userdata/<profile 目录名>-storage.json；相对路径按仓库根解析）"
        ),
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="无头模式；需要人工登录时不可用（会以退出码 2 退出）",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="输出目录（默认仓库下 _诊断/probe-<时间戳>）",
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
        "--channel",
        choices=("msedge", "chrome"),
        default="msedge",
        help="浏览器通道（默认 msedge；也可 chrome）",
    )
    parser.add_argument(
        "--settle",
        type=float,
        default=DEFAULT_PAGE_SETTLE_S,
        metavar="SECONDS",
        help="进课后稳定等待秒数（默认 2.5）",
    )
    parser.add_argument(
        "--detect-timeout",
        type=int,
        default=DETECT_TIMEOUT_MS,
        metavar="MS",
        help="等目录 item 出现的超时毫秒数（默认 20000）",
    )
    parser.add_argument(
        "--nav-wait",
        type=int,
        default=DEFAULT_NAV_WAIT_MS,
        metavar="MS",
        help="点击/跳转后等课程页 URL 的上限毫秒数（默认 15000）",
    )
    parser.add_argument(
        "--popup-wait",
        type=int,
        default=DEFAULT_POPUP_WAIT_MS,
        metavar="MS",
        help=(
            f"点击后等新标签页出现的上限毫秒数（默认 {DEFAULT_POPUP_WAIT_MS}；"
            "新页落在课程域即算进入成功）"
        ),
    )
    parser.add_argument(
        "--hold-after-nav",
        type=float,
        default=DEFAULT_HOLD_AFTER_NAV_S,
        metavar="SECONDS",
        help="进入课程页后再观察多久确认没被弹回（默认 6）",
    )
    parser.add_argument(
        "--card-wait",
        type=float,
        default=DEFAULT_CARD_WAIT_S,
        metavar="SECONDS",
        help="等首页课程卡渲染的秒数上限（默认 15）",
    )
    parser.add_argument(
        "--note",
        default="",
        help="写入 catalog.json / meta.json 的备注（不要放凭证）",
    )
    return parser


def _resolve_mode(args: argparse.Namespace) -> str:
    """由参数决定探测模式（调用前已通过校验）。"""
    if args.url:
        return _MODE_DIRECT_URL
    if args.enter_by_name is not None:
        return _MODE_ENTER_BY_NAME
    return _MODE_COURSE_INDEX


def _validate_args(args: argparse.Namespace) -> str | None:
    """参数校验：返回错误文案；``None`` 表示通过。"""
    has_enter = args.enter_by_name is not None or args.course_index is not None
    if args.url and has_enter:
        return "不能同时给 --url 与 --enter-by-name/--course-index：--url 是直连模式"
    if not args.url and not has_enter:
        return "必须给一个入口：--enter-by-name 课程名 / --course-index 序号 / --url 课程页链接"
    if args.enter_by_name is not None and args.course_index is not None:
        return "只能给一个：--enter-by-name 或 --course-index"
    if args.enter_by_name is not None and not str(args.enter_by_name).strip():
        return "--enter-by-name 不能是空字符串"
    if args.course_index is not None and args.course_index < 0:
        return f"--course-index 必须 >= 0：{args.course_index}"
    if args.url:
        url = str(args.url).strip()
        if not url.lower().startswith(("http://", "https://")):
            return f"--url 不是合法 http(s) 链接：{args.url}"
    if args.login_timeout <= 0:
        return f"--login-timeout 必须为正数：{args.login_timeout}"
    if args.detect_timeout <= 0:
        return f"--detect-timeout 必须为正数：{args.detect_timeout}"
    if args.nav_wait <= 0:
        return f"--nav-wait 必须为正数：{args.nav_wait}"
    if args.popup_wait <= 0:
        return f"--popup-wait 必须为正数：{args.popup_wait}"
    if args.hold_after_nav < 0:
        return f"--hold-after-nav 不能为负：{args.hold_after_nav}"
    if args.card_wait <= 0:
        return f"--card-wait 必须为正数：{args.card_wait}"
    if args.settle < 0:
        return f"--settle 不能为负：{args.settle}"
    return None


def _resolve_path(raw: Path | None, default: Path) -> Path:
    """相对路径按仓库根解析（保证从任意 cwd 跑都落到同一处）。"""
    if raw is None:
        return default
    return raw if raw.is_absolute() else (_REPO_ROOT / raw)


def _resolve_output_dir(raw: Path | None) -> Path:
    """输出目录：默认 _诊断/probe-<时间戳>。"""
    if raw is not None:
        return _resolve_path(raw, DEFAULT_OUT_ROOT)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return DEFAULT_OUT_ROOT / f"probe-{stamp}"


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """写 JSON（UTF-8、缩进 2、末尾换行）。"""
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _page_url(page: object) -> str:
    """读页面 URL（异常时返回空串，不打断探测）。"""
    try:
        return str(getattr(page, "url", "") or "").strip()
    except Exception:
        return ""


async def _page_title(page: object) -> str | None:
    """读页面标题（失败返回 None，不打断探测）。"""
    try:
        title = await page.title()  # type: ignore[attr-defined]
    except Exception:
        return None
    return str(title).strip() or None


def _tick_printer(total_s: float) -> Callable[[float, str], None]:
    """wait_for_login 的进度回调：每约 10s 打一行剩余时间。"""
    last = {"elapsed": -1.0}

    def tick(elapsed: float, current_url: str) -> None:
        if elapsed - last["elapsed"] < 10.0 and elapsed > 0:
            return
        last["elapsed"] = elapsed
        remaining = max(total_s - elapsed, 0.0)
        where = redact_url(current_url) or "未知地址"
        _print(f"    ... 等待登录中：已等 {elapsed:.0f}s / 剩余 {remaining:.0f}s（当前 {where}）")

    return tick


def _injected_count(session: object) -> int:
    """读本次启动从 storage_state 注入的 cookie 条数（桩会话没有该属性时算 0）。"""
    value = getattr(session, "state_cookies_loaded", 0)
    return value if isinstance(value, int) else 0


async def _save_state(session: object) -> int:
    """把登录态导出成 storage_state 并打印条数（失败只警告，不打断探测）。"""
    saver = getattr(session, "save_state", None)
    if not callable(saver):
        return 0
    try:
        result = saver()
        if inspect.isawaitable(result):
            result = await result
    except Exception as err:
        _print(f"  ! 登录态保存失败：{type(err).__name__}: {err}")
        return 0
    count = result if isinstance(result, int) else 0
    _print(f"  登录态已保存（{count} 条）")
    return count


async def _ensure_login(page: object, timeout_s: float, headless: bool) -> LoginProbe | None:
    """确保登录态可用：已登录直接返回；需要登录则提示人工登录并有限等待。"""
    probe = await probe_login(page, settle_s=_PROBE_SETTLE_S)
    _print(f"  登录态：{probe.state.value}（探针耗时 {probe.elapsed_s:.1f}s）— {probe.evidence}")
    if probe.is_logged_in:
        return probe
    if probe.state is LoginState.UNKNOWN:
        _print("  ! 登录态未知，先继续；若页面跳到登录页，会再给一次人工登录机会。")
        return probe
    if headless:
        _print("  [X] 需要登录，但 --headless 模式无法人工登录。")
        _print("    请去掉 --headless 重跑一次，在打开的浏览器窗口里手动完成登录。")
        return None
    _print("  " + "=" * 64)
    _print("  需要人工登录智慧树（本工具不填账号密码）：")
    _print("    1) 在刚打开的浏览器窗口里手动登录（推荐扫码）；")
    _print("    2) 登录成功后不用操作，脚本会自动继续；")
    _print(f"    3) 最多等 {timeout_s:g} 秒，超时退出码=2。")
    _print("  " + "=" * 64)
    try:
        done = await wait_for_login(page, timeout_s, on_tick=_tick_printer(timeout_s))
    except LoginTimeoutError as err:
        _print(f"  [X] {err}")
        return None
    _print(f"  [OK] {done.evidence}")
    return done


def _snapshot_selectors() -> dict[str, str]:
    """给快照统计用的课程页选择器表（5 课型 × 6 字段，命名 <课型>.<字段>）。"""
    names = ("item", "active", "complete", "progress", "title", "course_title")
    selectors: dict[str, str] = {}
    for platform_id, spec in CATALOG_SPECS.items():
        for field_name in names:
            value = getattr(spec, field_name)
            if value:
                selectors[f"{platform_id}.{field_name}"] = str(value)
    return selectors


def _homepage_selectors() -> dict[str, str]:
    """首页快照要统计的选择器（课程卡/分区/重要提醒）。"""
    selectors = {
        "home.card": ".hoverList",
        "home.card.name": ".courseName",
        "home.card.progress": ".processNum",
        "home.card.menu": ".right-item-course",
        "home.remember.item": ".course-name",
    }
    for index, (section_id, _partition) in enumerate(PARTITION_IDS):
        selectors[f"home.section.{index}"] = f"#{section_id}"
    return selectors


async def _capture_snapshot(
    page: object,
    out_dir: Path,
    note: str,
    stem: str,
    warnings: list[str],
    *,
    selectors: Mapping[str, str],
    browser_version: str | None,
    url_override: str | None = None,
    screenshot: bool = True,
) -> dict[str, Any]:
    """落一份快照（失败只记警告，不打断探测）。"""
    try:
        snapshot = await capture(
            page,
            out_dir,
            note,
            selectors=selectors,
            browser_version=browser_version,
            stem=stem,
            url_override=url_override,
            screenshot=screenshot,
        )
    except Exception as err:
        message = f"{stem} 快照失败：{type(err).__name__}: {err}"
        warnings.append(message)
        return {"html": None, "screenshot": None, "meta": None, "error": message}
    warnings.extend(snapshot.warnings)
    shot = snapshot.screenshot_path.name if snapshot.screenshot_path else None
    _print(
        f"  快照（{stem}）：{snapshot.html_path.name} / {shot or '（截图失败）'} / {snapshot.meta_path.name}"
    )
    return {
        "html": snapshot.html_path.name,
        "screenshot": shot,
        "meta": snapshot.meta_path.name,
        "error": None,
    }


def _navigation_doc(entered: bool, reason: str, attempts: Sequence[NavAttempt]) -> dict[str, Any]:
    """组装 catalog.json 的 navigation 段（尝试序号按总顺序重排，避免重进后重复编号）。"""
    items: list[dict[str, Any]] = []
    for index, attempt in enumerate(attempts, start=1):
        item = attempt.to_json()
        item["attempt"] = index
        items.append(item)
    return {
        "entered": entered,
        "reason": reason or None,
        # 进入模式按策略清单逐条尝试（4 条）；直连模式仍是最多 3 次。
        "attempt_limit": max(NAV_ATTEMPTS, len(CLICK_STRATEGIES)),
        "attempts_used": len(items),
        "final_url": redact_url(attempts[-1].url) if attempts else "",
        "strategy_order": [item for item in CLICK_STRATEGIES],
        "strategies": [
            {"strategy": strategy, "label": describe_strategy(strategy)}
            for strategy in CLICK_STRATEGIES
        ],
        "attempts": items,
    }


def _partition_summary(cards: Sequence[CourseCard]) -> tuple[PartitionSummary, ...]:
    """按固定分区顺序统计卡片数（空分区也要列出来）。"""
    counts = [0] * len(PARTITION_IDS)
    for card in cards:
        if 0 <= card.section_index < len(counts):
            counts[card.section_index] += 1
    return tuple(
        PartitionSummary(section_index=index, partition=name, card_count=counts[index])
        for index, (_section_id, name) in enumerate(PARTITION_IDS)
    )


def _courses_document(
    courses: CourseList,
    *,
    mode: str,
    source_url: str,
    selected: CourseCard | None,
    warnings: Sequence[str],
) -> dict[str, Any]:
    """组装 courses.json 文档（首页课程列表，不含任何凭证）。"""
    cards = tuple(courses.cards)
    return {
        "schema": "lumina.courses/1",
        "captured_at": datetime.now(UTC).isoformat(),
        "mode": mode,
        "source_url": redact_url(source_url),
        "partitions": [item.to_json() for item in _partition_summary(cards)],
        "cards": [card.to_json() for card in cards],
        "selected": selected.to_json() if selected is not None else None,
        "warnings": list(warnings),
    }


def _write_courses_json(
    out_dir: Path,
    courses: CourseList,
    *,
    mode: str,
    source_url: str,
    selected: CourseCard | None,
    warnings: Sequence[str],
) -> Path:
    """写 courses.json 并返回路径。"""
    path = out_dir / "courses.json"
    _write_json(
        path,
        _courses_document(
            courses,
            mode=mode,
            source_url=source_url,
            selected=selected,
            warnings=warnings,
        ),
    )
    return path


def _print_course_list(courses: CourseList) -> None:
    """打印首页课程列表（分区 + 卡片 + 进度 + 是否需点击）。"""
    _print("  首页课程列表：")
    for item in _partition_summary(courses.cards):
        _print(f"    [{item.section_index}] {item.partition}：{item.card_count} 门")
    for card in courses.cards:
        if card.progress is None:
            progress = "进度未知"
        else:
            progress = f"{card.progress:g}%"
        entry = "有入口链接" if card.has_entry else "需点击进入"
        _print(f"    #{card.index} {card.name}（{card.partition}，{progress}，{entry}）")


async def _extract_course_rows(page: object) -> list[Mapping[str, Any]]:
    """用浏览器版脚本抽课程行（主路径）。"""
    try:
        result = await page.evaluate(COURSE_LIST_JS)  # type: ignore[attr-defined]
    except Exception:
        return []
    if not isinstance(result, list):
        return []
    return [row for row in result if isinstance(row, Mapping)]


async def _parse_courses_from_html(page: object) -> CourseList:
    """退化路径：拿页面 HTML 用纯函数解析（脚本被禁/执行失败时）。"""
    try:
        html = await page.content()  # type: ignore[attr-defined]
    except Exception:
        return CourseList()
    return parse_course_list(html)


async def _collect_courses(page: object, wait_s: float, warnings: list[str]) -> CourseList:
    """等首页课程卡渲染并解析（JS 主路径，HTML 退化）。"""
    deadline = time.monotonic() + max(wait_s, 0.0)
    last = CourseList()
    while True:
        rows = await _extract_course_rows(page)
        if rows:
            cards = normalize_course_rows(rows)
            if cards:
                return CourseList(cards=cards, partitions=_partition_summary(cards))
        parsed = await _parse_courses_from_html(page)
        if parsed.cards:
            return parsed
        last = parsed
        now = time.monotonic()
        if now >= deadline:
            break
        await asyncio.sleep(min(1.0, max(deadline - now, 0.05)))
    warnings.append(f"首页等了 {wait_s:g}s 仍没解析到课程卡")
    return last


def _match_card(courses: CourseList, target: CourseCard) -> CourseCard | None:
    """在重新抽取的列表里找回目标课程（优先同名，其次原序号）。"""
    for card in courses.cards:
        if card.name == target.name:
            return card
    if 0 <= target.index < len(courses.cards):
        return courses.cards[target.index]
    for card in courses.cards:
        if target.name and target.name in card.name:
            return card
    return None


async def _ensure_home(page: object, settle_s: float) -> None:
    """确保页面在学生端首页（已在首页就不重复导航）。"""
    verdict, _evidence = classify_course_nav(_page_url(page))
    if verdict is NavVerdict.HOME:
        return
    await page.goto(  # type: ignore[attr-defined]
        STUDENT_HOME_URL, wait_until="domcontentloaded", timeout=COURSE_NAV_TIMEOUT_MS
    )
    if settle_s > 0:
        await asyncio.sleep(settle_s)


def _context_pages(page: object) -> list[object]:
    """同一上下文里的其他页面（点卡片可能开新标签页）。"""
    try:
        context = getattr(page, "context", None)
        pages = getattr(context, "pages", None)
        return [other for other in list(pages) if other is not page]
    except Exception:
        return []


def _context_pages_all(page: object) -> list[object]:
    """同一上下文里的所有页面（含自己；拿不到上下文时只剩自己）。"""
    pages = _context_pages(page)
    if not any(item is page for item in pages):
        pages.insert(0, page)
    return pages


def _new_pages_since(page: object, before: set[int]) -> list[object]:
    """点击后上下文里新增的页面（0 个或多个；按出现顺序）。"""
    return [
        item
        for item in _context_pages_all(page)
        if item is not page and id(item) not in before
    ]


async def _wait_page_ready(page: object, timeout_ms: int) -> None:
    """等新标签页到 domcontentloaded（失败只记录，不打断探测）。"""
    waiter = getattr(page, "wait_for_load_state", None)
    if not callable(waiter):
        return
    try:
        await waiter("domcontentloaded", timeout=min(max(timeout_ms, 1_000), COURSE_NAV_TIMEOUT_MS))
    except Exception:
        return


async def _act_and_watch_popup(
    page: object,
    action: Callable[[], Any],
    popup_wait_ms: int,
) -> tuple[object | None, str | None]:
    """执行一次点击，并同时监听新标签页；返回 ``(新页面, 失败说明)``。

    点击本身失败 → 立刻返回异常文案（调用方换下一个选择器）；点击成功但没开新标签页 →
    返回 ``(None, None)``，由同页导航校验兜底。新页面会等 ``domcontentloaded`` 后才交给
    :func:`_wait_for_course` 做导航校验（智慧树进课常先开 about:blank 再跳课程域）。
    """
    before = {id(item) for item in _context_pages_all(page)}
    started = time.monotonic()
    try:
        await action()
    except Exception as err:
        return None, f"{type(err).__name__}: {err}"
    new_pages = _new_pages_since(page, before)
    if not new_pages and popup_wait_ms > 0:
        deadline = started + popup_wait_ms / 1000.0
        while time.monotonic() < deadline:
            await asyncio.sleep(0.1)
            new_pages = _new_pages_since(page, before)
            if new_pages:
                break
    if not new_pages:
        return None, None
    new_page = new_pages[0]
    await _wait_page_ready(new_page, popup_wait_ms)
    return new_page, None


async def _close_page_quietly(page: object) -> None:
    """关掉这次尝试弹出的非课程页（失败不打断后续策略）。"""
    closer = getattr(page, "close", None)
    if not callable(closer):
        return
    try:
        await closer()
    except Exception:
        return


def _locator_action(locator: object, method: str) -> Callable[[], Any]:
    """把 locator 的 click/dblclick 包成可 await 的零参动作。"""

    async def action() -> None:
        handler = getattr(locator, method)
        await handler(timeout=CLICK_TIMEOUT_MS)

    return action


async def _click_first_match(
    page: object,
    selectors: Sequence[str],
    *,
    method: str,
    popup_wait_ms: int,
) -> tuple[bool, object | None, str | None]:
    """按选择器依次 click/dblclick，返回 ``(是否成功, 新标签页, 失败说明)``。"""
    errors: list[str] = []
    for selector in selectors:
        try:
            locator = page.locator(selector).first  # type: ignore[attr-defined]
        except Exception as err:
            errors.append(f"{selector}: 定位失败（{type(err).__name__}）")
            continue
        new_page, error = await _act_and_watch_popup(
            page, _locator_action(locator, method), popup_wait_ms
        )
        if error is None:
            return True, new_page, None
        errors.append(f"{selector}: {error}")
    detail = "；".join(errors)[:400] if errors else "没有可用的选择器"
    return False, None, detail


async def _strategy_click_name(
    page: object, card: CourseCard, popup_wait_ms: int
) -> tuple[bool, object | None, str | None]:
    """策略 a：直接点课程名文本（现状），点不中再退到卡片容器。"""
    selectors = (
        f"{card_selector(card.index)} .courseName",
        f"{card_selector(card.index)} .item-left-course",
        card_selector(card.index),
    )
    return await _click_first_match(page, selectors, method="click", popup_wait_ms=popup_wait_ms)


async def _mark_entry_button(page: object, card: CourseCard) -> bool:
    """问浏览器：hover 后卡片/整页里有没有「继续学习」类按钮？有就打标记。"""
    try:
        found = await page.evaluate(ENTRY_BUTTON_JS, card.index)  # type: ignore[attr-defined]
    except Exception:
        return False
    return bool(found)


async def _strategy_hover_button(
    page: object, card: CourseCard, popup_wait_ms: int
) -> tuple[bool, object | None, str | None]:
    """策略 b：hover 卡片让前端渲染出「继续学习/进入课程」按钮，再点那个按钮。"""
    hover_targets = (
        card_selector(card.index),
        f"{card_selector(card.index)} .dd-in",
        f"{card_selector(card.index)} img",
    )
    reasons: list[str] = []
    for target in hover_targets:
        try:
            await page.locator(target).first.hover(timeout=CLICK_TIMEOUT_MS)  # type: ignore[attr-defined]
        except Exception as err:
            reasons.append(f"hover {target} 失败（{type(err).__name__}）")
            continue
        await asyncio.sleep(HOVER_SETTLE_S)
        if not await _mark_entry_button(page, card):
            reasons.append(f"hover {target} 后没出现「继续学习/进入课程」按钮")
            continue
        locator = page.locator(ENTRY_MARK_SELECTOR).first  # type: ignore[attr-defined]
        new_page, error = await _act_and_watch_popup(
            page, _locator_action(locator, "click"), popup_wait_ms
        )
        if error is None:
            return True, new_page, f"hover {target} 后点「继续学习」按钮"
        reasons.append(f"点「继续学习」按钮失败（{error}）")
    buttons = "/".join(ENTRY_BUTTON_TEXTS)
    return False, None, f"没出现「{buttons}」按钮（{'；'.join(reasons)}）"[:400]


async def _strategy_dblclick_cover(
    page: object, card: CourseCard, popup_wait_ms: int
) -> tuple[bool, object | None, str | None]:
    """策略 c：双击课程封面/图片区域（封面常是真正的「进课」热区）。"""
    selectors = (
        f"{card_selector(card.index)} .dd-in",
        f"{card_selector(card.index)} dd",
        f"{card_selector(card.index)} .dd-in img",
        f"{card_selector(card.index)} img",
        card_selector(card.index),
    )
    return await _click_first_match(page, selectors, method="dblclick", popup_wait_ms=popup_wait_ms)


async def _strategy_goto_entry(
    page: object, card: CourseCard
) -> tuple[bool, object | None, str | None]:
    """策略 d：兜底 —— 卡片 href 的 fromUrl 里有真学习页，直接 goto。"""
    if not card.entry_url:
        return False, None, "卡片没有可直跳的学习页入口（href 里没有 fromUrl）"
    try:
        await page.goto(  # type: ignore[attr-defined]
            card.entry_url,
            wait_until="domcontentloaded",
            timeout=COURSE_NAV_TIMEOUT_MS,
        )
    except Exception as err:
        return False, None, f"打开入口链接失败：{type(err).__name__}: {err}"
    return True, None, f"直接打开入口链接 {redact_url(card.entry_url)}"


async def _run_strategy(
    page: object, strategy: str, card: CourseCard, *, popup_wait_ms: int
) -> tuple[bool, object | None, str | None]:
    """按策略 id 执行一次「进课」动作，返回 ``(是否做成, 新标签页, 说明)``。"""
    if strategy == STRATEGY_CLICK_NAME:
        return await _strategy_click_name(page, card, popup_wait_ms)
    if strategy == STRATEGY_HOVER_BUTTON:
        return await _strategy_hover_button(page, card, popup_wait_ms)
    if strategy == STRATEGY_DBLCLICK_COVER:
        return await _strategy_dblclick_cover(page, card, popup_wait_ms)
    if strategy == STRATEGY_GOTO_ENTRY:
        return await _strategy_goto_entry(page, card)
    return False, None, f"未知策略 {strategy}"


def _nav_check(page: object) -> Callable[[], tuple[NavVerdict, str]]:
    """构造 poll_catalog_items 的导航校验回调（绑定当前 page，避免闭包捕获循环变量）。"""

    def check() -> tuple[NavVerdict, str]:
        return classify_course_nav(_page_url(page))

    return check


async def _wait_for_course(
    page: object,
    timeout_ms: int,
    *,
    fail_fast: bool = False,
) -> tuple[NavVerdict, str, str, object]:
    """轮询等页面进入课程域；返回 (结论, 依据, URL, 真正在课程页的那个 page)。

    Args:
        page: 当前页面。
        timeout_ms: 等待上限（毫秒）。
        fail_fast: True 时一旦发现停在首页/登录页立即返回（直连模式用）。
    """
    deadline = time.monotonic() + max(timeout_ms, 0) / 1000.0
    while True:
        current = _page_url(page)
        verdict, evidence = classify_course_nav(current)
        if verdict is NavVerdict.COURSE:
            return verdict, evidence, current, page
        for other in _context_pages(page):
            other_url = _page_url(other)
            other_verdict, other_evidence = classify_course_nav(other_url)
            if other_verdict is NavVerdict.COURSE:
                return other_verdict, f"{other_evidence}（新标签页）", other_url, other
        if fail_fast and verdict in (NavVerdict.HOME, NavVerdict.LOGIN):
            return verdict, evidence, current, page
        if time.monotonic() >= deadline:
            return verdict, evidence, current, page
        await asyncio.sleep(0.25)


async def _hold_course(page: object, seconds: float) -> tuple[bool, int, str]:
    """进入课程页后再观察一段时间，确认没有被弹回首页。"""
    started = time.monotonic()
    if seconds <= 0:
        return True, 0, _page_url(page)
    deadline = started + seconds
    while True:
        current = _page_url(page)
        verdict, _evidence = classify_course_nav(current)
        if verdict is not NavVerdict.COURSE:
            return False, int((time.monotonic() - started) * 1000), current
        if time.monotonic() >= deadline:
            return True, int((time.monotonic() - started) * 1000), current
        await asyncio.sleep(0.5)


async def _enter_course(
    page: object,
    selected: CourseCard,
    args: argparse.Namespace,
    warnings: list[str],
    *,
    max_attempts: int | None = None,
) -> EntryOutcome:
    """从学生端首页进入课程页：按策略清单逐个退避尝试。

    策略顺序见 :func:`core.diagnose.course_nav.strategy_plan`：点课程名 → hover 后点
    「继续学习」按钮 → 双击封面 → 直跳 href 里的 fromUrl 入口。每次尝试都同时监听
    新标签页（智慧树进课常开新页）和同页跳转，结论写进 ``navigation.attempts``；
    全部失败时把「试过哪些策略」写进失败原因并打印策略清单（退出码 4）。
    """
    attempts: list[NavAttempt] = []
    active = page
    plan: tuple[str, ...] = strategy_plan(selected.has_entry)
    if max_attempts is not None and max_attempts > 0:
        plan = plan[:max_attempts]
        if not plan:
            plan = (STRATEGY_CLICK_NAME,)
    _print(f"  进课策略（按顺序退避）：{describe_strategies(plan)}")
    for attempt, strategy in enumerate(plan, start=1):
        started = time.monotonic()
        _print(
            f"  第 {attempt}/{len(plan)} 次尝试：{strategy}（{describe_strategy(strategy)}）"
        )
        await _ensure_home(active, args.settle)
        courses = await _collect_courses(active, min(args.card_wait, 8.0), warnings)
        target = _match_card(courses, selected)
        current_url = _page_url(active)
        new_page: object | None = None
        if target is None:
            acted, detail = False, f"首页里找不到课程「{selected.name}」"
        else:
            acted, new_page, detail = await _run_strategy(
                active, strategy, target, popup_wait_ms=args.popup_wait
            )
        if not acted:
            # 动作没做成（元素不在/点了报错）：不用等满 nav_wait，直接记一条失败进下一步。
            elapsed_ms = int((time.monotonic() - started) * 1000)
            verdict, evidence = classify_course_nav(_page_url(active))
            attempts.append(
                NavAttempt(
                    attempt=attempt,
                    action=strategy,
                    strategy=strategy,
                    url=_page_url(active),
                    elapsed_ms=elapsed_ms,
                    verdict=verdict,
                    evidence=evidence,
                    detail=detail,
                )
            )
            _print(f"    → 动作未生效：{detail}（{elapsed_ms}ms）")
            if verdict is NavVerdict.LOGIN:
                login = await _ensure_login(active, args.login_timeout, args.headless)
                if login is None:
                    return EntryOutcome(
                        False,
                        active,
                        tuple(attempts),
                        selected,
                        current_url,
                        "进入课程页时落到登录域，且等待人工登录超时",
                        login_required=True,
                    )
            continue
        verdict, evidence, current_url, active = await _wait_for_course(active, args.nav_wait)
        if verdict is not NavVerdict.COURSE and new_page is not None:
            # 这次弹出的是非课程页（成绩/问答/中间页）：留证据后关掉，别干扰后续策略。
            popup_url = redact_url(_page_url(new_page)) or "未知地址"
            detail = f"{detail or ''}；新标签页停在 {popup_url}"
            await _close_page_quietly(new_page)
        held_ms = 0
        if verdict is NavVerdict.COURSE:
            stable, held_ms, held_url = await _hold_course(active, args.hold_after_nav)
            if not stable:
                current_url = held_url
                verdict, evidence = classify_course_nav(held_url)
                evidence = f"进入后 {held_ms}ms 被弹回：{evidence}"
        elapsed_ms = int((time.monotonic() - started) * 1000)
        attempts.append(
            NavAttempt(
                attempt=attempt,
                action=strategy,
                strategy=strategy,
                url=current_url,
                elapsed_ms=elapsed_ms,
                verdict=verdict,
                evidence=evidence,
                held_ms=held_ms,
                detail=detail,
                new_page=new_page is not None,
            )
        )
        _print(f"    → {verdict.value}：{evidence}（{elapsed_ms}ms）")
        if verdict is NavVerdict.COURSE:
            return EntryOutcome(True, active, tuple(attempts), selected, current_url, "")
        if verdict is NavVerdict.LOGIN:
            login = await _ensure_login(active, args.login_timeout, args.headless)
            if login is None:
                return EntryOutcome(
                    False,
                    active,
                    tuple(attempts),
                    selected,
                    current_url,
                    "进入课程页时落到登录域，且等待人工登录超时",
                    login_required=True,
                )
    _print("  [X] 所有进课策略都没成功，策略清单：")
    for index, strategy in enumerate(plan, start=1):
        _print(f"    {index}. {strategy}：{describe_strategy(strategy)}")
    return EntryOutcome(
        False,
        active,
        tuple(attempts),
        selected,
        _page_url(active),
        f"按名进入课程页失败：{summarize_attempts(attempts)}；"
        f"已尝试策略：{describe_strategies(plan)}",
    )


async def _enter_direct(
    page: object,
    url: str,
    args: argparse.Namespace,
    warnings: list[str],
    *,
    max_attempts: int = NAV_ATTEMPTS,
) -> EntryOutcome:
    """直连课程页并做导航校验（默认最多 3 次尝试）。"""
    attempts: list[NavAttempt] = []
    active = page
    limit = max(max_attempts, 1)
    for attempt in range(1, limit + 1):
        started = time.monotonic()
        _print(f"  第 {attempt}/{limit} 次尝试：直连 {redact_url(url)}")
        detail: str | None = None
        try:
            await active.goto(  # type: ignore[attr-defined]
                url, wait_until="domcontentloaded", timeout=COURSE_NAV_TIMEOUT_MS
            )
        except Exception as err:
            detail = f"打开课程页失败：{type(err).__name__}: {err}"
        if args.settle > 0:
            await asyncio.sleep(args.settle)
        verdict, evidence, current_url, active = await _wait_for_course(
            active, args.nav_wait, fail_fast=True
        )
        held_ms = 0
        if verdict is NavVerdict.COURSE:
            stable, held_ms, held_url = await _hold_course(active, args.hold_after_nav)
            if not stable:
                current_url = held_url
                verdict, evidence = classify_course_nav(held_url)
                evidence = f"进入后 {held_ms}ms 被弹回：{evidence}"
        elapsed_ms = int((time.monotonic() - started) * 1000)
        attempts.append(
            NavAttempt(
                attempt=attempt,
                action="goto-url",
                strategy=STRATEGY_GOTO_URL,
                url=current_url,
                elapsed_ms=elapsed_ms,
                verdict=verdict,
                evidence=evidence,
                held_ms=held_ms,
                detail=detail,
            )
        )
        _print(f"    → {verdict.value}：{evidence}（{elapsed_ms}ms）")
        if verdict is NavVerdict.COURSE:
            return EntryOutcome(True, active, tuple(attempts), None, current_url, "")
        if verdict is NavVerdict.LOGIN:
            login = await _ensure_login(active, args.login_timeout, args.headless)
            if login is None:
                return EntryOutcome(
                    False,
                    active,
                    tuple(attempts),
                    None,
                    current_url,
                    "直连课程页被重定向到登录域，且等待人工登录超时",
                    login_required=True,
                )
        if attempt < limit:
            await asyncio.sleep(NAV_RETRY_BACKOFF_S)
    return EntryOutcome(
        False,
        active,
        tuple(attempts),
        None,
        _page_url(active),
        f"直连课程页导航校验失败（页面不在课程域）：{summarize_attempts(attempts)}",
    )


async def _write_nav_failure(
    *,
    out_dir: Path,
    page: object,
    args: argparse.Namespace,
    mode: str,
    attempts: Sequence[NavAttempt],
    reason: str,
    warnings: list[str],
    browser_version: str | None,
    snapshots: dict[str, Any],
    exit_code: int = EXIT_NAV_FAILED,
) -> int:
    """导出导航失败的证据：最后停在的页面 + catalog.json（entered=false）。"""
    _print(f"[X] 没能进入课程页（退出码 {exit_code}）：{reason}")
    _print(f"  尝试记录：{summarize_attempts(tuple(attempts))}")
    _print("  进课策略清单（设计顺序；实际尝试见上）：")
    for index, strategy in enumerate(CLICK_STRATEGIES, start=1):
        _print(f"    {index}. {strategy}：{describe_strategy(strategy)}")
    snapshots["last_attempt"] = await _capture_snapshot(
        page,
        out_dir,
        "进入课程页失败时停在这里",
        "last-attempt",
        warnings,
        selectors=_snapshot_selectors(),
        browser_version=browser_version,
    )
    frame_html: str | None = None
    try:
        frame_html = await page.content()  # type: ignore[attr-defined]
    except Exception:
        frame_html = None
    dom_doc = build_dom_candidates_document(
        frame_html or "",
        source={"kind": "homepage-fallback", "url": _page_url(page), "note": reason},
    )
    _write_json(out_dir / "dom_candidates.json", dom_doc)
    document = build_course_document(
        mode=mode,
        url=_page_url(page),
        page_title=await _page_title(page),
        candidate_order=(),
        detection_frame=None,
        frames=(),
        results=(),
        detected=None,
        navigation=_navigation_doc(False, reason, attempts),
        wait_timeout_ms=args.detect_timeout,
        waited_ms=0,
        wait_timed_out=False,
        url_drifted=True,
        snapshots=snapshots,
        dom_candidates={
            "path": "dom_candidates.json",
            "source": dom_doc["source"],
            "top_class_count": len(dom_doc["top_classes"]),
        },
        browser={
            "channel": args.channel,
            "headless": bool(args.headless),
            "version": browser_version,
        },
        note=args.note,
        warnings=warnings,
    )
    _write_json(out_dir / "catalog.json", document)
    _print(f"  证据已写入：{out_dir}（catalog.json / last-attempt.* / dom_candidates.json）")
    return exit_code


async def _probe_and_write(
    *,
    page: object,
    out_dir: Path,
    args: argparse.Namespace,
    mode: str,
    selected: CourseCard | None,
    attempts: list[NavAttempt],
    snapshots: dict[str, Any],
    warnings: list[str],
    browser_version: str | None,
) -> int:
    """课程页探测主流程：落快照 → 等目录（防弹回）→ iframe 遍历 → 写 catalog.json。"""
    active = page
    attempts_used = len(attempts)
    snapshots["course"] = await _capture_snapshot(
        active,
        out_dir,
        "课程页（进入成功后立即抓取）",
        "course",
        warnings,
        selectors=_snapshot_selectors(),
        browser_version=browser_version,
    )
    order = resolve_candidate_order(_page_url(active))
    poll = await poll_catalog_items(
        active,
        order,
        args.detect_timeout,
        url_check=_nav_check(active),
    )
    url_drifted = False
    while poll.abort_reason is not None:
        url_drifted = True
        warnings.append(poll.abort_reason)
        _print(f"  ! {poll.abort_reason}")
        if classify_course_nav(_page_url(active))[0] is NavVerdict.LOGIN:
            _print("  登录态失效：给一次人工登录机会，登录后会重新进入课程页")
            relogin = await _ensure_login(active, args.login_timeout, args.headless)
            if relogin is None:
                exit_code = await _write_nav_failure(
                    out_dir=out_dir,
                    page=active,
                    args=args,
                    mode=mode,
                    attempts=attempts,
                    reason="探测期间登录态失效，且等待人工登录超时",
                    warnings=warnings,
                    browser_version=browser_version,
                    snapshots=snapshots,
                    exit_code=EXIT_LOGIN_TIMEOUT,
                )
                return exit_code
        if attempts_used >= NAV_MAX_ATTEMPTS:
            return await _write_nav_failure(
                out_dir=out_dir,
                page=active,
                args=args,
                mode=mode,
                attempts=attempts,
                reason=f"探测期间页面离开课程域且重试次数用尽：{poll.abort_reason}",
                warnings=warnings,
                browser_version=browser_version,
                snapshots=snapshots,
            )
        _print("  页面被弹回，重新进入课程页后再探一次……")
        if mode == _MODE_DIRECT_URL:
            remaining = max(1, NAV_ATTEMPTS - attempts_used)
            outcome = await _enter_direct(
                active, str(args.url).strip(), args, warnings, max_attempts=remaining
            )
        elif selected is None:
            outcome = EntryOutcome(
                False, active, (), None, _page_url(active), "重进时丢失了目标课程信息"
            )
        else:
            courses = await _collect_courses(active, min(args.card_wait, 8.0), warnings)
            target = _match_card(courses, selected)
            if target is None:
                outcome = EntryOutcome(
                    False,
                    active,
                    (),
                    selected,
                    _page_url(active),
                    f"重进时首页里找不到课程「{selected.name}」",
                )
            else:
                outcome = await _enter_course(active, target, args, warnings)
        attempts.extend(outcome.attempts)
        attempts_used = len(attempts)
        if not outcome.entered:
            exit_code = await _write_nav_failure(
                out_dir=out_dir,
                page=outcome.page,
                args=args,
                mode=mode,
                attempts=attempts,
                reason=outcome.reason,
                warnings=warnings,
                browser_version=browser_version,
                snapshots=snapshots,
                exit_code=EXIT_LOGIN_TIMEOUT if outcome.login_required else EXIT_NAV_FAILED,
            )
            return exit_code
        active = outcome.page
        if selected is None and outcome.selected is not None:
            selected = outcome.selected
        snapshots["course"] = await _capture_snapshot(
            active,
            out_dir,
            "课程页（重进后重新抓取）",
            "course",
            warnings,
            selectors=_snapshot_selectors(),
            browser_version=browser_version,
        )
        order = resolve_candidate_order(_page_url(active))
        poll = await poll_catalog_items(
            active,
            order,
            args.detect_timeout,
            url_check=_nav_check(active),
        )
    if poll.timed_out:
        warning = f"等待候选目录 item 超时（{args.detect_timeout}ms）"
        warnings.append(warning)
        _print(f"  ! {warning}；仍继续做 iframe 遍历与 5 类课型统计。")
    else:
        frame_text = "/".join(str(index) for index in poll.frame_hits) or "?"
        _print(f"  候选目录 item 已出现（等待 {poll.waited_ms}ms，命中帧 {frame_text}）")
    _print("[5/6] iframe 遍历 + 5 类课型探测")
    probes = await probe_frames(active)
    for probe in probes:
        hits = ", ".join(f"{key}={value}" for key, value in probe.item_hits.items())
        main_tag = "主帧" if probe.is_main else f"iframe#{probe.index}"
        _print(f"  - {main_tag} {redact_url(probe.url) or '（空地址）'}：{hits}")
    best = choose_best_frame(probes)
    frame_list = frames_of(active)
    if best is None:
        detection_frame = None
        chosen = frame_list[0] if frame_list else active
        frame_url = _page_url(active)
        _print("  ! 所有帧都没命中任何课型 item（等人工定选择器，见 dom_candidates.json）")
    else:
        detection_frame = best.index
        chosen = frame_list[best.index] if best.index < len(frame_list) else active
        frame_url = best.url
        frame_kind = "主帧" if best.is_main else "iframe"
        _print(
            f"  命中帧：#{best.index}（{frame_kind}）"
            f" 课型={best.best_platform} 命中 {best.best_count} 个"
        )
    results = await probe_catalogs_in_frame(chosen)
    order = resolve_candidate_order(frame_url or _page_url(active))
    detected = detect_catalog(order, results)
    for result in results:
        _print(f"  - {result.platform_id:<9} 命中 {result.count} 个")
    detected_text = detected or "未识别到任何课型"
    _print(f"  识别结果：{detected_text}")
    frame_html: str | None = None
    if best is not None and not best.is_main:
        snapshots["course_frame"] = await _capture_snapshot(
            chosen,
            out_dir,
            "课程页（命中帧 DOM）",
            "course-frame",
            warnings,
            selectors=_snapshot_selectors(),
            browser_version=browser_version,
            url_override=frame_url,
            screenshot=False,
        )
        try:
            frame_html = await chosen.content()  # type: ignore[attr-defined]
        except Exception:
            frame_html = None
    if frame_html is None:
        try:
            frame_html = await active.content()  # type: ignore[attr-defined]
        except Exception:
            frame_html = None
    dom_source = {
        "kind": "course-frame" if best is not None and not best.is_main else "course",
        "url": frame_url or _page_url(active),
        "frame_index": detection_frame,
    }
    dom_doc = build_dom_candidates_document(frame_html or "", source=dom_source)
    _write_json(out_dir / "dom_candidates.json", dom_doc)
    top_count = len(dom_doc["top_classes"])
    keyword_count = len(dom_doc["keyword_classes"])
    _print(f"  dom_candidates.json：{top_count} 个高频 class / {keyword_count} 个关键字 class")
    document = build_course_document(
        mode=mode,
        url=_page_url(active),
        page_title=await _page_title(active),
        frame_url=frame_url,
        candidate_order=order,
        detection_frame=detection_frame,
        frames=probes,
        results=results,
        detected=detected,
        navigation=_navigation_doc(True, "", attempts),
        wait_timeout_ms=args.detect_timeout,
        waited_ms=poll.waited_ms,
        wait_timed_out=poll.timed_out,
        url_drifted=url_drifted,
        snapshots=snapshots,
        dom_candidates={
            "path": "dom_candidates.json",
            "source": dom_doc["source"],
            "top_class_count": top_count,
        },
        browser={
            "channel": args.channel,
            "headless": bool(args.headless),
            "version": browser_version,
        },
        note=args.note,
        warnings=warnings,
    )
    catalog_path = out_dir / "catalog.json"
    _write_json(catalog_path, document)
    _print(f"  catalog.json：{catalog_path}")
    if detected is None:
        _print(f"[X] 已进入课程页，但 5 类课型一个都没命中（退出码 {EXIT_UNRECOGNIZED}）。")
        _print("    请把输出目录发给内核代理：dom_candidates.json + course.html 足够定新选择器。")
        return EXIT_UNRECOGNIZED
    _print(f"[OK] 探测完成：课型={detected}，命中帧=#{detection_frame}，输出目录={out_dir}")
    return EXIT_OK


async def run_probe(
    args: argparse.Namespace,
    *,
    session_factory: SessionFactory | None = None,
) -> int:
    """主流程（返回退出码；所有异常都转成可读输出）。"""
    _make_output_safe()
    error = _validate_args(args)
    if error is not None:
        _print(f"[X] {error}")
        return EXIT_ERROR
    mode = _resolve_mode(args)
    out_dir = _resolve_output_dir(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    profile_dir = _resolve_path(args.profile, DEFAULT_PROFILE_DIR)
    state_path = _resolve_path(args.state, default_state_path(profile_dir))
    factory: SessionFactory = session_factory or BrowserSession
    session = factory(
        SessionConfig(
            profile_dir=profile_dir,
            channel=args.channel,
            headless=args.headless,
            state_path=state_path,
        )
    )
    page: object | None = None
    warnings: list[str] = []
    snapshots: dict[str, Any] = {}
    try:
        await session.open()
        page = session.page
        version = session.browser_version or "未知"
        _print(f"输出目录：{out_dir}")
        _print(f"用户数据目录：{profile_dir}")
        _print(
            f"[1/6] 浏览器已启动：channel={args.channel} headless={args.headless} 版本={version}"
        )
        injected = _injected_count(session)
        _print(f"  登录态注入 {injected} 条（{state_path}）")
        if injected == 0:
            _print("  （没有可复用的登录态：首次登录成功后会写入该文件）")
        _print(f"  模式：{mode}")
        _print("[2/6] 探测登录态（学生端首页）")
        login = await _ensure_login(page, args.login_timeout, args.headless)
        if login is None:
            snapshots["homepage"] = await _capture_snapshot(
                page,
                out_dir,
                "登录失败/超时",
                "homepage",
                warnings,
                selectors=_homepage_selectors(),
                browser_version=session.browser_version,
            )
            return EXIT_LOGIN_TIMEOUT
        if login.is_logged_in:
            # 登录成功后立刻落盘：智慧树的 session cookie 撑不过一次 Chromium 关闭。
            await _save_state(session)
        selected: CourseCard | None = None
        if mode == _MODE_DIRECT_URL:
            _print("[3/6] 抓学生端首页快照（登录证据）")
            snapshots["homepage"] = await _capture_snapshot(
                page,
                out_dir,
                "学生端首页",
                "homepage",
                warnings,
                selectors=_homepage_selectors(),
                browser_version=session.browser_version,
            )
            _print("[4/6] 直连课程页并做导航校验")
            entry = await _enter_direct(page, str(args.url).strip(), args, warnings)
            if not entry.entered:
                exit_code = await _write_nav_failure(
                    out_dir=out_dir,
                    page=entry.page,
                    args=args,
                    mode=mode,
                    attempts=entry.attempts,
                    reason=entry.reason,
                    warnings=warnings,
                    browser_version=session.browser_version,
                    snapshots=snapshots,
                    exit_code=EXIT_LOGIN_TIMEOUT if entry.login_required else EXIT_NAV_FAILED,
                )
                return exit_code
            active = entry.page
            attempts = list(entry.attempts)
        else:
            _print("[3/6] 打开学生端首页并解析课程列表")
            await _ensure_home(page, args.settle)
            courses = await _collect_courses(page, args.card_wait, warnings)
            if (
                not courses.cards
                and classify_login(_page_url(page))[0] is LoginState.LOGIN_REQUIRED
            ):
                _print("  ! 首页列表加载期间被重定向到登录页：登录态已失效，需要重新登录")
                relogin = await _ensure_login(page, args.login_timeout, args.headless)
                if relogin is None:
                    snapshots["homepage"] = await _capture_snapshot(
                        page,
                        out_dir,
                        "登录态失效/等待超时",
                        "homepage",
                        warnings,
                        selectors=_homepage_selectors(),
                        browser_version=session.browser_version,
                    )
                    return EXIT_LOGIN_TIMEOUT
                await _ensure_home(page, args.settle)
                courses = await _collect_courses(page, args.card_wait, warnings)
            snapshots["homepage"] = await _capture_snapshot(
                page,
                out_dir,
                "学生端首页（课程列表）",
                "homepage",
                warnings,
                selectors=_homepage_selectors(),
                browser_version=session.browser_version,
            )
            _print_course_list(courses)
            source_url = _page_url(page)
            courses_path = _write_courses_json(
                out_dir,
                courses,
                mode=mode,
                source_url=source_url,
                selected=None,
                warnings=warnings,
            )
            _print(f"  courses.json：{courses_path}")
            if not courses.cards:
                _print(f"[X] 首页没有解析到任何课程卡（退出码 {EXIT_COURSE_NOT_FOUND}）。")
                _print("    确认持久化 profile 已登录且首页「共享课」有课程；也可改用 --url 直连。")
                return EXIT_COURSE_NOT_FOUND
            _print("[4/6] 选中目标课程")
            try:
                selected = select_course(courses, name=args.enter_by_name, index=args.course_index)
            except CourseSelectionError as err:
                _print(f"[X] {err}（退出码 {EXIT_COURSE_NOT_FOUND}）")
                return EXIT_COURSE_NOT_FOUND
            _print(f"  目标：[{selected.index}] {selected.name}（{selected.partition}）")
            courses_path = _write_courses_json(
                out_dir,
                courses,
                mode=mode,
                source_url=source_url,
                selected=selected,
                warnings=warnings,
            )
            entry = await _enter_course(page, selected, args, warnings)
            if not entry.entered:
                exit_code = await _write_nav_failure(
                    out_dir=out_dir,
                    page=entry.page,
                    args=args,
                    mode=mode,
                    attempts=entry.attempts,
                    reason=entry.reason,
                    warnings=warnings,
                    browser_version=session.browser_version,
                    snapshots=snapshots,
                    exit_code=EXIT_LOGIN_TIMEOUT if entry.login_required else EXIT_NAV_FAILED,
                )
                return exit_code
            active = entry.page
            attempts = list(entry.attempts)
        _print("[5/6] 探测课程页（等目录 → iframe 遍历 → 5 类课型）")
        return await _probe_and_write(
            page=active,
            out_dir=out_dir,
            args=args,
            mode=mode,
            selected=selected,
            attempts=attempts,
            snapshots=snapshots,
            warnings=warnings,
            browser_version=session.browser_version,
        )
    except Exception as err:
        _print(f"[X] 探测失败：{type(err).__name__}: {err}")
        if page is not None:
            note = f"异常：{type(err).__name__}"
            try:
                await _capture_snapshot(
                    page,
                    out_dir,
                    note,
                    "last-attempt",
                    warnings,
                    selectors=_snapshot_selectors(),
                    browser_version=session.browser_version,
                )
            except Exception as snap_err:
                _print(f"  ! 异常快照也失败：{type(snap_err).__name__}: {snap_err}")
        return EXIT_ERROR
    finally:
        # 结束时再保存一次：把本次运行期间续期/新增的 cookie 也写回去。
        await _save_state(session)
        await session.close()


def main(argv: Sequence[str] | None = None) -> int:
    """CLI 入口：解析参数并跑一次探测。"""
    _make_output_safe()
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        return asyncio.run(run_probe(args))
    except KeyboardInterrupt:
        _print("已取消。")
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
