'''core/runner.py 的单测（假适配器 + 假 learner + 虚拟时钟，不启浏览器、不真 sleep）。

覆盖任务要求的六条：

1. 学习模式跳过已完成；复习模式全量；start_from 生效；
2. 失败隔离：1 节失败后继续；连续 2 节失败 → 停止（原因写明）；
3. pause / stop 在**课时内**即时生效（should_stop 注入）：stop 后当前课时按 ABORTED 收尾、
   不再调用下一节；pause 收尾当前课时后等待 resume，再重入同一节（T15/B9）；
4. 时长上限：limit_total_minutes=0.01 用虚拟时钟 → 正常停止（不是失败）；
5. 事件序列包含 lesson.start / done / failed 与 course.done；
6. 全部用例 < 2s（注入 clock / sleep，绝不真等）。

另补：事件去重（learn_lesson 自己发的三条不会重复落盘）、异常兜底、空计划、
配置校验、idle 态控制被忽略、RunFinished 计数与耗时。
'''

from __future__ import annotations

from collections.abc import Awaitable, Callable

import pytest

from core.events import (
    FailureReason,
    LessonDone,
    LessonFailed,
    LessonProgress,
    LessonStart,
    MemorySink,
    RunFinished,
    RunMode,
    StopReason,
    parse_event,
)
from core.platform.base import Catalog, Lesson, PlatformProgress, ProgressSource
from core.playback.lesson_runner import (
    JS_PAUSE_VIDEO,
    LessonOutcome,
    LessonStatus,
    PlaybackConfig,
    learn_lesson,
)
from core.playback.video_control import (
    JS_APPLY_SETTINGS,
    JS_PLAY,
    JS_READ_STATE,
    JS_SEEK,
)
from core.runner import (
    RunConfig,
    Runner,
    RunPhase,
    RunStopCause,
)

COURSE_URL = 'https://studywisdomh5.zhihuishu.com/study/index?recruitAndCourseId=4e5a'


class FakeClock:
    '''虚拟单调时钟：测试里推进它，时长上限就能立刻命中（不真 sleep）。'''

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeAdapter:
    '''假课型适配器：runner 只用到 catalog（activate/progress 归 M1，不在这里测）。'''

    id = 'wisdom'
    display_name = '假智慧共享课（新版目录）'

    def __init__(self, lessons: tuple[Lesson, ...]) -> None:
        self.lessons = lessons
        self.catalog_calls = 0

    async def catalog(self, page: object) -> Catalog:
        self.catalog_calls += 1
        return Catalog(
            platform_id=self.id,
            lessons=self.lessons,
            course_title='人工智能通识基础（大模型篇）',
            course_id='4e5a',
        )


def _lessons(
    count: int = 4,
    *,
    completed: tuple[int, ...] = (),
    progress: dict[int, float] | None = None,
) -> tuple[Lesson, ...]:
    '''假目录：sort_no = 1.1 / 1.2 / ...，index 0 起。'''
    progress = progress or {}
    return tuple(
        Lesson(
            index=index,
            title=f'第 {index + 1} 讲 假课时',
            level=3,
            sort_no=f'1.{index + 1}',
            duration_s=600.0,
            is_complete=index in completed,
            platform_progress=progress.get(index),
            lesson_id=f'part{index}',
        )
        for index in range(count)
    )


def _completed() -> LessonOutcome:
    return LessonOutcome(
        status=LessonStatus.COMPLETED,
        reason='平台进度 100.0%，已确认完成',
        platform_progress=100.0,
        elapsed_s=0.0,
        retries=0,
        duration_s=600.0,
    )


def _failed(status: LessonStatus) -> LessonOutcome:
    return LessonOutcome(
        status=status,
        reason='假失败原因',
        platform_progress=68.0,
        elapsed_s=0.0,
        retries=1,
        duration_s=600.0,
    )


class FakeLearner:
    '''假 learn_lesson：按剧本返回结论；会像真实现一样自己发 lesson.* 事件。'''

    def __init__(
        self,
        statuses: dict[int, LessonStatus] | None = None,
        *,
        clock: FakeClock | None = None,
        advance_s: float = 0.0,
        raise_on: set[int] | None = None,
        on_call: Callable[[int], None] | None = None,
    ) -> None:
        self.statuses = statuses or {}
        self.clock = clock
        self.advance_s = advance_s
        self.raise_on = raise_on or set()
        self.on_call = on_call
        self.calls: list[int] = []

    async def __call__(
        self,
        page: object,
        adapter: object,
        lesson: Lesson,
        config: PlaybackConfig,
        sink: object,
    ) -> LessonOutcome:
        self.calls.append(lesson.index)
        if self.on_call is not None:
            self.on_call(lesson.index)
        if self.clock is not None and self.advance_s:
            self.clock.advance(self.advance_s)
        if lesson.index in self.raise_on:
            raise RuntimeError('假播放器炸了')
        status = self.statuses.get(lesson.index, LessonStatus.COMPLETED)
        # 真 learn_lesson 会自己发这三条；Runner 必须过滤它们，避免 JSONL 重复。
        sink.emit(LessonStart(lesson_index=lesson.index, lesson_title=lesson.title))
        if status is LessonStatus.COMPLETED:
            sink.emit(
                LessonDone(
                    lesson_index=lesson.index,
                    lesson_title=lesson.title,
                    platform_progress=100.0,
                    duration_s=600.0,
                )
            )
            return _completed()
        sink.emit(
            LessonFailed(
                lesson_index=lesson.index,
                lesson_title=lesson.title,
                reason=FailureReason.PROGRESS_REGRESSED,
                detail='假失败',
                attempts=2,
            )
        )
        return _failed(status)


class ControlAwareLearner:
    '''假 learn_lesson（控制感知版）：每个 poll 查 config.should_stop，命中返回 ABORTED。

    与真 learn_lesson 对齐的三点：① 每个 poll 先回调 on_poll 再查 should_stop；
    ② 命中返回 ``LessonStatus.ABORTED`` 且不发 lesson.failed；③ 每个 poll 推进虚拟时钟
    （模拟播放耗时），这样「课时内命中时长上限」不用真等。
    '''

    def __init__(
        self,
        *,
        clock: FakeClock | None = None,
        polls_per_call: int = 6,
        advance_s: float = 0.05,
        on_poll: Callable[[int, int], None] | None = None,
    ) -> None:
        self.clock = clock
        self.polls_per_call = polls_per_call
        self.advance_s = advance_s
        #: 测试钩子：每个 poll 回调 (lesson.index, poll)，用来在课时内按按钮
        self.on_poll = on_poll
        #: 每次调用实际跑过的 poll 数（验证「课时内就退出」）
        self.poll_counts: list[int] = []
        self.calls: list[int] = []

    async def __call__(
        self,
        page: object,
        adapter: object,
        lesson: Lesson,
        config: PlaybackConfig,
        sink: object,
    ) -> LessonOutcome:
        self.calls.append(lesson.index)
        polls = 0
        sink.emit(LessonStart(lesson_index=lesson.index, lesson_title=lesson.title))
        for poll in range(self.polls_per_call):
            polls += 1
            if self.on_poll is not None:
                self.on_poll(lesson.index, poll)
            if config.should_stop is not None and config.should_stop():
                self.poll_counts.append(polls)
                return LessonOutcome(
                    status=LessonStatus.ABORTED,
                    reason='控制中止（假 learner）',
                    platform_progress=40.0,
                )
            if self.clock is not None:
                self.clock.advance(self.advance_s)
        self.poll_counts.append(polls)
        sink.emit(
            LessonDone(
                lesson_index=lesson.index,
                lesson_title=lesson.title,
                platform_progress=100.0,
                duration_s=600.0,
            )
        )
        return _completed()


# ---- 集成测试用迷你假页（真 learn_lesson + 真 Runner 的接线验证，不启浏览器）----


class _MiniVideo:
    '''迷你 ``<video>``：按虚拟时钟前进，支持 play / pause / seek。'''

    def __init__(self, duration: float = 60.0) -> None:
        self.duration = duration
        self.current_time = 0.0
        self.paused = True
        self.ended = False
        self.play_calls = 0
        self.pause_calls = 0

    def tick(self, elapsed: float) -> None:
        if self.paused or self.ended:
            return
        self.current_time = min(self.duration, self.current_time + elapsed)
        if self.current_time >= self.duration:
            self.ended = True
            self.paused = True

    def snapshot(self) -> dict[str, object]:
        return {
            'currentTime': self.current_time,
            'duration': self.duration,
            'paused': self.paused,
            'ended': self.ended,
            'muted': False,
            'playbackRate': 1.0,
            'readyState': 4,
        }


class _MiniPage:
    '''只实现 video_control / lesson_runner 需要的 ``evaluate``（按 JS 常量分发）。'''

    def __init__(self, video: _MiniVideo) -> None:
        self.video = video

    async def evaluate(self, expression: str, arg: object = None) -> object:
        if expression is JS_READ_STATE:
            return self.video.snapshot()
        if expression is JS_APPLY_SETTINGS:
            return True
        if expression is JS_PLAY:
            self.video.play_calls += 1
            self.video.paused = False
            return True
        if expression is JS_SEEK:
            self.video.current_time = max(0.0, float(arg[0]))  # type: ignore[index]
            self.video.ended = False
            return True
        if expression is JS_PAUSE_VIDEO:
            self.video.pause_calls += 1
            self.video.paused = True
            return True
        raise AssertionError(f'假 page 收到未知脚本：{expression[:40]}')


class _MiniAdapter:
    '''目录 + 播放都要的最小适配器（真 learn_lesson 走它，进度由可注入函数给）。'''

    id = 'mini'
    display_name = '迷你适配器'

    def __init__(
        self,
        lessons: tuple[Lesson, ...] = (),
        progress_fn: Callable[[], float] | None = None,
    ) -> None:
        self.lessons = lessons
        self.progress_fn = progress_fn
        self.activate_calls = 0
        self.progress_calls = 0

    async def catalog(self, page: object) -> Catalog:
        return Catalog(
            platform_id=self.id,
            lessons=self.lessons,
            course_title='迷你课程',
            course_id='mini',
        )

    async def activate(self, page: object, lesson: Lesson) -> None:
        self.activate_calls += 1

    async def is_active(self, page: object, lesson: Lesson) -> bool:
        return True

    async def progress(self, page: object, lesson: Lesson | None = None) -> PlatformProgress:
        self.progress_calls += 1
        if self.progress_fn is None:
            percent = min(99.0, self.progress_calls * 10.0)
        else:
            percent = self.progress_fn()
        return PlatformProgress(lesson_percent=percent, source=ProgressSource.DOM)

    async def overlays(self, page: object) -> tuple[object, ...]:
        return ()


def _mini_playback(clock: FakeClock, video: _MiniVideo) -> PlaybackConfig:
    '''给真 learn_lesson 的虚拟时钟配置：所有等待瞬时完成、播放按 sleep 前进。'''

    async def fake_sleep(delay: float) -> None:
        clock.advance(delay)
        video.tick(delay)

    return PlaybackConfig(
        poll_s=0.05,
        stall_s=10.0,
        confirm_s=0.05,
        activation_timeout_s=0.2,
        video_ready_timeout_s=0.1,
        clock=clock,
        sleep=fake_sleep,
    )


def _runner(
    lessons: tuple[Lesson, ...],
    *,
    config: RunConfig | None = None,
    sink: MemorySink | None = None,
    clock: FakeClock | None = None,
    learner: FakeLearner | None = None,
    sleep: Callable[[float], Awaitable[None]] | None = None,
) -> Runner:
    '''组装一个不启浏览器的 Runner（page 给空对象，适配器只回目录）。'''
    return Runner(
        config or RunConfig(courses=(COURSE_URL,)),
        sink=sink,
        page=object(),
        adapter=FakeAdapter(lessons),
        learner=learner or FakeLearner(),
        clock=clock or FakeClock(),
        sleep=sleep,
    )


def _kinds(sink: MemorySink) -> tuple[str, ...]:
    return sink.kinds()


# ---------------------------------------------------------------------------
# 1. 课时筛选 / 复习模式 / 起点 / 数量上限
# ---------------------------------------------------------------------------


async def test_learn_mode_skips_completed_by_flag() -> None:
    '''学习模式：is_complete 的课时不跑（B5 已完成不重跑）。'''
    lessons = _lessons(4, completed=(1,))
    learner = FakeLearner()
    state = await _runner(lessons, learner=learner).start()
    assert learner.calls == [0, 2, 3]
    assert state.lessons_done == 3
    assert state.lessons_failed == 0
    assert state.stop_cause is RunStopCause.COMPLETED
    assert state.phase is RunPhase.FINISHED


async def test_learn_mode_skips_progress_100() -> None:
    '''学习模式：进度读到 100% 但 is_complete 没置位也算已完成，跳过。'''
    lessons = _lessons(3, progress={2: 100.0})
    learner = FakeLearner()
    state = await _runner(lessons, learner=learner).start()
    assert learner.calls == [0, 1]
    assert state.lessons_done == 2


async def test_review_mode_runs_all_lessons() -> None:
    '''复习模式：已完成课时也重跑（B6）。'''
    lessons = _lessons(4, completed=(1, 2))
    learner = FakeLearner()
    config = RunConfig(courses=(COURSE_URL,), mode=RunMode.REVIEW)
    state = await _runner(lessons, config=config, learner=learner).start()
    assert learner.calls == [0, 1, 2, 3]
    assert state.lessons_done == 4


async def test_start_from_sort_no() -> None:
    '''--start-from 1.2：从 sort_no 1.2（index 1）开始，含它本身。'''
    learner = FakeLearner()
    config = RunConfig(courses=(COURSE_URL,), start_from='1.2')
    state = await _runner(_lessons(4), config=config, learner=learner).start()
    assert learner.calls == [1, 2, 3]
    assert state.lessons_done == 3


async def test_start_from_flat_index() -> None:
    '''--start-from 2：纯数字按目录内扁平序号（0 起）。'''
    learner = FakeLearner()
    config = RunConfig(courses=(COURSE_URL,), start_from='2')
    await _runner(_lessons(4), config=config, learner=learner).start()
    assert learner.calls == [2, 3]


async def test_start_from_points_at_completed_lesson_starts_at_next_pending() -> None:
    '''起点指到已完成课时：从它之后的第一个待学课时开始（不会把整轮变空）。'''
    lessons = _lessons(4, completed=(1,))
    learner = FakeLearner()
    config = RunConfig(courses=(COURSE_URL,), start_from='1.2')
    state = await _runner(lessons, config=config, learner=learner).start()
    assert learner.calls == [2, 3]
    assert state.lessons_done == 2


async def test_max_lessons_caps_plan() -> None:
    '''--max-lessons 2：只跑计划里的前 2 节。'''
    learner = FakeLearner()
    config = RunConfig(courses=(COURSE_URL,), max_lessons=2)
    state = await _runner(_lessons(5), config=config, learner=learner).start()
    assert learner.calls == [0, 1]
    assert state.lessons_planned == 2


async def test_build_plan_is_pure_and_review_includes_completed() -> None:
    '''build_plan 是纯函数：同一目录可反复算，复习模式含已完成。'''
    lessons = _lessons(3, completed=(0,))
    catalog = await FakeAdapter(lessons).catalog(object())
    runner = _runner(lessons)
    assert [lesson.index for lesson in runner.build_plan(catalog)] == [1, 2]
    review = _runner(lessons, config=RunConfig(courses=(COURSE_URL,), mode=RunMode.REVIEW))
    assert [lesson.index for lesson in review.build_plan(catalog)] == [0, 1, 2]
    assert runner.resolve_start_position(catalog) == 0


# ---------------------------------------------------------------------------
# 2. 失败隔离 / 连续失败
# ---------------------------------------------------------------------------


async def test_failure_isolation_continues_next_lesson() -> None:
    '''单节失败只发 lesson.failed，继续下一节（E6 失败隔离）。'''
    sink = MemorySink()
    learner = FakeLearner({1: LessonStatus.FAILED_PROGRESS})
    state = await _runner(_lessons(4), sink=sink, learner=learner).start()
    assert learner.calls == [0, 1, 2, 3]
    assert state.lessons_done == 3
    assert state.lessons_failed == 1
    assert state.stop_cause is RunStopCause.COMPLETED
    failed = [event for event in sink.events if event.kind == 'lesson.failed']
    assert len(failed) == 1
    assert failed[0].reason is FailureReason.PROGRESS_REGRESSED
    assert failed[0].lesson_index == 1


async def test_two_failed_lessons_in_a_row_stop_the_run() -> None:
    '''默认连续失败上限 2：第 2 节失败后停止，不再调用第 3 节。'''
    sink = MemorySink()
    statuses = {0: LessonStatus.FAILED_STALL, 1: LessonStatus.FAILED_PROGRESS}
    learner = FakeLearner(statuses)
    state = await _runner(_lessons(4), sink=sink, learner=learner).start()
    assert learner.calls == [0, 1]
    assert state.lessons_failed == 2
    assert state.stop_cause is RunStopCause.CONSECUTIVE_FAILURES
    assert state.stop_reason is StopReason.FATAL_ERROR
    assert state.phase is RunPhase.FAILED
    assert '连续 2 节' in state.stop_detail
    assert _kinds(sink)[-1] == 'run.finished'
    finished = sink.events[-1]
    assert isinstance(finished, RunFinished)
    assert finished.stopped_reason is StopReason.FATAL_ERROR
    course = [event for event in sink.events if event.kind == 'course.done'][0]
    assert course.stopped_reason is StopReason.FATAL_ERROR
    assert course.failed == 2


async def test_success_resets_consecutive_failure_counter() -> None:
    '''失败的连续计数被成功清零：失败-成功-失败 不会触发停止（上限 2）。'''
    statuses = {0: LessonStatus.FAILED_STALL, 2: LessonStatus.FAILED_PROGRESS}
    learner = FakeLearner(statuses)
    state = await _runner(_lessons(4), learner=learner).start()
    assert learner.calls == [0, 1, 2, 3]
    assert state.lessons_failed == 2
    assert state.stop_cause is RunStopCause.COMPLETED


async def test_learner_exception_is_isolated_as_failed_player() -> None:
    '''播放函数抛异常 → 记成 FAILED_PLAYER，不毁整轮（兜底契约）。'''
    sink = MemorySink()
    learner = FakeLearner(raise_on={1})
    state = await _runner(_lessons(3), sink=sink, learner=learner).start()
    assert learner.calls == [0, 1, 2]
    assert state.lessons_failed == 1
    assert state.lessons_done == 2
    failed = [event for event in sink.events if event.kind == 'lesson.failed'][0]
    assert failed.reason is FailureReason.PLAYBACK_ERROR
    assert '假播放器炸了' in failed.detail


@pytest.mark.parametrize(
    ('status', 'expected'),
    [
        (LessonStatus.FAILED_STALL, FailureReason.STALLED),
        (LessonStatus.FAILED_PROGRESS, FailureReason.PROGRESS_REGRESSED),
        (LessonStatus.INTERRUPTED_OVERLAY, FailureReason.HUMAN_TIMEOUT),
        (LessonStatus.FAILED_ACTIVATION, FailureReason.ACTIVATE_TIMEOUT),
        (LessonStatus.FAILED_PLAYER, FailureReason.PLAYBACK_ERROR),
    ],
)
async def test_lesson_status_maps_to_failure_reason(
    status: LessonStatus, expected: FailureReason
) -> None:
    '''LessonStatus → lesson.failed.reason（复用 core.events 已有词汇）。'''
    sink = MemorySink()
    learner = FakeLearner({0: status})
    await _runner(_lessons(1), sink=sink, learner=learner).start()
    failed = [event for event in sink.events if event.kind == 'lesson.failed'][0]
    assert failed.reason is expected


# ---------------------------------------------------------------------------
# 3. 控制方法（课时边界生效）
# ---------------------------------------------------------------------------


async def test_stop_takes_effect_at_lesson_boundary() -> None:
    '''stop() 后不再调用下一节；课程/整轮事件正常收尾（B9 降级版）。'''
    sink = MemorySink()
    lessons = _lessons(4)
    clock = FakeClock()
    learner = FakeLearner(clock=clock)
    holder: dict[str, Runner] = {}

    def stop_on_first(index: int) -> None:
        if index == 0:
            holder['runner'].stop()

    learner.on_call = stop_on_first
    runner = _runner(lessons, sink=sink, clock=clock, learner=learner)
    holder['runner'] = runner
    state = await runner.start()
    assert learner.calls == [0]  # 第 2 节没有被调用
    assert state.stop_cause is RunStopCause.USER_STOPPED
    assert state.stop_reason is StopReason.USER_STOPPED
    assert state.phase is RunPhase.FINISHED
    assert _kinds(sink)[-1] == 'run.finished'
    course = [event for event in sink.events if event.kind == 'course.done'][0]
    assert course.stopped_reason is StopReason.USER_STOPPED
    assert course.completed == 1


async def test_pause_waits_then_resumes_at_lesson_boundary() -> None:
    '''pause() 在课时边界进入等待，resume() 后继续下一节（注入 sleep，不真等）。'''
    lessons = _lessons(3)
    clock = FakeClock()
    learner = FakeLearner(clock=clock)
    slept: list[float] = []
    holder: dict[str, Runner] = {}

    async def fake_sleep(delay: float) -> None:
        slept.append(delay)
        holder['runner'].resume()

    def pause_on_first(index: int) -> None:
        if index == 0:
            holder['runner'].pause()

    learner.on_call = pause_on_first
    runner = _runner(lessons, clock=clock, learner=learner, sleep=fake_sleep)
    holder['runner'] = runner
    state = await runner.start()
    assert slept  # 至少进过一次暂停等待
    assert learner.calls == [0, 1, 2]
    assert state.pause_requested is False
    assert state.phase is RunPhase.FINISHED


async def test_skip_skips_next_lesson_only() -> None:
    '''skip() 在课时边界跳过下一节：既不算失败，也不重跑。'''
    sink = MemorySink()
    lessons = _lessons(4)
    clock = FakeClock()
    learner = FakeLearner(clock=clock)
    holder: dict[str, Runner] = {}

    def skip_after_first(index: int) -> None:
        if index == 0:
            holder['runner'].skip()

    learner.on_call = skip_after_first
    runner = _runner(lessons, sink=sink, clock=clock, learner=learner)
    holder['runner'] = runner
    state = await runner.start()
    assert learner.calls == [0, 2, 3]  # 第 2 节（index 1）被跳过
    assert state.lessons_skipped == 1
    assert state.lessons_failed == 0
    assert state.lessons_done == 3
    starts = [event for event in sink.events if event.kind == 'lesson.start']
    assert [event.lesson_index for event in starts] == [0, 2, 3]
    # 跳过不发 lesson.failed（偏离 T4 骨架的说明见 core/runner.py 模块 docstring）：
    # 假失败会污染真实失败计数，跳过只记 RunState.lessons_skipped。
    assert [event for event in sink.events if event.kind == 'lesson.failed'] == []


def test_idle_controls_are_ignored() -> None:
    '''空闲/结束态调用 pause/resume/stop/skip 不应报错、也不该置标志位。'''
    runner = _runner(_lessons(2))
    runner.pause()
    runner.resume()
    runner.stop()
    runner.skip()
    assert runner.state.phase is RunPhase.IDLE
    assert runner.state.stop_requested is False
    assert runner.state.skip_requested is False


# ---------------------------------------------------------------------------
# 4. 时长上限（正常停止，不是失败）
# ---------------------------------------------------------------------------


async def test_total_time_limit_stops_normally() -> None:
    '''limit_total_minutes=0.01（0.6s）+ 虚拟时钟：到点正常停，不是失败。'''
    clock = FakeClock()
    learner = FakeLearner(clock=clock, advance_s=0.5)
    config = RunConfig(courses=(COURSE_URL,), limit_total_minutes=0.01)
    state = await _runner(_lessons(4), config=config, clock=clock, learner=learner).start()
    assert learner.calls == [0, 1]
    assert state.lessons_done == 2
    assert state.lessons_failed == 0
    assert state.stop_cause is RunStopCause.TIME_LIMIT
    assert state.stop_reason is StopReason.TIME_LIMIT
    assert state.phase is RunPhase.FINISHED
    assert '总时长上限' in state.stop_detail


async def test_course_time_limit_stops_normally() -> None:
    '''limit_course_minutes=0.01：单课累计到点也正常停，原因写明单课上限。'''
    clock = FakeClock()
    learner = FakeLearner(clock=clock, advance_s=0.5)
    config = RunConfig(courses=(COURSE_URL,), limit_course_minutes=0.01)
    state = await _runner(_lessons(4), config=config, clock=clock, learner=learner).start()
    assert learner.calls == [0, 1]
    assert state.stop_cause is RunStopCause.TIME_LIMIT
    assert state.phase is RunPhase.FINISHED
    assert '单课时长上限' in state.stop_detail


# ---------------------------------------------------------------------------
# 5. 事件序列 / 计数 / 空计划 / 配置
# ---------------------------------------------------------------------------


async def test_event_sequence_has_no_duplicate_lesson_events() -> None:
    '''事件序列：catalog.detected → (lesson.start→done)×2 → course.done → run.finished。'''
    sink = MemorySink()
    learner = FakeLearner()
    await _runner(_lessons(2), sink=sink, learner=learner).start()
    assert _kinds(sink) == (
        'catalog.detected',
        'lesson.start',
        'lesson.done',
        'lesson.start',
        'lesson.done',
        'course.done',
        'run.finished',
    )
    for event in sink.events:
        parse_event(event.to_jsonl())  # 每行都能被 core.events 解析（契约合规）
    # 同一轮的事件必须共用一个 run_id（catalog.detected 在 start 之前发，最容易漏）
    run_ids = {event.run_id for event in sink.events}
    assert len(run_ids) == 1
    assert None not in run_ids

async def test_catalog_detected_carries_completed_and_pending_counts() -> None:
    '''T27：catalog.detected 带「目录已完成数」与「本次计划数」（UI 进度环的起点）。

    学习模式下 completed=(0,1) 的两节跳过：completed_count=2；计划只剩 3 节 →
    pending_count=3（19 个目录的一门课里只跑待学）。
    '''
    sink = MemorySink()
    state = await _runner(_lessons(5, completed=(0, 1)), sink=sink).start()
    catalog_event = sink.events[0]
    assert catalog_event.kind == 'catalog.detected'
    assert catalog_event.lesson_count == 5
    assert catalog_event.completed_count == 2
    assert catalog_event.pending_count == 3
    assert state.lessons_done == 3


async def test_learner_progress_heartbeat_is_forwarded_with_run_id() -> None:
    '''T27：播放层发的 lesson.progress 由 _LearnerSink 放行并补本次运行 run_id。

    与 lesson.start/done/failed 不同，进度心跳不重发：JSONL 里只有播放层那一条。
    '''
    sink = MemorySink()

    class ProgressLearner:
        '''假 learn_lesson：发一条进度心跳 + 自己发的终态事件（会被过滤）。'''

        async def __call__(self, page, adapter, lesson, config, learner_sink):
            learner_sink.emit(
                LessonProgress(
                    lesson_index=lesson.index,
                    lesson_title=lesson.title,
                    platform_progress=42.0,
                    current_time_s=126.0,
                    duration_s=600.0,
                    rate=1.8,
                    lag=3.0,
                )
            )
            learner_sink.emit(LessonStart(lesson_index=lesson.index, lesson_title=lesson.title))
            return _completed()

    runner = _runner(_lessons(1), sink=sink, learner=ProgressLearner())
    await runner.start()

    progress = [event for event in sink.events if event.kind == 'lesson.progress']
    assert len(progress) == 1
    heartbeat = progress[0]
    assert isinstance(heartbeat, LessonProgress)
    assert heartbeat.run_id == runner.run_id
    assert heartbeat.platform_progress == pytest.approx(42.0)
    assert heartbeat.current_time_s == pytest.approx(126.0)
    # _LearnerSink 仍然过滤播放层的 lesson.start（Runner 自己发的那条在）
    starts = [event for event in sink.events if event.kind == 'lesson.start']
    assert len(starts) == 1


async def test_run_finished_counts_and_duration() -> None:
    '''run.finished 的计数 / 耗时用注入时钟算（不依赖 wall clock）。'''
    sink = MemorySink()
    clock = FakeClock()
    learner = FakeLearner(clock=clock, advance_s=0.5)
    state = await _runner(_lessons(2), sink=sink, clock=clock, learner=learner).start()
    finished = sink.events[-1]
    assert isinstance(finished, RunFinished)
    assert finished.run_id
    assert finished.lessons_done == 2
    assert finished.lessons_failed == 0
    assert finished.courses_done == 1
    assert finished.duration_s == pytest.approx(1.0)
    assert finished.stopped_reason is StopReason.COMPLETED
    assert len(state.outcomes) == 2
    assert [outcome.status for outcome in state.outcomes] == [
        LessonStatus.COMPLETED,
        LessonStatus.COMPLETED,
    ]
    assert state.started_at is not None and state.finished_at is not None


async def test_empty_plan_when_everything_completed() -> None:
    '''学习模式下全已完成 → EMPTY_PLAN（CLI 退出码 4），一节课都不调用。'''
    sink = MemorySink()
    learner = FakeLearner()
    state = await _runner(_lessons(3, completed=(0, 1, 2)), sink=sink, learner=learner).start()
    assert learner.calls == []
    assert state.stop_cause is RunStopCause.EMPTY_PLAN
    assert state.phase is RunPhase.FINISHED
    assert '没有待学课时' in state.stop_detail
    course = [event for event in sink.events if event.kind == 'course.done'][0]
    assert course.total == 0


async def test_start_from_not_found_gives_empty_plan() -> None:
    '''--start-from 指到不存在的课时 → EMPTY_PLAN，原因里带起点。'''
    config = RunConfig(courses=(COURSE_URL,), start_from='9.9.9')
    learner = FakeLearner()
    state = await _runner(_lessons(3), config=config, learner=learner).start()
    assert learner.calls == []
    assert state.stop_cause is RunStopCause.EMPTY_PLAN
    assert '9.9.9' in state.stop_detail


async def test_empty_courses_is_no_courses_not_exception() -> None:
    '''courses 为空：返回 NO_COURSES 状态（不抛异常），run.finished 照发。'''
    sink = MemorySink()
    runner = _runner(_lessons(2), config=RunConfig(), sink=sink)
    state = await runner.start()
    assert state.stop_cause is RunStopCause.NO_COURSES
    assert state.phase is RunPhase.FINISHED
    assert _kinds(sink)[-1] == 'run.finished'


def test_run_config_validation() -> None:
    '''非法配置在构造时就报错（fail fast，不等到跑起来）。'''
    with pytest.raises(ValueError):
        RunConfig(max_lessons=0)
    with pytest.raises(ValueError):
        RunConfig(limit_total_minutes=0)
    with pytest.raises(ValueError):
        RunConfig(limit_course_minutes=-1)
    with pytest.raises(ValueError):
        RunConfig(start_from='   ')
    with pytest.raises(ValueError):
        RunConfig(max_consecutive_failures=-1)
    with pytest.raises(ValueError):
        RunConfig(courses=('   ',))


# ---------------------------------------------------------------------------
# 6. 课时内即时生效（T15/B9）：stop / pause / 时长上限不再等课时边界
# ---------------------------------------------------------------------------


async def test_stop_takes_effect_inside_lesson_not_at_boundary() -> None:
    '''课时内第 3 个 poll 按停止：当前课时 ABORTED 收尾（不计失败），不再调用下一节。'''
    sink = MemorySink()
    clock = FakeClock()
    holder: dict[str, Runner] = {}

    def press_stop(index: int, poll: int) -> None:
        if index == 0 and poll == 2:  # 第 3 个 poll
            holder['runner'].stop()

    learner = ControlAwareLearner(clock=clock, polls_per_call=50, on_poll=press_stop)
    runner = _runner(_lessons(3), sink=sink, clock=clock, learner=learner)
    holder['runner'] = runner
    state = await runner.start()

    assert learner.calls == [0]  # 停止后不再进入下一节
    assert learner.poll_counts == [3]  # 第 3 个 poll 就退出（课时内，不是播完）
    assert state.lessons_aborted == 1
    assert state.lessons_failed == 0  # ABORTED 不计失败
    assert state.lessons_done == 0
    assert state.stop_cause is RunStopCause.USER_STOPPED
    assert state.stop_reason is StopReason.USER_STOPPED
    assert state.phase is RunPhase.FINISHED
    assert '课时内' in state.stop_detail
    # 事件序列：控制中止不发 lesson.failed（和 M1 的 ABORTED 口径一致）
    assert _kinds(sink) == ('catalog.detected', 'lesson.start', 'course.done', 'run.finished')
    course = [event for event in sink.events if event.kind == 'course.done'][0]
    assert (course.total, course.completed, course.failed) == (3, 0, 0)
    assert course.stopped_reason is StopReason.USER_STOPPED
    finished = sink.events[-1]
    assert isinstance(finished, RunFinished)
    assert finished.lessons_failed == 0  # 整轮口径同样不含 aborted


async def test_pause_takes_effect_inside_lesson_and_reenters_same_lesson() -> None:
    '''课时内按暂停：收尾当前课时 → 等 resume → 重入同一节并播完（不记失败/不记 aborted）。'''
    sink = MemorySink()
    clock = FakeClock()
    holder: dict[str, Runner] = {}
    slept: list[float] = []
    paused_once = {'done': False}

    def press_pause(index: int, poll: int) -> None:
        if index == 0 and poll == 2 and not paused_once['done']:
            paused_once['done'] = True
            holder['runner'].pause()

    async def fake_sleep(delay: float) -> None:
        slept.append(delay)
        holder['runner'].resume()

    learner = ControlAwareLearner(clock=clock, polls_per_call=5, on_poll=press_pause)
    runner = _runner(_lessons(2), sink=sink, clock=clock, learner=learner, sleep=fake_sleep)
    holder['runner'] = runner
    state = await runner.start()

    assert slept  # 暂停等待发生在课时内（不是课时边界）
    assert learner.calls == [0, 0, 1]  # 暂停后重入第 0 节，再跑第 1 节
    assert state.lessons_done == 2
    assert state.lessons_aborted == 0  # 暂停中断不构成课时结论
    assert state.lessons_failed == 0
    assert state.stop_cause is RunStopCause.COMPLETED
    assert [outcome.status for outcome in state.outcomes] == [
        LessonStatus.COMPLETED,
        LessonStatus.COMPLETED,
    ]
    starts = [event for event in sink.events if event.kind == 'lesson.start']
    assert [event.lesson_index for event in starts] == [0, 0, 1]
    assert 'lesson.failed' not in _kinds(sink)


async def test_time_limit_triggers_inside_lesson_and_ends_normally() -> None:
    '''时长上限在课时内命中：正常结束（TIME_LIMIT）、aborted 不计失败。'''
    sink = MemorySink()
    clock = FakeClock()
    learner = ControlAwareLearner(clock=clock, polls_per_call=100, advance_s=0.05)
    config = RunConfig(courses=(COURSE_URL,), limit_total_minutes=0.005)  # 0.3s
    state = await _runner(
        _lessons(3), config=config, sink=sink, clock=clock, learner=learner
    ).start()

    assert learner.poll_counts[0] < 100  # 课时内就中止，没跑满假 learner 的 100 个 poll
    assert state.stop_cause is RunStopCause.TIME_LIMIT
    assert state.stop_reason is StopReason.TIME_LIMIT
    assert state.phase is RunPhase.FINISHED  # 正常结束，不是 FAILED
    assert '总时长上限' in state.stop_detail
    assert state.lessons_aborted == 1
    assert state.lessons_failed == 0
    assert state.lessons_done == 0
    course = [event for event in sink.events if event.kind == 'course.done'][0]
    assert (course.completed, course.failed) == (0, 0)  # course.done 的失败数不含 aborted
    finished = sink.events[-1]
    assert isinstance(finished, RunFinished)
    assert finished.lessons_failed == 0


async def test_stop_inside_lesson_end_to_end_with_real_learner() -> None:
    '''接线验证：Runner.stop() → PlaybackConfig.should_stop → 真 learn_lesson 优雅暂停。'''
    clock = FakeClock()
    video = _MiniVideo(duration=600.0)
    page = _MiniPage(video)
    sink = MemorySink()
    holder: dict[str, Runner] = {}
    adapter = _MiniAdapter(_lessons(2))

    def progress() -> float:
        if adapter.progress_calls >= 3:  # 第 3 个 poll 时按停止
            holder['runner'].stop()
        return min(99.0, adapter.progress_calls * 10.0)

    adapter.progress_fn = progress
    runner = Runner(
        RunConfig(courses=(COURSE_URL,), max_lessons=1),
        sink=sink,
        page=page,
        adapter=adapter,
        learner=learn_lesson,
        clock=clock,
        playback_config=_mini_playback(clock, video),
    )
    holder['runner'] = runner
    state = await runner.start()

    assert adapter.progress_calls == 3  # 命中后一个 poll 内退出
    assert video.play_calls == 1  # 已经播起来了（不是等课时播完）
    assert video.pause_calls == 1  # 优雅收尾：暂停 <video>
    assert video.paused is True
    assert state.stop_cause is RunStopCause.USER_STOPPED
    assert state.lessons_aborted == 1
    assert state.lessons_failed == 0
    assert state.lessons_done == 0
    # T27：真 learn_lesson 会带 lesson.progress 心跳；这里只断言课时级终态序列。
    terminal_kinds = tuple(kind for kind in _kinds(sink) if kind != 'lesson.progress')
    assert terminal_kinds == ('catalog.detected', 'lesson.start', 'course.done', 'run.finished')


async def test_pause_inside_lesson_end_to_end_reenters_same_lesson() -> None:
    '''接线验证：课时内 pause → ABORTED 收尾 → resume 后真 learn_lesson 重入同一节并播完。'''
    clock = FakeClock()
    video = _MiniVideo(duration=600.0)
    page = _MiniPage(video)
    sink = MemorySink()
    holder: dict[str, Runner] = {}
    resumed = {'done': False}
    adapter = _MiniAdapter(_lessons(1))

    async def runner_sleep(delay: float) -> None:
        # 暂停等待：第一次 sleep 就 resume（不真等）
        resumed['done'] = True
        holder['runner'].resume()

    def progress() -> float:
        if adapter.progress_calls == 3 and not resumed['done']:
            holder['runner'].pause()
        return min(100.0, adapter.progress_calls * 10.0)

    adapter.progress_fn = progress
    runner = Runner(
        RunConfig(courses=(COURSE_URL,), max_lessons=1),
        sink=sink,
        page=page,
        adapter=adapter,
        learner=learn_lesson,
        clock=clock,
        sleep=runner_sleep,
        playback_config=_mini_playback(clock, video),
    )
    holder['runner'] = runner
    state = await runner.start()

    assert adapter.activate_calls == 2  # resume 后重新进入同一课时
    assert adapter.progress_calls >= 10  # 进度续上了（平台进度保留）
    assert state.lessons_done == 1
    assert state.lessons_aborted == 0  # 暂停中断不构成课时结论
    assert state.lessons_failed == 0
    assert state.stop_cause is RunStopCause.COMPLETED
    assert [outcome.status for outcome in state.outcomes] == [LessonStatus.COMPLETED]
    starts = [event for event in sink.events if event.kind == 'lesson.start']
    assert [event.lesson_index for event in starts] == [0, 0]  # 两次进入同一节
    assert 'lesson.failed' not in _kinds(sink)
    assert video.pause_calls == 1
    assert video.paused is False  # 重入后继续播放

async def test_browser_closed_is_not_a_lesson_failure() -> None:
    '''浏览器被用户关掉 → 整轮以 BROWSER_CLOSED 正常结束，**不计课时失败**（真机 2026-12-16 08:05）。'''
    clock = FakeClock()
    sink = MemorySink()
    adapter = FakeAdapter(_lessons(2))

    def boom(index: int) -> None:
        raise RuntimeError('Page.evaluate: Target page, context or browser has been closed')

    learner = FakeLearner(on_call=boom)
    runner = Runner(
        RunConfig(courses=(COURSE_URL,), max_lessons=2),
        sink=sink,
        page=object(),
        adapter=adapter,
        learner=learner,
        clock=clock,
    )
    state = await runner.start()

    assert state.stop_cause is RunStopCause.BROWSER_CLOSED
    assert state.lessons_failed == 0
    assert state.lessons_aborted == 1
    assert len(learner.calls) == 1  # 立刻结束，不再跑下一节


async def test_browser_closed_reason_in_outcome_is_reclassified() -> None:
    '''适配器把关闭包成失败结果（activate_timeout/playback_error）时也要改判。'''
    clock = FakeClock()
    sink = MemorySink()
    adapter = FakeAdapter(_lessons(2))
    learner = FakeLearner({0: LessonStatus.FAILED_ACTIVATION})

    async def wrapped(page: object, adapter_: object, lesson: Lesson, config: object, sink_: object) -> LessonOutcome:
        await learner(page, adapter_, lesson, config, sink_)
        return LessonOutcome(
            status=LessonStatus.FAILED_ACTIVATION,
            reason="激活课时失败：TargetClosedError('Locator.count: Target page, context or browser has been closed')",
        )

    runner = Runner(
        RunConfig(courses=(COURSE_URL,), max_lessons=2),
        sink=sink,
        page=object(),
        adapter=adapter,
        learner=wrapped,
        clock=clock,
    )
    state = await runner.start()

    assert state.stop_cause is RunStopCause.BROWSER_CLOSED
    assert state.lessons_failed == 0
    assert state.lessons_aborted == 1
