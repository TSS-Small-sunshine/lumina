"""课型选择器表 + 目录探测结果的数据契约（M0 探测用，来源：``_方案/spec/selectors.yaml``）。

这个模块只做三件事，全部是**纯函数 / 常量**，不碰浏览器，方便单测：

1. 把 spec 里 5 类课型（legacy / wisdom / fusion / hike / ai_smart）的选择器落成
   :class:`CatalogSelectors`，每条都带 ``source``（spec 里的上游文件:行号），改版时能回溯；
2. 课型识别顺序：与 spec ``detection.candidate_resolution`` 一致 —— 默认
   ``wisdom → legacy → fusion``；URL 含 ``hike.zhihuishu.com`` 只试 hike（不降级）；
   URL 含 ``fusioncourseh5`` 试 ``fusion → wisdom → legacy``；
3. 把探测结果组装成 ``catalog.json`` 的文档结构（URL 先脱敏，**不落 cookie**）。

与 spec 的三处已知差异（故意不照抄，已在代码注释标出）：

* ``ai_smart`` 上游完全未适配（README.md:139），这里保留占位并标 ``unsupported``，
  **不臆造选择器**；
* ``fusion.course_title`` 上游没有（selectors.yaml 标待实测），这里保持 ``None``；
* 进度解析：spec 把「非有限值」归 0，本项目约定「读不到就是 ``None``」，
  不用 0.0 冒充（见 :mod:`core.platform.base` 的 ``platform_progress`` 约定）。
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

from core.diagnose.snapshot import redact_url

__all__ = [
    "CATALOG_SPECS",
    "DEFAULT_CANDIDATE_ORDER",
    "DETECT_TIMEOUT_MS",
    "LESSON_PREVIEW_LIMIT",
    "URL_BRANCH_ORDER",
    "CatalogProbeResult",
    "CatalogSelectors",
    "LessonProbe",
    "build_catalog_document",
    "build_catalogs_section",
    "catalog_status",
    "detect_catalog",
    "parse_progress",
    "resolve_candidate_order",
]

#: 目录 item 的等待上限（ms）。与 spec ``detection.probe.timeout_ms`` 一致（20s）。
DETECT_TIMEOUT_MS: Final = 20_000
#: 每个课型只落前 N 个课时的标题与进度（探测目标：判断课型 + 抽样目录）。
LESSON_PREVIEW_LIMIT: Final = 3

#: 默认候选顺序（spec selectors.yaml ``detection.candidate_resolution.default_order``）。
DEFAULT_CANDIDATE_ORDER: Final = ("wisdom", "legacy", "fusion")
#: URL 关键字 → 候选顺序（先命中先得；hike 命中后不降级）。
URL_BRANCH_ORDER: Final = (
    ("hike.zhihuishu.com", ("hike",)),
    ("fusioncourseh5", ("fusion", "wisdom", "legacy")),
)


@dataclass(frozen=True, slots=True)
class CatalogSelectors:
    """一个课型的选择器集合（字段名与上游 ``CatalogSelectors`` 契约对齐）。

    Attributes:
        platform_id: 本项目内部 id（``legacy``/``wisdom``/``fusion``/``hike``/``ai_smart``）。
        spec_key: spec 里的键名（``ai-smart`` 带连字符）。
        display_name: 中文展示名。
        item: 课时（叶子/容器）选择器；``None`` 表示 spec 没给（上游未适配）。
        active: 当前播放课时选择器。
        complete: 完成标记选择器。
        progress: 进度选择器。
        progress_attribute: 读属性名（``aria-valuenow``）；``None`` 表示读文本。
        title: 标题选择器。
        course_title: 课程名选择器；``None`` 表示该课型读不到。
        status: ``ok``（上游在用）或 ``待实测`` / ``unsupported``。
        source: spec 里的上游出处（文件:行号）或文档行号。
    """

    platform_id: str
    spec_key: str
    display_name: str
    item: str | None = None
    active: str | None = None
    complete: str | None = None
    progress: str | None = None
    progress_attribute: str | None = None
    title: str | None = None
    course_title: str | None = None
    status: str = "ok"
    source: str = ""

    @property
    def has_selectors(self) -> bool:
        """是否有可探测的 item 选择器（ai_smart 为 ``False``）。"""
        return bool(self.item)


#: 5 类课型的选择器表，逐条对应 spec/selectors.yaml 的 catalogs 段。
CATALOG_SPECS: Final[Mapping[str, CatalogSelectors]] = {
    "legacy": CatalogSelectors(
        platform_id="legacy",
        spec_key="legacy",
        display_name="智慧共享课（旧版播放器/旧版目录）",
        item=".clearfix.video",
        active=".clearfix.video.current_play",
        complete=".time_icofinish",
        progress=".progress-num",
        title="#lessonOrder",
        course_title=".source-name",
        status="ok",
        source="modules/lesson_navigation.py:63-69",
    ),
    "wisdom": CatalogSelectors(
        platform_id="wisdom",
        spec_key="wisdom",
        display_name="智慧共享课（新版目录，child-info）",
        item=".child-info.hasvideo",
        active=".child-info.hasvideo.current",
        complete=".child-check",
        progress="[role='progressbar'][aria-valuenow]",
        progress_attribute="aria-valuenow",
        title=".child-name",
        course_title=".course-name",
        status="ok",
        source="modules/lesson_navigation.py:23-30",
    ),
    "fusion": CatalogSelectors(
        platform_id="fusion",
        spec_key="fusion",
        display_name="融合共享课（新版融合页）",
        item=".chapter-item",
        active=".chapter-content-second.current",
        complete=".finish-icon",
        progress=".el-progress",
        progress_attribute="aria-valuenow",
        title=".item-name",
        course_title=None,
        status="待实测",
        source="modules/lesson_navigation.py:33-48",
    ),
    "hike": CatalogSelectors(
        platform_id="hike",
        spec_key="hike",
        display_name="hike 课程（hike.zhihuishu.com）",
        item=".file-item",
        active=".file-item.active",
        complete=".icon-finish",
        progress=".rate",
        title="span[title]",
        course_title=".course-name",
        status="待实测",
        source="modules/lesson_navigation.py:52-58",
    ),
    "ai_smart": CatalogSelectors(
        platform_id="ai_smart",
        spec_key="ai-smart",
        display_name="智慧树新版 AI 课程（观察位，上游未适配）",
        status="unsupported",
        source="README.md:139",
    ),
}


@dataclass(frozen=True, slots=True)
class LessonProbe:
    """探测到的一个课时（只取标题 + 进度，够判断课型和抽样目录）。"""

    index: int
    title: str | None = None
    progress: float | None = None
    raw_progress: str | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class CatalogProbeResult:
    """一个课型的探测结果。"""

    platform_id: str
    count: int = 0
    lessons: tuple[LessonProbe, ...] = ()
    error: str | None = None


def resolve_candidate_order(url: str) -> tuple[str, ...]:
    """按 URL 关键字决定课型候选顺序（spec ``detection.candidate_resolution``）。

    * 含 ``hike.zhihuishu.com`` → 只试 hike（上游明确「不降级」）；
    * 含 ``fusioncourseh5`` → fusion → wisdom → legacy；
    * 其余 → 默认 wisdom → legacy → fusion。

    注意（spec 已记录的风险）：真实融合课链接常是 ``wisdom-mooc.zhihuishu.com``，
    不含 ``fusioncourseh5``，因此会走默认顺序；探测结果里的多课型命中数就是为这个
    「待实测」问题留的证据。
    """
    lowered = (url or "").lower()
    for hint, order in URL_BRANCH_ORDER:
        if hint in lowered:
            return order
    return DEFAULT_CANDIDATE_ORDER


def detect_catalog(
    candidate_order: Sequence[str],
    results: Sequence[CatalogProbeResult],
) -> str | None:
    """按候选顺序取第一个「item 命中数 > 0」的课型；都不命中返回 ``None``。

    与上游一致的语义：**顺序即优先级**，第一命中即定案（不是取命中最多）。
    """
    counts = {result.platform_id: result.count for result in results}
    for platform_id in candidate_order:
        if counts.get(platform_id, 0) > 0:
            return platform_id
    return None


def parse_progress(raw: str | None) -> float | None:
    """把平台进度文本/属性值解析成 0~100 的百分比；读不到返回 ``None``。

    规则（spec ``progress_semantics.parse_rule``）：去尾部百分号 → float →
    非有限值丢弃 → 截断取整 → 夹紧到 ``[0, 100]``。

    与 spec 的唯一差异：非有限值（``nan``/``inf``）返回 ``None`` 而不是 0，
    避免把「格式变了」读成「进度 0%」（上游把格式错误静默归 0 是 65% 误判根因之一）。
    """
    if raw is None:
        return None
    text = str(raw).strip().replace("%", "").replace("％", "").strip()
    if not text:
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    if not math.isfinite(value):
        return None
    return float(int(min(max(value, 0.0), 100.0)))


def catalog_status(spec: CatalogSelectors, result: CatalogProbeResult) -> str:
    """探测状态：``unsupported`` / ``error`` / ``hit`` / ``miss``。"""
    if not spec.has_selectors:
        return "unsupported"
    if result.error:
        return "error"
    return "hit" if result.count > 0 else "miss"


def _selector_dump(spec: CatalogSelectors) -> dict[str, Any]:
    """课型选择器的 JSON 视图（含 spec 出处，方便改版后回溯）。"""
    return {
        "item": spec.item,
        "active": spec.active,
        "complete": spec.complete,
        "progress": spec.progress,
        "progress_attribute": spec.progress_attribute,
        "title": spec.title,
        "course_title": spec.course_title,
        "status": spec.status,
        "source": spec.source,
    }


def _lesson_dump(lesson: LessonProbe) -> dict[str, Any]:
    """课时探测结果的 JSON 视图。"""
    return {
        "index": lesson.index,
        "title": lesson.title,
        "progress": lesson.progress,
        "raw_progress": lesson.raw_progress,
        "error": lesson.error,
    }


def build_catalogs_section(
    results: Sequence[CatalogProbeResult],
    preview_limit: int = LESSON_PREVIEW_LIMIT,
) -> dict[str, Any]:
    """组装 catalogs 段（5 类课型逐项的探测结果）。

    抽出来给 catalog.json（v1）与课程页探测文档（v2）共用，避免两处结构漂移。

    Args:
        results: 探测结果（缺的课型按「未探测」处理）。
        preview_limit: 每个课型最多落几个课时。

    Returns:
        platform_id 到探测结果字典的映射。
    """
    results_by_id = {result.platform_id: result for result in results}
    catalogs: dict[str, Any] = {}
    for platform_id, spec in CATALOG_SPECS.items():
        result = results_by_id.get(platform_id, CatalogProbeResult(platform_id=platform_id))
        catalogs[platform_id] = {
            "display_name": spec.display_name,
            "status": catalog_status(spec, result),
            "item_selector": spec.item,
            "count": result.count,
            "lessons": [_lesson_dump(lesson) for lesson in result.lessons[:preview_limit]],
            "error": result.error,
            "selectors": _selector_dump(spec),
        }
    return catalogs


def build_catalog_document(
    *,
    url: str,
    results: Sequence[CatalogProbeResult],
    candidate_order: Sequence[str] = DEFAULT_CANDIDATE_ORDER,
    detected: str | None = None,
    note: str = "",
    browser: Mapping[str, object] | None = None,
    page_title: str | None = None,
    wait_timeout_ms: int = DETECT_TIMEOUT_MS,
    waited_ms: int = 0,
    wait_timed_out: bool = False,
    preview_limit: int = LESSON_PREVIEW_LIMIT,
    warnings: Sequence[str] = (),
    captured_at: datetime | None = None,
) -> dict[str, Any]:
    """组装 ``catalog.json`` 的文档（纯函数，无 IO；URL 已脱敏）。

    Args:
        url: 课程页 URL（落盘前脱敏）。
        results: 5 类课型的探测结果（缺的课型按「未探测」处理）。
        candidate_order: 本次使用的候选顺序（来自 :func:`resolve_candidate_order`）。
        detected: 命中的课型；``None`` 表示没识别出来。
        note: 备注（调用方保证不含凭证）。
        browser: 浏览器信息 ``{"channel","headless","version"}``。
        page_title: 页面标题。
        wait_timeout_ms: 等目录 item 的超时（spec 20s）。
        waited_ms: 实际等待毫秒数。
        wait_timed_out: 等待是否超时。
        preview_limit: 每个课型最多落几个课时。
        warnings: 探测过程的警告（逐条进文档，诊断包可读）。
        captured_at: 采集时刻，默认当前 UTC。

    Returns:
        JSON 可序列化的 dict（结构见模块 docstring 与测试 ``test_probe.py``）。
    """
    order = tuple(candidate_order)
    unknown = [platform_id for platform_id in order if platform_id not in CATALOG_SPECS]
    if unknown:
        raise ValueError(f"candidate_order 里有未知课型：{unknown}")
    if detected is not None and detected not in CATALOG_SPECS:
        raise ValueError(f"detected 不是已知课型：{detected}")
    catalogs = build_catalogs_section(results, preview_limit)
    moment = captured_at or datetime.now(UTC)
    return {
        "schema": "lumina.catalog/1",
        "captured_at": moment.isoformat(),
        "note": note,
        "url": redact_url(url),
        "page": {"url": redact_url(url), "title": page_title},
        "browser": dict(browser or {}),
        "detection": {
            "candidate_order": list(order),
            "detected": detected,
            "order_source": "spec/selectors.yaml#detection.candidate_resolution",
            "wait_timeout_ms": wait_timeout_ms,
            "waited_ms": waited_ms,
            "wait_timed_out": wait_timed_out,
        },
        "lesson_preview_limit": preview_limit,
        "catalogs": catalogs,
        "warnings": list(warnings),
    }
