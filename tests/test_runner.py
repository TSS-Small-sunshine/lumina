'''core/runner.py 的单测（假适配器 + 假 learner + 虚拟时钟，不启浏览器、不真 sleep）。

覆盖任务要求的六条：

1. 学习模式跳过已完成；复习模式全量；start_from 生效；
2. 失败隔离：1 节失败后继续；连续 2 节失败 → 停止（原因写明）；
3. pause / stop 在课时边界生效（stop 后不再调用下一节）；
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
    LessonStart,
    MemorySink,
    RunFinished,
    RunMode,
    StopReason,
    parse_event,
)
from core.platform.base import Catalog, Lesson
from core.playback.lesson_runner import LessonOutcome, LessonStatus, PlaybackConfig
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
