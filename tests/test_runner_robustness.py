"""F3 内核鲁棒性回归：R-01 暂停竞态 / R-04 跨重入预算 / R-05 活跃时长 / P0-1 暂不支持。

全部用假适配器 + 假 learner + 虚拟时钟（不启浏览器、不联网、不真等）。
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

import pytest

from core.events import MemorySink, OverlayKind, StopReason
from core.platform.adapters.legacy import LegacyAdapter
from core.platform.base import Overlay
from core.platform.registry import build_default_registry
from core.playback.lesson_runner import LessonOutcome, LessonStatus, PlaybackConfig, learn_lesson
from core.runner import RunConfig, Runner, RunPhase, RunStopCause
from tests.test_runner import (
    COURSE_URL,
    ControlAwareLearner,
    FakeAdapter,
    FakeClock,
    FakeLearner,
    _completed,
    _lessons,
    _mini_playback,
    _MiniAdapter,
    _MiniPage,
    _MiniVideo,
    _runner,
)

# ---------------------------------------------------------------------------
# R-01：暂停后很快点继续 → 当前课时不能被跳过，整轮也不能错报 COMPLETED
# ---------------------------------------------------------------------------


async def test_pause_resume_race_reenters_same_lesson_instead_of_skipping() -> None:
    """resume() 落在 ABORTED 已产生、_handle_aborted 还没读标志的窗口里（复现脚本同款）。

    旧行为：learner.calls=[0,1]，第 0 节被跳过却报 COMPLETED。
    新行为：pause_seq 仍变化 → 认出这次 ABORTED 是暂停造成的 → 重入第 0 节并播完。
    """
    clock = FakeClock()
    holder: dict[str, Runner] = {}
    calls: list[int] = []

    class RaceLearner:
        async def __call__(self, page, adapter, lesson, config, sink):  # noqa: ANN001
            calls.append(lesson.index)
            if lesson.index == 0 and calls.count(0) == 1:
                holder['runner'].pause()
                assert config.should_stop is not None and config.should_stop() is True
                # 用户在这时点了「继续」：pause_requested 被清掉，但这次 ABORTED 已经产生
                holder['runner'].resume()
                return LessonOutcome(status=LessonStatus.ABORTED, reason='控制中止（暂停竞态）')
            return _completed()

    runner = _runner(_lessons(2), learner=RaceLearner(), clock=clock)
    holder['runner'] = runner
    state = await runner.start()

    assert calls == [0, 0, 1]  # 第 0 节被重入，而不是被静默跳过
    assert state.lessons_done == 2
    assert state.lessons_aborted == 0
    assert state.lessons_failed == 0
    assert state.stop_cause is RunStopCause.COMPLETED
    assert [outcome.status for outcome in state.outcomes] == [
        LessonStatus.COMPLETED,
        LessonStatus.COMPLETED,
    ]


async def test_pause_seq_is_reset_between_runs() -> None:
    """pause_seq 是 RunState 字段：reset 后清零，上一轮暂停不会污染下一轮。"""
    clock = FakeClock()
    holder: dict[str, Runner] = {}
    calls: list[int] = []

    class Learner:
        async def __call__(self, page, adapter, lesson, config, sink):  # noqa: ANN001
            calls.append(lesson.index)
            if calls == [0]:
                holder['runner'].pause()
                holder['runner'].resume()
                return LessonOutcome(status=LessonStatus.ABORTED, reason='暂停竞态')
            if config.should_stop is not None and config.should_stop():
                return LessonOutcome(status=LessonStatus.ABORTED, reason='意外命中')
            return _completed()

    runner = _runner(_lessons(1), learner=Learner(), clock=clock)
    holder['runner'] = runner
    state = await runner.start()
    assert state.lessons_done == 1
    assert state.pause_seq == 1
    # 同一次 Runner 再跑一轮：序号清零，不能把普通的 ABORTED 当暂停处理
    state = await runner.start()
    assert state.lessons_done == 1
    assert state.stop_cause is RunStopCause.COMPLETED


# ---------------------------------------------------------------------------
# R-04：暂停重入同一课时不重置 retry_budget / 其他累计预算
# ---------------------------------------------------------------------------


async def test_carry_object_is_reused_across_pause_reentry_and_reset_per_lesson() -> None:
    """同一课时暂停重入拿同一个 LessonCarry；切到下一节换新对象。"""
    clock = FakeClock()
    holder: dict[str, Runner] = {}
    seen: list[tuple[int, int, int, int]] = []

    class CarryLearner:
        async def __call__(self, page, adapter, lesson, config, sink):  # noqa: ANN001
            carry = config.lesson_carry
            assert carry is not None
            seen.append((lesson.index, id(carry), carry.retries, id(config)))
            if lesson.index == 0 and sum(1 for row in seen if row[0] == 0) == 1:
                carry.retries = 2  # 模拟本次已用 2 次回退额度
                holder['runner'].pause()
                return LessonOutcome(status=LessonStatus.ABORTED, reason='暂停')
            if lesson.index == 0 and sum(1 for row in seen if row[0] == 0) == 2:
                assert carry.retries == 2  # 重入后预算没有归零
                return _completed()
            # 第 1 节是新课：carry 必须是全新的（retries 归零）
            assert carry.retries == 0
            return _completed()

    async def fake_sleep(delay: float) -> None:
        holder['runner'].resume()

    runner = _runner(
        _lessons(2), learner=CarryLearner(), clock=clock, sleep=fake_sleep
    )
    holder['runner'] = runner
    state = await runner.start()

    assert state.lessons_done == 2
    assert state.stop_cause is RunStopCause.COMPLETED
    lesson0 = [row for row in seen if row[0] == 0]
    assert len(lesson0) == 2
    assert lesson0[0][1] == lesson0[1][1]  # 同一个 carry 对象
    lesson1 = [row for row in seen if row[0] == 1]
    assert len(lesson1) == 1 and lesson1[0][2] == 0
    assert lesson1[0][1] != lesson0[0][1]  # 下一节换新 carry


async def test_runner_passes_course_title_and_quiz_archive_path_to_playback() -> None:
    """P1-1：Runner 必须把课程名与 userdata 归档路径透传进 PlaybackConfig。"""
    clock = FakeClock()
    captured: dict[str, Any] = {}

    class CaptureLearner:
        async def __call__(self, page, adapter, lesson, config, sink):  # noqa: ANN001
            captured['config'] = config
            return _completed()

    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / 'quiz-archive.jsonl'
        runner = Runner(
            RunConfig(courses=(COURSE_URL,)),
            page=object(),
            adapter=FakeAdapter(_lessons(1)),  # 复用假目录适配器
            learner=CaptureLearner(),
            clock=clock,
            quiz_archive_path=path,
        )
        state = await runner.start()
        assert state.lessons_done == 1
        config = captured['config']
        assert isinstance(config, PlaybackConfig)
        assert config.quiz_archive_path == path
        assert config.course_title == '人工智能通识基础（大模型篇）'
        assert config.lesson_carry is not None


# ---------------------------------------------------------------------------
# R-05：时长上限只算活跃学习时长；暂停不再 pop outcome 丢记录
# ---------------------------------------------------------------------------


async def test_pause_wait_is_excluded_from_total_time_limit() -> None:
    """暂停 3s 不吃 quota：恢复后重入同节；上限按活跃时间（0.3s）在之后才命中。"""
    clock = FakeClock()
    holder: dict[str, Runner] = {}
    sleeps: list[float] = []
    paused = {'done': False}

    def on_poll(index: int, poll: int) -> None:
        if index == 0 and poll == 1 and not paused['done']:
            paused['done'] = True
            holder['runner'].pause()

    async def fake_sleep(delay: float) -> None:
        clock.now += 1.0  # 每次暂停轮询模拟 1 秒（共 3 秒）
        sleeps.append(delay)
        if len(sleeps) >= 3:
            holder['runner'].resume()

    learner = ControlAwareLearner(clock=clock, polls_per_call=100, advance_s=0.05, on_poll=on_poll)
    config = RunConfig(courses=(COURSE_URL,), limit_total_minutes=0.005)  # 0.3s
    runner = _runner(_lessons(2), config=config, learner=learner, clock=clock, sleep=fake_sleep)
    holder['runner'] = runner
    state = await runner.start()

    # 旧行为：resume 后立刻 TIME_LIMIT（learner.calls=[0]，outcomes=[]，aborted=0）
    assert learner.calls == [0, 0]  # 恢复后重入同一节，而不是立刻被上限结束
    assert state.stop_cause is RunStopCause.TIME_LIMIT
    assert '已用 0.3s' in state.stop_detail  # 3s 暂停没算进 quota
    # 暂停中断的 ABORTED 记录没有被 pop 丢：恰好在上限处收尾也会留下并补记 aborted
    assert [outcome.status for outcome in state.outcomes] == [LessonStatus.ABORTED]
    assert state.lessons_aborted == 1
    assert state.lessons_failed == 0


async def test_long_pause_does_not_trigger_time_limit_after_resume() -> None:
    """暂停 1 小时（虚拟）后继续：只要活跃学习时间没到上限，课时照常播完。"""
    clock = FakeClock()
    holder: dict[str, Runner] = {}
    paused = {'done': False}

    def on_poll(index: int, poll: int) -> None:
        if index == 0 and poll == 0 and not paused['done']:
            paused['done'] = True
            holder['runner'].pause()

    async def fake_sleep(delay: float) -> None:
        clock.now += 3600.0  # 暂停一小时
        holder['runner'].resume()

    learner = ControlAwareLearner(clock=clock, polls_per_call=5, advance_s=0.05, on_poll=on_poll)
    config = RunConfig(courses=(COURSE_URL,), limit_total_minutes=0.01)  # 0.6s
    runner = _runner(_lessons(1), config=config, learner=learner, clock=clock, sleep=fake_sleep)
    holder['runner'] = runner
    state = await runner.start()

    assert learner.calls == [0, 0]
    assert state.lessons_done == 1
    assert state.stop_cause is RunStopCause.COMPLETED  # 没有被 1 小时暂停拖成 TIME_LIMIT
    assert [outcome.status for outcome in state.outcomes] == [LessonStatus.COMPLETED]


async def test_human_wait_callback_is_excluded_from_time_limit() -> None:
    """人工等待（PlaybackConfig.on_human_wait → Runner）同样不吃时长上限。"""
    clock = FakeClock()
    sink = MemorySink()

    class WaitingLearner:
        async def __call__(self, page, adapter, lesson, config, sink_):  # noqa: ANN001
            assert config.on_human_wait is not None
            config.on_human_wait(True)  # 开始等人工
            clock.now += 600.0
            config.on_human_wait(False)  # 人处理完了
            assert config.should_stop is not None
            # 600s 人工等待必须已被剔除：不应误判「到达时长上限」
            assert config.should_stop() is False
            clock.now += 0.2  # 活跃学习 0.2s
            return _completed()

    config = RunConfig(courses=(COURSE_URL,), limit_total_minutes=0.01)  # 0.6s
    runner = _runner(_lessons(1), config=config, learner=WaitingLearner(), clock=clock, sink=sink)
    state = await runner.start()

    assert state.lessons_done == 1
    assert state.stop_cause is RunStopCause.COMPLETED
    finished = sink.events[-1]
    assert finished.duration_s == pytest.approx(0.2)  # run.finished 只报活跃时长


# ---------------------------------------------------------------------------
# P0-1：非 wisdom 链接 → 明确的 UNSUPPORTED（「该课型暂不支持」），不是 FATAL
# ---------------------------------------------------------------------------


async def test_runner_reports_unsupported_for_known_unimplemented_course_type() -> None:
    """legacy 链接经默认注册表 → UNSUPPORTED + 「该课型暂不支持」，不再 FATAL/NotImplementedError。"""
    sink = MemorySink()
    url = 'https://studyh5.zhihuishu.com/videoStudy.html?courseId=1'
    runner = Runner(
        RunConfig(courses=(url,)),
        sink=sink,
        registry=build_default_registry(),
        page=object(),
        learner=FakeLearner(),
        clock=FakeClock(),
    )
    state = await runner.start()

    assert state.stop_cause is RunStopCause.UNSUPPORTED
    assert state.stop_reason is StopReason.UNSUPPORTED
    assert state.phase is RunPhase.FAILED  # 沿用既有口径：UNSUPPORTED 不是「跑完了」
    assert '该课型暂不支持' in state.stop_detail
    assert 'legacy' in state.stop_detail
    assert state.lessons_done == 0 and state.lessons_failed == 0
    assert sink.kinds()[-1] == 'run.finished'


async def test_runner_maps_not_implemented_adapter_to_unsupported_not_fatal() -> None:
    """即使调用方硬塞空壳适配器，NotImplementedError 也按「暂不支持」收尾（不是 FATAL）。"""
    runner = Runner(
        RunConfig(courses=('https://studyh5.zhihuishu.com/x',)),
        page=object(),
        adapter=LegacyAdapter(),
        learner=FakeLearner(),
        clock=FakeClock(),
    )
    state = await runner.start()

    assert state.stop_cause is RunStopCause.UNSUPPORTED
    assert state.stop_reason is StopReason.UNSUPPORTED
    assert '该课型暂不支持' in state.stop_detail
    assert state.lessons_done == 0


async def test_runner_still_supports_wisdom_url() -> None:
    """默认注册表仍认得 wisdom URL → 正常跑完（不能因为收缩注册表伤到已实现课型）。"""
    runner = Runner(
        RunConfig(courses=(COURSE_URL,)),
        registry=build_default_registry(),
        page=object(),
        learner=FakeLearner(),
        clock=FakeClock(),
    )
    # FakeLearner 不采目录：显式让 Runner 用注入的假目录适配器；这里只验证 detect 命中 wisdom
    adapter = runner._detect_adapter(COURSE_URL)
    assert adapter is not None and adapter.id == 'wisdom'


def test_default_registry_only_lists_wisdom() -> None:
    registry = build_default_registry()
    assert registry.ids() == ('wisdom',)
    assert 'legacy' in registry.unsupported_ids
    assert registry.explain_unsupported('https://hike.zhihuishu.com/x') is not None
    assert registry.explain_unsupported(COURSE_URL) is None


async def test_runner_human_wait_is_excluded_from_time_limit_end_to_end() -> None:
    """R-05 接线（真 learn_lesson）：课中等人 5s 不吃 quota → 仍能播完，不误判 TIME_LIMIT。"""
    clock = FakeClock()
    video = _MiniVideo(duration=60.0)
    page = _MiniPage(video)
    holder: dict[str, Any] = {}

    class WaitingAdapter(_MiniAdapter):
        async def overlays(self, page_: object) -> tuple[Overlay, ...]:
            if clock.now < 5.0:  # 前 5 秒有验证层，需要人工处理
                return (
                    Overlay(kind=OverlayKind.CAPTCHA, handle=".captcha", detail="等人", blocking=True),
                )
            return ()

    adapter = WaitingAdapter(_lessons(1), progress_fn=lambda: 100.0)
    sink = MemorySink()
    runner = Runner(
        RunConfig(courses=(COURSE_URL,), limit_total_minutes=0.01, max_lessons=1),  # 0.6s 活跃上限
        sink=sink,
        page=page,
        adapter=adapter,
        learner=learn_lesson,
        clock=clock,
        playback_config=_mini_playback(clock, video),
    )
    holder["runner"] = runner

    state = await runner.start()

    assert state.stop_cause is RunStopCause.COMPLETED  # 旧行为：等人工 0.6s 就被 TIME_LIMIT
    assert state.lessons_done == 1
    assert state.lessons_failed == 0
    assert state.outcomes[0].status is LessonStatus.COMPLETED
    assert state.outcomes[0].human_wait_s >= 5.0


async def test_run_config_quiz_archive_path_is_honored(tmp_path: Path) -> None:
    """P1-1：RunConfig.quiz_archive_path 也能把 userdata 路径传给播放层（worker 可选入口）。"""
    clock = FakeClock()
    path = tmp_path / "userdata" / "quiz-archive.jsonl"
    captured: dict[str, Any] = {}

    class CaptureLearner:
        async def __call__(self, page, adapter, lesson, config, sink):  # noqa: ANN001
            captured["config"] = config
            return _completed()

    runner = Runner(
        RunConfig(courses=(COURSE_URL,), quiz_archive_path=path),
        page=object(),
        adapter=FakeAdapter(_lessons(1)),
        learner=CaptureLearner(),
        clock=clock,
    )
    state = await runner.start()
    assert state.lessons_done == 1
    assert captured["config"].quiz_archive_path == path
