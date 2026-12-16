"""F3 播放内核鲁棒性回归：R-02 timeout / R-03 弹题取消 / R-04 跨重入预算 / R-06 安全读 / R-08 干扰查询失败。

复用既有假页/假适配器（tests.test_playback_lesson / test_playback_quiz / test_playback_overlay），
不启浏览器、不联网；等待全部用虚拟时钟。
"""

from __future__ import annotations

from typing import Any

import pytest

from core.events import MemorySink, OverlayDetected
from core.platform.adapters.wisdom import WisdomAdapter
from core.playback import quiz as quiz_module
from core.playback.lesson_runner import (
    LessonCarry,
    LessonStatus,
    _align_start_position,
    _blocking_overlays,
    _LessonRun,
    _read_overlays,
    _wait_video_ready,
    learn_lesson,
)
from core.playback.quiz import QuizStatus, answer_quiz, detect_quiz
from core.playback.video_control import JS_READ_STATE
from tests.test_playback_lesson import (
    LESSON,
    FakeAdapter,
    FakeClock,
    FakeVideo,
    FakeVideoPage,
    make_config,
)
from tests.test_playback_overlay import LESSON as OVERLAY_LESSON
from tests.test_playback_overlay import FakeAdapter as OverlayAdapter
from tests.test_playback_overlay import FakeClock as OverlayClock
from tests.test_playback_overlay import FakeVideo as OverlayVideo
from tests.test_playback_overlay import (
    FakeVideoPage as OverlayVideoPage,
)
from tests.test_playback_overlay import make_config as make_overlay_config
from tests.test_playback_quiz import (
    AI_EMPTY_CONTENT_HTML,
    ORDINARY_QUIZ_WITH_CLOSE_HTML,
    SINGLE_CHOICE_HTML,
    FakeQuizPage,
    QuizAdapter,
    QuizVideoPage,
    quiz_of,
)
from tests.test_playback_quiz import FakeClock as QuizClock
from tests.test_playback_quiz import FakeVideo as QuizVideo
from tests.test_playback_quiz import make_config as make_quiz_config

# ---------------------------------------------------------------------------
# R-06：_wait_video_ready / _align_start_position 用安全读，一次瞬时异常不判 FAILED_PLAYER
# ---------------------------------------------------------------------------


class FlakyReadPage(FakeVideoPage):
    """前 N 次 JS_READ_STATE 抛瞬时异常（模拟 Execution context was destroyed）。"""

    def __init__(self, video: FakeVideo, fails: int = 1) -> None:
        super().__init__(video)
        self.fails = fails
        self.read_calls = 0

    async def evaluate(self, expression: str, arg: Any = None) -> Any:
        if expression is JS_READ_STATE:
            self.read_calls += 1
            if self.fails > 0:
                self.fails -= 1
                raise RuntimeError("Page.evaluate: Execution context was destroyed")
        return await super().evaluate(expression, arg)


async def test_wait_video_ready_survives_transient_evaluate_error() -> None:
    """R-06：就绪轮询里一次 evaluate 异常 → 按「还没就绪」继续等，不是 FAILED_PLAYER。"""
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    page = FlakyReadPage(video, fails=1)
    config = make_config(clock, video_ready_timeout_s=1.0)

    state = await _wait_video_ready(page, config)

    assert state is not None and state.is_ready
    assert page.fails == 0 and page.read_calls >= 2


async def test_wait_video_ready_returns_none_when_evaluate_always_fails() -> None:
    """一直读不到 → 返回 None（由调用方按超时判 FAILED_PLAYER），也不抛异常。"""
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    page = FlakyReadPage(video, fails=999)
    config = make_config(clock, video_ready_timeout_s=0.3)

    state = await _wait_video_ready(page, config)

    assert state is None
    assert clock.now() <= 0.5


async def test_align_start_position_uses_safe_read_and_seek_error_is_swallowed() -> None:
    """R-06：起播对齐首次读状态抛异常不向上炸；seek_to 抛异常也只告警保持原状态。"""
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    page = FlakyReadPage(video, fails=1)
    adapter = FakeAdapter(progress_fn=lambda: 50.0)
    config = make_config(clock, start_align_tolerance_s=0.1)
    run = _LessonRun()

    # 第一次读状态抛异常 → 安全读返回 None → 不做对齐、不抛异常
    first = await _align_start_position(page, adapter, LESSON, config, run)
    assert first is None

    # 第二次正常：平台 50% → 目标 5s，视频 0s → 前跳并读回
    aligned = await _align_start_position(page, adapter, LESSON, config, run)
    assert aligned is not None
    assert aligned.current_time == pytest.approx(5.0)
    assert video.seek_calls == [5.0]


async def test_align_start_position_seek_failure_does_not_raise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """seek 本身抛异常（页面重绘中）→ 只警告并返回 None（保持现状继续播）。"""
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    page = FakeVideoPage(video)
    adapter = FakeAdapter(progress_fn=lambda: 50.0)
    config = make_config(clock, start_align_tolerance_s=0.1)
    run = _LessonRun()

    async def failing_seek_to(page_: Any, seconds: float) -> bool:
        raise RuntimeError("seek failed: Execution context was destroyed")

    import core.playback.lesson_runner as lr

    monkeypatch.setattr(lr, "seek_to", failing_seek_to)
    result = await _align_start_position(page, adapter, LESSON, config, run)
    assert result is None


# ---------------------------------------------------------------------------
# R-08：干扰查询失败 ≠ 已消失（不提前发 resolved / 不恢复播放）
# ---------------------------------------------------------------------------


async def test_read_overlays_returns_none_on_failure() -> None:
    """查询失败返回 None，与「确认没有干扰」的空元组区分开。"""
    class BoomAdapter:
        async def overlays(self, page: Any) -> tuple[Any, ...]:
            raise RuntimeError("evaluate: Execution context was destroyed")

    assert await _read_overlays(BoomAdapter(), object()) is None  # type: ignore[arg-type]
    assert await _blocking_overlays(BoomAdapter(), object()) is None  # type: ignore[arg-type]


class FlakyOverlayAdapter(OverlayAdapter):
    """前 N 次 overlays() 抛异常（模拟页面重绘时刻的瞬时 evaluate 失败）。"""

    def __init__(self, *args: Any, fail_first: int = 1, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fail_first = fail_first

    async def overlays(self, page: Any) -> tuple[Any, ...]:
        if self.fail_first > 0:
            self.fail_first -= 1
            raise RuntimeError("evaluate: Execution context was destroyed")
        return await super().overlays(page)


async def test_overlay_query_failure_during_human_wait_is_not_fake_resolved(tmp_path: Any) -> None:
    """R-08：人工等待里查询失败一次 → 继续等（4s）而不是当消失（旧行为 2s 就发 resolved）。"""
    clock = OverlayClock()
    video = OverlayVideo(duration=10.0)
    clock.on_tick(video.tick)
    adapter = FlakyOverlayAdapter(clock=clock, block_rounds=1, overlay_until=3.0, fail_first=1)
    page = OverlayVideoPage(video)
    sink = MemorySink()
    config = make_overlay_config(clock, overlay_wait_s=10.0, overlay_dump_root=tmp_path)

    outcome = await learn_lesson(page, adapter, OVERLAY_LESSON, config, sink)

    assert outcome.status is LessonStatus.COMPLETED
    # 若把失败当「没有干扰」会在 t=2 就结束等待（human_wait_s=2）；正确是等到 t=4
    assert outcome.human_wait_s == pytest.approx(4.0)
    detected = [event for event in sink.events if isinstance(event, OverlayDetected)]
    assert [event.action for event in detected] == ["await_human", "resolved"]


# ---------------------------------------------------------------------------
# R-02：bounding_box() 必须显式传 timeout（不再吃 30s 默认值）
# ---------------------------------------------------------------------------


class _RecBox:
    def __init__(self, timeouts: list[Any], *, accept_timeout: bool = True) -> None:
        self.timeouts = timeouts
        self.accept_timeout = accept_timeout

    @property
    def first(self) -> _RecBox:
        return self

    async def bounding_box(self, timeout: float | None = None) -> dict[str, float]:
        if not self.accept_timeout and timeout is not None:
            raise TypeError("bounding_box() got an unexpected keyword argument 'timeout'")
        self.timeouts.append(timeout)
        return {"x": 10.0, "y": 10.0, "width": 20.0, "height": 20.0}


class _ClickPage:
    """够用的 quiz 假页：locator.bounding_box 记录 timeout，mouse.click 记录坐标。"""

    def __init__(self, *, accept_timeout: bool = True) -> None:
        self.timeouts: list[Any] = []
        self.clicks: list[tuple[float, float]] = []
        self.accept_timeout = accept_timeout
        self.mouse = self

    def locator(self, selector: str) -> _RecBox:
        return _RecBox(self.timeouts, accept_timeout=self.accept_timeout)

    async def evaluate(self, expression: str, arg: Any = None) -> Any:
        return None  # 命中测试不可用 → 不阻塞点击

    async def click(self, x: float, y: float) -> None:
        self.clicks.append((float(x), float(y)))


async def test_quiz_locator_rect_passes_explicit_timeout_down_from_click_budget() -> None:
    """R-02：_click_selector_center 把 click_timeout_ms 传进 bounding_box(timeout=...) 。"""
    page = _ClickPage()
    failure = await quiz_module._click_selector_center(
        page,
        selector=".close-box",
        fallback_rect=None,
        label="关闭按钮",
        click_timeout_ms=321,
    )
    assert failure is None
    assert page.timeouts == [321]
    assert page.clicks == [(20.0, 20.0)]


async def test_quiz_locator_rect_still_accepts_legacy_stub_without_timeout_kwarg() -> None:
    """只接受无参 bounding_box() 的旧测试桩仍可用（TypeError 回退无参调用）。"""
    page = _ClickPage(accept_timeout=False)
    rect = await quiz_module._locator_rect(page, ".x", timeout_ms=500)
    assert rect == (10.0, 10.0, 20.0, 20.0)


async def test_wisdom_click_locator_passes_explicit_timeout_to_bounding_box() -> None:
    """R-02：wisdom._click_locator 的 bounding_box 也显式带 timeout。"""
    page = _ClickPage()
    target = _RecBox(page.timeouts)
    await WisdomAdapter()._click_locator(page, target, timeout_ms=654)
    assert page.timeouts == [654]
    assert page.clicks == [(20.0, 20.0)]


# ---------------------------------------------------------------------------
# R-03：弹题处理各等待点响应 should_cancel（stop / pause 1~2s 内中断）
# ---------------------------------------------------------------------------


async def test_detect_quiz_content_wait_stops_immediately_on_should_cancel() -> None:
    """内容就绪等待（默认 8s）里 should_cancel 命中 → detect_quiz 立刻返回 None。"""
    clock = QuizClock()
    page = FakeQuizPage(AI_EMPTY_CONTENT_HTML)
    cancelled = {"v": False}

    def should_cancel() -> bool:
        if clock.now() >= 1.0:
            cancelled["v"] = True
            return True
        return False

    result = await detect_quiz(
        page,
        wait_ready=True,
        ready_wait_s=8.0,
        poll_s=0.5,
        clock=clock.now,
        sleep=clock.sleep,
        should_cancel=should_cancel,
    )

    assert result is None
    assert cancelled["v"] is True
    assert clock.now() <= 1.5  # 远小于 8s 预算


async def test_answer_quiz_cancelled_mid_wait_returns_cancelled_quickly() -> None:
    """提交后卡在等弹层消失（10s）→ should_cancel 命中返回 CANCELLED（不是失败/人工）。"""
    clock = QuizClock()
    page = FakeQuizPage(SINGLE_CHOICE_HTML, dismiss_on_submit=False)
    quiz = await quiz_of(page)

    result = await answer_quiz(
        page,
        quiz,
        clock=clock.now,
        sleep=clock.sleep,
        poll_s=0.05,
        click_timeout_ms=100,
        dismiss_timeout_s=10.0,
        post_submit_auto_dismiss_s=10.0,
        close_timeout_s=5.0,
        should_cancel=lambda: clock.now() >= 0.5,
    )

    assert result.status is QuizStatus.CANCELLED
    assert result.ok is False
    assert clock.now() < 2.0  # 1~2s 内中断，不是等满 10s
    assert result.elapsed_s == pytest.approx(clock.now(), abs=0.01)


async def test_lesson_runner_stop_during_quiz_processing_aborts_within_two_seconds(
    tmp_path: Any,
) -> None:
    """R-03 接线：弹题提交后平台不关（默认要等 4s+）→ should_stop 命中即 ABORTED（~1s 内）。"""
    clock = QuizClock()
    video = QuizVideo(duration=10.0)
    clock.on_tick(video.tick)
    page = QuizVideoPage(video, html_text=SINGLE_CHOICE_HTML, dismiss_on_submit=False)
    adapter = QuizAdapter(page)
    sink = MemorySink()
    config = make_quiz_config(
        clock,
        quiz_dump_root=tmp_path,
        quiz_ready_wait_s=0.1,
        quiz_archive_path=tmp_path / "quiz-archive.jsonl",
        should_stop=lambda: clock.now() >= 0.6,
    )

    outcome = await learn_lesson(page, adapter, LESSON, config, sink)

    assert outcome.status is LessonStatus.ABORTED
    assert outcome.elapsed_s <= 2.0  # 远小于原来弹题处理的几十秒
    assert page.option_clicks == [0]
    assert page.submit_clicks == 1
    assert "human.required" not in sink.kinds()
    assert not [
        event
        for event in sink.events
        if isinstance(event, OverlayDetected) and event.action == "rule_answer_failed"
    ]
    assert "lesson.failed" not in sink.kinds()


# ---------------------------------------------------------------------------
# R-04：同一课时跨暂停重入的预算累计（learn_lesson 级）
# ---------------------------------------------------------------------------


async def test_lesson_retry_budget_is_cumulative_across_pause_reentry() -> None:
    """R-04：第一次进入已用 1 次回退 → 暂停重入带同一 carry → 总共只允许 3 次（不重置）。"""
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    clock.on_tick(video.tick)

    def progress() -> float:
        return float(min(100, 65 + 5 * max(0, video.reached_end - 1)))

    adapter = FakeAdapter(progress_fn=progress)
    carry = LessonCarry()
    sink1 = MemorySink()
    page = FakeVideoPage(video)

    # 第一次：回退一次后 should_stop 命中（用户暂停）
    config1 = make_config(
        clock,
        start_align=False,
        retry_budget=3,
        should_stop=lambda: bool(video.seek_calls),
        lesson_carry=carry,
    )
    outcome1 = await learn_lesson(page, adapter, LESSON, config1, sink1)
    assert outcome1.status is LessonStatus.ABORTED
    assert outcome1.retries == 1
    assert carry.retries == 1
    assert carry.progress_at_retry == pytest.approx(65.0)

    # 第二次：同一 carry 重入（模拟 resume 后 Runner 再调 learn_lesson）
    sink2 = MemorySink()
    config2 = make_config(
        clock,
        start_align=False,
        retry_budget=3,
        lesson_carry=carry,
        should_stop=None,
    )
    outcome2 = await learn_lesson(page, adapter, LESSON, config2, sink2)

    # 旧行为会重新拿到 3 次预算；现在只剩 2 次（总计 3 次）→ FAILED_PROGRESS
    assert outcome2.status is LessonStatus.FAILED_PROGRESS
    assert outcome2.retries == 3
    assert carry.retries == 3
    attempts = [e.attempt for e in sink2.events if e.kind == "lesson.retry"]
    assert attempts == [2, 3]  # 编号延续，不是重新 1,2,3
    assert "已回退 3 次" in outcome2.reason


async def test_quiz_reloaded_flag_survives_reentry(tmp_path: Any) -> None:
    """R-04：carry.quiz_reloaded=True → 重入后不再重载（每课时最多一次）。"""
    clock = QuizClock()
    video = QuizVideo(duration=10.0)
    clock.on_tick(video.tick)
    page = QuizVideoPage(
        video,
        html_text=ORDINARY_QUIZ_WITH_CLOSE_HTML,
        close_modes=frozenset(),
    )
    adapter = QuizAdapter(page)
    sink = MemorySink()
    carry = LessonCarry(quiz_reloaded=True)
    config = make_quiz_config(
        clock,
        quiz_dump_root=tmp_path,
        quiz_prefer_close_non_ai=True,
        quiz_archive_path=tmp_path / "quiz-archive.jsonl",
        lesson_carry=carry,
    )

    outcome = await learn_lesson(page, adapter, LESSON, config, sink)

    # 关闭全失败 → 想走「重载续播」但本课已用过 → 不重载、退回作答并最终播完
    assert page.reload_calls == 0
    assert outcome.status is LessonStatus.COMPLETED
