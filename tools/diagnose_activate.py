"""课时激活诊断 CLI（T13）：看清「点课时之后 DOM 到底怎么变」。

背景（2026-12-15 第二轮真机证据，本脚本就是复现它的工具）：

* 旧实现用 element.click()（DOM 合成点击，isTrusted=false）点课时：current 不移动，
  约 3~5s 后主框架被跳到 https://www.zhihuishu.com/（整页目录消失）——所以
  learn_one --lesson 1.2 才会报「5000ms 内没有出现 current 标记」；
* 换成真实鼠标事件（page.mouse.click / locator.click，isTrusted=true）后，
  current 0.3s 内移到目标课时；
* 页面可能有整屏提醒弹窗（学前必读 / 课程提醒）遮住目录，真实鼠标点击会先落到遮罩上。

用法（在仓库根执行）::

    # 1) 诊断指定课时（sort_no 或扁平序号），默认 headful（能人工登录），带已保存登录态
    uv run python tools/diagnose_activate.py --url "<课程页 URL>" --lesson 1.2

    # 2) 无头也能跑（登录态已持久化时）
    uv run python tools/diagnose_activate.py --url "<课程页 URL>" --lesson 1.2 --headless

    # 3) 只试某几个策略 / 不重新加载页面
    uv run python tools/diagnose_activate.py --lesson 1.2 --strategies click-node,dom-click --no-reload

每个策略都按 --snapshots（默认 0.5,2,5 秒）抓点击后的 DOM 摘要 + 截图 + 关键 DOM 片段，
并给出判定：activated / already-active / blocked / new-page / no-op / error。

产物（默认 _诊断/activate-<时间戳>/）::

    report.json                 机器可读的完整证据（URL 已脱敏，不含 cookie）
    summary.txt                 人话结论 + 每个策略的判定表
    <策略>-<时刻>.png           点击后各时刻截图（视口截图）
    <策略>-<时刻>.dom.txt       关键 DOM 片段（目标课时 / 当前课时 / 可见弹窗）

退出码：0=有策略成功激活（或目标本来就是当前课时）；1=其它错误（参数/浏览器/页面）；
2=需要登录但等待超时；3=课型未识别；4=目录里找不到指定课时；
5=所有策略都没能激活（看 summary.txt 里的判定与 blocked 原因）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Protocol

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
from core.platform.adapters.wisdom import (  # noqa: E402
    CLICK_TIMEOUT_MS,
    HIT_TEST_JS,
    STRATEGY_CLICK_NODE,
    STRATEGY_CLICK_SORT,
    STRATEGY_CLICK_TITLE,
    STRATEGY_DBLCLICK_NODE,
    STRATEGY_DOM_CLICK,
    TITLE_SELECTOR,
    WISDOM_COURSE_HOSTS,
    WisdomAdapter,
)
from core.platform.base import Catalog, CourseAdapter, Lesson  # noqa: E402
from core.platform.registry import (  # noqa: E402
    DEFAULT_ADAPTER_IDS,
    Registry,
    build_default_registry,
)
from core.session import (  # noqa: E402
    DEFAULT_PROFILE_DIR,
    BrowserSession,
    SessionConfig,
    default_state_path,
)

__all__ = [
    "DEFAULT_SNAPSHOT_TIMES",
    "EXIT_LESSON_NOT_FOUND",
    "EXIT_LOGIN_TIMEOUT",
    "EXIT_NOT_ACTIVATED",
    "EXIT_OK",
    "EXIT_UNRECOGNIZED",
    "STRATEGY_LABELS",
    "STRATEGY_SCROLL_CLICK",
    "VERDICT_ACTIVATED",
    "VERDICT_ALREADY_ACTIVE",
    "VERDICT_BLOCKED",
    "VERDICT_ERROR",
    "VERDICT_NEW_PAGE",
    "VERDICT_NO_OP",
    "build_parser",
    "main",
    "run_diagnose",
]

# ---------------------------------------------------------------------------
# 退出码 / 判定 / 默认值
# ---------------------------------------------------------------------------

EXIT_OK: Final = 0
EXIT_ERROR: Final = 1
EXIT_LOGIN_TIMEOUT: Final = 2
EXIT_UNRECOGNIZED: Final = 3
EXIT_LESSON_NOT_FOUND: Final = 4
EXIT_NOT_ACTIVATED: Final = 5

VERDICT_ACTIVATED: Final = "activated"
VERDICT_ALREADY_ACTIVE: Final = "already-active"
VERDICT_BLOCKED: Final = "blocked"
VERDICT_NEW_PAGE: Final = "new-page"
VERDICT_NO_OP: Final = "no-op"
VERDICT_ERROR: Final = "error"

STRATEGY_SCROLL_CLICK: Final = "scroll-click"

#: 策略 id → 人话说明（打印 + report.json 都用）。
STRATEGY_LABELS: Final[dict[str, str]] = {
    STRATEGY_CLICK_NODE: "点课时节点中心（真实鼠标 locator.click）",
    STRATEGY_SCROLL_CLICK: "滚动到节点后点中心（scroll_into_view + mouse.click）",
    STRATEGY_CLICK_TITLE: "点标题文本 .child-name（真实鼠标）",
    STRATEGY_DBLCLICK_NODE: "双击课时节点（真实鼠标 dblclick）",
    STRATEGY_CLICK_SORT: "点编号区域 .child-sort（真实鼠标）",
    STRATEGY_DOM_CLICK: "旧实现 element.click()（DOM 合成点击，复现反爬跳转）",
}
#: 默认策略顺序：先是被验证过的真实鼠标路径，最后用旧实现复现根因。
DEFAULT_STRATEGIES: Final = (
    STRATEGY_CLICK_NODE,
    STRATEGY_SCROLL_CLICK,
    STRATEGY_CLICK_TITLE,
    STRATEGY_DBLCLICK_NODE,
    STRATEGY_CLICK_SORT,
    STRATEGY_DOM_CLICK,
)
DEFAULT_SNAPSHOT_TIMES: Final = (0.5, 2.0, 5.0)

#: 打开课程页的导航上限（毫秒）。
COURSE_NAV_TIMEOUT_MS: Final = 45_000
#: 打开课程页后的稳定等待（秒）。
PAGE_SETTLE_S: Final = 2.5
#: 登录探针的稳定等待（秒）。
PROBE_SETTLE_S: Final = 1.5
#: 人工登录等待上限（秒）。
DEFAULT_LOGIN_TIMEOUT_S: Final = 300.0
#: 默认输出根目录（_诊断/ 被 .gitignore 忽略，不进仓库）。
DEFAULT_OUT_ROOT: Final = _REPO_ROOT / "_诊断"
#: 每个策略点完弹窗的预算（毫秒）。
DISMISS_BUDGET_MS: Final = 2_000
#: 目录采集重试次数（SPA 首屏慢时）。
CATALOG_ATTEMPTS: Final = 3
CATALOG_RETRY_S: Final = 2.0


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
        """导出登录态。"""


# ---------------------------------------------------------------------------
# 页面读取脚本（只读，不点任何东西）
# ---------------------------------------------------------------------------

#: 点击后的 DOM 摘要：current / 目标节点 / 视频 / 弹窗 / 验证。
DOM_STATE_JS: Final = r"""
(id) => {
  const vis = (el) => {
    try {
      const r = el.getBoundingClientRect();
      const st = getComputedStyle(el);
      return r.width > 1 && r.height > 1 && st.display !== "none" &&
        st.visibility !== "hidden" && st.opacity !== "0";
    } catch (e) { return false; }
  };
  const inView = (r) => r.width > 1 && r.height > 1 && r.top < innerHeight &&
    r.bottom > 0 && r.left < innerWidth && r.right > 0;
  const sortOf = (el) => {
    const s = el.querySelector(":scope > .child-sort > span");
    return s ? (s.textContent || "").trim() : null;
  };
  const rectOf = (el) => {
    const r = el.getBoundingClientRect();
    return {x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height)};
  };
  const target = document.getElementById(id);
  let targetInfo = null;
  if (target) {
    const r = target.getBoundingClientRect();
    const top = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
    const node = top ? top.closest(".child-info") : null;
    targetInfo = {
      exists: true,
      cls: String(target.className || ""),
      sort_no: sortOf(target),
      rect: rectOf(target),
      in_viewport: inView(r),
      hit: top ? {
        tag: top.tagName,
        cls: String(top.className || "").slice(0, 120),
        node_id: node ? node.getAttribute("id") : null,
        self: node !== null && node.getAttribute("id") === id,
      } : null,
    };
  }
  const video = document.querySelector("video");
  const dialogues = Array.from(document.querySelectorAll(".el-dialog, .el-overlay-dialog"))
    .filter(vis)
    .map((d) => ({cls: String(d.className || "").slice(0, 100),
                  text: (d.innerText || "").replace(/\s+/g, " ").slice(0, 120)}));
  const captcha = Array.from(document.querySelectorAll(
      "[id^='tcaptcha_transform'], .yidun_popup, .yidun_modal, iframe[src*='captcha']"))
    .filter(vis)
    .filter((el) => inView(el.getBoundingClientRect()))
    .map((el) => ({tag: el.tagName, id: el.id || null,
                   cls: String(el.className || "").slice(0, 80), rect: rectOf(el)}));
  const loading = Array.from(document.querySelectorAll(".el-loading-mask, .el-loading-spinner"))
    .filter(vis).length;
  return {
    url: location.href,
    title: document.title,
    lessons: document.querySelectorAll(".child-info.hasvideo").length,
    current: Array.from(document.querySelectorAll(".child-info.current")).map((el) => ({
      id: el.getAttribute("id"), sort_no: sortOf(el), cls: String(el.className || ""),
    })),
    target: targetInfo,
    video: video ? {
      duration: Number.isFinite(video.duration) ? video.duration : null,
      currentTime: video.currentTime,
      paused: video.paused,
      readyState: video.readyState,
      src: String(video.currentSrc || video.src || "").slice(0, 200),
    } : null,
    dialogs: dialogues,
    iframes: Array.from(document.querySelectorAll("iframe")).map((f) => ({
      src: (f.src || "").slice(0, 160), visible: vis(f),
    })),
    captcha: captcha,
    loading_visible: loading,
  };
}
"""

#: 关键 DOM 片段：目标课时 / 当前课时 / 可见弹窗（落盘）。
DOM_SNIPPET_JS: Final = r"""
(id) => {
  const LIMIT = 6000;
  const vis = (el) => {
    try {
      const r = el.getBoundingClientRect();
      const st = getComputedStyle(el);
      return r.width > 1 && r.height > 1 && st.display !== "none" && st.visibility !== "hidden";
    } catch (e) { return false; }
  };
  const cut = (raw) => (raw || "").slice(0, LIMIT);
  const target = document.getElementById(id);
  return {
    target: target ? cut(target.outerHTML) : null,
    current: Array.from(document.querySelectorAll(".child-info.current"))
      .slice(0, 3).map((el) => cut(el.outerHTML)),
    dialogs: Array.from(document.querySelectorAll(".el-dialog, .el-overlay-dialog"))
      .filter(vis).slice(0, 3).map((el) => cut(el.outerHTML)),
  };
}
"""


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
    """统一输出（flush，长步骤里也能及时看到进度）。"""
    print(message, flush=True)


def _json_safe(value: Any) -> Any:
    """把页面返回值收窄成可 JSON 序列化的结构（NaN/Infinity → None）。"""
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return None
        return value
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def _resolve_path(raw: Path | None, default: Path) -> Path:
    """相对路径按仓库根解析。"""
    if raw is None:
        return default
    return raw if raw.is_absolute() else (_REPO_ROOT / raw)


def _out_dir(raw: Path | None) -> Path:
    """输出目录：默认 _诊断/activate-<时间戳>。"""
    if raw is not None:
        return _resolve_path(raw, DEFAULT_OUT_ROOT)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return DEFAULT_OUT_ROOT / f"activate-{stamp}"


def _parse_times(raw: str) -> tuple[float, ...]:
    """"0.5,2,5" → (0.5, 2.0, 5.0)（去重升序；非法值报错）。"""
    times: list[float] = []
    for chunk in str(raw).replace("，", ",").split(","):
        text = chunk.strip()
        if not text:
            continue
        try:
            value = float(text)
        except ValueError:
            raise ValueError(f"--snapshots 里有非数字：{text!r}") from None
        if value <= 0:
            raise ValueError(f"--snapshots 的时刻必须为正数：{value}")
        times.append(value)
    if not times:
        raise ValueError("--snapshots 不能为空（示例：0.5,2,5）")
    return tuple(sorted(set(times)))


def _parse_strategies(raw: str) -> tuple[str, ...]:
    """"click-node,dom-click" → 策略 id 元组；不认识的 id 报错。"""
    chosen: list[str] = []
    for chunk in str(raw).replace("，", ",").split(","):
        text = chunk.strip()
        if not text:
            continue
        if text not in STRATEGY_LABELS:
            known = "、".join(STRATEGY_LABELS)
            raise ValueError(f"未知策略 {text!r}；可用：{known}")
        chosen.append(text)
    if not chosen:
        raise ValueError("--strategies 不能为空")
    return tuple(dict.fromkeys(chosen))


def build_parser() -> argparse.ArgumentParser:
    """CLI 参数定义（--help 即验收项）。"""
    parser = argparse.ArgumentParser(
        prog="python tools/diagnose_activate.py",
        description=(
            "课时激活诊断：逐策略点击目标课时，记录点击前状态 + 点击后各时刻的 DOM 摘要、"
            "截图与关键 DOM 片段，判定 activated / already-active / blocked / new-page / no-op。"
        ),
        epilog=(
            "退出码：0=有策略成功激活；1=其它错误；2=需要登录但等待超时；3=课型未识别；"
            "4=课时未找到；5=所有策略都没能激活。"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--url", default=None, metavar="URL", help="课程播放页 URL（必填）")
    parser.add_argument(
        "--lesson",
        default=None,
        metavar="序号|sort_no",
        help="目标课时：纯数字=扁平序号（0 起）；含点号=sort_no（如 1.2）",
    )
    parser.add_argument("--profile", type=Path, default=None, help="用户数据目录（默认 userdata/browser-profile）")
    parser.add_argument("--state", type=Path, default=None, help="登录态文件（默认按 --profile 推导）")
    parser.add_argument("--channel", choices=("msedge", "chrome"), default="msedge", help="浏览器通道（默认 msedge）")
    parser.add_argument("--headless", action="store_true", help="无头模式（需要人工登录时会给退出码 2）")
    parser.add_argument(
        "--login-timeout",
        type=float,
        default=DEFAULT_LOGIN_TIMEOUT_S,
        metavar="SECONDS",
        help="人工登录等待上限（默认 300）",
    )
    parser.add_argument("--no-login-probe", action="store_true", help="跳过学生端登录探针（直接开课程页）")
    parser.add_argument("--out", type=Path, default=None, help="输出目录（默认 _诊断/activate-<时间戳>）")
    parser.add_argument("--settle", type=float, default=PAGE_SETTLE_S, metavar="SECONDS", help="每次打开课程页后的稳定等待（默认 2.5）")
    parser.add_argument(
        "--snapshots",
        default=",".join(f"{item:g}" for item in DEFAULT_SNAPSHOT_TIMES),
        metavar="SECONDS",
        help="点击后抓 DOM 摘要的时刻（默认 0.5,2,5）",
    )
    parser.add_argument(
        "--strategies",
        default=",".join(DEFAULT_STRATEGIES),
        metavar="IDS",
        help="要试的策略（逗号分隔；默认全部）",
    )
    parser.add_argument(
        "--click-timeout",
        type=int,
        default=CLICK_TIMEOUT_MS,
        metavar="MS",
        help=f"单次点击上限（默认 {CLICK_TIMEOUT_MS}）",
    )
    parser.add_argument("--no-reload", action="store_true", help="策略之间不重新加载课程页（默认每个策略前重载，保证同一起点）")
    parser.add_argument("--note", default="", help="写进 report.json 的备注（不要放凭证）")
    return parser


def _validate_args(args: argparse.Namespace) -> str | None:
    """参数校验：返回错误文案；None 表示通过。"""
    raw_url = getattr(args, "url", None)
    if raw_url is None or not str(raw_url).strip():
        return "必须给 --url（课程播放页链接）"
    if not str(raw_url).strip().lower().startswith(("http://", "https://")):
        return f"--url 不是合法 http(s) 链接：{raw_url}"
    if args.login_timeout <= 0:
        return f"--login-timeout 必须为正数：{args.login_timeout}"
    if args.settle < 0:
        return f"--settle 不能为负：{args.settle}"
    if args.click_timeout <= 0:
        return f"--click-timeout 必须为正数：{args.click_timeout}"
    raw_lesson = getattr(args, "lesson", None)
    if raw_lesson is not None and not str(raw_lesson).strip():
        return "--lesson 不能是空字符串（纯数字=序号 0 起；含点号=sort_no，如 1.2）"
    return None


# ---------------------------------------------------------------------------
# 页面交互
# ---------------------------------------------------------------------------


def _page_url(page: object) -> str:
    """读页面 URL（异常时返回空串）。"""
    try:
        return str(getattr(page, "url", "") or "").strip()
    except Exception:
        return ""


def _context_page_urls(page: object) -> list[str]:
    """同一上下文里所有页面的 URL（脱敏后）——点课时可能开新标签页。"""
    try:
        pages = list(getattr(page.context, "pages", []) or [])
    except Exception:
        return []
    return [redact_url(_page_url(item)) for item in pages]


async def _ensure_login(
    page: object, session: _SessionLike, timeout_s: float, headless: bool
) -> int | None:
    """确保登录态可用；返回 None 表示继续，否则是退出码。"""
    probe = await probe_login(page, settle_s=PROBE_SETTLE_S)
    _print(f"  登录态：{probe.state.value}（探针 {probe.elapsed_s:.1f}s）— {probe.evidence}")
    if probe.is_logged_in:
        return None
    if probe.state is LoginState.UNKNOWN:
        _print("  ! 登录态判不出来，先继续；若课程页被弹登录，会再给一次人工登录机会。")
        return None
    if headless:
        _print(f"  [X] 需要登录，但 --headless 模式没法人工登录（退出码 {EXIT_LOGIN_TIMEOUT}）。")
        return EXIT_LOGIN_TIMEOUT
    _print("  需要人工登录智慧树（本工具不填账号密码、不点提交）：")
    _print("    1) 在刚打开的浏览器窗口里手动登录（推荐扫码）；")
    _print(f"    2) 登录成功后不用管，脚本会自动继续（最多等 {timeout_s:g}s）。")
    try:
        done = await wait_for_login(page, timeout_s)
    except LoginTimeoutError as err:
        _print(f"  [X] {err}")
        return EXIT_LOGIN_TIMEOUT
    _print(f"  [OK] {done.evidence}")
    saved = await save_login_state(session)
    _print(f"  登录态已保存（{saved} 条）")
    return None


async def _open_course(page: object, url: str, settle_s: float) -> bool:
    """打开课程页并等 SPA 渲染；失败返回 False。"""
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=COURSE_NAV_TIMEOUT_MS)  # type: ignore[attr-defined]
    except Exception as err:
        _print(f"  [X] 打开课程页失败：{type(err).__name__}: {err}")
        return False
    if settle_s > 0:
        await asyncio.sleep(settle_s)
    _print(f"  当前页面：{redact_url(_page_url(page)) or '未知地址'}")
    return True


def _detect_adapter(registry: Registry, urls: Sequence[str]) -> CourseAdapter | None:
    """按「当前页面 URL → 用户给的 URL」依次识别课型。"""
    for url in urls:
        if not url:
            continue
        adapter = registry.detect(url)
        if adapter is not None:
            return adapter
    return None


async def _collect_catalog(adapter: CourseAdapter, page: object) -> Catalog:
    """采目录（SPA 首屏慢时有限重试）。"""
    last: Exception | None = None
    for attempt in range(1, CATALOG_ATTEMPTS + 1):
        try:
            return await adapter.catalog(page)
        except NotImplementedError:
            raise
        except Exception as err:
            last = err
            if attempt >= CATALOG_ATTEMPTS:
                raise
            _print(
                f"  ! 目录采集第 {attempt}/{CATALOG_ATTEMPTS} 次失败（{type(err).__name__}），"
                f"{CATALOG_RETRY_S:g}s 后重试"
            )
            await asyncio.sleep(CATALOG_RETRY_S)
    raise last if last is not None else RuntimeError("目录采集失败")


def _select_lesson(lessons: Sequence[Lesson], raw: str | None) -> Lesson | None:
    """按 --lesson 选课时（纯数字=扁平序号；含点号=sort_no；不给=第一节待学）。"""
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
    for lesson in lessons:
        if lesson.title == text:
            return lesson
    return None


def _format_lesson(lesson: Lesson) -> str:
    """课时 → 一行摘要。"""
    parts = [f"#{lesson.index}"]
    if lesson.sort_no:
        parts.append(lesson.sort_no)
    parts.append(lesson.title)
    if lesson.lesson_id:
        parts.append(f"id={lesson.lesson_id}")
    if lesson.duration_s is not None:
        parts.append(f"{lesson.duration_s / 60:.1f} 分钟")
    return " · ".join(parts)


async def _snapshot(page: object, out_dir: Path, label: str, target_id: str) -> dict[str, Any]:
    """抓一次 DOM 摘要 + 截图 + 关键 DOM 片段。"""
    try:
        raw = await page.evaluate(DOM_STATE_JS, target_id)  # type: ignore[attr-defined]
    except Exception as err:
        raw = {"error": f"{type(err).__name__}: {err}", "url": _page_url(page)}
    info: dict[str, Any] = _json_safe(raw if isinstance(raw, Mapping) else {"raw": raw})
    info["label"] = label
    info["context_pages"] = _context_page_urls(page)
    shot = out_dir / f"{label}.png"
    try:
        await page.screenshot(path=str(shot))  # type: ignore[attr-defined]
        info["screenshot"] = shot.name
    except Exception as err:
        info["screenshot_error"] = f"{type(err).__name__}: {err}"
    dom_path = out_dir / f"{label}.dom.txt"
    try:
        snippet = await page.evaluate(DOM_SNIPPET_JS, target_id)  # type: ignore[attr-defined]
        dom_path.write_text(
            json.dumps(_json_safe(snippet), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        info["dom_snippet"] = dom_path.name
    except Exception as err:
        info["dom_snippet_error"] = f"{type(err).__name__}: {err}"
    return info


def _current_identity_matches(row: Mapping[str, Any], lesson: Lesson) -> bool:
    """一行 current 记录是否就是目标课时（按 id / sort_no 身份）。"""
    row_id = row.get("id")
    row_sort = row.get("sort_no")
    if lesson.lesson_id and isinstance(row_id, str) and row_id == lesson.lesson_id:
        return True
    return bool(
        lesson.sort_no and isinstance(row_sort, str) and row_sort == lesson.sort_no
    )


def _target_active(state: Mapping[str, Any], lesson: Lesson) -> bool:
    """该时刻目标课时是否是 current。"""
    rows = state.get("current")
    if not isinstance(rows, list):
        return False
    return any(
        isinstance(row, Mapping) and _current_identity_matches(row, lesson) for row in rows
    )


def _course_host_ok(url: str) -> bool:
    """URL 是否还在 wisdom 课程域（跳到 www.zhihuishu.com 就是被踢了）。"""
    lowered = (url or "").lower()
    return any(host in lowered for host in WISDOM_COURSE_HOSTS)


def _summarize_state(state: Mapping[str, Any]) -> str:
    """DOM 摘要 → 控制台一行。"""
    current = state.get("current") or []
    current_text = (
        "、".join(
            f"{row.get('id')}:{row.get('sort_no')}"
            for row in current
            if isinstance(row, Mapping)
        )
        or "（无）"
    )
    target = state.get("target") if isinstance(state.get("target"), Mapping) else {}
    video = state.get("video") if isinstance(state.get("video"), Mapping) else None
    video_text = "（无 video）"
    if video:
        duration = video.get("duration")
        position = video.get("currentTime")
        position_text = round(float(position), 1) if isinstance(position, (int, float)) else "?"
        video_text = (
            f"video {duration if duration is not None else '?'}s@{position_text}s"
            f"{'（暂停）' if video.get('paused') else '（播放中）'}"
        )
    dialogs = len(state.get("dialogs") or [])
    captcha = len(state.get("captcha") or [])
    loading = state.get("loading_visible") or 0
    return (
        f"current={current_text} 目标class={target.get('cls') or '缺失'} "
        f"{video_text} 弹窗{dialogs} 验证{captcha} loading{loading} "
        f"课时数{state.get('lessons')}"
    )


def _verdict(entry: Mapping[str, Any], lesson: Lesson) -> str:
    """给一个策略的完整时间线下判定。"""
    pre = entry.get("pre") or {}
    if isinstance(pre, Mapping) and _target_active(pre, lesson):
        return VERDICT_ALREADY_ACTIVE
    timeline = [
        item for item in (entry.get("timeline") or []) if isinstance(item, Mapping)
    ]
    if any(_target_active(item, lesson) for item in timeline):
        return VERDICT_ACTIVATED
    if any(item.get("url") and not _course_host_ok(str(item.get("url"))) for item in timeline):
        return VERDICT_NEW_PAGE
    pre_target = pre.get("target") if isinstance(pre, Mapping) else None
    pre_hit = pre_target.get("hit") if isinstance(pre_target, Mapping) else None
    pre_blocked = isinstance(pre_hit, Mapping) and not pre_hit.get("self")
    if any(item.get("captcha") for item in timeline):
        return VERDICT_BLOCKED
    if pre_blocked and any(item.get("dialogs") for item in timeline):
        return VERDICT_BLOCKED
    action = entry.get("action") or {}
    if isinstance(action, Mapping) and action.get("error"):
        return VERDICT_ERROR
    return VERDICT_NO_OP


async def _run_strategy(
    page: object,
    locator: Any,
    strategy: str,
    lesson: Lesson,
    out_dir: Path,
    snapshots: Sequence[float],
    click_timeout_ms: int,
) -> dict[str, Any]:
    """在一个干净页面上执行一个策略，返回完整证据（含判定）。"""
    entry: dict[str, Any] = {
        "id": strategy,
        "label": STRATEGY_LABELS.get(strategy, strategy),
        "pre": {},
        "action": {},
        "timeline": [],
    }
    target_id = lesson.lesson_id or ""
    pre = await _snapshot(page, out_dir, f"{strategy}-00-pre", target_id)
    entry["pre"] = pre
    _print(f"  点击前：{_summarize_state(pre)}")
    target = pre.get("target") if isinstance(pre.get("target"), Mapping) else {}
    if _target_active(pre, lesson):
        entry["verdict"] = VERDICT_ALREADY_ACTIVE
        _print("    → 目标本来就是 current，无需点击（already-active）")
        return entry
    if target and isinstance(target.get("hit"), Mapping) and not target["hit"].get("self"):
        hit = target["hit"]
        _print(
            f"    ! 目标中心被遮挡：<{hit.get('tag')} class={hit.get('cls')}>"
            "（真实鼠标点击会先点到遮罩上）"
        )
    action: dict[str, Any] = {"mode": STRATEGY_LABELS.get(strategy, strategy), "error": None}
    started = time.monotonic()
    try:
        if strategy == STRATEGY_CLICK_NODE:
            await locator.click(timeout=click_timeout_ms)
        elif strategy == STRATEGY_SCROLL_CLICK:
            await locator.scroll_into_view_if_needed(timeout=click_timeout_ms)
            box = await locator.bounding_box()
            if box is None:
                raise RuntimeError("课时节点没有几何信息（不可见/不在 DOM 里）")
            x = float(box["x"]) + float(box["width"]) / 2.0
            y = float(box["y"]) + float(box["height"]) / 2.0
            action["click_point"] = [round(x, 1), round(y, 1)]
            action["hit"] = _json_safe(
                await page.evaluate(HIT_TEST_JS, [x, y, lesson.lesson_id])  # type: ignore[attr-defined]
            )
            await page.mouse.click(x, y)  # type: ignore[attr-defined]
        elif strategy == STRATEGY_CLICK_TITLE:
            action["click_point"] = "标题文本 .child-name"
            await locator.locator(TITLE_SELECTOR).first.click(timeout=click_timeout_ms)
        elif strategy == STRATEGY_DBLCLICK_NODE:
            await locator.dblclick(timeout=click_timeout_ms)
        elif strategy == STRATEGY_CLICK_SORT:
            action["click_point"] = "编号区域 .child-sort"
            await locator.locator(".child-sort").first.click(timeout=click_timeout_ms)
        elif strategy == STRATEGY_DOM_CLICK:
            await locator.evaluate("element => element.click()")
        else:  # pragma: no cover - 参数层已校验
            raise ValueError(f"未知策略：{strategy}")
        action["ok"] = True
    except Exception as err:
        action["ok"] = False
        action["error"] = f"{type(err).__name__}: {err}"[:400]
        _print(f"    ! 点击动作失败：{action['error']}")
    action["elapsed_ms"] = int((time.monotonic() - started) * 1000)
    entry["action"] = action

    elapsed = 0.0
    for moment in snapshots:
        wait_s = max(float(moment) - elapsed, 0.0)
        if wait_s > 0:
            await asyncio.sleep(wait_s)
        elapsed = float(moment)
        state = await _snapshot(page, out_dir, f"{strategy}-{moment:g}s", target_id)
        state["at_s"] = moment
        entry["timeline"].append(state)
        _print(f"    [{moment:g}s] {_summarize_state(state)}")
        if _target_active(state, lesson):
            _print("    → current 已移到目标（activated）")
            break
        if state.get("url") and not _course_host_ok(str(state["url"])):
            _print(f"    → 页面被跳到课程域之外：{redact_url(str(state['url']))}（new-page）")
            break
    entry["verdict"] = _verdict(entry, lesson)
    return entry


async def _reload_course(
    page: object, url: str, settle_s: float, adapter: WisdomAdapter
) -> bool:
    """策略之间重载课程页，回到「刚打开课程页」同一起点。"""
    _print("  重载课程页（回到同一起点）…")
    if not await _open_course(page, url, settle_s):
        return False
    closed = await adapter.dismiss_known_popups(page, budget_ms=DISMISS_BUDGET_MS)
    if closed:
        _print(f"  关掉 {closed} 个整屏提醒弹窗（学前必读/课程提醒）")
    return True


async def run_diagnose(
    args: argparse.Namespace,
    *,
    session_factory: Any | None = None,
    registry: Registry | None = None,
) -> int:
    """主流程：打开课程页 → 定位课时 → 逐策略点击并记录证据（返回退出码）。"""
    _make_output_safe()
    problem = _validate_args(args)
    if problem is not None:
        _print(f"[X] {problem}")
        return EXIT_ERROR
    try:
        snapshot_times = _parse_times(args.snapshots)
        strategies = _parse_strategies(args.strategies)
    except ValueError as err:
        _print(f"[X] {err}")
        return EXIT_ERROR

    out_dir = _out_dir(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    profile_dir = _resolve_path(args.profile, DEFAULT_PROFILE_DIR)
    state_path = _resolve_path(args.state, default_state_path(profile_dir))
    adapter_registry = registry or build_default_registry()
    factory = session_factory or BrowserSession
    config = SessionConfig(
        profile_dir=profile_dir,
        channel=args.channel,
        headless=args.headless,
        state_path=state_path,
    )
    _print(f"输出目录：{out_dir}")
    _print(f"用户数据目录：{profile_dir}")
    _print(f"登录态文件：{state_path}")
    try:
        session: _SessionLike = factory(config)
    except Exception as err:
        _print(f"[X] 创建浏览器会话失败：{type(err).__name__}: {err}")
        return EXIT_ERROR
    try:
        await session.open()
        page = session.page
        _print(
            f"[1/4] 浏览器已启动：channel={args.channel} headless={args.headless} "
            f"版本={session.browser_version or '未知'}"
        )
        if not args.no_login_probe:
            _print("[2/4] 登录态探针（学生端首页）")
            login_code = await _ensure_login(page, session, args.login_timeout, args.headless)
            if login_code is not None:
                return login_code
        else:
            _print("[2/4] 跳过登录探针（--no-login-probe）")
        _print("[3/4] 打开课程页并辨认课型")
        target_url = str(args.url).strip()
        _print(f"  目标：{redact_url(target_url)}")
        if not await _open_course(page, target_url, args.settle):
            return EXIT_ERROR
        adapter = _detect_adapter(adapter_registry, (_page_url(page), target_url))
        if adapter is None:
            known = "、".join(DEFAULT_ADAPTER_IDS)
            _print(f"[X] 课型未识别（退出码 {EXIT_UNRECOGNIZED}）：URL 没命中任何已知课型（已知：{known}）。")
            return EXIT_UNRECOGNIZED
        _print(f"  课型：{adapter.id} · {adapter.display_name}")
        if not isinstance(adapter, WisdomAdapter):
            _print(f"[X] 目前只支持 wisdom 激活诊断（识别到 {adapter.id}）。")
            return EXIT_UNRECOGNIZED
        _print("[4/4] 采集目录并定位课时")
        try:
            catalog = await _collect_catalog(adapter, page)
        except Exception as err:
            _print(f"[X] 目录采集失败：{type(err).__name__}: {err}")
            return EXIT_ERROR
        _print(f"  课时总数：{len(catalog.lessons)}（课程：{catalog.course_title or '未知'}）")
        lesson = _select_lesson(catalog.lessons, args.lesson)
        if lesson is None:
            wanted = "(默认待学)" if args.lesson is None else str(args.lesson)
            preview = "、".join(item.sort_no or f"#{item.index}" for item in catalog.lessons[:10])
            _print(f"[X] 目录里找不到课时 {wanted}（退出码 {EXIT_LESSON_NOT_FOUND}）。")
            _print(f"    可用 sort_no（前 10 个）：{preview}")
            return EXIT_LESSON_NOT_FOUND
        _print(f"  目标课时：{_format_lesson(lesson)}")
        locator = await adapter.locate_lesson(page, lesson)
        if locator is None:
            _print(f"[X] 目标课时在 DOM 里定位不到（lesson_id={lesson.lesson_id}）。")
            return EXIT_LESSON_NOT_FOUND

        entries: list[dict[str, Any]] = []
        reload_each = not args.no_reload
        for index, strategy in enumerate(strategies, start=1):
            _print("")
            _print(f"[策略 {index}/{len(strategies)}] {strategy}：{STRATEGY_LABELS[strategy]}")
            if index > 1 and reload_each:
                if not await _reload_course(page, target_url, args.settle, adapter):
                    _print("  [X] 重载课程页失败，停止后续策略。")
                    break
            elif index > 1 and not _course_host_ok(_page_url(page)):
                _print(f"  [X] 页面已不在课程域（{redact_url(_page_url(page))}），停止后续策略。")
                break
            elif index == 1:
                closed = await adapter.dismiss_known_popups(page, budget_ms=DISMISS_BUDGET_MS)
                if closed:
                    _print(f"  关掉 {closed} 个整屏提醒弹窗（学前必读/课程提醒）")
            locator = await adapter.locate_lesson(page, lesson)
            if locator is None:
                _print("  [X] 定位不到目标课时，停止后续策略。")
                break
            entry = await _run_strategy(
                page, locator, strategy, lesson, out_dir, snapshot_times, args.click_timeout
            )
            entries.append(entry)
            _print(f"    → 判定：{entry['verdict']}")

        activated_by = next(
            (entry["id"] for entry in entries if entry["verdict"] == VERDICT_ACTIVATED), None
        )
        already = any(entry["verdict"] == VERDICT_ALREADY_ACTIVE for entry in entries)
        new_page_ids = [entry["id"] for entry in entries if entry["verdict"] == VERDICT_NEW_PAGE]
        blocked_ids = [entry["id"] for entry in entries if entry["verdict"] == VERDICT_BLOCKED]
        report = {
            "schema": "lumina.diagnose-activate/1",
            "generated_at": datetime.now(UTC).isoformat(),
            "note": args.note,
            "url": redact_url(target_url),
            "final_url": redact_url(_page_url(page)),
            "course": {
                "title": catalog.course_title,
                "course_id": catalog.course_id,
                "lessons": len(catalog.lessons),
            },
            "lesson": {
                "index": lesson.index,
                "sort_no": lesson.sort_no,
                "title": lesson.title,
                "lesson_id": lesson.lesson_id,
                "duration_s": lesson.duration_s,
                "platform_progress": lesson.platform_progress,
            },
            "browser": {
                "channel": args.channel,
                "headless": bool(args.headless),
                "version": session.browser_version,
            },
            "snapshot_times_s": list(snapshot_times),
            "strategies_requested": list(strategies),
            "strategies": entries,
            "conclusion": {
                "activated_by": activated_by,
                "already_active": already,
                "new_page": new_page_ids,
                "blocked": blocked_ids,
                "root_cause": _root_cause(activated_by, already, new_page_ids, blocked_ids),
            },
        }
        (out_dir / "report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        summary = _render_summary(report)
        (out_dir / "summary.txt").write_text(summary + "\n", encoding="utf-8")
        _print("")
        _print(summary)
        _print("")
        _print(f"证据目录：{out_dir}")
        if activated_by is not None:
            _print(f"[OK] 成功策略：{activated_by}")
            return EXIT_OK
        if already:
            _print("[OK] 目标课时在点击前就是 current（already-active）；无法据此验证点击链路。")
            return EXIT_OK
        _print(f"[X] 所有策略都没能激活目标课时（退出码 {EXIT_NOT_ACTIVATED}），详见 summary.txt。")
        return EXIT_NOT_ACTIVATED
    except Exception as err:
        _print(f"[X] 运行失败：{type(err).__name__}: {err}")
        return EXIT_ERROR
    finally:
        await session.close()


def _root_cause(
    activated_by: str | None,
    already: bool,
    new_page_ids: Sequence[str],
    blocked_ids: Sequence[str],
) -> str:
    """根据判定给出根因结论（写进 report/summary）。"""
    if activated_by is not None:
        if STRATEGY_DOM_CLICK in new_page_ids:
            return (
                f"真实鼠标策略 {activated_by} 能激活；旧实现 {STRATEGY_DOM_CLICK}"
                "（element.click，isTrusted=false）会触发平台反爬：current 不移动、"
                "页面被跳到门户首页。→ 旧版 activate() 的点击方式是激活超时的根因。"
            )
        return f"真实鼠标策略 {activated_by} 成功把 current 移到目标课时。"
    if already:
        return "目标课时在点击前就是 current（already-active），本次没有验证「点击→current 迁移」。"
    if new_page_ids and blocked_ids:
        return (
            f"策略 {list(new_page_ids)} 导致页面被跳到课程域之外；"
            f"策略 {list(blocked_ids)} 被弹窗/验证挡住。"
        )
    if new_page_ids:
        return (
            f"策略 {list(new_page_ids)} 点击后页面被跳到课程域之外"
            "（平台拦截了合成事件或需要人工处理）。"
        )
    if blocked_ids:
        return f"策略 {list(blocked_ids)} 被遮挡层/验证挡住；请先人工关掉提醒弹窗再重跑。"
    return "所有策略都没让 current 移动，也没出现跳转/遮挡：点击事件可能没被 Vue 处理器接收。"


def _render_summary(report: Mapping[str, Any]) -> str:
    """人话摘要（summary.txt 与控制台共用）。"""
    lesson = report.get("lesson") or {}
    course = report.get("course") or {}
    browser = report.get("browser") or {}
    lines = [
        "课时激活诊断报告",
        f"  课程：{course.get('title') or '未知'}（{course.get('lessons')} 课时）",
        f"  目标：#{lesson.get('index')} {lesson.get('sort_no') or ''} {lesson.get('title') or ''}"
        f"（id={lesson.get('lesson_id')}）",
        f"  URL：{report.get('url')}",
        f"  浏览器：{browser.get('channel')} headless={browser.get('headless')}",
        "",
        "策略判定：",
    ]
    for entry in report.get("strategies") or []:
        if not isinstance(entry, Mapping):
            continue
        action = entry.get("action") or {}
        note = ""
        if isinstance(action, Mapping):
            note = str(action.get("error") or action.get("click_point") or "")
        lines.append(f"  - {entry.get('id')}：{entry.get('verdict')}  （{note}）")
    conclusion = report.get("conclusion") or {}
    lines.append("")
    lines.append(f"根因结论：{conclusion.get('root_cause') or '（无）'}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI 入口。"""
    _make_output_safe()
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        return asyncio.run(run_diagnose(args))
    except KeyboardInterrupt:
        _print("已取消。")
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
