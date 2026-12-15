"""课程目录探测 CLI（M0 垂直切片：进课 → 判登录 → 认课型 → 采目录 → 落快照）。

用法（在仓库根执行）::

    uv run python tools/probe_catalog.py --url <课程播放页 URL>

流程（每步都会打印进度）：

1. 启动持久化浏览器（系统 Edge/Chrome，profile 默认 userdata/browser-profile）；
2. 打开学生端首页探登录态：已登录直接继续；需要登录则提示用户在浏览器里手动登录，
   并有限等待（默认 300s，超时退出码 2）；M0 不自动填账号密码；
3. 打开课程页，domcontentloaded + 固定稳定等待（默认 2.5s），再探一次登录态；
4. 按 spec 的候选顺序探测 5 类课型（legacy/wisdom/fusion/hike/ai_smart），统计
   item 数量与前 3 个课时的标题/进度；
5. 写 catalog.json + 页面快照（page.html / page.png / meta.json，URL 已脱敏）。

退出码：0 成功；2 需要登录但等待超时；3 未识别到任何课型；1 其它错误。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Final

_REPO_ROOT: Final = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from core.auth import (  # noqa: E402
    LoginProbe,
    LoginState,
    LoginTimeoutError,
    probe_login,
    wait_for_login,
)
from core.diagnose.catalog_spec import (  # noqa: E402
    CATALOG_SPECS,
    DETECT_TIMEOUT_MS,
    LESSON_PREVIEW_LIMIT,
    CatalogProbeResult,
    CatalogSelectors,
    LessonProbe,
    build_catalog_document,
    detect_catalog,
    parse_progress,
    resolve_candidate_order,
)
from core.diagnose.snapshot import capture, redact_url  # noqa: E402
from core.session import DEFAULT_PROFILE_DIR, BrowserSession, SessionConfig  # noqa: E402

__all__ = [
    "EXIT_ERROR",
    "EXIT_LOGIN_TIMEOUT",
    "EXIT_OK",
    "EXIT_UNRECOGNIZED",
    "build_parser",
    "main",
    "run_probe",
]

#: 成功：识别到课型并写出 catalog.json。
EXIT_OK: Final = 0
#: 其它错误（参数非法、浏览器起不来、页面异常等）。
EXIT_ERROR: Final = 1
#: 需要登录但等待超时（或 headless 下无法人工登录）。
EXIT_LOGIN_TIMEOUT: Final = 2
#: 打开了页面，但 5 类课型的选择器一个都没命中。
EXIT_UNRECOGNIZED: Final = 3

#: 人工登录等待上限（秒），与 core.auth.DEFAULT_LOGIN_TIMEOUT_S 对齐。
DEFAULT_LOGIN_TIMEOUT_S: Final = 300.0
#: 进课后固定稳定等待（秒）：spec 说上游固定 1500ms 偏激进（timing.yaml SPA_READY_WAIT_MS）。
DEFAULT_PAGE_SETTLE_S: Final = 2.5
#: 默认输出根目录（相对仓库根；_诊断/ 属于项目容器层，不进仓库）。
DEFAULT_OUT_ROOT: Final = _REPO_ROOT / "_诊断"
#: 读标题/进度的单次上限（ms）：探测阶段不允许继承 30s 默认超时卡住。
LOCATOR_TIMEOUT_MS: Final = 2_000
#: 打开课程页的导航上限（ms）。
COURSE_NAV_TIMEOUT_MS: Final = 45_000


def _make_output_safe() -> None:
    """把 stdout/stderr 改成 errors=replace。

    Windows 控制台默认 GBK：页面标题里只要出现一个 GBK 编码不了的字符（emoji、
    解码失败的替换符等），直接 print 会抛 UnicodeEncodeError 把整个探测打断。
    这里保留原编码、只把不能编码的字符替换成 ?，保证探测不会因为日志而失败。
    """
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
            "课程目录探测：启动持久化浏览器 → 判登录态（需要时人工登录）→ 打开课程页 → "
            "探测 5 类课型/课时/进度 → 写 catalog.json 与页面快照。"
        ),
        epilog=(
            "退出码：0=成功；2=需要登录但等待超时；3=未识别到任何课型；1=其它错误。"
            "示例：uv run python tools/probe_catalog.py --url <课程播放页 URL>"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--url", required=True, help="课程播放页 URL（必填）")
    parser.add_argument(
        "--profile",
        type=Path,
        default=None,
        help="用户数据目录（默认仓库下 userdata/browser-profile；相对路径按仓库根解析）",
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
        "--note",
        default="",
        help="写入 catalog.json / meta.json 的备注（不要放凭证）",
    )
    return parser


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


def _tick_printer(total_s: float):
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


async def _page_title(page: object) -> str | None:
    """读页面标题（失败返回 None，不打断探测）。"""
    try:
        title = await page.title()  # type: ignore[attr-defined]
    except Exception:
        return None
    return str(title).strip() or None


async def _ensure_login(page: object, timeout_s: float, headless: bool) -> LoginProbe | None:
    """确保登录态可用：已登录直接返回；需要登录则提示人工登录并有限等待。

    Returns:
        登录态探测结果；None 表示「需要人工登录但没法等/等超时」，调用方以退出码 2 结束。
    """
    probe = await probe_login(page)
    _print(f"  登录态：{probe.state.value}（探针耗时 {probe.elapsed_s:.1f}s）— {probe.evidence}")
    if probe.is_logged_in:
        return probe
    if probe.state is LoginState.UNKNOWN:
        _print("  ! 登录态未知，先继续；若课程页把页面跳到登录页，会再给一次人工登录机会。")
        return probe
    if headless:
        _print("  [X] 需要登录，但 --headless 模式无法人工登录。")
        _print("    请去掉 --headless 重跑一次，在打开的浏览器窗口里手动完成登录。")
        return None
    _print("  " + "=" * 64)
    _print("  需要人工登录智慧树（M0 不做登录自动化，本工具不会填账号密码）：")
    _print("    1) 在刚刚打开的浏览器窗口里手动登录（推荐扫码）；")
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


async def _open_course(page: object, url: str, settle_s: float) -> None:
    """打开课程页并等 SPA 稳定（domcontentloaded + 固定等待）。"""
    _print(f"  打开课程页：{redact_url(url)}")
    await page.goto(url, wait_until="domcontentloaded", timeout=COURSE_NAV_TIMEOUT_MS)  # type: ignore[attr-defined]
    if settle_s > 0:
        await asyncio.sleep(settle_s)
    title = await _page_title(page)
    current = redact_url(str(getattr(page, "url", "")))
    _print(f"  当前页面：{current or "未知"}（title={title or "未知"}）")


async def _wait_for_catalog(page: object, order: Sequence[str], timeout_ms: int) -> tuple[int, bool]:
    """等候选课型的 item 出现：返回 (等待毫秒, 是否超时)。"""
    selectors = [CATALOG_SPECS[pid].item for pid in order if CATALOG_SPECS[pid].item]
    if not selectors:
        return 0, False
    expression = ", ".join(selectors)
    started = time.monotonic()
    try:
        await page.wait_for_selector(expression, state="attached", timeout=timeout_ms)  # type: ignore[attr-defined]
    except Exception:
        return int((time.monotonic() - started) * 1000), True
    return int((time.monotonic() - started) * 1000), False


async def _probe_lesson(node: object, spec: CatalogSelectors, index: int) -> LessonProbe:
    """从单个课时节点读标题与进度（读不到只记 error，不抛出）。"""
    errors: list[str] = []
    title: str | None = None
    if spec.title:
        try:
            target = node.locator(spec.title).first  # type: ignore[attr-defined]
            title = await target.get_attribute("title", timeout=LOCATOR_TIMEOUT_MS)
            if not title:
                text = await target.inner_text(timeout=LOCATOR_TIMEOUT_MS)
                title = text.strip() or None
        except Exception as err:
            errors.append(f"读标题失败：{type(err).__name__}")
    raw_progress: str | None = None
    progress: float | None = None
    if spec.progress:
        try:
            target = node.locator(spec.progress).first  # type: ignore[attr-defined]
            if spec.progress_attribute:
                raw_progress = await target.get_attribute(
                    spec.progress_attribute, timeout=LOCATOR_TIMEOUT_MS
                )
            else:
                raw_progress = await target.inner_text(timeout=LOCATOR_TIMEOUT_MS)
            progress = parse_progress(raw_progress)
        except Exception as err:
            errors.append(f"读进度失败：{type(err).__name__}")
    return LessonProbe(
        index=index,
        title=title,
        progress=progress,
        raw_progress=raw_progress,
        error="；".join(errors) or None,
    )


async def _probe_catalog(page: object, spec: CatalogSelectors) -> CatalogProbeResult:
    """统计一个课型的 item 数量，并抽样前 N 个课时的标题/进度。"""
    if not spec.has_selectors or spec.item is None:
        return CatalogProbeResult(
            spec.platform_id,
            count=0,
            error="spec 未给出选择器（上游未适配，观察位）",
        )
    try:
        items = page.locator(spec.item)  # type: ignore[attr-defined]
        count = int(await items.count())
    except Exception as err:
        return CatalogProbeResult(
            spec.platform_id,
            count=0,
            error=f"统计 item 失败：{type(err).__name__}: {err}",
        )
    lessons: list[LessonProbe] = []
    for index in range(min(count, LESSON_PREVIEW_LIMIT)):
        lessons.append(await _probe_lesson(items.nth(index), spec, index))
    return CatalogProbeResult(spec.platform_id, count=count, lessons=tuple(lessons))


def _describe_result(result: CatalogProbeResult) -> str:
    """把一个课型的探测结果压成一行（CLI 输出）。"""
    spec = CATALOG_SPECS[result.platform_id]
    if not spec.has_selectors:
        return "无选择器（上游未适配，观察位）"
    if result.error:
        return f"探测失败：{result.error}"
    if result.count == 0:
        return "未命中（0 个）"
    previews: list[str] = []
    for lesson in result.lessons:
        name = lesson.title or "（标题读不到）"
        percent = f"{lesson.progress:g}%" if lesson.progress is not None else "进度未知"
        previews.append(f"{name} {percent}")
    joined = "；".join(previews)
    return f"命中 {result.count} 个课时；前 {len(previews)} 个：{joined}"


def _snapshot_selectors() -> dict[str, str]:
    """给快照统计用的选择器表（5 课型 × 6 字段，命名 <课型>.<字段>）。"""
    names = ("item", "active", "complete", "progress", "title", "course_title")
    selectors: dict[str, str] = {}
    for platform_id, spec in CATALOG_SPECS.items():
        for field_name in names:
            value = getattr(spec, field_name)
            if value:
                selectors[f"{platform_id}.{field_name}"] = str(value)
    return selectors


async def _write_snapshot(
    page: object,
    out_dir: Path,
    note: str,
    browser_version: str | None,
    warnings: list[str],
) -> None:
    """落页面快照（HTML/PNG/meta），把快照自己的告警并进 warnings。"""
    snapshot = await capture(
        page,
        out_dir,
        note,
        selectors=_snapshot_selectors(),
        browser_version=browser_version,
    )
    warnings.extend(snapshot.warnings)
    shot = snapshot.screenshot_path.name if snapshot.screenshot_path else "（截图失败）"
    _print(f"  快照：{snapshot.html_path.name} / {shot} / {snapshot.meta_path.name}")


async def run_probe(args: argparse.Namespace) -> int:
    """主流程（返回退出码；所有异常都转成可读输出）。"""
    _make_output_safe()
    url = str(args.url or "").strip()
    if not url.lower().startswith(("http://", "https://")):
        _print(f"[X] --url 不是合法 http(s) 链接：{args.url}")
        return EXIT_ERROR
    if args.login_timeout <= 0:
        _print(f"[X] --login-timeout 必须为正数：{args.login_timeout}")
        return EXIT_ERROR
    if args.detect_timeout <= 0:
        _print(f"[X] --detect-timeout 必须为正数：{args.detect_timeout}")
        return EXIT_ERROR
    if args.settle < 0:
        _print(f"[X] --settle 不能为负：{args.settle}")
        return EXIT_ERROR

    out_dir = _resolve_output_dir(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    profile_dir = _resolve_path(args.profile, DEFAULT_PROFILE_DIR)
    _print(f"输出目录：{out_dir}")
    _print(f"用户数据目录：{profile_dir}")

    session = BrowserSession(
        SessionConfig(profile_dir=profile_dir, channel=args.channel, headless=args.headless)
    )
    page: object | None = None
    warnings: list[str] = []
    try:
        await session.open()
        page = session.page
        version = session.browser_version or "未知"
        _print(
            f"[1/5] 浏览器已启动：channel={args.channel} "
            f"headless={args.headless} 版本={version}"
        )
        _print("[2/5] 探测登录态（学生端首页）")
        login = await _ensure_login(page, args.login_timeout, args.headless)
        if login is None:
            await _write_snapshot(page, out_dir, "登录失败/超时", session.browser_version, warnings)
            return EXIT_LOGIN_TIMEOUT

        _print("[3/5] 打开课程页")
        await _open_course(page, url, args.settle)
        recheck = await probe_login(page)
        if recheck.needs_login:
            _print(f"  ! 课程页被重定向到登录页（{recheck.evidence}）")
            login = await _ensure_login(page, args.login_timeout, args.headless)
            if login is None:
                note = "登录失败/超时（课程页重定向）"
                await _write_snapshot(page, out_dir, note, session.browser_version, warnings)
                return EXIT_LOGIN_TIMEOUT
            await _open_course(page, url, args.settle)
        current_url = str(getattr(page, "url", "") or url)

        order = resolve_candidate_order(current_url)
        order_text = ", ".join(order)
        _print(f"[4/5] 探测课型：候选顺序 {order_text}")
        _print("  （候选顺序来源：spec/selectors.yaml detection.candidate_resolution）")
        waited_ms, timed_out = await _wait_for_catalog(page, order, args.detect_timeout)
        if timed_out:
            warning = f"等待候选目录 item 超时（{args.detect_timeout}ms）"
            warnings.append(warning)
            _print(f"  ! {warning}；仍继续统计 5 类课型命中数。")
        else:
            _print(f"  候选目录 item 已出现（等待 {waited_ms}ms）")
        results: list[CatalogProbeResult] = []
        for platform_id in CATALOG_SPECS:
            result = await _probe_catalog(page, CATALOG_SPECS[platform_id])
            results.append(result)
            _print(f"  - {platform_id:<9} {_describe_result(result)}")
        detected = detect_catalog(order, results)
        _print(f"  识别结果：{detected or "未识别到任何课型"}")

        _print("[5/5] 写快照与 catalog.json")
        await _write_snapshot(
            page, out_dir, args.note or "课程目录探测", session.browser_version, warnings
        )
        document = build_catalog_document(
            url=current_url,
            results=results,
            candidate_order=order,
            detected=detected,
            note=args.note,
            browser={
                "channel": args.channel,
                "headless": bool(args.headless),
                "version": session.browser_version,
            },
            page_title=await _page_title(page),
            wait_timeout_ms=args.detect_timeout,
            waited_ms=waited_ms,
            wait_timed_out=timed_out,
            warnings=warnings,
        )
        catalog_path = out_dir / "catalog.json"
        catalog_path.write_text(
            json.dumps(document, ensure_ascii=False, indent=2) + chr(10),
            encoding="utf-8",
        )
        _print(f"  catalog.json：{catalog_path}")
        if detected is None:
            _print("[X] 未识别到任何课型（退出码 3）。请把 catalog.json 与本目录快照发给内核代理。")
            return EXIT_UNRECOGNIZED
        _print(f"[OK] 探测完成：课型={detected}，结果目录={out_dir}")
        return EXIT_OK
    except Exception as err:
        _print(f"[X] 探测失败：{type(err).__name__}: {err}")
        if page is not None:
            note = f"异常：{type(err).__name__}"
            try:
                await _write_snapshot(page, out_dir, note, session.browser_version, warnings)
            except Exception as snap_err:
                _print(f"  ! 异常快照也失败：{type(snap_err).__name__}: {snap_err}")
        return EXIT_ERROR
    finally:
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
