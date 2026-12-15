"""wisdom —— 智慧共享课 · 新版目录（child-info 系）· M1 目录采集。

真机事实（2026-12-15 实测，fixture 可离线回放，**不要凭上游 spec 猜**）:

* 课程页 `studywisdomh5.zhihuishu.com/study/index?recruitAndCourseId=...`；
* fixture `_诊断/probe-20261215-220657/course.html`（5.7 MB / 1534 行，目录区全部落在第 1389 行）：
  14 章 / 8 节 / **52 个 `div.child-info.hasvideo` 课时** / 2 个 `img.finish-icon` /
  1 个 `current` / 1 个 `aria-valuenow=68` 进度环。

对上游 spec（`_方案/spec/selectors.yaml` → `catalogs.wisdom`）的实测更正：

1. `complete`：上游写 `.child-check`，**本页 0 命中**；真机是 `img.finish-icon`（2 个）。
2. `current`：任务口径里的 `cur` **在 52 个课时上全都有**，不能当激活标记；
   只有 `current` token 是唯一的（1 个）。所以激活判定只取 `current`（见 `known_issue`）。
3. `progress`：`aria-valuenow` 的进度环**不是只挂在当前课时上**，本页挂在 1.2「从数据到知识」
   （`part1002167790`，68%），当前课时 1.1.1 反而没有环。解析规则因此按「有 aria 用它，
   否则有 finish-icon 视为 100，否则 None（**不用 0 冒充**）」执行。
4. 层级：章 `div.item > .item-main > .item-name`；节 `div.child > .child-info`（无 hasvideo）；
   课时 `div.child-info.hasvideo`（可能是节的子节点 `div.child.son`，也可能直接挂在章下，
   如 `1.2`）。`sort_no` 的段数就是层级：`1.2` = 章下直挂课时，`1.1.1` = 节下课时。

M1 范围：只做目录采集 + 定位/激活 + 进度读取；不做播放控制与弹题作答（那是后续里程碑）。
所有等待都有上限（需求 D3），超时抛异常不静默吞掉（base.CourseAdapter 约定）。

选择器来源：每条常量后面的注释写明 fixture 行号与字符偏移（行内片段可 grep 校验）。
"""

from __future__ import annotations

import asyncio
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, ClassVar, Final, Protocol, runtime_checkable
from urllib.parse import parse_qs, urlparse

from core.events import OverlayKind
from core.platform.base import (
    BaseCourseAdapter,
    Catalog,
    Lesson,
    Overlay,
    PageLike,
    PlatformProgress,
    ProgressSource,
)

__all__ = [
    "ACTIVATE_POLL_MS",
    "ACTIVATE_TIMEOUT_MS",
    "CATALOG_JS",
    "CATALOG_ROOT",
    "CHAPTER_SELECTOR",
    "CHAPTER_TITLE_SELECTOR",
    "CHILD_INFO_SELECTOR",
    "CHILD_SELECTOR",
    "COMPLETE_SELECTOR",
    "COURSE_TITLE_SELECTOR",
    "CURRENT_CLASS_TOKEN",
    "CatalogPage",
    "DURATION_SELECTOR",
    "LESSON_ID_ATTRIBUTE",
    "LESSON_SELECTOR",
    "LEVEL_CHAPTER",
    "LEVEL_LESSON",
    "LEVEL_SECTION",
    "PROGRESS_ATTRIBUTE",
    "PROGRESS_SELECTOR",
    "SORT_SELECTOR",
    "TITLE_SELECTOR",
    "WisdomActivateTimeoutError",
    "WisdomAdapter",
    "WisdomCatalog",
    "WisdomCatalogError",
    "WisdomLessonNotFoundError",
    "WisdomNode",
    "build_catalog",
    "course_title_from_text",
    "normalize_text",
    "parse_course_id",
    "parse_duration",
    "parse_percent",
    "parse_sort_no",
    "resolve_platform_progress",
    "split_class_tokens",
]

# ---------------------------------------------------------------------------
# 选择器常量（wisdom 实测版）
#
# 来源标记格式：`第 <行> 行 @<字符偏移>`，指 `_诊断/probe-20261215-220657/course.html`。
# 该文件是课程页 `outerHTML` 原样快照，目录区整段都在第 1389 行，所以行号只用于定位区块，
# 精确位置靠字符偏移 + 行内片段（可用 `html[offset:offset+80]` 复核）。
# ---------------------------------------------------------------------------

#: 目录容器：`<div class="el-scrollbar catalogue">`（第 1389 行 @195375）。
#: 用它把 `.item` 限定在目录里——页面别处还有 7 个 `.item`（左侧 `wisdom-menu` 导航）。
CATALOG_ROOT: Final = ".catalogue"

#: 章节点：`<div class="item" id="part1001299058">`（第 1389 行 @195531）。
CHAPTER_SELECTOR: Final = ".item"

#: 章标题：`<div class="item-name">第一章：导论与基础</div>`（第 1389 行 @195630）。
CHAPTER_TITLE_SELECTOR: Final = ".item-name"

#: 节/课时的外层容器：`<div class="child">`（节）、`<div class="child son">`（节下课时），
#: 第 1389 行 @196183（第一个 `child son`）。
CHILD_SELECTOR: Final = ".child"

#: 单个节点信息块：`<div class="child-info ..." id="part...">`（第 1389 行 @195822 起）。
CHILD_INFO_SELECTOR: Final = ".child-info"

#: 课时：`<div class="child-info cur hasvideo">`，本页 52 个（`hasvideo` 计数 = 52）。
LESSON_SELECTOR: Final = ".child-info.hasvideo"

#: 编号：`<div class="child-sort"><span>1.1.1</span>`（第 1389 行 @195892）。
SORT_SELECTOR: Final = ".child-sort > span"

#: 时长：`<div class="child-time"><span>00:10:17</span>`（第 1389 行 @196573，挂在 1.1.1 内）。
#: 只有视频课时有这个节点（`child-time` 计数 = 52 = hasvideo 计数）。
DURATION_SELECTOR: Final = ".child-time > span"

#: 标题：`<span title="判别式/生成式AI" class="child-name">判别式/生成式AI</span>`；
#: `title` 属性与文本一致（第 1389 行 @196090），优先读 `title` 属性。
TITLE_SELECTOR: Final = ".child-name"

#: 完成标记：`<img class="finish-icon ...">`，**直接挂在 `child-info` 下**（第 1389 行 @196316、
#: @196995，本页只有 2 个）。上游 spec 的 `.child-check` 在本页 0 命中，已更正。
COMPLETE_SELECTOR: Final = "img.finish-icon"

#: 当前课时：class token 只有一个 `current`（第 1389 行 @196232：`child-info current cur hasvideo`）。
#: 注意 `cur` 在全部 52 个课时上都有，**不能**作为激活标记（见模块 docstring 更正 2）。
CURRENT_CLASS_TOKEN: Final = "current"

#: 进度环：`<div class="el-progress ..." role="progressbar" aria-valuenow="68">`
#: （第 1389 行 @197805，挂在 1.2 `part1002167790` 内）；只对「有进度的课时」渲染，不是每个课时都有。
PROGRESS_SELECTOR: Final = ".el-progress[role='progressbar'][aria-valuenow]"

#: 进度属性名：`aria-valuenow`（真机为真实百分比 0~100，可直接用）。
PROGRESS_ATTRIBUTE: Final = "aria-valuenow"

#: 课程名：`<div class="course-name"><span>课程名称:</span><span>人工智能通识基础（大模型篇）</span></div>`
#: （第 1375 行 @174790）。文本带「课程名称:」前缀，读取后要剥掉（见 `course_title_from_text`）。
COURSE_TITLE_SELECTOR: Final = ".course-name"

#: 课时 id 属性：`id="part1001764449"`，直接挂在 `child-info` 上（本页 52/52 都有），
#: 断点续刷（C10）与定位都靠它。
LESSON_ID_ATTRIBUTE: Final = "id"

#: 目录层级（语义层级，不是 DOM 深度）：章 1 / 节 2 / 课时 3。
#: 章下直挂的课时（`1.2`）DOM 深度只有 2，但语义仍是课时，所以 level 仍是 3。
LEVEL_CHAPTER: Final = 1
LEVEL_SECTION: Final = 2
LEVEL_LESSON: Final = 3

#: 交互等待上限（需求 D3：所有等待有上限）。
#: 目录采集只发一次 evaluate（不 wait/轮询），所以只有「点击课时后等 current 标记」用这两个值。
ACTIVATE_TIMEOUT_MS: Final = 5_000
ACTIVATE_POLL_MS: Final = 100

_DURATION_RE: Final = re.compile(r"^(?:(\d+):)?(\d{1,2}):(\d{1,2})$")
_SORT_NO_RE: Final = re.compile(r"^\d+(?:\.\d+)*$")
_PERCENT_RE: Final = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$")
_ID_SAFE_RE: Final = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")
_COURSE_TITLE_LABEL_RE: Final = re.compile(r"^\s*课程名称\s*[:：]\s*")

# ---------------------------------------------------------------------------
# 异常：目录/定位/激活失败都往上抛，由状态机分类成 FailureReason（base 约定）
# ---------------------------------------------------------------------------


class WisdomCatalogError(RuntimeError):
    """目录结构不认识，或一个课时都没采到（不静默返回空目录）。"""


class WisdomLessonNotFoundError(LookupError):
    """按 lesson_id / sort_no / 序号都定位不到目标课时。"""


class WisdomActivateTimeoutError(TimeoutError):
    """点击课时后限时内没等到 current 标记（M1 最小实现，不驱动播放器）。"""


# ---------------------------------------------------------------------------
# 纯函数解析层（不碰页面，单测直接喂字符串/行数据）
# ---------------------------------------------------------------------------


def normalize_text(raw: object) -> str | None:
    """压空白去首尾；空串按「读不到」处理（返回 ``None``，不返回空串）。"""
    if raw is None:
        return None
    text = " ".join(str(raw).split())
    return text or None


def parse_duration(raw: object) -> float | None:
    """``00:10:17`` / ``10:17`` → 秒；格式不认识返回 ``None``（不归 0）。"""
    text = normalize_text(raw)
    if text is None:
        return None
    matched = _DURATION_RE.match(text)
    if matched is None:
        return None
    hours = int(matched.group(1)) if matched.group(1) else None
    minutes, seconds = int(matched.group(2)), int(matched.group(3))
    if seconds > 59 or (hours is not None and minutes > 59):
        return None
    return float((hours or 0) * 3600 + minutes * 60 + seconds)


def parse_sort_no(raw: object) -> str | None:
    """目录编号只接受 ``1`` / ``1.1`` / ``1.1.1`` 这类点分数字。"""
    text = normalize_text(raw)
    if text is None or _SORT_NO_RE.match(text) is None:
        return None
    return text


def parse_percent(raw: object) -> float | None:
    """平台百分比：去 ``%`` → float → 夹到 [0, 100]；读不到返回 ``None``。

    与上游相反：上游把格式错误静默归 0（65% 误判根因），这里一律返回 ``None``，
    让上层知道「没读到」，**不要拿 0 当真实进度**（base.PlatformProgress 约定）。
    """
    text = normalize_text(raw)
    if text is None:
        return None
    if text.endswith("%"):
        text = text[:-1].strip()
    if _PERCENT_RE.match(text) is None:
        return None
    value = float(text)
    if not math.isfinite(value):
        return None
    return min(max(value, 0.0), 100.0)


def split_class_tokens(raw: object) -> frozenset[str]:
    """class 属性按空格切 token（``current-next`` 不会被误判成 ``current``）。"""
    text = normalize_text(raw)
    return frozenset(text.split()) if text else frozenset()


def resolve_platform_progress(progress_raw: object, *, is_complete: bool) -> float | None:
    """wisdom 平台进度规则（真机实测）：

    1. 有 ``aria-valuenow`` → 用它（本页 68 的真实百分比）；
    2. 否则有 ``img.finish-icon`` → 视为 100；
    3. 两者都没有 → ``None``（**不要用 0 冒充**）。
    """
    percent = parse_percent(progress_raw)
    if percent is not None:
        return percent
    return 100.0 if is_complete else None


def course_title_from_text(raw: object) -> str | None:
    """``课程名称:人工智能通识基础（大模型篇）`` → ``人工智能通识基础（大模型篇）``。"""
    text = normalize_text(raw)
    if text is None:
        return None
    return normalize_text(_COURSE_TITLE_LABEL_RE.sub("", text))


def parse_course_id(url: str) -> str | None:
    """课程 id：wisdom 链接在 ``recruitAndCourseId``，兜底 ``courseId``。"""
    query = parse_qs(urlparse(url or "").query)
    for key in ("recruitAndCourseId", "courseId"):
        values = query.get(key)
        if values and values[0]:
            return values[0]
    return None

# ---------------------------------------------------------------------------
# DOM 采集脚本：一次 evaluate 采完整棵目录（74 个节点），避免 52 次 round-trip
# ---------------------------------------------------------------------------

#: 返回 ``{"course_title": str | None, "rows": [ {...}, ... ]}``。
#: 行内只放原始字符串（title/sort/duration/aria 原值），格式解析全部交给上面的纯函数。
#: 注意：JS 里的选择器与上面模块常量一一对应（内联是为了单次 evaluate 拿到整棵目录），
#: 改常量时必须同步改这里；单测 tests/test_wisdom_adapter.py 会拿真机 fixture 校验两者一致。
#: 章节点用「有 `.item-main > .item-name`」过滤：页面别处还有 7 个 `.item`（左侧导航）。
CATALOG_JS: Final = r"""
() => {
  const root = document.querySelector('.catalogue') || document.body;
  const text = (node) => (node && node.textContent ? node.textContent.trim() : null);
  const rows = [];
  const chapters = Array.from(root.querySelectorAll(".item")).filter(
    (item) => item.querySelector(":scope > .item-main > .item-name") !== null
  );
  for (const item of chapters) {
    rows.push({
      level: 1,
      title: text(item.querySelector(":scope > .item-main > .item-name")),
      sort_no: null,
      duration_raw: null,
      progress_raw: null,
      complete: false,
      current: item.classList.contains("current"),
      lesson_id: item.getAttribute("id"),
      has_video: false,
    });
    // 用后代选择器按文档顺序取：节（div.child）与节下课时（div.child.son）都要，
    // 只取 `:scope > .child` 会漏掉 29 个嵌套课时（本页 31 顶层 + 29 嵌套 = 60 个 child-info）。
    for (const child of Array.from(item.querySelectorAll(".child"))) {
      const info = child.querySelector(":scope > .child-info");
      if (info === null) continue;
      const hasVideo = info.classList.contains("hasvideo");
      const titleNode = info.querySelector(".child-name");
      const progressNode = info.querySelector(`.el-progress[role='progressbar'][aria-valuenow]`);
      rows.push({
        level: hasVideo ? 3 : 2,
        nested: child.classList.contains("son"),
        title: titleNode ? (titleNode.getAttribute("title") || text(titleNode)) : null,
        sort_no: text(info.querySelector(".child-sort > span")),
        duration_raw: text(info.querySelector(".child-time > span")),
        progress_raw: progressNode ? progressNode.getAttribute("aria-valuenow") : null,
        complete: info.querySelector("img.finish-icon") !== null,
        current: info.classList.contains("current"),
        lesson_id: info.getAttribute("id"),
        has_video: hasVideo,
      });
    }
  }
  return {course_title: text(document.querySelector(".course-name")), rows: rows};
}
"""


# ---------------------------------------------------------------------------
# 目录数据模型与组装（纯函数）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class WisdomNode:
    """目录树的一个节点：章（level 1）/ 节（level 2）/ 课时（level 3）。"""

    index: int
    level: int
    title: str
    sort_no: str | None = None
    duration_s: float | None = None
    platform_progress: float | None = None
    is_complete: bool = False
    is_current: bool = False
    lesson_id: str | None = None
    has_video: bool = False
    parent_index: int | None = None


@dataclass(frozen=True, slots=True)
class WisdomCatalog:
    """wisdom 目录的完整解析结果：树节点 + 扁平课时 + 课程元信息。"""

    nodes: tuple[WisdomNode, ...] = ()
    lessons: tuple[Lesson, ...] = ()
    course_title: str | None = None
    course_id: str | None = None

    @property
    def chapters(self) -> tuple[WisdomNode, ...]:
        """章节点（level 1），本页 14 个。"""
        return tuple(node for node in self.nodes if node.level == LEVEL_CHAPTER)

    @property
    def sections(self) -> tuple[WisdomNode, ...]:
        """节节点（level 2，无 hasvideo），本页 8 个。"""
        return tuple(node for node in self.nodes if node.level == LEVEL_SECTION)

    @property
    def completed_lessons(self) -> tuple[Lesson, ...]:
        """平台标完成的课时（本页 2 条）。"""
        return tuple(lesson for lesson in self.lessons if lesson.is_complete)

    @property
    def current_node(self) -> WisdomNode | None:
        """带 ``current`` token 的节点（本页恰好 1 个）。"""
        return next((node for node in self.nodes if node.is_current), None)

    @property
    def current_lesson(self) -> Lesson | None:
        """当前课时（按节点顺序折算成扁平课时序号）。"""
        node = self.current_node
        if node is None or node.level != LEVEL_LESSON:
            return None
        position = sum(
            1 for other in self.nodes if other.level == LEVEL_LESSON and other.index < node.index
        )
        return self.lessons[position] if position < len(self.lessons) else None


def _rows_from_raw(raw: object) -> list[Mapping[str, object]]:
    """从 evaluate 结果取出 rows（也接受直接传 list，方便纯函数单测）。"""
    payload: object = raw.get("rows") if isinstance(raw, Mapping) else raw
    if not isinstance(payload, Sequence) or isinstance(payload, (str, bytes)):
        return []
    return [row for row in payload if isinstance(row, Mapping)]


def _coerce_level(raw: object) -> int | None:
    """只接受 1/2/3；bool 与乱值一律丢掉（不臆造层级）。"""
    if isinstance(raw, bool):
        return None
    try:
        level = int(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return level if level in (LEVEL_CHAPTER, LEVEL_SECTION, LEVEL_LESSON) else None


def _normalize_lesson_id(raw: object) -> str | None:
    """课时 id 只留可安全放进 ``#id`` 选择器的形态（如 ``part1001764449``）。"""
    text = normalize_text(raw)
    if text is None or _ID_SAFE_RE.match(text) is None:
        return None
    return text


def build_catalog(
    raw: object,
    *,
    course_title: str | None = None,
    course_id: str | None = None,
) -> WisdomCatalog:
    """把 evaluate 出来的行数据组装成目录（纯函数：单测喂假行即可，不碰浏览器）。"""
    if course_title is None and isinstance(raw, Mapping):
        course_title = course_title_from_text(raw.get("course_title"))
    nodes: list[WisdomNode] = []
    lessons: list[Lesson] = []
    current_chapter: int | None = None
    current_section: int | None = None
    for row in _rows_from_raw(raw):
        level = _coerce_level(row.get("level"))
        if level is None:
            continue
        node_index = len(nodes)
        if level == LEVEL_CHAPTER:
            parent_index = None
            current_chapter, current_section = node_index, None
            fallback_title = f"未命名章 {node_index + 1}"
        elif level == LEVEL_SECTION:
            parent_index = current_chapter
            current_section = node_index
            fallback_title = f"未命名节 {node_index + 1}"
        else:
            # 只有嵌套在节里的课时（div.child.son）才归到节；章下直挂的课时（如 1.2）归章。
            # 这里必须看 DOM 的 son 标记，不能只看「前面出现过节」，否则 1.2 会被错挂到 1.1 节下。
            nested = bool(row.get("nested"))
            parent_index = (
                current_section if nested and current_section is not None else current_chapter
            )
            fallback_title = f"课时 {len(lessons) + 1}"
        complete_icon = bool(row.get("complete"))
        progress = resolve_platform_progress(row.get("progress_raw"), is_complete=complete_icon)
        node = WisdomNode(
            index=node_index,
            level=level,
            title=normalize_text(row.get("title")) or fallback_title,
            sort_no=parse_sort_no(row.get("sort_no")),
            duration_s=parse_duration(row.get("duration_raw")),
            platform_progress=progress,
            is_complete=complete_icon or (progress is not None and progress >= 100.0),
            is_current=bool(row.get("current")),
            lesson_id=_normalize_lesson_id(row.get("lesson_id")),
            has_video=bool(row.get("has_video")) or level == LEVEL_LESSON,
            parent_index=parent_index,
        )
        nodes.append(node)
        if level == LEVEL_LESSON:
            lessons.append(
                Lesson(
                    index=len(lessons),
                    title=node.title,
                    level=LEVEL_LESSON,
                    platform_progress=node.platform_progress,
                    is_complete=node.is_complete,
                    lesson_id=node.lesson_id,
                    page_index=node_index,
                    sort_no=node.sort_no,
                    duration_s=node.duration_s,
                )
            )
    return WisdomCatalog(
        nodes=tuple(nodes),
        lessons=tuple(lessons),
        course_title=course_title,
        course_id=course_id,
    )


# ---------------------------------------------------------------------------
# 页面能力投影 + 干扰层配方
# ---------------------------------------------------------------------------


@runtime_checkable
class CatalogPage(PageLike, Protocol):
    """wisdom 真正需要的页面能力（Playwright ``Page`` 的子集；单测可传假对象）。"""

    def locator(self, selector: str) -> Any: ...

    async def evaluate(self, expression: str, arg: Any = None) -> Any: ...


#: 已知干扰层配方：(选择器, 类型, 说明, 是否阻塞)。
#: 选择器来源 ``_方案/spec/overlays.yaml`` 的 ``detect.selectors``。
#: 必须按可见性判定：本页 12 个 ``.ss2077-custom-modal`` 常驻 DOM 但全部不可见，
#: 用 ``count>0`` 会每门课都误报「有弹窗」（spec 里 LEGACY_STUDYTIME_POPUP 的同类坑）。
_OVERLAY_RULES: Final = (
    (
        ".topic-title",
        OverlayKind.QUIZ,
        "新版课中弹题（overlays.yaml QUESTION_STUDYWISDOM）",
        True,
    ),
    (
        ".ss2077-custom-modal .ss2077-custom-dialog",
        OverlayKind.POPUP,
        "ss2077 自定义弹窗（overlays.yaml PREREAD_POPUP）",
        False,
    ),
    (
        ".yidun_popup .yidun_modal",
        OverlayKind.CAPTCHA,
        "易盾安全验证（overlays.yaml VERIFY_YIDUN）",
        True,
    ),
    (
        "[id^='tcaptcha_transform']",
        OverlayKind.CAPTCHA,
        "易盾验证容器（overlays.yaml VERIFY_YIDUN）",
        True,
    ),
)


async def _read_progress_markers(node: Any) -> tuple[str | None, bool]:
    """从一个课时节点读 ``(aria-valuenow 原值, 是否有 finish-icon)``。"""
    bar = node.locator(PROGRESS_SELECTOR)
    progress_raw: str | None = None
    if await bar.count() > 0:
        progress_raw = await bar.first.get_attribute(PROGRESS_ATTRIBUTE)
    finish = node.locator(COMPLETE_SELECTOR)
    return progress_raw, await finish.count() > 0


# ---------------------------------------------------------------------------
# 适配器
# ---------------------------------------------------------------------------


class WisdomAdapter(BaseCourseAdapter):
    """智慧共享课（新版目录）：目录采集 + 课时定位/激活 + 进度读取（M1）。"""

    id: ClassVar[str] = "wisdom"
    display_name: ClassVar[str] = "智慧共享课（新版目录，child-info）"
    #: URL 弱特征：新版共享课主域 `studywisdomh5`（真机实测入口）；`wisdom-mooc` 是融合课/共享课
    #: 的另一入口（fusion 优先级更高，会先命中）。**`studyvideoh5` 故意不放进来**：那是旧版播放域，
    #: 放进来会让 legacy 页面被误判成 wisdom（wisdom 优先级 30 高于 legacy 40），
    #: 旧版页改由 probe_markers（`.clearfix.video`）在探测阶段确认。
    url_hints: ClassVar[tuple[str, ...]] = (
        "studywisdomh5.zhihuishu.com",
        "wisdom-mooc.zhihuishu.com",
    )
    probe_markers: ClassVar[tuple[str, ...]] = (LESSON_SELECTOR, CATALOG_ROOT)
    exclusive: ClassVar[bool] = False

    def __init__(self) -> None:
        self._last_catalog: WisdomCatalog | None = None

    @property
    def last_catalog(self) -> WisdomCatalog | None:
        """最近一次采集的完整目录树（含章/节，给 UI 与断点续刷用）。"""
        return self._last_catalog

    async def catalog_detail(self, page: CatalogPage) -> WisdomCatalog:
        """采整棵目录（章/节/课时）并返回带层级的解析结果。"""
        raw = await page.evaluate(CATALOG_JS)
        detail = build_catalog(raw, course_id=parse_course_id(getattr(page, "url", "") or ""))
        if not detail.lessons:
            raise WisdomCatalogError(
                "wisdom 目录里没有采到任何 .child-info.hasvideo 课时，目录结构可能已改版"
                f"（选择器见 {__name__} 模块常量，fixture 见 _诊断/probe-20261215-220657/course.html）"
            )
        self._last_catalog = detail
        return detail

    async def catalog(self, page: CatalogPage) -> Catalog:
        """CourseAdapter 协议方法：返回可播放课时的 ``Catalog``（本页 52 条，扁平 index 0 起）。"""
        detail = await self.catalog_detail(page)
        return Catalog(
            platform_id=self.id,
            lessons=detail.lessons,
            course_title=detail.course_title,
            course_id=detail.course_id,
        )

    async def _locate(self, page: CatalogPage, lesson: Lesson) -> Any | None:
        """定位课时节点：``#lesson_id`` → ``:has(sort_no)`` → 第 ``index`` 个课时。"""
        if lesson.lesson_id and _ID_SAFE_RE.match(lesson.lesson_id):
            locator = page.locator(f"#{lesson.lesson_id}")
            if await locator.count() > 0:
                return locator.first
        if lesson.sort_no and _SORT_NO_RE.match(lesson.sort_no):
            locator = page.locator(
                f"{LESSON_SELECTOR}:has(> {SORT_SELECTOR}:text-is('{lesson.sort_no}'))"
            )
            if await locator.count() > 0:
                return locator.first
        locator = page.locator(LESSON_SELECTOR)
        if lesson.index < await locator.count():
            return locator.nth(lesson.index)
        return None

    async def activate(
        self,
        page: CatalogPage,
        lesson: Lesson,
        *,
        timeout_ms: int = ACTIVATE_TIMEOUT_MS,
    ) -> None:
        """点击课时行（DOM ``element.click()``）并限时等 ``current`` 标记。

        M1 只保证「选中课时」这一步：点击用 DOM click，绕开遮罩/懒加载带来的可点性抖动；
        等不到 ``current`` 就抛 :class:`WisdomActivateTimeoutError`，由状态机分类（不静默）。
        """
        locator = await self._locate(page, lesson)
        if locator is None:
            raise WisdomLessonNotFoundError(
                f"wisdom 目录里找不到课时：{lesson.title!r}"
                f"（lesson_id={lesson.lesson_id} sort_no={lesson.sort_no} index={lesson.index}）"
            )
        await locator.evaluate("element => element.click()")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_ms / 1000.0
        while loop.time() < deadline:
            if await self.is_active(page, lesson):
                return
            await asyncio.sleep(ACTIVATE_POLL_MS / 1000.0)
        raise WisdomActivateTimeoutError(
            f"点击课时后 {timeout_ms}ms 内没有出现 {CURRENT_CLASS_TOKEN} 标记：{lesson.title!r}"
        )

    async def is_active(self, page: CatalogPage, lesson: Lesson) -> bool:
        """当前课时判定：只看 ``current`` token（``cur`` 在全部 52 个课时上都有，不能用）。"""
        locator = await self._locate(page, lesson)
        if locator is None:
            return False
        return CURRENT_CLASS_TOKEN in split_class_tokens(await locator.get_attribute("class"))

    async def progress(
        self, page: CatalogPage, lesson: Lesson | None = None
    ) -> PlatformProgress:
        """读某一课时（默认当前课时）的平台进度；读不到返回 UNAVAILABLE（不是 0）。"""
        duration_s = lesson.duration_s if lesson is not None else None
        if lesson is None:
            locator = page.locator(f"{LESSON_SELECTOR}.{CURRENT_CLASS_TOKEN}")
            if await locator.count() == 0:
                return PlatformProgress()
            node = locator.first
        else:
            node = await self._locate(page, lesson)
            if node is None:
                return PlatformProgress()
        progress_raw, complete_icon = await _read_progress_markers(node)
        percent = resolve_platform_progress(progress_raw, is_complete=complete_icon)
        if percent is None:
            return PlatformProgress(video_duration_s=duration_s)
        return PlatformProgress(
            lesson_percent=percent,
            video_duration_s=duration_s,
            source=ProgressSource.DOM,
        )

    async def overlays(self, page: CatalogPage) -> tuple[Overlay, ...]:
        """按**可见性**枚举已知干扰层（常驻隐藏的 modal 不算，避免误报）。"""
        found: list[Overlay] = []
        for selector, kind, detail, blocking in _OVERLAY_RULES:
            locator = page.locator(selector)
            if await locator.count() == 0:
                continue
            if not await locator.first.is_visible():
                continue
            found.append(Overlay(kind=kind, handle=selector, detail=detail, blocking=blocking))
        return tuple(found)