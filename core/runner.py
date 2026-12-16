'''M2 整门课连跑：RunConfig / RunState / Runner（需求 B5/B6/B7/B9/B10/C9/E6/D19）。

**一句话**：进来一门课，按目录顺序把待学课时一节节交给 M1 的 ``learn_lesson``；
单节失败只记账不毁整轮，连续失败 / 时长上限 / 用户停止各自给出可读的结束原因。

本模块只做**上层编排**，播放逻辑一行都不重写：

* 单课时播放 → :func:`core.playback.lesson_runner.learn_lesson`（M1 已真机验收）；
* 课型识别 + 目录 → :class:`core.platform.base.CourseAdapter`（wisdom 已真机跑通）；
* 事件契约 → 严格复用 :mod:`core.events` 已有 kind，不新增、不改字段（G1）。

## 课时筛选与起点（B5 / B6 / B7）

* 学习模式（默认，D19）：只跑「待学」课时——``platform_progress >= 100`` 或
  ``is_complete`` 都算已完成，跳过不重跑；
* 复习模式：目录里全部课时都跑一遍；
* 起点 ``start_from``：纯数字 = 目录内扁平序号（0 起，与 ``tools/learn_one.py`` 一致），
  含点号 = 平台 ``sort_no``（如 ``1.2``）；起点这一节包含在计划里。
  定位顺序是「先在全量目录里找到起点位置，再过滤已完成」，所以 ``--start-from`` 指到
  一节已完成的课时时，会从它之后的第一个待学课时开始，不会把整轮变空。

## 失败隔离与停止条件（B10 / C9 / E6）

* 单节失败（FAILED_STALL / FAILED_PROGRESS / INTERRUPTED_OVERLAY / FAILED_ACTIVATION /
  FAILED_PLAYER，或播放函数抛异常）→ 发 ``lesson.failed`` 后继续下一节，不毁整轮；
* 连续失败达到 ``max_consecutive_failures``（默认 2）→ 停止整轮
  （``RunStopCause.CONSECUTIVE_FAILURES``）；中间任何一次成功都会清零连续计数；
* 单课累计耗时超过 ``limit_course_minutes`` 或整轮累计耗时超过 ``limit_total_minutes``
  → **正常结束**（不算失败，``RunStopCause.TIME_LIMIT``），原因写进 ``RunState.stop_detail``；
* 用户 ``stop()`` → ``RunStopCause.USER_STOPPED``；``skip()`` → 跳过下一节，不算失败；
* 控制中止（``LessonStatus.ABORTED``：停止 / 暂停 / 课时内命中时长上限）→ **不算失败**、
  不发 ``lesson.failed``，单独记 ``RunState.lessons_aborted``（详见下面两节）。

## 控制方法：课时内即时生效（T15 / B9）

``pause()`` / ``resume()`` / ``stop()`` 仍是同步方法、只置标志位，但不再等到课时边界：
每节播放前把「停止标志 / 暂停标志 / 是否到达时长上限」合成一个
``should_stop: Callable[[], bool]`` 注入 ``PlaybackConfig``，``learn_lesson`` 每个轮询
周期查一次，命中即**优雅收尾**（暂停 ``<video>``、不再等待）并返回
:attr:`~core.playback.lesson_runner.LessonStatus.ABORTED`。

暂停的语义（本实现二选一里的「收尾等待」）：

* 暂停命中 → 当前课时按 ABORTED 收尾（**不计失败**、不发 ``lesson.failed``）→ Runner 用
  ``PAUSE_POLL_S`` 轮询 ``pause_requested`` 等待 ``resume()``；
* ``resume()`` 后**重新进入同一课时**（重跑 ``learn_lesson``：重新激活、续播；平台进度
  保留，所以不会把已看的进度丢掉），而不是记成失败或跳过；这次暂停中断不构成课时结论，
  因此不计入 ``lessons_aborted``、也不进 ``RunState.outcomes``（只有最终结论进）；
* 暂停等待期间按 ``stop()`` → 直接以 ``RunStopCause.USER_STOPPED`` 结束整轮。

停止的语义：停止命中 → 当前课时 ABORTED 收尾（不计失败、不发 ``lesson.failed``）→
记 ``lessons_aborted``，整轮以 ``USER_STOPPED`` 结束。时长上限的语义：上限在课时内命中 →
同样 ABORTED 收尾，但整轮按 ``TIME_LIMIT`` **正常结束**（不是失败）。

``skip()`` 仍只在课时边界生效（跳过的是边界上的下一节）：它的既有契约是「跳过下一节、
不算失败」，改成课时内立即跳过会改变 ``test_skip_skips_next_lesson_only`` 的既定行为，
所以本任务不动它。

## 计数口径：aborted 与 failed 是两回事

``LessonStatus.ABORTED`` 是**上层控制中止**，不是平台侧失败：``RunState.lessons_aborted``
单独记账（新增字段的理由见下），``lessons_failed`` 不含它，``course.done.failed`` /
``run.finished.lessons_failed`` 也不含它。``RunState.outcomes`` 记录 ABORTED 的最终结论
（暂停中断的中间尝试会被撤掉，见上）。

``course.done`` / ``run.finished`` 没有 aborted 字段（``core.events`` 契约冻结、本任务不改），
所以这两条事件里 ``total`` 仍含被中止的课时，但 ``completed + failed`` 会小于 ``total``
（差集包含 aborted、未跑、跳过）；精确的 aborted 数看 ``RunState.lessons_aborted``。
CLI 汇总表的 ``not_run = planned - done - failed - skipped`` 会把 aborted 归到「未跑」
（``tools/`` 不在本任务范围内，未改动）。

## 事件与计数口径

* 每节：``lesson.start`` → ``lesson.done`` / ``lesson.failed``，由本模块统一发；
  ``learn_lesson`` 自己发的那三条会被 :class:`_LearnerSink` 过滤掉，保证 JSONL 里
  每节只有一对起止事件（lesson.retry / overlay.detected / human.required 原样转发）；
  控制中止（ABORTED）的课时**不发终态事件**（不是完成也不是失败），表现为
  ``lesson.start`` 后直接接 ``course.done`` / 下一节的 ``lesson.start``（与 skip 同口径）；
* 每门课：``course.done``（有失败也发，E6）；
* 整轮：``run.finished``（``run_id`` 必填；未分类异常也发，然后向上抛）。

计数口径：:class:`core.events.CourseDone` / ``RunFinished`` **没有 skipped / aborted 字段**
（事件契约冻结，本任务不改），所以 ``total`` 是计划节数，``completed`` / ``failed`` 是
已跑完的结论（failed **不含** aborted），未跑部分由 ``total - completed - failed`` 体现
（差集含 aborted / skipped / 未跑）；精确的跳过数与中止数在 ``RunState.lessons_skipped`` /
``RunState.lessons_aborted``，CLI 汇总表会单独打出来。

与 T4 骨架的一处有意偏离：骨架里曾写「skip 发 lesson.failed(reason=UNKNOWN)」，实现时
**不发**——跳过不是失败，而事件契约里没有 skipped 字段，发一条假失败会把真实失败数
（``course.done.failed`` / ``run.finished.lessons_failed``）与跳过混在一起。跳过的课时
不产生任何播放事件，只在 ``RunState.lessons_skipped`` 记账；事件流里表现为连续两个
``lesson.start`` 之间少一节，配合 CLI 汇总表即可还原。
'''

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from core.events import (
    CatalogDetected,
    CourseDone,
    EventKind,
    EventSink,
    EventUnion,
    FailureReason,
    LessonDone,
    LessonFailed,
    LessonStart,
    RunFinished,
    RunMode,
    StopReason,
)
from core.platform.base import Catalog, CourseAdapter, Lesson
from core.playback.lesson_runner import (
    LessonCarry,
    LessonOutcome,
    LessonStatus,
    PlaybackConfig,
    learn_lesson,
)

if TYPE_CHECKING:
    from core.platform.registry import Registry

__all__ = [
    'CATALOG_ATTEMPTS',
    'CATALOG_RETRY_S',
    'PAUSE_POLL_S',
    'RunConfig',
    'RunPhase',
    'RunState',
    'RunStopCause',
    'Runner',
]

LOGGER = logging.getLogger(__name__)

#: 浏览器被关 / 崩溃时 Playwright 抛的典型文案（真机 2026-12-16 08:05 复现：用户手动关窗）。
_BROWSER_CLOSED_MARKERS: Final[tuple[str, ...]] = (
    'target page, context or browser has been closed',
    'browser has been closed',
    'browser closed',
    'targetclosederror',
)


def is_browser_closed(error: object) -> bool:
    '''判断异常/文案是不是「浏览器被关闭」。

    用户手动关窗、浏览器崩溃、进程被杀都会走到这里；这类情况**不是课时失败**，
    应该优雅结束整轮（``RunStopCause.BROWSER_CLOSED``），而不是记 2 次失败 + 连续失败停止。
    '''
    if error is None:
        return False
    text = f'{type(error).__name__}: {error}'.lower()
    return any(marker in text for marker in _BROWSER_CLOSED_MARKERS)

#: 时间源：单调秒（测试注入虚拟时钟）。
ClockFn = Callable[[], float]
#: 等待函数（测试注入「立刻返回 + 快进虚拟时钟」的实现）。
SleepFn = Callable[[float], Awaitable[None]]
#: 单课时播放函数（生产用 learn_lesson，单测注入假实现）。
LearnFn = Callable[[Any, CourseAdapter, Lesson, PlaybackConfig, EventSink], Awaitable[LessonOutcome]]
#: 多课程排队时的「打开课程页」回调（单课程模式不用）。
PageOpener = Callable[[str], Awaitable[Any]]

#: 目录采集的最多尝试次数（SPA 首屏慢时重试；每次都在上限内）。
CATALOG_ATTEMPTS: Final = 3
#: 目录采集失败后的重试间隔（秒）。
CATALOG_RETRY_S: Final = 2.0
#: 暂停期间轮询标志位的间隔（秒；B9 要求按钮即时生效，所以取小值）。
PAUSE_POLL_S: Final = 0.1


class RunPhase(StrEnum):
    '''一轮运行的生命周期（UI 运行页状态卡直接展示）。'''

    IDLE = 'idle'
    RUNNING = 'running'
    PAUSED = 'paused'
    STOPPING = 'stopping'
    FINISHED = 'finished'
    FAILED = 'failed'


class RunStopCause(StrEnum):
    '''整轮结束原因（比 core.events.StopReason 更细，CLI 据此映射退出码）。'''

    #: 计划里的课时全部跑完（含「目录里没有待学课时」以外的正常收尾）。
    COMPLETED = 'completed'
    #: 用户按了停止（课时边界生效）。
    USER_STOPPED = 'user_stopped'
    #: 到达单课 / 单次时长上限：正常结束，不是失败。
    TIME_LIMIT = 'time_limit'
    #: 连续失败达到 max_consecutive_failures，停止整轮。
    CONSECUTIVE_FAILURES = 'consecutive_failures'
    #: 课型未识别（没有可用适配器）。
    UNSUPPORTED = 'unsupported'
    #: RunConfig.courses 为空。
    NO_COURSES = 'no_courses'
    #: 计划为空：学习模式下全已完成，或 start_from 指到不存在的课时。
    EMPTY_PLAN = 'empty_plan'
    #: 浏览器被关闭（用户手动关窗 / 浏览器崩溃）：本轮结束，但**不算课时失败**。
    BROWSER_CLOSED = 'browser_closed'
    #: 其它未分类异常（目录采集失败、没有页面等）。
    FATAL_ERROR = 'fatal_error'


#: RunStopCause → 事件契约里的 StopReason（core.events 的词汇表，不新增）。
_STOP_REASON: Final[dict[RunStopCause, StopReason]] = {
    RunStopCause.COMPLETED: StopReason.COMPLETED,
    RunStopCause.USER_STOPPED: StopReason.USER_STOPPED,
    RunStopCause.TIME_LIMIT: StopReason.TIME_LIMIT,
    RunStopCause.CONSECUTIVE_FAILURES: StopReason.FATAL_ERROR,
    RunStopCause.UNSUPPORTED: StopReason.UNSUPPORTED,
    RunStopCause.NO_COURSES: StopReason.COMPLETED,
    RunStopCause.EMPTY_PLAN: StopReason.COMPLETED,
    RunStopCause.BROWSER_CLOSED: StopReason.USER_STOPPED,
    RunStopCause.FATAL_ERROR: StopReason.FATAL_ERROR,
}

#: LessonStatus → LessonFailed.reason（与 core.playback.lesson_runner 的表保持一致，
#: 复用 core.events 已有词汇，不新增）。
_FAILURE_REASON: Final[dict[LessonStatus, FailureReason]] = {
    LessonStatus.FAILED_STALL: FailureReason.STALLED,
    LessonStatus.FAILED_PROGRESS: FailureReason.PROGRESS_REGRESSED,
    LessonStatus.INTERRUPTED_OVERLAY: FailureReason.HUMAN_TIMEOUT,
    LessonStatus.FAILED_ACTIVATION: FailureReason.ACTIVATE_TIMEOUT,
    LessonStatus.FAILED_PLAYER: FailureReason.PLAYBACK_ERROR,
}

#: learn_lesson 自己发的课时级终态事件（改由 Runner 统一发，避免 JSONL 里重复）。
_LEARNER_OWNED_KINDS: Final[frozenset[str]] = frozenset(
    kind.value for kind in (EventKind.LESSON_START, EventKind.LESSON_DONE, EventKind.LESSON_FAILED)
)


@dataclass(frozen=True, slots=True)
class RunConfig:
    '''一轮运行的输入配置（UI 设置页 → runner 的唯一入口）。

    Attributes:
        courses: 课程链接（v0.1 手动粘贴，需求 B1/D06）；``start()`` 时才校验非空。
        mode: 学习 / 复习模式（D19 默认学习）。
        lesson_time_limit_s: 【兼容旧字段】单课时长上限（秒），``None`` 不限制；
            新代码请用 ``limit_course_minutes``（两者都设时分钟字段优先）。
        run_time_limit_s: 【兼容旧字段】单次运行时长上限（秒）；新代码用
            ``limit_total_minutes``（两者都设时分钟字段优先）。
        start_lesson_index: 【兼容旧字段】起点：目录内扁平序号（0 起）。
        max_retries: 单课重试上限（C5）。播放层已由 PlaybackConfig.retry_budget 执行，
            这里保留字段给上层重试策略（M2 未启用）。
        verify_timeout_s: 完成校验超时（C8），保留字段（M1 内部已实现）。
        start_from: 起点：纯数字 = 序号（0 起），含点号 = 平台 sort_no（如 ``1.2``）。
        max_lessons: 本轮最多跑几节（``None`` = 计划里全部）。
        limit_course_minutes: 单课累计时长上限（分钟，``None`` = 不限制）。
        limit_total_minutes: 整轮累计时长上限（分钟，``None`` = 不限制）。
        max_consecutive_failures: 连续失败多少节就停（默认 2；0 = 不因连续失败停）。
        quiz_archive_path: 弹题归档 ``quiz-archive.jsonl`` 的完整路径（P1-1）；``None`` =
            用 :mod:`core.quiz_archive` 的仓库 ``userdata`` 默认。worker 可传 ``app.paths`` 的
            userdata 路径（core 不 import app）。
    '''

    courses: tuple[str, ...] = ()
    mode: RunMode = RunMode.LEARN
    lesson_time_limit_s: float | None = None
    run_time_limit_s: float | None = None
    start_lesson_index: int | None = None
    max_retries: int = 3
    verify_timeout_s: float = 120.0
    start_from: str | None = None
    max_lessons: int | None = None
    limit_course_minutes: float | None = None
    limit_total_minutes: float | None = None
    max_consecutive_failures: int = 2
    quiz_archive_path: Path | None = None

    def __post_init__(self) -> None:
        for name in ('lesson_time_limit_s', 'run_time_limit_s'):
            value = getattr(self, name)
            if value is not None and value <= 0:
                raise ValueError(f'{name} 必须为正数或 None：{value}')
        for name in ('limit_course_minutes', 'limit_total_minutes'):
            value = getattr(self, name)
            if value is not None and value <= 0:
                raise ValueError(f'{name} 必须为正数或 None：{value}')
        if self.start_lesson_index is not None and self.start_lesson_index < 0:
            raise ValueError(f'start_lesson_index 不能为负：{self.start_lesson_index}')
        if self.start_from is not None and not str(self.start_from).strip():
            raise ValueError('start_from 不能是空字符串（纯数字=序号；含点号=sort_no）')
        if self.max_lessons is not None and self.max_lessons <= 0:
            raise ValueError(f'max_lessons 必须为正数或 None：{self.max_lessons}')
        if self.max_retries < 0:
            raise ValueError(f'max_retries 不能为负：{self.max_retries}')
        if self.verify_timeout_s <= 0:
            raise ValueError(f'verify_timeout_s 必须为正数：{self.verify_timeout_s}')
        if self.max_consecutive_failures < 0:
            raise ValueError(f'max_consecutive_failures 不能为负：{self.max_consecutive_failures}')
        for course in self.courses:
            if not course.strip():
                raise ValueError('courses 里不能有空链接')

    @property
    def effective_course_limit_s(self) -> float | None:
        '''单课时长上限（秒）：limit_course_minutes 优先，其次兼容 lesson_time_limit_s。'''
        if self.limit_course_minutes is not None:
            return self.limit_course_minutes * 60.0
        return self.lesson_time_limit_s

    @property
    def effective_total_limit_s(self) -> float | None:
        '''整轮时长上限（秒）：limit_total_minutes 优先，其次兼容 run_time_limit_s。'''
        if self.limit_total_minutes is not None:
            return self.limit_total_minutes * 60.0
        return self.run_time_limit_s

    @property
    def start_position(self) -> str | None:
        '''起点（原始文本）：start_from 优先，其次兼容 start_lesson_index。'''
        if self.start_from is not None:
            return str(self.start_from).strip()
        if self.start_lesson_index is not None:
            return str(self.start_lesson_index)
        return None


@dataclass(slots=True)
class RunState:
    '''一轮运行的可变状态（UI 只读快照，内核写）。

    控制标志位由 :meth:`Runner.pause` / ``stop`` / ``skip`` 置位；``pause`` / ``stop``
    经 ``should_stop`` 注入在**课时内**即时生效（见模块 docstring），``skip`` 仍在
    课时边界由 :meth:`Runner._checkpoint` 消费。
    '''

    phase: RunPhase = RunPhase.IDLE
    course_index: int = 0
    lesson_index: int | None = None
    lessons_done: int = 0
    #: 失败节数（**不含**控制中止：aborted 单独记在 ``lessons_aborted``）。
    lessons_failed: int = 0
    lessons_skipped: int = 0
    #: 控制中止（ABORTED）的课时数：用户停止 / 暂停中断未重入 / 课时内命中时长上限。
    #: 新增字段的理由：``course.done.failed`` / ``run.finished.lessons_failed`` 的契约
    #: （core.events，冻结不改）没有 aborted 字段，只能在本模块的状态里精确区分。
    lessons_aborted: int = 0
    #: 本轮计划要跑的课时总数（各课程计划之和）。
    lessons_planned: int = 0
    #: 已经收尾的课程门数（含计划为空的课程）。
    courses_done: int = 0
    #: 当前连续失败节数（成功一次即清零，用于 max_consecutive_failures 判定）。
    consecutive_failures: int = 0
    started_at: datetime | None = None
    finished_at: datetime | None = None
    #: 事件契约口径的结束原因（写进 run.finished）。
    stop_reason: StopReason | None = None
    #: 编排口径的结束原因（比 StopReason 细，CLI 据此映射退出码）。
    stop_cause: RunStopCause | None = None
    #: 人话结束说明（时长上限 / 连续失败 / 用户停止 / 空计划都写在这里）。
    stop_detail: str = ''
    pause_requested: bool = False
    #: R-01：暂停请求序号（每次 pause() 自增）。暂停 → 很快 resume() 会把 pause_requested
    #: 清掉，但序号仍变化 → _handle_aborted 能认出「这次 ABORTED 是暂停造成的」并重入同节。
    pause_seq: int = 0
    stop_requested: bool = False
    skip_requested: bool = False
    #: 每节 LessonOutcome（按执行顺序；UI 运行历史 / 汇总表的数据源）。
    outcomes: list[LessonOutcome] = field(default_factory=list)

    @property
    def is_active(self) -> bool:
        '''是否处于「正在跑 / 暂停 / 正在停」这三种活态。'''
        return self.phase in (RunPhase.RUNNING, RunPhase.PAUSED, RunPhase.STOPPING)

    def elapsed_s(self, now: datetime | None = None) -> float:
        '''已运行秒数（未开始为 0；结束后固定在 ``finished_at``）。'''
        if self.started_at is None:
            return 0.0
        end = self.finished_at or now or datetime.now(UTC)
        return max((end - self.started_at).total_seconds(), 0.0)

    def reset(self) -> None:
        '''回到初始状态（重开一轮运行前调用）。'''
        self.phase = RunPhase.IDLE
        self.course_index = 0
        self.lesson_index = None
        self.lessons_done = 0
        self.lessons_failed = 0
        self.lessons_skipped = 0
        self.lessons_aborted = 0
        self.lessons_planned = 0
        self.courses_done = 0
        self.consecutive_failures = 0
        self.started_at = None
        self.finished_at = None
        self.stop_reason = None
        self.stop_cause = None
        self.stop_detail = ''
        self.pause_requested = False
        self.pause_seq = 0
        self.stop_requested = False
        self.skip_requested = False
        self.outcomes.clear()


class _LearnerSink:
    '''转给 learn_lesson 的事件出口：丢掉它自己发的课时级终态事件（改由 Runner 发）。

    learn_lesson 会发 ``lesson.start`` / ``lesson.done`` / ``lesson.failed``；Runner
    也要发同样三条（这样才能带上 course_id / mode，并让假 learner 的用例也有一致的事件
    序列）。两边都发会在 JSONL 里出现重复，所以这里过滤掉播放层那三条；其余
    （``lesson.progress`` 进度心跳 / lesson.retry / overlay.detected / human.required）
    原样转发，并补上本次运行的 run_id——心跳由播放层限频（progress_interval_s），
    Runner 不再另发，所以 UI 拿到的进度是每秒/数秒一条的稳定流。
    '''

    __slots__ = ('_inner', '_run_id')

    def __init__(self, inner: EventSink | None, run_id: str) -> None:
        self._inner = inner
        self._run_id = run_id

    def emit(self, event: EventUnion) -> None:
        if self._inner is None or event.kind in _LEARNER_OWNED_KINDS:
            return
        if event.run_id is None:
            event = event.model_copy(update={'run_id': self._run_id})
        self._inner.emit(event)


class Runner:
    '''一轮运行的编排器（M2：整门课连跑；只做编排，不碰播放细节）。

    构造时注入「页面 + 适配器 + 播放函数 + 时钟 + sleep」：

    * 生产：``Runner(config, sink=..., page=session.page, adapter=...,
      learner=learn_lesson)``；
    * 单测：page 给一个空对象、adapter 给假目录、learner 给假实现、clock/sleep 给
      虚拟时钟——全程不启浏览器、不真等待。
    '''

    __slots__ = (
        '_adapter',
        '_carry',
        '_carry_key',
        '_clock',
        '_course_started_mono',
        '_human_wait_at_course_start',
        '_human_wait_began_mono',
        '_human_wait_total_s',
        '_learner',
        '_open_course',
        '_page',
        '_pause_began_mono',
        '_pause_seq_before',
        '_paused_at_course_start',
        '_paused_total_s',
        '_playback_config',
        '_provisional_lesson',
        '_provisional_outcome',
        '_quiz_archive_path',
        '_registry',
        '_run_id',
        '_sink',
        '_sleep',
        '_started_mono',
        'config',
        'state',
    )

    def __init__(
        self,
        config: RunConfig,
        *,
        sink: EventSink | None = None,
        registry: Registry | None = None,
        page: Any = None,
        adapter: CourseAdapter | None = None,
        learner: LearnFn | None = None,
        clock: ClockFn | None = None,
        sleep: SleepFn | None = None,
        playback_config: PlaybackConfig | None = None,
        open_course: PageOpener | None = None,
        quiz_archive_path: Path | None = None,
    ) -> None:
        '''``sink`` 为空时事件被丢弃（单测/体检用）；``page``/``adapter`` 可留空，由
        ``start(page=..., adapter=...)`` 或 registry 现算。

        ``quiz_archive_path``：弹题归档 ``quiz-archive.jsonl`` 的完整路径（P1-1）。不传时
        用 :mod:`core.quiz_archive` 的仓库 ``userdata`` 默认；worker 应传 ``app.paths``
        的 userdata 路径（core 不 import app）。
        '''
        self.config = config
        self.state = RunState()
        self._sink = sink
        self._registry = registry
        self._page = page
        self._adapter = adapter
        self._learner = learner or learn_lesson
        self._clock = clock or time.monotonic
        self._sleep = sleep or asyncio.sleep
        self._playback_config = playback_config or PlaybackConfig()
        self._open_course = open_course
        self._run_id = uuid.uuid4().hex[:12]
        self._started_mono = 0.0
        self._course_started_mono: float | None = None
        self._quiz_archive_path = Path(quiz_archive_path) if quiz_archive_path is not None else None
        # R-04：同一课时暂停重入时复用的累计预算对象（换课时/换课程重置）
        self._carry: LessonCarry | None = None
        self._carry_key: tuple[int, int] | None = None
        # R-05：只算「活跃学习时长」——暂停与人工等待都从时长上限里剔除
        self._paused_total_s = 0.0
        self._pause_began_mono: float | None = None
        self._pause_seq_before = 0
        self._human_wait_total_s = 0.0
        self._human_wait_began_mono: float | None = None
        self._paused_at_course_start = 0.0
        self._human_wait_at_course_start = 0.0
        # R-05：暂停中断的 outcome 不再 pop 掉，先挂起为 provisional，重入后原位替换；
        # 若在检查点直接按上限/停止收尾，它就是这条课时的最终 aborted 记录。
        self._provisional_outcome: int | None = None
        self._provisional_lesson: int | None = None

    @property
    def sink(self) -> EventSink | None:
        return self._sink

    @property
    def registry(self) -> Registry | None:
        return self._registry

    @property
    def is_running(self) -> bool:
        return self.state.is_active

    @property
    def run_id(self) -> str:
        '''本轮运行 id（同一次运行的事件共用；run.finished 必填）。'''
        return self._run_id

    # ---- 主流程 ---------------------------------------------------------

    async def start(
        self,
        *,
        page: Any = None,
        adapter: CourseAdapter | None = None,
        catalog: Catalog | None = None,
    ) -> RunState:
        '''启动一轮运行（异步），返回结束时的 :class:`RunState`。

        流程：校验配置 → 逐门课（识别课型 → 采目录 → 筛课时 → 逐节 learn_lesson）→
        发 ``course.done`` / ``run.finished``。失败隔离：单节失败不抛异常；未分类异常
        会把状态落成 FAILED、发完 ``run.finished`` 再向上抛（CLI 给退出码 1）。

        Args:
            page: 播放页（缺省用构造时注入的 page）。
            adapter: 课型适配器（缺省用构造时注入的 adapter，或 registry.detect）。
            catalog: 已采好的目录（CLI 先打印计划表再跑时用；只支持单课程）。
        '''
        self._begin_run()
        try:
            if not self.config.courses:
                self.state.stop_detail = 'RunConfig.courses 为空：没有可跑的课程'
                self._finish_run(RunStopCause.NO_COURSES)
                return self.state
            if catalog is not None and len(self.config.courses) != 1:
                raise ValueError('catalog 只用于单课程运行；多课程请注入 page/adapter 让 Runner 自己采目录')
            cause = await self._run_all(page=page, adapter=adapter, catalog=catalog)
        except Exception as err:
            LOGGER.exception('整轮运行出现未分类异常')
            self.state.stop_detail = f'{type(err).__name__}: {err}'
            self._finish_run(RunStopCause.FATAL_ERROR)
            raise
        self._finish_run(cause)
        return self.state

    # ---- 控制方法（同步、只置标志位）-----------------------------------

    def pause(self) -> None:
        '''请求暂停（同步、立即返回）；空闲/结束态调用忽略，不报错。

        课时内即时生效：当前课时按 ABORTED 优雅收尾，resume 后重新进入该课时。
        '''
        if not self.state.is_active:
            return
        if self._pause_began_mono is None:
            self._pause_began_mono = self._clock()
        # R-01：pause_seq 记录「本轮发生过暂停」；resume() 会清 pause_requested，但清不掉它。
        self.state.pause_seq += 1
        self.state.pause_requested = True
        if self.state.phase is RunPhase.RUNNING:
            self.state.phase = RunPhase.PAUSED

    def resume(self) -> None:
        '''请求从暂停恢复（同步、立即返回）。'''
        self.state.pause_requested = False
        self._settle_pause()
        if self.state.phase is RunPhase.PAUSED:
            self.state.phase = RunPhase.RUNNING

    def stop(self) -> None:
        '''请求停止整轮（同步、立即返回；课时内即时生效）。

        当前课时按 ABORTED 优雅收尾（不计失败），整轮以 USER_STOPPED 结束。
        '''
        if not self.state.is_active:
            return
        self.state.stop_requested = True
        self.state.phase = RunPhase.STOPPING

    def skip(self) -> None:
        '''请求跳过课时（同步、立即返回；不算失败，课时边界生效）。'''
        if self.state.is_active:
            self.state.skip_requested = True

    # ---- 目录与计划（dry-run 也复用）-----------------------------------

    async def load_catalog(
        self,
        *,
        page: Any = None,
        adapter: CourseAdapter | None = None,
    ) -> Catalog:
        '''采目录（有限重试）并发 ``catalog.detected``；``--dry-run`` 也走这里。'''
        resolved_page = page if page is not None else self._page
        resolved_adapter = adapter if adapter is not None else self._adapter
        if resolved_page is None or resolved_adapter is None:
            raise ValueError('load_catalog 需要 page 与 adapter：构造 Runner 或调用时传入')
        catalog: Catalog | None = None
        for attempt in range(1, CATALOG_ATTEMPTS + 1):
            try:
                catalog = await resolved_adapter.catalog(resolved_page)
                break
            except NotImplementedError:
                raise
            except Exception as err:
                if attempt >= CATALOG_ATTEMPTS:
                    raise
                LOGGER.warning('目录采集第 %d/%d 次失败（%s），%.1fs 后重试', attempt, CATALOG_ATTEMPTS, err, CATALOG_RETRY_S)
                await self._sleep(CATALOG_RETRY_S)
        if catalog is None:
            raise RuntimeError('目录采集失败：重试次数用尽')
        # T27：把「目录里已完成数」与「本次计划数」一并带给 UI（进度环 / 待学课时的起点）。
        # completed_count 是目录的平台口径（完成标记或进度 >=100），与运行模式无关；
        # pending_count 复用 build_plan（已含学习/复习模式、起点、max_lessons 的筛选）。
        completed_count = sum(1 for lesson in catalog.lessons if _is_lesson_done(lesson))
        pending_count = len(self.build_plan(catalog))
        self._emit(
            CatalogDetected(
                run_id=self._run_id,
                platform_id=catalog.platform_id,
                lesson_count=len(catalog.lessons),
                course_id=catalog.course_id,
                course_title=catalog.course_title,
                url=None,
                completed_count=completed_count,
                pending_count=pending_count,
            )
        )
        return catalog

    def build_plan(self, catalog: Catalog) -> tuple[Lesson, ...]:
        '''目录 → 本轮计划（筛选 + 起点 + 数量上限），纯函数、不做 IO。'''
        ordered = tuple(sorted(catalog.lessons, key=lambda lesson: lesson.index))
        position = self.resolve_start_position(catalog)
        if position is None:
            return ()
        plan = [lesson for lesson in ordered[position:] if self._should_run(lesson)]
        if self.config.max_lessons is not None:
            plan = plan[: self.config.max_lessons]
        return tuple(plan)

    def resolve_start_position(self, catalog: Catalog) -> int | None:
        '''起点在「全量课时顺序」里的位置；没设起点返回 0；设了但找不到返回 None。'''
        raw = self.config.start_position
        if raw is None:
            return 0
        ordered = tuple(sorted(catalog.lessons, key=lambda lesson: lesson.index))
        return self._find_start_position(ordered, raw)

    # ---- 一轮 / 一门课 / 一节课 ----------------------------------------

    async def _run_all(
        self, *, page: Any, adapter: CourseAdapter | None, catalog: Catalog | None
    ) -> RunStopCause:
        page_source = page if page is not None else self._page
        adapter_source = adapter if adapter is not None else self._adapter
        last_catalog: Catalog | None = catalog
        for course_index, course_url in enumerate(self.config.courses):
            self.state.course_index = course_index
            course_adapter = adapter_source or self._detect_adapter(course_url)
            if course_adapter is None:
                # P0-1：命中了「已知但未实现」的课型（legacy / fusion / hike …）时给出明确
                # 「该课型暂不支持」；完全认不出的 URL 才保留原来的「课型未识别」。
                detail: str | None = None
                if self._registry is not None:
                    try:
                        detail = self._registry.explain_unsupported(course_url)
                    except Exception as err:  # noqa: BLE001 - 解释失败退回通用文案
                        LOGGER.warning('生成不支持课型说明失败：%r', err)
                self.state.stop_detail = detail or f'课型未识别，无法跑这门课：{course_url}'
                return RunStopCause.UNSUPPORTED
            course_page = page_source
            if course_page is None:
                if self._open_course is None:
                    self.state.stop_detail = '没有可用页面：构造 Runner 时注入 page，或注入 open_course 回调'
                    return RunStopCause.FATAL_ERROR
                course_page = await self._open_course(course_url)
            if catalog is not None:
                course_catalog = catalog
            else:
                try:
                    course_catalog = await self.load_catalog(page=course_page, adapter=course_adapter)
                except NotImplementedError:
                    # P0-1：即便调用方硬塞了空壳适配器，也按「该课型暂不支持」收尾（UNSUPPORTED，
                    # 不是 FATAL_ERROR），别让 NotImplementedError 把整轮判成未分类异常。
                    name = getattr(course_adapter, 'display_name', '') or getattr(course_adapter, 'id', '未知课型')
                    self.state.stop_detail = (
                        f'该课型暂不支持：{name}（{getattr(course_adapter, "id", "?")}）——'
                        '适配器尚未实现，本轮没有开始学习'
                    )
                    return RunStopCause.UNSUPPORTED
                except Exception as err:
                    self.state.stop_detail = f'目录采集失败：{type(err).__name__}: {err}'
                    return RunStopCause.FATAL_ERROR
            last_catalog = course_catalog
            plan = self.build_plan(course_catalog)
            if not plan:
                self._emit(
                    self._course_done(
                        course_catalog,
                        total=0,
                        completed=0,
                        failed=0,
                        duration_s=0.0,
                        stopped_reason=StopReason.COMPLETED,
                    )
                )
                self.state.courses_done += 1
                continue
            cause = await self._run_course(
                adapter=course_adapter, page=course_page, catalog=course_catalog, plan=plan
            )
            if cause is not RunStopCause.COMPLETED:
                return cause
        if self.state.lessons_planned == 0:
            self.state.stop_detail = self._explain_empty_plan(last_catalog)
            return RunStopCause.EMPTY_PLAN
        return RunStopCause.COMPLETED

    async def _run_course(
        self,
        *,
        adapter: CourseAdapter,
        page: Any,
        catalog: Catalog,
        plan: tuple[Lesson, ...],
    ) -> RunStopCause:
        total = len(plan)
        completed = failed = 0
        self.state.lessons_planned += total
        self._course_started_mono = self._clock()
        # R-05：课程维度的活跃时长也从这门课开始时已累计的暂停/人工等待算起
        self._paused_at_course_start = self._paused_total_s
        self._human_wait_at_course_start = self._human_wait_total_s
        self._carry = None
        self._carry_key = None
        self._provisional_outcome = None
        self._provisional_lesson = None
        LOGGER.info('开始课程 %s：计划 %d 节', catalog.course_title or catalog.course_id, total)
        cause = RunStopCause.COMPLETED
        stopped_reason = StopReason.COMPLETED
        stop = False
        for lesson in plan:
            # 内层 while：暂停恢复后重入同一节；停止/上限/失败/跳过则结束本节
            while not stop:
                boundary = await self._checkpoint()
                if boundary is not None:
                    cause = boundary
                    stopped_reason = _STOP_REASON[boundary]
                    stop = True
                    break
                if self.state.skip_requested:
                    self.state.skip_requested = False
                    self.state.lessons_skipped += 1
                    LOGGER.info('跳过课时（用户请求，课时边界生效）：%s', lesson.title)
                    break
                outcome = await self._run_lesson(
                    adapter=adapter, page=page, lesson=lesson, catalog=catalog
                )
                if outcome.ok:
                    completed += 1
                    break
                if outcome.status is LessonStatus.ABORTED:
                    abort_cause, reenter = await self._handle_aborted(lesson, outcome)
                    if abort_cause is not None:
                        cause = abort_cause
                        stopped_reason = _STOP_REASON[abort_cause]
                        stop = True
                        break
                    if reenter:
                        continue
                    break
                failed += 1
                limit = self.config.max_consecutive_failures
                if limit > 0 and self.state.consecutive_failures >= limit:
                    self.state.stop_detail = (
                        f'连续 {self.state.consecutive_failures} 节课失败（上限 {limit}），停止整轮运行'
                    )
                    cause = RunStopCause.CONSECUTIVE_FAILURES
                    stopped_reason = StopReason.FATAL_ERROR
                    stop = True
                break
            if stop:
                break
        self._emit(
            self._course_done(
                catalog,
                total=total,
                completed=completed,
                failed=failed,
                duration_s=self._course_elapsed(),
                stopped_reason=stopped_reason,
            )
        )
        self.state.courses_done += 1
        self.state.lesson_index = None
        return cause

    async def _run_lesson(
        self,
        *,
        adapter: CourseAdapter,
        page: Any,
        lesson: Lesson,
        catalog: Catalog,
    ) -> LessonOutcome:
        '''跑一节：发 lesson.start → 调播放函数 → 记结论并发终态事件。

        控制注入（B9）：把「停止 / 暂停 / 是否到时长上限」合成 ``should_stop`` 放进
        :class:`PlaybackConfig` 再交给播放函数，播放层每个 poll 周期查一次，命中即
        返回 ``ABORTED``（不计失败、不发 lesson.failed）。
        '''
        self.state.phase = RunPhase.RUNNING
        self.state.lesson_index = lesson.index
        self._emit(
            LessonStart(
                run_id=self._run_id,
                lesson_index=lesson.index,
                lesson_title=lesson.title,
                course_id=catalog.course_id,
                mode=self.config.mode,
            )
        )
        started_at = self._clock()
        # R-04：同一课时（同课程同 index）暂停重入时复用同一份 carry；换课时/换课程重置。
        carry_key = (self.state.course_index, lesson.index)
        if self._carry is None or self._carry_key != carry_key:
            self._carry = LessonCarry()
            self._carry_key = carry_key
        # R-01：记下本节课开始前的 pause_seq；ABORTED 后若序号变了 = 这次是暂停造成的
        # （哪怕 resume() 已经把 pause_requested 清掉），必须重入同节而不是跳过。
        self._pause_seq_before = self.state.pause_seq
        playback_config = replace(
            self._playback_config,
            should_stop=self._playback_should_stop,
            lesson_carry=self._carry,
            course_title=catalog.course_title,
            quiz_archive_path=(
                self._quiz_archive_path
                or self.config.quiz_archive_path
                or self._playback_config.quiz_archive_path
            ),
            on_human_wait=self._on_human_wait_state,
        )
        try:
            outcome = await self._learner(
                page, adapter, lesson, playback_config, _LearnerSink(self._sink, self._run_id)
            )
        except Exception as err:
            if is_browser_closed(err):
                # 用户关窗 / 浏览器崩溃：不是课时失败，直接结束本轮（issue：真机手动关窗被记 2 次失败）。
                LOGGER.warning('浏览器已关闭（%s），本轮结束：%r', lesson.title, err)
                self.state.stop_requested = True
                self.state.stop_cause = RunStopCause.BROWSER_CLOSED
                self.state.stop_detail = f'浏览器被关闭：{type(err).__name__}'
                outcome = LessonOutcome(
                    status=LessonStatus.ABORTED,
                    reason='浏览器被关闭（用户关窗或崩溃）',
                )
            else:
                # learn_lesson 契约上不抛异常；真抛了也按 FAILED_PLAYER 记账，绝不毁整轮（E6）。
                LOGGER.warning('播放函数抛异常（%s）：%r', lesson.title, err)
                outcome = LessonOutcome(
                    status=LessonStatus.FAILED_PLAYER,
                    reason=f'播放函数抛异常：{type(err).__name__}: {err}',
                )
        # 防御：控制回调若漏发 False，也不能让「人工等待」状态跨课时泄漏
        self._settle_human_wait()
        elapsed = max(self._clock() - started_at, 0.0)
        if outcome.elapsed_s <= 0.0 and elapsed > 0.0:
            outcome = replace(outcome, elapsed_s=elapsed)
        if not outcome.ok and is_browser_closed(outcome.reason):
            # 适配器/内核把 TargetClosedError 包成了失败结果（activate_timeout / playback_error），
            # 这里改判为「浏览器被关闭」，避免记成课时失败。
            LOGGER.warning('浏览器已关闭（%s），本轮结束：%s', lesson.title, outcome.reason)
            self.state.stop_requested = True
            self.state.stop_cause = RunStopCause.BROWSER_CLOSED
            self.state.stop_detail = '浏览器被关闭（用户关窗或崩溃）'
            outcome = replace(outcome, status=LessonStatus.ABORTED, reason='浏览器被关闭（用户关窗或崩溃）')
        if (
            self._provisional_outcome is not None
            and self._provisional_lesson == lesson.index
            and 0 <= self._provisional_outcome < len(self.state.outcomes)
        ):
            # R-05：暂停中断的 outcome 不再 pop 掉；重入后原位替换成最终结论，不丢记录也不重复
            self.state.outcomes[self._provisional_outcome] = outcome
            self._provisional_outcome = None
            self._provisional_lesson = None
        else:
            self._finalize_provisional()
            self.state.outcomes.append(outcome)
        if outcome.ok:
            self.state.lessons_done += 1
            self.state.consecutive_failures = 0
            progress = outcome.platform_progress
            self._emit(
                LessonDone(
                    run_id=self._run_id,
                    lesson_index=lesson.index,
                    lesson_title=lesson.title,
                    platform_progress=100.0 if progress is None else min(100.0, max(0.0, progress)),
                    duration_s=max(outcome.duration_s, 0.0),
                )
            )
        elif outcome.status is LessonStatus.ABORTED:
            # 控制中止：不是失败，不计失败/连续失败，也不发 lesson.failed；
            # 由 _run_course 的 _handle_aborted 决定「暂停后重入」还是「记 aborted 收尾」。
            LOGGER.info('课时被控制中止（ABORTED，不计失败）：%s', lesson.title)
        else:
            self.state.lessons_failed += 1
            self.state.consecutive_failures += 1
            self._emit(
                LessonFailed(
                    run_id=self._run_id,
                    lesson_index=lesson.index,
                    reason=_FAILURE_REASON.get(outcome.status, FailureReason.UNKNOWN),
                    lesson_title=lesson.title,
                    detail=outcome.reason or None,
                    attempts=max(1, outcome.retries + 1),
                )
            )
        return outcome

    # ---- 控制中止 / 检查点 / 限制 --------------------------------------

    def _playback_should_stop(self) -> bool:
        '''课时内控制注入（B9）：停止 / 暂停 / 时长上限任一命中就让播放层优雅中止。

        播放层每 poll 查一次；命中只是「当前课时收尾」，整轮怎么结束由
        :meth:`_handle_aborted` 按标志位决定。
        '''
        if self.state.stop_requested or self.state.pause_requested:
            return True
        return self._limit_reached()

    def _settle_pause(self) -> None:
        '''把「正在暂停」的时长结算进 _paused_total_s（重复调用安全）。'''
        if self._pause_began_mono is not None:
            self._paused_total_s += max(0.0, self._clock() - self._pause_began_mono)
            self._pause_began_mono = None

    def _settle_human_wait(self) -> None:
        '''把「正在等人工」的时长结算进 _human_wait_total_s（重复调用安全）。'''
        if self._human_wait_began_mono is not None:
            self._human_wait_total_s += max(0.0, self._clock() - self._human_wait_began_mono)
            self._human_wait_began_mono = None

    def _on_human_wait_state(self, waiting: bool) -> None:
        '''播放层通知人工等待开始/结束（R-05）：把这段时间从时长上限里剔除。'''
        if waiting:
            if self._human_wait_began_mono is None:
                self._human_wait_began_mono = self._clock()
        else:
            self._settle_human_wait()
        original = self._playback_config.on_human_wait
        if original is not None:
            try:
                original(waiting)
            except Exception as err:  # noqa: BLE001 - 透传回调失败不能影响播放
                LOGGER.warning('透传 on_human_wait 回调失败（忽略）：%r', err)

    def _wait_excluded_s(self) -> float:
        '''本轮被暂停 / 人工等待占掉的秒数（含进行中的等待，R-05）。'''
        now = self._clock()
        total = self._paused_total_s + self._human_wait_total_s
        if self._pause_began_mono is not None:
            total += max(0.0, now - self._pause_began_mono)
        if self._human_wait_began_mono is not None:
            total += max(0.0, now - self._human_wait_began_mono)
        return total

    def _finalize_provisional(self) -> None:
        '''把「暂停中断」挂起的 outcome 定案为 aborted（R-05：不再 pop 丢记录）。'''
        if self._provisional_outcome is not None:
            self._provisional_outcome = None
            self._provisional_lesson = None
            self.state.lessons_aborted += 1

    async def _wait_resume(self) -> RunStopCause | None:
        '''暂停等待（课时内暂停的「收尾等待」语义）。

        R-05：等待期间只累计「暂停时长」——它从时长上限里剔除（只算活跃学习时长）。

        Returns:
            ``None`` = 已 resume，可以继续；否则是等待期间按了停止（USER_STOPPED）。
        '''
        self.state.phase = RunPhase.PAUSED
        if self._pause_began_mono is None:
            # 直接改 state.pause_requested 的调用方（测试）也要能正确计入暂停时长
            self._pause_began_mono = self._clock()
        while self.state.pause_requested and not self.state.stop_requested:
            await self._sleep(PAUSE_POLL_S)
        self._settle_pause()
        if self.state.stop_requested:
            self.state.phase = RunPhase.STOPPING
            self.state.stop_detail = '用户请求停止（暂停等待中立即生效）'
            return RunStopCause.USER_STOPPED
        self.state.phase = RunPhase.RUNNING
        return None

    async def _handle_aborted(
        self, lesson: Lesson, outcome: LessonOutcome
    ) -> tuple[RunStopCause | None, bool]:
        '''消费一次「课时内控制中止」（B9）。

        暂停 → 撤掉这条 ABORTED 记录并等 resume 之后重入同一节（平台进度保留，不算失败、
        不计 aborted）；停止 → 记 aborted 并结束整轮；课时内命中时长上限 → 记 aborted 并
        按 TIME_LIMIT 正常结束。

        Returns:
            ``(整轮结束原因, 是否重入同一节)``；原因为 ``None`` 表示整轮继续。
        '''
        if self.state.stop_requested:
            self._finalize_provisional()
            self.state.lessons_aborted += 1
            if self.state.stop_cause is RunStopCause.BROWSER_CLOSED:
                # 浏览器被关（用户关窗/崩溃）：保留 BROWSER_CLOSED，不要覆盖成 USER_STOPPED。
                self.state.stop_detail = self.state.stop_detail or '浏览器被关闭（用户关窗或崩溃）'
                return RunStopCause.BROWSER_CLOSED, False
            self.state.stop_detail = '用户请求停止（课时内即时生效）'
            return RunStopCause.USER_STOPPED, False
        if self.state.pause_requested or self.state.pause_seq != self._pause_seq_before:
            # R-01：不能只看 pause_requested —— resume() 可能在 ABORTED 产生后、这里读标志前
            # 就把它清掉了（用户快速点「继续」）。pause_seq 变了就说明这次 ABORTED 是暂停造成的，
            # 必须重入同节，不能静默跳过并把整轮报成 COMPLETED。
            # R-05：不再 pop outcome —— 挂起为 provisional，重入后原位替换成最终结论；
            # 若随后在检查点按上限/停止收尾，它就是这条课时留下的 aborted 记录。
            if self.state.outcomes and self.state.outcomes[-1] is outcome:
                self._provisional_outcome = len(self.state.outcomes) - 1
                self._provisional_lesson = lesson.index
            boundary = await self._wait_resume()
            if boundary is not None:
                self._finalize_provisional()
                return boundary, False
            LOGGER.info('暂停结束，重新进入课时（平台进度保留）：%s', lesson.title)
            return None, True
        if self._limit_reached():
            self.state.lessons_aborted += 1
            return RunStopCause.TIME_LIMIT, False
        # 外部注入的 should_stop 命中、但本模块没有对应标志：按控制中止记账后继续下一节
        self.state.lessons_aborted += 1
        LOGGER.info('课时被外部控制回调中止但无控制标志（%s），继续下一节', lesson.title)
        return None, False

    async def _checkpoint(self) -> RunStopCause | None:
        '''课时边界检查点：消费停止/暂停标志 + 判定时长上限。

        课时内的判定在 :meth:`_playback_should_stop`；这里只在两节之间兜底（例如暂停恰好
        打在课时结束时）。

        Returns:
            ``None`` = 继续跑下一节；否则是让整轮停下的原因（USER_STOPPED / TIME_LIMIT）。
        '''
        if self.state.stop_requested:
            self._finalize_provisional()
            self.state.phase = RunPhase.STOPPING
            self.state.stop_detail = '用户请求停止'
            return RunStopCause.USER_STOPPED
        if self.state.pause_requested:
            boundary = await self._wait_resume()
            if boundary is not None:
                self._finalize_provisional()
                return boundary
        if self._limit_reached():
            # R-05：暂停中断挂起的 ABORTED 恰好在这里因上限收尾 → 补记 aborted，记录不丢
            self._finalize_provisional()
            return RunStopCause.TIME_LIMIT
        self.state.phase = RunPhase.RUNNING
        return None

    def _limit_reached(self) -> bool:
        '''时长上限判定（正常结束，不是失败）；命中时把原因写进 stop_detail。'''
        total_limit = self.config.effective_total_limit_s
        if total_limit is not None:
            elapsed = self._elapsed_total()
            if elapsed >= total_limit:
                self.state.stop_detail = (
                    f'达到单次总时长上限 {total_limit / 60.0:g} 分钟（已用 {elapsed:.1f}s），正常结束'
                )
                return True
        course_limit = self.config.effective_course_limit_s
        if course_limit is not None:
            elapsed = self._course_elapsed()
            if elapsed >= course_limit:
                self.state.stop_detail = (
                    f'达到单课时长上限 {course_limit / 60.0:g} 分钟（本课已用 {elapsed:.1f}s），正常结束'
                )
                return True
        return False

    def _elapsed_total(self) -> float:
        # R-05：只算活跃学习时长（暂停 + 人工等待都剔除，含进行中的等待）
        return max(self._clock() - self._started_mono - self._wait_excluded_s(), 0.0)

    def _course_elapsed(self) -> float:
        if self._course_started_mono is None:
            return 0.0
        excluded = self._wait_excluded_s() - (
            self._paused_at_course_start + self._human_wait_at_course_start
        )
        return max(self._clock() - self._course_started_mono - max(0.0, excluded), 0.0)

    # ---- 内部工具 -------------------------------------------------------

    def _detect_adapter(self, url: str) -> CourseAdapter | None:
        if self._registry is None:
            return None
        try:
            return self._registry.detect(url)
        except Exception as err:
            LOGGER.warning('课型识别失败（%s）：%r', url, err)
            return None

    def _find_start_position(self, ordered: tuple[Lesson, ...], raw: str) -> int | None:
        '''起点文本 → 全量顺序里的位置：纯数字比 index，其余比 sort_no。'''
        text = raw.strip()
        if not text:
            return None
        if text.isdigit():
            wanted = int(text)
            for position, lesson in enumerate(ordered):
                if lesson.index == wanted:
                    return position
            return None
        for position, lesson in enumerate(ordered):
            if lesson.sort_no == text:
                return position
        return None

    def _should_run(self, lesson: Lesson) -> bool:
        '''学习模式只跑待学；复习模式全跑（B5/B6）。'''
        if self.config.mode is RunMode.REVIEW:
            return True
        return not _is_lesson_done(lesson)

    def _explain_empty_plan(self, catalog: Catalog | None) -> str:
        if catalog is None:
            return '没有可跑的课时'
        start = self.config.start_position
        if start is not None and self.resolve_start_position(catalog) is None:
            last = max(len(catalog.lessons) - 1, 0)
            return f'起点 {start} 在目录里找不到（可用序号 0~{last}，或平台 sort_no）'
        if self.config.mode is RunMode.LEARN:
            return f'学习模式下没有待学课时：目录共 {len(catalog.lessons)} 节，已全部完成'
        return f'目录为空（共 {len(catalog.lessons)} 节）'

    def _course_done(
        self,
        catalog: Catalog,
        *,
        total: int,
        completed: int,
        failed: int,
        duration_s: float,
        stopped_reason: StopReason,
    ) -> CourseDone:
        return CourseDone(
            run_id=self._run_id,
            course_id=catalog.course_id or '',
            total=total,
            completed=completed,
            failed=failed,
            course_title=catalog.course_title,
            duration_s=max(duration_s, 0.0),
            stopped_reason=stopped_reason,
        )

    def _begin_run(self) -> None:
        self.state.reset()
        self.state.phase = RunPhase.RUNNING
        self.state.started_at = datetime.now(UTC)
        # run_id 在构造时生成、整轮不变：CLI 会在 start() 之前先 load_catalog，
        # 那时发出去的 catalog.detected 与后面的 lesson/course/run 事件必须同 id。
        self._started_mono = self._clock()
        self._course_started_mono = None
        self._paused_total_s = 0.0
        self._pause_began_mono = None
        self._human_wait_total_s = 0.0
        self._human_wait_began_mono = None
        self._paused_at_course_start = 0.0
        self._human_wait_at_course_start = 0.0
        self._carry = None
        self._carry_key = None
        self._provisional_outcome = None
        self._provisional_lesson = None
        self._pause_seq_before = 0

    def _finish_run(self, cause: RunStopCause) -> None:
        '''收尾：落状态 + 发 run.finished（异常路径也走这里）。'''
        # R-05：结束（含异常/中途停止）时把进行中的暂停、人工等待结算掉；挂起的 aborted 定案
        self._settle_pause()
        self._settle_human_wait()
        self._finalize_provisional()
        self.state.stop_cause = cause
        self.state.stop_reason = _STOP_REASON[cause]
        self.state.finished_at = datetime.now(UTC)
        self.state.lesson_index = None
        self.state.phase = (
            RunPhase.FINISHED
            if cause
            in (
                RunStopCause.COMPLETED,
                RunStopCause.TIME_LIMIT,
                RunStopCause.USER_STOPPED,
                RunStopCause.NO_COURSES,
                RunStopCause.EMPTY_PLAN,
            )
            else RunPhase.FAILED
        )
        self._emit(
            RunFinished(
                run_id=self._run_id,
                mode=self.config.mode,
                lessons_done=self.state.lessons_done,
                lessons_failed=self.state.lessons_failed,
                courses_done=self.state.courses_done,
                duration_s=self._elapsed_total(),
                stopped_reason=self.state.stop_reason,
            )
        )

    def _emit(self, event: EventUnion) -> None:
        if self._sink is not None:
            self._sink.emit(event)


def _is_lesson_done(lesson: Lesson) -> bool:
    '''平台口径的「已完成」：完成标记 或 进度 >= 100（读不到进度就不算完成）。'''
    if lesson.is_complete:
        return True
    return lesson.platform_progress is not None and lesson.platform_progress >= 100.0
