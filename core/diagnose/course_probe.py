"""课程页探测：iframe 遍历 + 帧内课型探测 + catalog.json(v2) 组装。

2026-12-15 真机事故：课程页探测「打开了课程页」和「真的进到课程页」是两回事。
那次 ``--url`` 直接打开课程页后，控制台打印的还是 wisdom-mooc，但 20 秒探测超时后
页面已经退回学生首页，结果 5 类课型全 0 命中、快照是首页。本模块把探测拆成三步，
每一步都可断言：

1. :func:`probe_frames` —— 枚举 ``page.frames``，对每一帧统计 5 类课型的 item 命中数
   （融合/共享课的真实目录常在 iframe 里，只看主 frame 必然 0 命中）；
2. :func:`choose_best_frame` —— 取命中最多的一帧（并列时优先主帧），结果记进
   ``catalog.json`` 的 ``frames`` 段，方便下次直接盯那一帧；
3. :func:`poll_catalog_items` —— 轮询等候选目录出现；轮询期间每轮做一次导航校验，
   一旦被弹回首页/登录页立即返回 ``abort_reason``，不白等 20 秒。

这里只做「探测」和「组装」，不负责点击进入与落快照（那是 CLI 层的事）。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

from core.diagnose.catalog_spec import (
    CATALOG_SPECS,
    DETECT_TIMEOUT_MS,
    LESSON_PREVIEW_LIMIT,
    CatalogProbeResult,
    CatalogSelectors,
    LessonProbe,
    build_catalogs_section,
    parse_progress,
)
from core.diagnose.course_nav import NavVerdict, describe_verdict
from core.diagnose.snapshot import redact_url

__all__ = [
    "LOCATOR_TIMEOUT_MS",
    "MAX_FRAMES",
    "POLL_INTERVAL_MS",
    "CatalogPoll",
    "FrameProbe",
    "build_course_document",
    "choose_best_frame",
    "frames_of",
    "poll_catalog_items",
    "probe_catalogs_in_frame",
    "probe_frames",
]

#: 读标题/进度的单次 locator 超时（ms）：探测阶段不允许继承 30s 默认超时卡住。
LOCATOR_TIMEOUT_MS: Final = 2_000
#: 轮询等目录的间隔（ms）。
POLL_INTERVAL_MS: Final = 500
#: 最多枚举多少帧（广告/统计 iframe 可能很多）。
MAX_FRAMES: Final = 25


@dataclass(frozen=True, slots=True)
class FrameProbe:
    """一帧的探测结果（记录 frame.url 与 5 类课型命中数）。"""

    index: int
    url: str
    is_main: bool
    name: str | None
    item_hits: Mapping[str, int]
    total_items: int
    best_platform: str | None
    best_count: int
    error: str | None = None

    def to_json(self) -> dict[str, Any]:
        """JSON 视图（URL 已脱敏）。"""
        return {
            "index": self.index,
            "url": redact_url(self.url),
            "is_main": self.is_main,
            "name": self.name,
            "item_hits": dict(self.item_hits),
            "total_items": self.total_items,
            "best_platform": self.best_platform,
            "best_count": self.best_count,
            "error": self.error,
        }


@dataclass(frozen=True, slots=True)
class CatalogPoll:
    """轮询等目录的结果（含导航漂移的中止原因）。"""

    waited_ms: int
    item_expression: str
    frame_hits: tuple[int, ...]
    timed_out: bool
    abort_reason: str | None = None
    abort_url: str = ""

    def to_json(self) -> dict[str, Any]:
        """JSON 视图（URL 已脱敏）。"""
        return {
            "waited_ms": self.waited_ms,
            "item_expression": self.item_expression,
            "frame_hits": list(self.frame_hits),
            "timed_out": self.timed_out,
            "abort_reason": self.abort_reason,
            "abort_url": redact_url(self.abort_url),
        }


def _frame_url(frame: object) -> str:
    try:
        return str(getattr(frame, "url", "") or "")
    except Exception:
        return ""


def _frame_name(frame: object) -> str | None:
    try:
        name = getattr(frame, "name", None)
    except Exception:
        return None
    if name is None:
        return None
    text = str(name).strip()
    return text or None


def frames_of(page: object) -> list[object]:
    """枚举页面所有帧（主帧在前，最多 :data:`MAX_FRAMES` 帧）。

    Args:
        page: Playwright ``Page`` 或单测桩。

    Returns:
        帧列表；桩对象没有 ``frames`` 时退化成 ``[main_frame 或 page]``。
    """
    raw = getattr(page, "frames", None)
    if raw is None:
        main = getattr(page, "main_frame", None)
        return [main if main is not None else page]
    try:
        frames = list(raw)
    except Exception:
        return [page]
    return frames[:MAX_FRAMES] or [page]


async def _count(target: object, selector: str) -> int:
    """统计选择器命中数；任何异常都记 0（探测不能因为一帧报错就整体失败）。"""
    try:
        locator = target.locator(selector)  # type: ignore[attr-defined]
        return int(await locator.count())
    except Exception:
        return 0


async def probe_frame(
    frame: object,
    index: int,
    *,
    is_main: bool,
    url: str | None = None,
    name: str | None = None,
) -> FrameProbe:
    """统计单帧里 5 类课型的 item 命中数。"""
    item_hits: dict[str, int] = {}
    for platform_id, spec in CATALOG_SPECS.items():
        if spec.item:
            item_hits[platform_id] = await _count(frame, spec.item)
        else:
            item_hits[platform_id] = 0
    total = sum(item_hits.values())
    best_platform: str | None = None
    best_count = 0
    for platform_id in CATALOG_SPECS:
        count = item_hits.get(platform_id, 0)
        if count > best_count:
            best_platform, best_count = platform_id, count
    return FrameProbe(
        index=index,
        url=_frame_url(frame) if url is None else url,
        is_main=is_main,
        name=_frame_name(frame) if name is None else name,
        item_hits=item_hits,
        total_items=total,
        best_platform=best_platform,
        best_count=best_count,
    )


async def probe_frames(page: object) -> tuple[FrameProbe, ...]:
    """枚举所有帧并逐帧探测（保持 ``page.frames`` 顺序）。"""
    frames = frames_of(page)
    main_frame = getattr(page, "main_frame", None)
    probes: list[FrameProbe] = []
    for index, frame in enumerate(frames):
        is_main = frame is main_frame if main_frame is not None else index == 0
        probes.append(await probe_frame(frame, index, is_main=is_main))
    return tuple(probes)


def choose_best_frame(probes: Sequence[FrameProbe]) -> FrameProbe | None:
    """取命中最多的一帧；并列时优先主帧，再优先顺序靠前的帧。

    Returns:
        命中的帧；所有帧都没命中返回 ``None``。
    """
    candidates = [probe for probe in probes if probe.best_count > 0]
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda probe: (
            probe.best_count,
            probe.total_items,
            1 if probe.is_main else 0,
            -probe.index,
        ),
    )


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


async def probe_catalogs_in_frame(
    frame: object,
    preview_limit: int = LESSON_PREVIEW_LIMIT,
) -> tuple[CatalogProbeResult, ...]:
    """在一个帧里跑 5 类课型探测，并抽样命中课型的前 N 个课时。"""
    results: list[CatalogProbeResult] = []
    for platform_id, spec in CATALOG_SPECS.items():
        if not spec.has_selectors or not spec.item:
            results.append(
                CatalogProbeResult(
                    platform_id,
                    count=0,
                    error="spec 未给出选择器（上游未适配，观察位）",
                )
            )
            continue
        try:
            items = frame.locator(spec.item)  # type: ignore[attr-defined]
            count = int(await items.count())
        except Exception as err:
            results.append(
                CatalogProbeResult(
                    platform_id,
                    count=0,
                    error=f"统计 item 失败：{type(err).__name__}: {err}",
                )
            )
            continue
        lessons: list[LessonProbe] = []
        for index in range(min(count, max(preview_limit, 0))):
            lessons.append(await _probe_lesson(items.nth(index), spec, index))
        results.append(CatalogProbeResult(platform_id, count=count, lessons=tuple(lessons)))
    return tuple(results)


async def poll_catalog_items(
    page: object,
    candidate_order: Sequence[str],
    timeout_ms: int,
    *,
    poll_ms: int = POLL_INTERVAL_MS,
    url_check: Callable[[], tuple[NavVerdict, str]] | None = None,
) -> CatalogPoll:
    """轮询等任一帧里出现候选课型的 item。

    Args:
        page: 页面对象。
        candidate_order: 本次候选顺序（决定等哪些 item 选择器）。
        timeout_ms: 等待上限（毫秒）。
        poll_ms: 轮询间隔（毫秒）。
        url_check: 可选导航校验回调，返回 ``(NavVerdict, 依据)``；
            一旦不是 ``course`` 就中止轮询（页面被弹回首页/登录页时不白等）。

    Returns:
        :class:`CatalogPoll`；命中时 ``frame_hits`` 给出命中的帧序号。
    """
    selectors = [
        CATALOG_SPECS[platform_id].item
        for platform_id in candidate_order
        if platform_id in CATALOG_SPECS and CATALOG_SPECS[platform_id].item
    ]
    expression = ", ".join(selector for selector in selectors if selector)
    if not expression:
        return CatalogPoll(
            waited_ms=0,
            item_expression="",
            frame_hits=(),
            timed_out=False,
            abort_reason="候选顺序里没有可等待的选择器",
        )
    started = time.monotonic()
    interval = max(poll_ms, 50) / 1000.0
    while True:
        hits: list[int] = []
        for index, frame in enumerate(frames_of(page)):
            if await _count(frame, expression) > 0:
                hits.append(index)
        if hits:
            return CatalogPoll(
                waited_ms=int((time.monotonic() - started) * 1000),
                item_expression=expression,
                frame_hits=tuple(hits),
                timed_out=False,
            )
        if url_check is not None:
            try:
                verdict, evidence = url_check()
            except Exception as err:
                verdict, evidence = NavVerdict.UNKNOWN, f"导航校验异常：{type(err).__name__}"
            if verdict is not NavVerdict.COURSE:
                return CatalogPoll(
                    waited_ms=int((time.monotonic() - started) * 1000),
                    item_expression=expression,
                    frame_hits=(),
                    timed_out=False,
                    abort_reason=(
                        f"等待目录期间页面离开课程域：{describe_verdict(verdict)}（{evidence}）"
                    ),
                    abort_url=_frame_url(page),
                )
        elapsed = time.monotonic() - started
        if elapsed * 1000 >= timeout_ms:
            return CatalogPoll(
                waited_ms=int(elapsed * 1000),
                item_expression=expression,
                frame_hits=(),
                timed_out=True,
            )
        await asyncio.sleep(min(interval, max(timeout_ms / 1000.0 - elapsed, 0.01)))


def build_course_document(
    *,
    mode: str,
    url: str,
    page_title: str | None = None,
    frame_url: str | None = None,
    candidate_order: Sequence[str] = (),
    detection_frame: int | None = None,
    frames: Sequence[FrameProbe] = (),
    results: Sequence[CatalogProbeResult] = (),
    detected: str | None = None,
    navigation: Mapping[str, Any] | None = None,
    wait_timeout_ms: int = DETECT_TIMEOUT_MS,
    waited_ms: int = 0,
    wait_timed_out: bool = False,
    url_drifted: bool = False,
    snapshots: Mapping[str, Any] | None = None,
    dom_candidates: Mapping[str, Any] | None = None,
    browser: Mapping[str, object] | None = None,
    note: str = "",
    preview_limit: int = LESSON_PREVIEW_LIMIT,
    warnings: Sequence[str] = (),
    captured_at: datetime | None = None,
) -> dict[str, Any]:
    """组装课程页探测的 ``catalog.json``（schema ``lumina.catalog/2``）。

    与 v1 的差别：多了 ``mode`` / ``navigation`` / ``frames`` / ``snapshots`` /
    ``dom_candidates``，``catalogs`` 只来自「命中最多的那一帧」（不再混着首页结果）。

    Args:
        mode: 探测模式（enter-by-name / course-index / direct-url）。
        url: 课程页 URL（顶层页面；落盘前脱敏）。
        page_title: 页面标题。
        frame_url: 参与判定的帧 URL（iframe 场景与顶层不同；落盘前脱敏）。
        candidate_order: 本次候选顺序（来自 resolve_candidate_order）。
        detection_frame: 被选中的帧序号；没命中为 None。
        frames: 所有帧的探测结果。
        results: 被选中帧里的 5 类课型探测结果。
        detected: 识别出的课型；None 表示没识别出来。
        navigation: 进入课程页的尝试记录（``{"attempts": [...], "entered": bool, ...}``）。
        wait_timeout_ms: 等目录 item 的超时（毫秒）。
        waited_ms: 实际等待毫秒数。
        wait_timed_out: 等待是否超时。
        url_drifted: 探测期间页面是否离开过课程域（被弹回）。
        snapshots: 快照文件信息（homepage / course / last-attempt）。
        dom_candidates: ``dom_candidates.json`` 的摘要（路径/来源/统计数）。
        browser: 浏览器信息 ``{"channel","headless","version"}``。
        note: 备注（调用方保证不含凭证）。
        preview_limit: 每个课型最多落几个课时。
        warnings: 探测过程的警告。
        captured_at: 采集时刻（默认当前 UTC）。

    Returns:
        JSON 可序列化的 dict。

    Raises:
        ValueError: ``candidate_order`` / ``detected`` 里有未知课型。
    """
    order = tuple(candidate_order)
    unknown = [platform_id for platform_id in order if platform_id not in CATALOG_SPECS]
    if unknown:
        raise ValueError(f"candidate_order 里有未知课型：{unknown}")
    if detected is not None and detected not in CATALOG_SPECS:
        raise ValueError(f"detected 不是已知课型：{detected}")
    moment = captured_at or datetime.now(UTC)
    return {
        "schema": "lumina.catalog/2",
        "captured_at": moment.isoformat(),
        "note": note,
        "mode": mode,
        "url": redact_url(url),
        "page": {"url": redact_url(url), "title": page_title},
        "detection": {
            "candidate_order": list(order),
            "detected": detected,
            "frame_index": detection_frame,
            "frame_url": redact_url(frame_url or ""),
            "order_source": "spec/selectors.yaml#detection.candidate_resolution",
            "wait_timeout_ms": wait_timeout_ms,
            "waited_ms": waited_ms,
            "wait_timed_out": wait_timed_out,
            "url_drifted": url_drifted,
        },
        "navigation": dict(navigation or {}),
        "frames": [probe.to_json() for probe in frames],
        "lesson_preview_limit": preview_limit,
        "catalogs": build_catalogs_section(results, preview_limit),
        "snapshots": dict(snapshots or {}),
        "dom_candidates": dict(dom_candidates or {}),
        "browser": dict(browser or {}),
        "warnings": list(warnings),
    }
