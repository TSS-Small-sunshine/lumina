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
* 用户 ``stop()`` → ``RunStopCause.USER_STOPPED``；``skip()`` → 跳过下一节，不算失败。

## 控制方法为什么只在课时边界生效（B9 的降级说明）

``pause()`` / ``resume()`` / ``stop()`` / ``skip()`` 都是同步方法，只置标志位，由
:meth:`Runner._checkpoint` 在**课时边界**消费。做不到「课时内立即生效」的原因：
:func:`core.playback.lesson_runner.learn_lesson` 的签名是
``(page, adapter, lesson, config, sink)``，**没有 should_stop 回调注入点**，播放循环
内部也不查外部标志；给 ``PlaybackConfig`` 注入 ``sleep`` 再抛控制异常，只会把这一节
打成 ``FAILED_PLAYER``、污染失败统计，所以不采用。

已知限制：按下停止 / 暂停后，**当前课时会播完**（或按 M1 自己的判定结束）才生效，
最长延迟 = 当前课时剩余时长；``skip()`` 跳过的是下一个边界上的那一节。UI/CLI 若要
「课时内立即停」，需要 M1 给 ``learn_lesson`` 加一个 ``should_stop: Callable[[], bool]``
注入点（本模块的 ``_checkpoint`` 已经收口，届时把回调接进来即可）。

## 事件与计数口径

* 每节：``lesson.start`` → ``lesson.done`` / ``lesson.failed``，由本模块统一发；
  ``learn_lesson`` 自己发的那三条会被 :class:`_LearnerSink` 过滤掉，保证 JSONL 里
  每节只有一对起止事件（lesson.retry / overlay.detected / human.required 原样转发）；
* 每门课：``course.done``（有失败也发，E6）；
* 整轮：``run.finished``（``run_id`` 必填；未分类异常也发，然后向上抛）。

计数口径：:class:`core.events.CourseDone` / ``RunFinished`` **没有 skipped 字段**
（事件契约冻结，本任务不改），所以 ``total`` 是计划节数，``completed`` / ``failed`` 是
已跑完的结论，未跑部分由 ``total - completed - failed`` 体现；精确的跳过数在
``RunState.lessons_skipped``，CLI 汇总表会单独打出来。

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

    控制标志位由 :meth:`Runner.pause` / ``stop`` / ``skip`` 置位，由
    :meth:`Runner._checkpoint` 在课时边界消费并清位——B9「按钮生效」的实现方式
    （受 M1 接口限制只能到课时边界，见模块 docstring）。
    '''

    phase: RunPhase = RunPhase.IDLE
    course_index: int = 0
    lesson_index: int | None = None
    lessons_done: int = 0
    lessons_failed: int = 0
    lessons_skipped: int = 0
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
        self.lessons_planned = 0
        self.courses_done = 0
        self.consecutive_failures = 0
        self.started_at = None
        self.finished_at = None
        self.stop_reason = None
        self.stop_cause = None
        self.stop_detail = ''
        self.pause_requested = False
        self.stop_requested = False
        self.skip_requested = False
        self.outcomes.clear()


class _LearnerSink:
    '''转给 learn_lesson 的事件出口：丢掉它自己发的课时级终态事件（改由 Runner 发）。

    learn_lesson 会发 ``lesson.start`` / ``lesson.done`` / ``lesson.failed``；Runner
    也要发同样三条（这样才能带上 course_id / mode，并让假 learner 的用例也有一致的事件
    序列）。两边都发会在 JSONL 里出现重复，所以这里过滤掉播放层那三条，其余
    （lesson.retry / overlay.detected / human.required）原样转发，并补上 run_id。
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
        '_clock',
        '_course_started_mono',
        '_learner',
        '_open_course',
        '_page',
        '_playback_config',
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
    ) -> None:
        '''``sink`` 为空时事件被丢弃（单测/体检用）；``page``/``adapter`` 可留空，由
        ``start(page=..., adapter=...)`` 或 registry 现算。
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
        '''请求暂停（同步、立即返回）；空闲/结束态调用忽略，不报错。'''
        if not self.state.is_active:
            return
        self.state.pause_requested = True
        if self.state.phase is RunPhase.RUNNING:
            self.state.phase = RunPhase.PAUSED

    def resume(self) -> None:
        '''请求从暂停恢复（同步、立即返回）。'''
        self.state.pause_requested = False
        if self.state.phase is RunPhase.PAUSED:
            self.state.phase = RunPhase.RUNNING

    def stop(self) -> None:
        '''请求停止整轮（同步、立即返回；课时边界生效）。'''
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
        self._emit(
            CatalogDetected(
                run_id=self._run_id,
                platform_id=catalog.platform_id,
                lesson_count=len(catalog.lessons),
                course_id=catalog.course_id,
                course_title=catalog.course_title,
                url=None,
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
                self.state.stop_detail = f'课型未识别，无法跑这门课：{course_url}'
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
        LOGGER.info('开始课程 %s：计划 %d 节', catalog.course_title or catalog.course_id, total)
        cause = RunStopCause.COMPLETED
        stopped_reason = StopReason.COMPLETED
        for lesson in plan:
            boundary = await self._checkpoint()
            if boundary is not None:
                cause = boundary
                stopped_reason = _STOP_REASON[boundary]
                break
            if self.state.skip_requested:
                self.state.skip_requested = False
                self.state.lessons_skipped += 1
                LOGGER.info('跳过课时（用户请求，课时边界生效）：%s', lesson.title)
                continue
            outcome = await self._run_lesson(
                adapter=adapter, page=page, lesson=lesson, catalog=catalog
            )
            if outcome.ok:
                completed += 1
                continue
            failed += 1
            limit = self.config.max_consecutive_failures
            if limit > 0 and self.state.consecutive_failures >= limit:
                self.state.stop_detail = (
                    f'连续 {self.state.consecutive_failures} 节课失败（上限 {limit}），停止整轮运行'
                )
                cause = RunStopCause.CONSECUTIVE_FAILURES
                stopped_reason = StopReason.FATAL_ERROR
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
        '''跑一节：发 lesson.start → 调播放函数 → 记结论并发终态事件。'''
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
        try:
            outcome = await self._learner(
                page, adapter, lesson, self._playback_config, _LearnerSink(self._sink, self._run_id)
            )
        except Exception as err:
            # learn_lesson 契约上不抛异常；真抛了也按 FAILED_PLAYER 记账，绝不毁整轮（E6）。
            LOGGER.warning('播放函数抛异常（%s）：%r', lesson.title, err)
            outcome = LessonOutcome(
                status=LessonStatus.FAILED_PLAYER,
                reason=f'播放函数抛异常：{type(err).__name__}: {err}',
            )
        elapsed = max(self._clock() - started_at, 0.0)
        if outcome.elapsed_s <= 0.0 and elapsed > 0.0:
            outcome = replace(outcome, elapsed_s=elapsed)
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

    # ---- 检查点 / 限制 --------------------------------------------------

    async def _checkpoint(self) -> RunStopCause | None:
        '''课时边界检查点：消费停止/暂停标志 + 判定时长上限。

        Returns:
            ``None`` = 继续跑下一节；否则是让整轮停下的原因（STOPPING / TIME_LIMIT）。
        '''
        while True:
            if self.state.stop_requested:
                self.state.phase = RunPhase.STOPPING
                self.state.stop_detail = '用户请求停止（课时边界生效）'
                return RunStopCause.USER_STOPPED
            if self.state.pause_requested:
                self.state.phase = RunPhase.PAUSED
                await self._sleep(PAUSE_POLL_S)
                continue
            break
        if self._limit_reached():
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
        return max(self._clock() - self._started_mono, 0.0)

    def _course_elapsed(self) -> float:
        if self._course_started_mono is None:
            return 0.0
        return max(self._clock() - self._course_started_mono, 0.0)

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

    def _finish_run(self, cause: RunStopCause) -> None:
        '''收尾：落状态 + 发 run.finished（异常路径也走这里）。'''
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
