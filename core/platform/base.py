"""平台适配层公共契约：CourseAdapter 协议 + 目录/课时/进度/干扰的数据模型。

T4 只定契约，不碰浏览器、不写平台业务：
* 适配器面向 :class:`PageLike`（Playwright ``Page`` 的最小投影），单测可传假对象；
* 方法一律 ``async``，实现方在 T5 里用 Playwright 的 async API；
* 所有数据模型 ``frozen``，内核各层之间传值不传引用，方便 UI 读取与单测断言。

分词约定与上游 spec 对齐（``spec/selectors.yaml``）：
* ``lesson.index`` 是**目录内扁平序号**（0 起），``Lesson.level`` 是层级（1=小节，2/3=子课时），
  两者都要保留：fusion 融合课是两级/三级目录，只用 index 会串课；
* ``lesson.platform_progress`` 只放「平台上读到的百分比」，读不到就是 ``None``，
  **不要用 0.0 冒充**（上游把格式错误静默归 0，是 65% 误判的根因之一）。
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import ClassVar, Protocol, runtime_checkable

from core.events import OverlayKind

__all__ = [
    "BaseCourseAdapter",
    "Catalog",
    "CourseAdapter",
    "DetectionProbe",
    "Lesson",
    "Overlay",
    "PageLike",
    "PlatformProgress",
    "ProgressSource",
]


class ProgressSource(StrEnum):
    """进度读数来源（需求 C3 三路读取）。"""

    DOM = "dom"
    PLAYER_TIME = "player_time"
    VIDEO_EVENT = "video_event"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class Lesson:
    """目录里的一节课。

    Attributes:
        index: 目录内扁平序号（0 起），内核状态机与事件都用它定位课时。
        title: 课时标题（读不到时用 ``"课时 {index + 1}"`` 占位，不要留空串）。
        level: 目录层级，1 为一级小节，2/3 为子课时（fusion 两级/三级目录）。
        platform_progress: 平台侧进度百分比 0~100；读不到为 ``None``。
        is_complete: 平台侧「已完成」标记（完成图标 / 进度 100 / 上报成功），三者取或。
        lesson_id: 平台侧课时 id（能读到就带上），用于断点续刷（需求 C10）。
        page_index: 目录中可点击节点的扁平序号，和 ``index`` 不同时说明该课时不可直接点。
        sort_no: 平台目录编号（如 ``"1.1.1"``，wisdom 实测可直接读）；读不到为 ``None``。
            层级信息也在这里：``"1.2"`` 是章下直挂课时，``"1.1.1"`` 是节下课时。
        duration_s: 平台标注的课时时长（秒，``00:10:17`` → 617.0）；读不到为 ``None``。
            只有视频课时才有该字段，用来给时长上限（C9）与停滞判定（C6）做基线。
    """

    index: int
    title: str
    level: int = 1
    platform_progress: float | None = None
    is_complete: bool = False
    lesson_id: str | None = None
    page_index: int | None = None
    sort_no: str | None = None
    duration_s: float | None = None

    def __post_init__(self) -> None:
        if self.index < 0:
            raise ValueError(f"lesson.index 不能为负：{self.index}")
        if self.level < 1:
            raise ValueError(f"lesson.level 从 1 起：{self.level}")
        if not self.title.strip():
            raise ValueError("lesson.title 不能为空（读不到请用占位标题）")
        progress = self.platform_progress
        if progress is not None and not 0.0 <= progress <= 100.0:
            raise ValueError(f"lesson.platform_progress 越界：{progress}")
        duration = self.duration_s
        if duration is not None and duration < 0:
            raise ValueError(f"lesson.duration_s 不能为负：{duration}")

    @property
    def is_pending(self) -> bool:
        """待学 = 平台没标完成（学习模式下用它筛课时，需求 B5）。"""
        return not self.is_complete


@dataclass(frozen=True, slots=True)
class Catalog:
    """一门课程的完整目录（含课型与课程名，需求 B3）。"""

    platform_id: str
    lessons: tuple[Lesson, ...] = ()
    course_title: str | None = None
    course_id: str | None = None

    def __post_init__(self) -> None:
        indexes = [lesson.index for lesson in self.lessons]
        if len(set(indexes)) != len(indexes):
            raise ValueError(f"catalog 里 lesson.index 重复：{indexes}")

    def __len__(self) -> int:
        return len(self.lessons)

    def __iter__(self) -> Iterator[Lesson]:
        return iter(self.lessons)

    @property
    def completed(self) -> tuple[Lesson, ...]:
        return tuple(lesson for lesson in self.lessons if lesson.is_complete)

    @property
    def pending(self) -> tuple[Lesson, ...]:
        """待学课时（学习模式跑这些；复习模式跑全部，需求 B6）。"""
        return tuple(lesson for lesson in self.lessons if lesson.is_pending)

    def next_pending(self, after_index: int | None = None) -> Lesson | None:
        """取 ``after_index`` 之后的第一个待学课时；不给起点时从 0 开始（需求 B7）。"""
        start = -1 if after_index is None else after_index
        for lesson in self.pending:
            if lesson.index > start:
                return lesson
        return None


@dataclass(frozen=True, slots=True)
class PlatformProgress:
    """一次进度读数（三路来源合一，需求 C3/C4）。"""

    lesson_percent: float | None = None
    video_position_s: float | None = None
    video_duration_s: float | None = None
    source: ProgressSource = ProgressSource.UNAVAILABLE
    measured_at: datetime | None = None

    def __post_init__(self) -> None:
        percent = self.lesson_percent
        if percent is not None and not 0.0 <= percent <= 100.0:
            raise ValueError(f"lesson_percent 越界：{percent}")
        for name in ("video_position_s", "video_duration_s"):
            value = getattr(self, name)
            if value is not None and value < 0:
                raise ValueError(f"{name} 不能为负：{value}")

    @property
    def is_complete(self) -> bool:
        """平台口径的完成：百分比 ≥ 100（最终完成判定还要走 C8 多路校验）。"""
        return self.lesson_percent is not None and self.lesson_percent >= 100.0

    @property
    def ratio(self) -> float | None:
        """0~1 的进度比；读不到返回 ``None``（**不要**用 0.0 代替）。"""
        if self.lesson_percent is not None:
            return self.lesson_percent / 100.0
        position, duration = self.video_position_s, self.video_duration_s
        if position is not None and duration:
            return min(max(position / duration, 0.0), 1.0)
        return None


@dataclass(frozen=True, slots=True)
class Overlay:
    """识别到的一个干扰层（弹窗 / 弹题 / AI 练习 / 人机验证 / 须知）。"""

    kind: OverlayKind
    handle: str
    detail: str | None = None
    blocking: bool = False


@dataclass(frozen=True, slots=True)
class DetectionProbe:
    """页面探测结果（URL 之外的识别依据）。

    适配器只按「标记是否出现」判断，不做语义解释；标记由 T5 的 probe 脚本填充，
    例如 ``".child-info.hasvideo"`` 命中、``"fusion-course"`` 数据属性存在。
    """

    markers: frozenset[str] = field(default_factory=frozenset)
    catalog_hits: tuple[tuple[str, int], ...] = ()

    @classmethod
    def empty(cls) -> DetectionProbe:
        """没有任何探测信息（只有 URL 可用时的默认值）。"""
        return cls()

    def hit(self, selector: str) -> int:
        """某选择器在页面上的命中数（0 = 没命中）。"""
        return dict(self.catalog_hits).get(selector, 0)

    @property
    def catalog_hit_map(self) -> Mapping[str, int]:
        return dict(self.catalog_hits)


@runtime_checkable
class PageLike(Protocol):
    """适配器能看到的页面最小面：只有 URL。

    T5 由 Playwright ``Page``（或其包装）注入；选择器与等待策略写在适配器内部，
    这样适配器单测可以直接传一个只有 ``url`` 的假对象。
    """

    @property
    def url(self) -> str: ...


@runtime_checkable
class CourseAdapter(Protocol):
    """课型适配器协议：五个方法覆盖「识别 → 采目录 → 进课时 → 播 → 查进度 → 清干扰」。

    实现约定：
    * ``matches`` 是**纯函数**（只看 URL 与探测结果，不碰页面），注册表据此排序；
    * 其余方法都是 async，且**不吞异常**：失败往上抛，由状态机/runner 分类成
      ``FailureReason`` 并发事件（B10）；
    * 所有等待都必须有上限（需求 D3：不允许无限等待）。
    """

    id: str
    display_name: str
    url_hints: tuple[str, ...]
    probe_markers: tuple[str, ...]
    exclusive: bool

    def matches(self, url: str, probe: DetectionProbe | None = None) -> bool:
        """URL（+可选探测结果）是否属于本课型。"""
        ...

    async def catalog(self, page: PageLike) -> Catalog:
        """展开折叠目录并采集全部课时（B3/B4）。"""
        ...

    async def activate(self, page: PageLike, lesson: Lesson) -> None:
        """选中并激活某个课时（B9/C1 的入口）。"""
        ...

    async def is_active(self, page: PageLike, lesson: Lesson) -> bool:
        """当前页面是否已停在目标课时上（防串课）。"""
        ...

    async def progress(self, page: PageLike, lesson: Lesson | None = None) -> PlatformProgress:
        """读当前课时进度（三路来源，读不到返回 ``UNAVAILABLE``）。"""
        ...

    async def overlays(self, page: PageLike) -> tuple[Overlay, ...]:
        """枚举当前页面上的干扰层（不处理，只识别，处理策略留给上层）。"""
        ...


class BaseCourseAdapter:
    """空实现基类：T4 的五个适配器都继承它，只声明 id 与 URL/探测特征。

    ``matches`` 有默认实现（子类只填类属性）；其余方法一律 ``NotImplementedError``，
    等 T5 按 ``spec/selectors.yaml`` 填。
    """

    id: ClassVar[str] = ""
    display_name: ClassVar[str] = ""
    url_hints: ClassVar[tuple[str, ...]] = ()
    probe_markers: ClassVar[tuple[str, ...]] = ()
    exclusive: ClassVar[bool] = False

    def matches(self, url: str, probe: DetectionProbe | None = None) -> bool:
        """URL 含任一 ``url_hints``，或探测命中任一 ``probe_markers``。"""
        lowered = url.lower()
        if any(hint.lower() in lowered for hint in self.url_hints):
            return True
        if probe is not None and self.probe_markers:
            return not probe.markers.isdisjoint(self.probe_markers)
        return False

    def _todo(self, method: str) -> NotImplementedError:
        return NotImplementedError(f"{self.id or type(self).__name__}.{method} 待 T5 实现")

    async def catalog(self, page: PageLike) -> Catalog:
        raise self._todo("catalog")

    async def activate(self, page: PageLike, lesson: Lesson) -> None:
        raise self._todo("activate")

    async def is_active(self, page: PageLike, lesson: Lesson) -> bool:
        raise self._todo("is_active")

    async def progress(self, page: PageLike, lesson: Lesson | None = None) -> PlatformProgress:
        raise self._todo("progress")

    async def overlays(self, page: PageLike) -> tuple[Overlay, ...]:
        raise self._todo("overlays")
