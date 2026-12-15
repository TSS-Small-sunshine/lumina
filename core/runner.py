"""任务编排骨架：RunConfig / RunState / Runner（T4 只定签名与状态声明，T5 填实现）。

职责（需求 B6/B7/B9/C5/C9/E1/E6/D19）：
* 一轮运行 = 多门课程排队；单课失败只发事件、不毁整轮（E6）；
* 学习模式只跑待学课时，复习模式跑全部（B6，默认学习模式 D19）；
* 时长上限：单课 + 单次（C9）；
* 暂停 / 继续 / 停止 / 跳过必须即时生效（B9）：控制方法都是**同步**的，只改标志位，
  真正的浏览器操作在播放循环的下一个检查点执行；
* 全程只通过 :class:`core.events.EventSink` 发事件，不碰 Qt、不碰页面对象。

T5 实现步骤（start 的骨架）：
1. 校验 ``RunConfig.courses`` 非空、URL 合法；
2. 每门课：``registry.resolve(url, probe)`` → ``adapter.catalog(page)`` → 发
   ``catalog.detected``；
3. 选待学课时（``Catalog.next_pending``）→ 驱动状态机（见 core.playback.state_machine）；
4. 每步发事件（lesson.start / retry / done / failed / overlay / human.required）；
5. 一轮结束发 ``run.finished``，并把 ``RunState.phase`` 落到 FINISHED/FAILED。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING

from core.events import EventSink, RunMode, StopReason

if TYPE_CHECKING:
    from core.platform.registry import Registry

__all__ = [
    "RunConfig",
    "RunPhase",
    "RunState",
    "Runner",
]


class RunPhase(StrEnum):
    """一轮运行的生命周期（UI 运行页状态卡直接展示）。"""

    IDLE = "idle"
    RUNNING = "running"
    PAUSED = "paused"
    STOPPING = "stopping"
    FINISHED = "finished"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class RunConfig:
    """一轮运行的输入配置（UI 设置页 → runner 的唯一入口）。

    Attributes:
        courses: 课程链接（v0.1 手动粘贴，需求 B1/D06）；允许为空以便构造骨架，
            ``start()`` 时才校验非空。
        mode: 学习 / 复习模式（D19 默认学习）。
        lesson_time_limit_s: 单课时长上限（C9），``None`` 表示不限制。
        run_time_limit_s: 单次运行时长上限（C9），``None`` 表示不限制。
        start_lesson_index: 指定起点（B7），``None`` 表示从第一个待学课时开始。
        max_retries: 单课重试上限（C5：有界上报重试，默认 3）。
        verify_timeout_s: 完成校验超时（C8），超时转人工介入或失败。
    """

    courses: tuple[str, ...] = ()
    mode: RunMode = RunMode.LEARN
    lesson_time_limit_s: float | None = None
    run_time_limit_s: float | None = None
    start_lesson_index: int | None = None
    max_retries: int = 3
    verify_timeout_s: float = 120.0

    def __post_init__(self) -> None:
        for name in ("lesson_time_limit_s", "run_time_limit_s"):
            value = getattr(self, name)
            if value is not None and value <= 0:
                raise ValueError(f"{name} 必须为正数或 None：{value}")
        if self.start_lesson_index is not None and self.start_lesson_index < 0:
            raise ValueError(f"start_lesson_index 不能为负：{self.start_lesson_index}")
        if self.max_retries < 0:
            raise ValueError(f"max_retries 不能为负：{self.max_retries}")
        if self.verify_timeout_s <= 0:
            raise ValueError(f"verify_timeout_s 必须为正数：{self.verify_timeout_s}")
        for course in self.courses:
            if not course.strip():
                raise ValueError("courses 里不能有空链接")


@dataclass(slots=True)
class RunState:
    """一轮运行的可变状态（UI 只读快照，内核写）。

    控制标志位由 :meth:`Runner.pause` / :meth:`Runner.stop` / :meth:`Runner.skip` 置位，
    播放循环在检查点消费后清位——这是 B9「按钮即时生效」的实现方式。
    """

    phase: RunPhase = RunPhase.IDLE
    course_index: int = 0
    lesson_index: int | None = None
    lessons_done: int = 0
    lessons_failed: int = 0
    lessons_skipped: int = 0
    started_at: datetime | None = None
    finished_at: datetime | None = None
    stop_reason: StopReason | None = None
    pause_requested: bool = False
    stop_requested: bool = False
    skip_requested: bool = False

    @property
    def is_active(self) -> bool:
        """是否处于「正在跑 / 暂停 / 正在停」这三种活态。"""
        return self.phase in (RunPhase.RUNNING, RunPhase.PAUSED, RunPhase.STOPPING)

    def elapsed_s(self, now: datetime | None = None) -> float:
        """已运行秒数（未开始为 0；结束后固定在 ``finished_at``）。"""
        if self.started_at is None:
            return 0.0
        end = self.finished_at or now or datetime.now(UTC)
        return max((end - self.started_at).total_seconds(), 0.0)

    def reset(self) -> None:
        """回到初始状态（重开一轮运行前调用）。"""
        self.phase = RunPhase.IDLE
        self.course_index = 0
        self.lesson_index = None
        self.lessons_done = 0
        self.lessons_failed = 0
        self.lessons_skipped = 0
        self.started_at = None
        self.finished_at = None
        self.stop_reason = None
        self.pause_requested = False
        self.stop_requested = False
        self.skip_requested = False


class Runner:
    """一轮运行的编排器（T4 只保证能构造，T5 实现主循环）。"""

    __slots__ = ("_registry", "_sink", "config", "state")

    def __init__(
        self,
        config: RunConfig,
        *,
        sink: EventSink | None = None,
        registry: Registry | None = None,
    ) -> None:
        """``sink`` 为空时事件被丢弃（单测/体检用）；``registry`` 为空时 T5 用默认注册表。"""
        self.config = config
        self.state = RunState()
        self._sink = sink
        self._registry = registry

    @property
    def sink(self) -> EventSink | None:
        return self._sink

    @property
    def registry(self) -> Registry | None:
        return self._registry

    @property
    def is_running(self) -> bool:
        return self.state.is_active

    async def start(self) -> None:
        """启动一轮运行（异步：浏览器会话与页面都在这里创建）。

        T5 实现：置 ``phase=RUNNING`` / ``started_at`` → 按模块 docstring 的 5 步跑 →
        结束时发 ``run.finished`` 并落 ``FINISHED``（异常则 ``FAILED`` + 发事件）。
        """
        raise NotImplementedError("T5：Runner.start")

    def pause(self) -> None:
        """请求暂停（同步、立即返回）；空闲/结束态调用应被忽略而不是报错。

        T5 实现：``state.pause_requested = True``，播放循环在检查点转 ``PAUSED``。
        """
        raise NotImplementedError("T5：Runner.pause")

    def resume(self) -> None:
        """请求从暂停恢复（同步、立即返回）。

        T5 实现：清 ``pause_requested``，播放循环在检查点回到 ``RUNNING``。
        """
        raise NotImplementedError("T5：Runner.resume")

    def stop(self) -> None:
        """请求停止整轮（同步、立即返回）。

        T5 实现：``state.stop_requested = True``，检查点转 ``STOPPING`` → 关页面 →
        ``stop_reason = USER_STOPPED`` → 发 ``run.finished``。
        """
        raise NotImplementedError("T5：Runner.stop")

    def skip(self) -> None:
        """请求跳过当前课时（同步、立即返回；不算失败）。

        T5 实现：``state.skip_requested = True``，检查点把当前课时标 ``lessons_skipped``
        并发 ``lesson.failed``（reason=``UNKNOWN``）+ 进下一节。
        """
        raise NotImplementedError("T5：Runner.skip")
