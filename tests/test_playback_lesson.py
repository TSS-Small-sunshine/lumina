"""T11 · M1 播放内核（单课时循环）单测：假 page + 假适配器，不启动浏览器、不联网。

覆盖（需求 C1/C2/C4/C5/C6/C8、D3/D4、B10）：

1. 正常完成（平台立即 100）→ COMPLETED，事件 lesson.start + lesson.done；
2. 播完平台 65%、每次只 +1% → 回退次数 ≤ ``retry_budget`` 后 FAILED_PROGRESS（**证明不再死循环**）；
3. 播完 65%、回退后涨到 100 → COMPLETED，且 lesson.retry 有记录；
4. 播放停滞 → play 恢复 2 次仍不动 → FAILED_STALL；
5. 干扰一直不消失 → human.required，超时 → INTERRUPTED_OVERLAY；干扰消失 → 恢复播放并 COMPLETED；
6. 激活超时 / 激活抛异常 → FAILED_ACTIVATION；``<video>`` 始终不就绪 → FAILED_PLAYER；
7. 切课 duration 变了 → 更新基准 + 重新下发播放参数（上游 #193 的坑）；
8. 所有等待都有上限：虚拟时钟 + 极小超时，整组用例真实耗时 < 2s。

测试设计：**不真的 sleep 数十秒**。``FakeClock`` 是虚拟时钟，``config.sleep`` 被替换成
「推进虚拟时间 + 通知 FakeVideo 前进」，所以 120s 停滞 / 300s 干扰等待在测试里瞬时完成，
而生产默认值（stall_s=120 等）保持真实、由 :func:`test_config_defaults_and_rate_clamp` 断言。
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any

import pytest

from core.events import (
    FailureReason,
    HumanRequired,
    LessonDone,
    LessonFailed,
    LessonRetry,
    MemorySink,
    OverlayKind,
)
from core.platform.base import Lesson, Overlay, PlatformProgress, ProgressSource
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

# =============================================================================
# 假对象：虚拟时钟 / 假 video / 假 page / 假适配器（全部不碰浏览器）
# =============================================================================


class FakeClock:
    """虚拟时钟：``sleep`` 只推进虚拟时间，并把每次前进通知给 FakeVideo。

    生产里 ``stall_s=120`` 的判定不会让测试真的等 120 秒——这是「时间逻辑可注入」的关键。
    """

    def __init__(self) -> None:
        self._now = 0.0
        self._tickers: list[Any] = []

    def now(self) -> float:
        return self._now

    def on_tick(self, ticker: Any) -> None:
        self._tickers.append(ticker)

    async def sleep(self, delay: float) -> None:
        step = max(0.0, delay)
        self._now += step
        for ticker in self._tickers:
            ticker(step)


class FakeVideo:
    """假 ``<video>``：按虚拟时钟前进，可编排「卡住 / 播完」。"""

    def __init__(self, *, duration: float = 10.0) -> None:
        self.duration = duration
        self.current_time = 0.0
        self.paused = True
        self.ended = False
        self.muted = False
        self.playback_rate = 1.0
        self.reached_end = 0
        self.play_calls = 0
        self.pause_calls = 0
        self.seek_calls: list[float] = []
        self.frozen = False
        self.freeze_after_s: float | None = None

    def tick(self, elapsed: float) -> None:
        if self.frozen or self.paused or self.ended:
            return
        self.current_time = min(self.duration, self.current_time + elapsed)
        if self.freeze_after_s is not None and self.current_time >= self.freeze_after_s:
            self.current_time = self.freeze_after_s
            self.frozen = True
            self.paused = True
            return
        if self.current_time >= self.duration:
            self.ended = True
            self.paused = True
            self.reached_end += 1

    def play(self) -> bool:
        self.play_calls += 1
        if self.frozen:
            return True  # 播放器被卡住：play 无效（模拟缓冲卡死）
        if self.ended:
            self.current_time = 0.0
            self.ended = False
        self.paused = False
        return True

    def pause(self) -> None:
        self.pause_calls += 1
        self.paused = True

    def seek(self, seconds: float) -> None:
        self.seek_calls.append(seconds)
        self.current_time = min(max(0.0, seconds), self.duration)
        self.ended = False

    def snapshot(self) -> dict[str, object]:
        return {
            "currentTime": self.current_time,
            "duration": self.duration,
            "paused": self.paused,
            "ended": self.ended,
            "muted": self.muted,
            "playbackRate": self.playback_rate,
            "readyState": 4,
        }


class FakeVideoPage:
    """假 page：只实现 video_control 需要的 ``evaluate``，按 JS 常量分发。

    按常量分发而不是按字符串前缀猜，是为了证明「测试跑的就是生产那段脚本」。
    """

    def __init__(self, video: FakeVideo | None) -> None:
        self.video = video
        self.settings_calls = 0
        self.play_requests = 0
        self.pause_requests = 0

    async def evaluate(self, expression: str, arg: Any = None) -> Any:
        if self.video is None:
            return None if expression is JS_READ_STATE else False
        if expression is JS_READ_STATE:
            return self.video.snapshot()
        if expression is JS_APPLY_SETTINGS:
            muted, rate = arg
            self.settings_calls += 1
            self.video.muted = bool(muted)
            self.video.playback_rate = float(rate)
            return True
        if expression is JS_PLAY:
            self.play_requests += 1
            return self.video.play()
        if expression is JS_PAUSE_VIDEO:
            self.pause_requests += 1
            self.video.pause()
            return True
        if expression is JS_SEEK:
            self.video.seek(float(arg[0]))
            return True
        raise AssertionError(f"假 page 收到未知脚本：{expression[:60]}")


class FakeAdapter:
    """假适配器：脚本控制进度与干扰，不碰页面。"""

    id = "fake"
    display_name = "假适配器"
    url_hints: tuple[str, ...] = ()
    probe_markers: tuple[str, ...] = ()
    exclusive = False

    def __init__(
        self,
        *,
        progress_fn: Any = None,
        overlay_fn: Any = None,
        active: bool = True,
        activate_error: Exception | None = None,
    ) -> None:
        self._progress_fn = progress_fn or (lambda: 0.0)
        self._overlay_fn = overlay_fn or (lambda: ())
        self.active = active
        self.activate_error = activate_error
        self.activate_calls = 0
        self.progress_calls = 0
        self.overlay_calls = 0

    async def catalog(self, page: Any) -> Any:
        raise NotImplementedError("播放内核单测不需要目录采集")

    async def activate(self, page: Any, lesson: Lesson) -> None:
        self.activate_calls += 1
        if self.activate_error is not None:
            raise self.activate_error

    async def is_active(self, page: Any, lesson: Lesson) -> bool:
        return self.active

    async def progress(self, page: Any, lesson: Lesson | None = None) -> PlatformProgress:
        self.progress_calls += 1
        percent = self._progress_fn()
        if percent is None:
            return PlatformProgress()
        return PlatformProgress(lesson_percent=float(percent), source=ProgressSource.DOM)

    async def overlays(self, page: Any) -> tuple[Overlay, ...]:
        self.overlay_calls += 1
        return tuple(self._overlay_fn())


LESSON = Lesson(index=0, title="1.1.1 判别式/生成式AI", level=3, duration_s=10.0)


def make_config(clock: FakeClock, **overrides: Any) -> PlaybackConfig:
    """测试用配置：默认把每个超时压到毫秒级（但时钟是虚拟的，真实耗时仍是 0）。"""
    defaults: dict[str, Any] = {
        "mute": True,
        "rate": 1.8,
        "poll_s": 0.05,
        "stall_s": 0.5,
        "confirm_s": 0.1,
        "overlay_wait_s": 0.3,
        "activation_timeout_s": 0.2,
        "video_ready_timeout_s": 0.1,
        "clock": clock.now,
        "sleep": clock.sleep,
    }
    defaults.update(overrides)
    return PlaybackConfig(**defaults)


async def _play(
    clock: FakeClock,
    video: FakeVideo | None,
    adapter: FakeAdapter,
    sink: MemorySink,
    **kwargs: Any,
) -> LessonOutcome:
    """跑一次 learn_lesson（默认 LESSON；config 参数走 kwargs）。"""
    lesson = kwargs.pop("lesson", LESSON)
    config = make_config(clock, **kwargs)
    return await learn_lesson(FakeVideoPage(video), adapter, lesson, config, sink)


# =============================================================================
# 1. 正常完成
# =============================================================================


async def test_platform_100_completes_immediately(event_sink: MemorySink) -> None:
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    clock.on_tick(video.tick)
    adapter = FakeAdapter(progress_fn=lambda: 100.0)

    outcome = await _play(clock, video, adapter, event_sink)

    assert outcome.status is LessonStatus.COMPLETED
    assert outcome.ok is True
    assert outcome.platform_progress == 100.0
    assert outcome.retries == 0
    assert outcome.duration_s == 10.0
    assert event_sink.kinds() == ("lesson.start", "lesson.done")
    done = event_sink.events[-1]
    assert isinstance(done, LessonDone)
    assert done.platform_progress == 100.0 and done.duration_s == 10.0
    # 静音 + 倍速真的下发到了播放器（需求 C1）
    assert video.muted is True
    assert video.playback_rate == pytest.approx(1.8)
    assert video.play_calls == 1


# =============================================================================
# 2. 65% 死循环：有界重试后放弃（上游最大坑）
# =============================================================================


async def test_65_percent_loop_is_bounded_not_infinite(event_sink: MemorySink) -> None:
    """播完只记 65%、每次回退只 +1%：回退 1 次后必须停（不再死循环）。"""
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    clock.on_tick(video.tick)

    def progress() -> float:
        return float(min(100, 65 + max(0, video.reached_end - 1)))

    adapter = FakeAdapter(progress_fn=progress)
    config = make_config(clock)

    outcome = await _play(clock, video, adapter, event_sink)

    assert outcome.status is LessonStatus.FAILED_PROGRESS
    assert outcome.retries == 1
    assert outcome.retries <= config.retry_budget
    assert outcome.platform_progress == pytest.approx(66.0)
    # 只回退一次：进度 +1% < 有效进展门槛（5 个百分点），不允许再回退
    assert len(video.seek_calls) == 1
    assert video.seek_calls[0] == pytest.approx(4.5)  # 10s * 65% - 2s 余量
    retries = [event for event in event_sink if isinstance(event, LessonRetry)]
    assert len(retries) == 1
    assert retries[0].attempt == 1 and retries[0].budget_left == 2
    failed = event_sink.events[-1]
    assert isinstance(failed, LessonFailed)
    assert failed.reason is FailureReason.PROGRESS_REGRESSED
    assert "有效进展" in (failed.detail or "")


async def test_retry_then_platform_reaches_100(event_sink: MemorySink) -> None:
    """播完 65%，回退重播后平台补到 100 → COMPLETED，且 lesson.retry 有记录。"""
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    clock.on_tick(video.tick)

    def progress() -> float:
        return 65.0 if not video.seek_calls else 100.0

    adapter = FakeAdapter(progress_fn=progress)
    outcome = await _play(clock, video, adapter, event_sink)

    assert outcome.status is LessonStatus.COMPLETED
    assert outcome.retries == 1
    # T27：心跳（lesson.progress）会插在中间；这里只断言课时级事件顺序。
    kinds = tuple(kind for kind in event_sink.kinds() if kind != "lesson.progress")
    assert kinds == ("lesson.start", "lesson.retry", "lesson.done")
    retry = next(event for event in event_sink if isinstance(event, LessonRetry))
    assert retry.attempt == 1
    assert "回退" in retry.reason
    assert len(video.seek_calls) == 1


# =============================================================================
# 2b. 视频到末尾后的确认窗口（需求 C8）：复读补到 100 就不再回退
# =============================================================================


async def test_confirm_window_completes_when_platform_catches_up(
    event_sink: MemorySink,
) -> None:
    """视频播完时平台还是 65%，``confirm_s`` 窗口内补到 100 → COMPLETED，不回退。"""
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    clock.on_tick(video.tick)

    def progress() -> float:
        # 平台上报有延迟：视频真正 ended 之后才补到 100
        return 100.0 if video.ended else 65.0

    adapter = FakeAdapter(progress_fn=progress)
    outcome = await _play(clock, video, adapter, event_sink, confirm_s=0.3)

    assert outcome.status is LessonStatus.COMPLETED
    assert outcome.retries == 0
    assert video.seek_calls == []
    assert "lesson.retry" not in event_sink.kinds()
    assert event_sink.kinds()[-1] == "lesson.done"


# =============================================================================
# 2c. 回退预算的上界：进展一直够但始终不满 100% 时，回退次数卡在 retry_budget
# =============================================================================


async def test_retry_budget_caps_total_retries(event_sink: MemorySink) -> None:
    """每次回退都有 ≥5 个百分点有效进展，但平台始终不到 100 → 回退次数 = retry_budget。"""
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    clock.on_tick(video.tick)

    def progress() -> float:
        # 每播完一轮 +7 个百分点：永远够「有效进展」，但永远到不了 100
        return float(min(99, 65 + 7 * video.reached_end))

    adapter = FakeAdapter(progress_fn=progress)
    config = make_config(clock, retry_budget=3)
    outcome = await _play(clock, video, adapter, event_sink)

    assert outcome.status is LessonStatus.FAILED_PROGRESS
    assert outcome.retries == config.retry_budget
    assert len(video.seek_calls) == config.retry_budget
    retries = [event for event in event_sink if isinstance(event, LessonRetry)]
    assert [event.attempt for event in retries] == [1, 2, 3]
    assert [event.budget_left for event in retries] == [2, 1, 0]

# =============================================================================
# 3. 停滞：play 恢复有界，失败有结论
# =============================================================================


async def test_stall_fails_after_bounded_play_recovery(event_sink: MemorySink) -> None:
    clock = FakeClock()
    video = FakeVideo(duration=100.0)
    video.freeze_after_s = 1.0  # 播到 1s 卡住（currentTime 不再动）
    clock.on_tick(video.tick)

    def progress() -> float:
        return min(100.0, video.current_time / video.duration * 100.0)

    adapter = FakeAdapter(progress_fn=progress)
    config = make_config(clock)

    outcome = await _play(clock, video, adapter, event_sink)

    assert outcome.status is LessonStatus.FAILED_STALL
    assert outcome.retries == 0
    # 首次 play + 恢复尝试 2 次（有界）
    assert video.play_calls == 1 + config.recover_attempts
    # 虚拟时间：播 1s + 停滞 0.5s + 恢复探测 0.2s，远小于任何真实卡死
    assert outcome.elapsed_s < 10.0
    failed = event_sink.events[-1]
    assert isinstance(failed, LessonFailed)
    assert failed.reason is FailureReason.STALLED
    assert "currentTime" in (failed.detail or "")


# =============================================================================
# 3b. 进度震荡（39↔40）与零预算：都不允许回退
# =============================================================================


async def test_progress_oscillation_never_retries_twice(event_sink: MemorySink) -> None:
    """回退后平台进度反而掉回更低（39↔40 震荡）：有效进展为负，立即放弃。"""
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    clock.on_tick(video.tick)

    def progress() -> float:
        # 第一次播完 40%；回退重播后反而只记 39%
        return 40.0 if not video.seek_calls else 39.0

    adapter = FakeAdapter(progress_fn=progress)
    outcome = await _play(clock, video, adapter, event_sink)

    assert outcome.status is LessonStatus.FAILED_PROGRESS
    assert outcome.retries == 1
    assert len(video.seek_calls) == 1
    assert outcome.platform_progress == pytest.approx(39.0)
    assert isinstance(event_sink.events[-1], LessonFailed)


async def test_zero_retry_budget_fails_without_seeking(event_sink: MemorySink) -> None:
    """``retry_budget=0``：预算注入生效，一次都不回退。"""
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    clock.on_tick(video.tick)
    adapter = FakeAdapter(progress_fn=lambda: 65.0)

    outcome = await _play(clock, video, adapter, event_sink, retry_budget=0)

    assert outcome.status is LessonStatus.FAILED_PROGRESS
    assert outcome.retries == 0
    assert video.seek_calls == []
    assert "lesson.retry" not in event_sink.kinds()


async def test_unreadable_platform_progress_fails_with_clear_reason(
    event_sink: MemorySink,
) -> None:
    """适配器读不到进度（返回 None）：不抛异常、不回退，给可读原因。"""
    clock = FakeClock()
    video = FakeVideo(duration=2.0)
    clock.on_tick(video.tick)
    adapter = FakeAdapter(progress_fn=lambda: None)

    outcome = await _play(clock, video, adapter, event_sink)

    assert outcome.status is LessonStatus.FAILED_PROGRESS
    assert outcome.platform_progress is None
    assert "读不到平台进度" in outcome.reason
    assert video.seek_calls == []
    assert adapter.progress_calls > 0


# =============================================================================
# 4. 干扰：human.required + 有上限等待
# =============================================================================

CAPTCHA = Overlay(
    kind=OverlayKind.CAPTCHA,
    handle=".yidun_popup .yidun_modal",
    detail="易盾安全验证（turing.captcha.gtimg.com）",
    blocking=True,
)


async def test_overlay_timeout_interrupts_with_human_required(event_sink: MemorySink) -> None:
    """干扰一直不消失：发 human.required，等满 overlay_wait_s 后 INTERRUPTED_OVERLAY。"""
    clock = FakeClock()
    video = FakeVideo(duration=100.0)
    clock.on_tick(video.tick)
    adapter = FakeAdapter(progress_fn=lambda: 12.0, overlay_fn=lambda: (CAPTCHA,))

    outcome = await _play(clock, video, adapter, event_sink)

    assert outcome.status is LessonStatus.INTERRUPTED_OVERLAY
    kinds = event_sink.kinds()
    assert kinds[0] == "lesson.start"
    assert "overlay.detected" in kinds
    assert "human.required" in kinds
    assert kinds[-1] == "lesson.failed"
    human = next(event for event in event_sink if isinstance(event, HumanRequired))
    assert human.timeout_s == pytest.approx(0.3)
    assert "captcha" in human.reason
    assert outcome.elapsed_s == pytest.approx(0.3, abs=0.2)
    failed = event_sink.events[-1]
    assert isinstance(failed, LessonFailed)
    assert failed.reason is FailureReason.HUMAN_TIMEOUT


async def test_overlay_clears_then_playback_resumes(event_sink: MemorySink) -> None:
    """干扰出现后被人处理掉：恢复播放并最终 COMPLETED。"""
    clock = FakeClock()
    video = FakeVideo(duration=100.0)
    clock.on_tick(video.tick)

    def overlays() -> tuple[Overlay, ...]:
        return (CAPTCHA,) if clock.now() < 0.2 else ()

    def progress() -> float:
        # T24：起播时平台不是 100%（否则起播前跳会把视频直接跳到末尾，
        # 测不到「干扰消失后恢复播放」这条路径）；干扰消失后平台记到 100%。
        return 54.0 if clock.now() < 0.2 else 100.0

    adapter = FakeAdapter(progress_fn=progress, overlay_fn=overlays)

    outcome = await _play(clock, video, adapter, event_sink)

    assert outcome.status is LessonStatus.COMPLETED
    kinds = event_sink.kinds()
    assert "overlay.detected" in kinds and "human.required" in kinds
    assert kinds[-1] == "lesson.done"
    assert video.play_calls >= 2  # 首次播放 + 干扰消失后恢复播放


# =============================================================================
# 5. 进入阶段失败
# =============================================================================


async def test_activation_timeout_fails_activation(event_sink: MemorySink) -> None:
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    clock.on_tick(video.tick)
    adapter = FakeAdapter(active=False, progress_fn=lambda: 0.0)

    outcome = await _play(clock, video, adapter, event_sink)

    assert outcome.status is LessonStatus.FAILED_ACTIVATION
    assert adapter.activate_calls == 1
    assert adapter.progress_calls == 0  # 没进播放阶段
    assert outcome.elapsed_s < 1.0
    failed = event_sink.events[-1]
    assert isinstance(failed, LessonFailed)
    assert failed.reason is FailureReason.ACTIVATE_TIMEOUT


async def test_activation_error_is_classified_not_raised(event_sink: MemorySink) -> None:
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    clock.on_tick(video.tick)
    adapter = FakeAdapter(activate_error=RuntimeError("点不中课时节点"))

    outcome = await _play(clock, video, adapter, event_sink)

    assert outcome.status is LessonStatus.FAILED_ACTIVATION
    assert "点不中课时节点" in outcome.reason
    assert isinstance(event_sink.events[-1], LessonFailed)


async def test_video_never_ready_fails_player(event_sink: MemorySink) -> None:
    """页面上没有 ``<video>``：限时等待后 FAILED_PLAYER（上游 F3/F8 的显式化）。"""
    clock = FakeClock()
    adapter = FakeAdapter(progress_fn=lambda: 0.0)

    outcome = await _play(clock, None, adapter, event_sink)

    assert outcome.status is LessonStatus.FAILED_PLAYER
    assert adapter.progress_calls == 0
    assert outcome.elapsed_s < 1.0
    failed = event_sink.events[-1]
    assert isinstance(failed, LessonFailed)
    assert failed.reason is FailureReason.PLAYBACK_ERROR


# =============================================================================
# 6. 切课：duration 变了要复位基准（上游 #193）
# =============================================================================


class SwitchedVideo(FakeVideo):
    """模拟 SPA 复用播放器：播到 2s 时换源（duration 10 → 5，位置回 0）。"""

    def __init__(self) -> None:
        super().__init__(duration=10.0)
        self.switched = False

    def tick(self, elapsed: float) -> None:
        super().tick(elapsed)
        if not self.switched and self.current_time >= 2.0:
            self.switched = True
            self.duration = 5.0
            self.current_time = 0.0


async def test_duration_change_resets_baseline_and_reapplies_settings(
    event_sink: MemorySink,
) -> None:
    clock = FakeClock()
    video = SwitchedVideo()
    clock.on_tick(video.tick)
    page = FakeVideoPage(video)

    def progress() -> float:
        return min(100.0, video.current_time / video.duration * 100.0)

    adapter = FakeAdapter(progress_fn=progress)
    outcome = await learn_lesson(page, adapter, LESSON, make_config(clock), event_sink)

    assert video.switched is True
    assert outcome.status is LessonStatus.COMPLETED
    assert outcome.duration_s == 5.0  # 用的是新 duration，不是切课前的 10s
    assert page.settings_calls == 2  # 首次 + duration 变化后重新下发静音/倍速


# =============================================================================
# 7. 配置：生产默认值真实、倍速夹紧、非法值拒绝
# =============================================================================


def test_config_defaults_and_rate_clamp() -> None:
    config = PlaybackConfig()
    assert config.mute is True
    assert config.rate == 1.8
    assert (config.stall_s, config.poll_s, config.confirm_s) == (120.0, 0.5, 5.0)
    assert config.retry_budget == 3
    assert config.progress_gain_threshold == 5.0
    assert config.overlay_wait_s == 300.0
    assert config.activation_timeout_s == 15.0
    assert config.seek_back_margin_s == 2.0
    assert PlaybackConfig(rate=9.0).rate == 1.8
    assert PlaybackConfig(rate=0.1).rate == 0.5
    # T19 自适应倍速对齐的生产默认值：开启 + 20/8 迟滞 + 降速档 1.0
    assert config.adaptive_rate is True
    assert (config.catch_up_high, config.catch_up_low) == (20.0, 8.0)
    assert config.catch_up_rate == 1.0
    assert PlaybackConfig(catch_up_rate=9.0).catch_up_rate == 1.8  # 降速档同样夹进 0.5~1.8
    # T22 起播对齐的生产默认值：开启 + 10s 容差
    assert config.start_align is True
    assert config.start_align_tolerance_s == 10.0
    # T27 进度心跳：与诊断行同频的生产默认值 5s
    assert config.progress_interval_s == 5.0
    # 控制注入默认关闭：M1 单独使用时行为与以前完全一致（不查任何外部标志）
    assert config.should_stop is None
    assert config.on_poll is None
    with pytest.raises(ValueError):
        PlaybackConfig(poll_s=0)
    with pytest.raises(ValueError):
        PlaybackConfig(retry_budget=-1)
    with pytest.raises(ValueError):
        PlaybackConfig(progress_gain_threshold=-1.0)
    # 迟滞区间必须 high > low（相等会让降速/恢复每 poll 来回横跳）
    with pytest.raises(ValueError):
        PlaybackConfig(catch_up_high=8.0, catch_up_low=8.0)
    with pytest.raises(ValueError):
        PlaybackConfig(catch_up_low=-1.0)
    with pytest.raises(ValueError):
        PlaybackConfig(start_align_tolerance_s=-1.0)
    with pytest.raises(ValueError):
        PlaybackConfig(progress_interval_s=0)


# =============================================================================
# 8. 所有等待都有上限：整组场景真实耗时 < 2s
# =============================================================================


async def test_every_wait_is_bounded_wall_clock_under_two_seconds() -> None:
    """把各超时压到 0.05~0.3s + 虚拟时钟：5 个最坏场景合计真实耗时 < 2s。"""
    started = time.perf_counter()
    statuses: list[LessonStatus] = []

    # (a) 停滞：上限 stall_s + 恢复探测
    clock = FakeClock()
    video = FakeVideo(duration=100.0)
    video.freeze_after_s = 0.5
    clock.on_tick(video.tick)
    adapter = FakeAdapter(progress_fn=lambda: 1.0)
    statuses.append((await _play(clock, video, adapter, MemorySink())).status)

    # (b) 干扰：上限 overlay_wait_s
    clock = FakeClock()
    video = FakeVideo(duration=100.0)
    clock.on_tick(video.tick)
    adapter = FakeAdapter(progress_fn=lambda: 1.0, overlay_fn=lambda: (CAPTCHA,))
    statuses.append((await _play(clock, video, adapter, MemorySink())).status)

    # (c) 激活：上限 activation_timeout_s
    clock = FakeClock()
    adapter = FakeAdapter(active=False)
    statuses.append((await _play(clock, FakeVideo(), adapter, MemorySink())).status)

    # (d) 播放器就绪：上限 video_ready_timeout_s
    clock = FakeClock()
    adapter = FakeAdapter(progress_fn=lambda: 0.0)
    statuses.append((await _play(clock, None, adapter, MemorySink())).status)

    # (e) 播完但进度上不去：上限 confirm_s + 回退预算
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    clock.on_tick(video.tick)
    adapter = FakeAdapter(progress_fn=lambda: 65.0)
    statuses.append((await _play(clock, video, adapter, MemorySink())).status)

    assert statuses == [
        LessonStatus.FAILED_STALL,
        LessonStatus.INTERRUPTED_OVERLAY,
        LessonStatus.FAILED_ACTIVATION,
        LessonStatus.FAILED_PLAYER,
        LessonStatus.FAILED_PROGRESS,
    ]
    assert time.perf_counter() - started < 2.0


# =============================================================================
# 9. 控制注入（B9）：should_stop 课时内即时生效、on_poll 每轮回调
# =============================================================================


async def test_should_stop_aborts_within_two_polls_and_pauses_video(
    event_sink: MemorySink,
) -> None:
    """第 3 次读平台进度后置位 should_stop：1~2 个 poll 内退出、ABORTED、停住视频。

    ABORTED **不是失败**：不发 lesson.failed（不计失败统计），这是与 FAILED_* 的核心区别。
    """
    clock = FakeClock()
    video = FakeVideo(duration=100.0)
    clock.on_tick(video.tick)
    page = FakeVideoPage(video)
    adapter = FakeAdapter(progress_fn=lambda: min(99.0, video.current_time))

    def should_stop() -> bool:
        # 播放到第 3 个 poll（第 3 次读平台进度）后由上层置位
        return adapter.progress_calls >= 3

    outcome = await learn_lesson(
        page, adapter, LESSON, make_config(clock, should_stop=should_stop), event_sink
    )

    assert outcome.status is LessonStatus.ABORTED
    assert outcome.ok is False
    assert outcome.aborted is True
    assert adapter.progress_calls == 3  # 命中后下一个 poll 就退出，不再读进度
    assert video.paused is True  # 优雅收尾：停住视频
    assert video.pause_calls == 1 and page.pause_requests == 1
    assert 0.0 < (outcome.platform_progress or 0.0) < 100.0
    assert "中止" in outcome.reason
    # ABORTED 不发课时终态事件：既不是完成也不是失败（T27 的进度心跳不算终态）
    assert tuple(kind for kind in event_sink.kinds() if kind != "lesson.progress") == ("lesson.start",)


async def test_should_stop_before_playback_is_aborted_not_activation_failure(
    event_sink: MemorySink,
) -> None:
    """课时一开始就叫停：ABORTED，而不是 FAILED_ACTIVATION / FAILED_PLAYER。"""
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    clock.on_tick(video.tick)
    adapter = FakeAdapter(progress_fn=lambda: 0.0)

    outcome = await _play(clock, video, adapter, event_sink, should_stop=lambda: True)

    assert outcome.status is LessonStatus.ABORTED
    assert adapter.activate_calls == 0 and adapter.progress_calls == 0
    assert video.play_calls == 0
    assert event_sink.kinds() == ("lesson.start",)


async def test_should_stop_during_overlay_wait_aborts_not_fails(
    event_sink: MemorySink,
) -> None:
    """干扰等待期间叫停：ABORTED，不是 INTERRUPTED_OVERLAY（人工超时才是失败）。"""
    clock = FakeClock()
    video = FakeVideo(duration=100.0)
    clock.on_tick(video.tick)
    adapter = FakeAdapter(progress_fn=lambda: 12.0, overlay_fn=lambda: (CAPTCHA,))

    def should_stop() -> bool:
        return adapter.overlay_calls >= 2

    outcome = await _play(clock, video, adapter, event_sink, should_stop=should_stop)

    assert outcome.status is LessonStatus.ABORTED
    kinds = event_sink.kinds()
    assert "human.required" in kinds  # 干扰已被识别（事件照常发出）
    assert "lesson.failed" not in kinds  # 但控制中止不算失败
    assert adapter.overlay_calls == 2
    assert video.paused is True


async def test_should_stop_during_confirm_window_aborts_without_retry(
    event_sink: MemorySink,
) -> None:
    """播完后的确认窗口内叫停：ABORTED，不回退重播、不判 FAILED_PROGRESS。"""
    clock = FakeClock()
    video = FakeVideo(duration=0.2)
    clock.on_tick(video.tick)
    adapter = FakeAdapter(progress_fn=lambda: 65.0)
    ended_polls = 0

    def should_stop() -> bool:
        nonlocal ended_polls
        if video.ended:
            ended_polls += 1
        return ended_polls >= 2  # 到末尾后再过一个 poll：确认窗口内

    outcome = await _play(clock, video, adapter, event_sink, should_stop=should_stop)

    assert outcome.status is LessonStatus.ABORTED
    assert video.ended is True
    assert video.seek_calls == []  # 没有回退重播
    kinds = event_sink.kinds()
    assert "lesson.retry" not in kinds
    assert "lesson.failed" not in kinds


async def test_on_poll_is_called_every_poll_cycle(event_sink: MemorySink) -> None:
    """on_poll 每个轮询周期回调一次（上层用它累计时长/心跳）。"""
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    clock.on_tick(video.tick)
    reads = 0

    def progress() -> float:
        nonlocal reads
        reads += 1
        return 100.0 if reads >= 3 else 50.0

    ticks: list[float] = []
    outcome = await _play(
        clock,
        video,
        FakeAdapter(progress_fn=progress),
        event_sink,
        on_poll=lambda: ticks.append(clock.now()),
    )

    assert outcome.status is LessonStatus.COMPLETED
    assert reads == 3
    assert len(ticks) >= reads  # 每个轮询周期都有回调（含完成那一轮）
    assert ticks == sorted(ticks)


async def test_control_callback_errors_do_not_break_playback(
    event_sink: MemorySink,
) -> None:
    """回调抛异常只记 warning：should_stop 按未请求处理、on_poll 不影响播放。"""
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    clock.on_tick(video.tick)

    def boom_stop() -> bool:
        raise RuntimeError("should_stop 炸了")

    def boom_poll() -> None:
        raise RuntimeError("on_poll 炸了")

    outcome = await _play(
        clock,
        video,
        FakeAdapter(progress_fn=lambda: 100.0),
        event_sink,
        should_stop=boom_stop,
        on_poll=boom_poll,
    )

    assert outcome.status is LessonStatus.COMPLETED


# =============================================================================
# 10. T19 自适应倍速对齐：lag 超阈值降速、平台追上恢复、不再靠回退重播
# =============================================================================


class RateAwareVideo(FakeVideo):
    """按 playbackRate 推进的假 video（T19：降速必须真的让视频慢下来）。"""

    def tick(self, elapsed: float) -> None:
        if self.frozen or self.paused or self.ended:
            return
        step = max(0.0, elapsed) * float(self.playback_rate or 1.0)
        self.current_time = min(self.duration, self.current_time + step)
        if self.freeze_after_s is not None and self.current_time >= self.freeze_after_s:
            self.current_time = self.freeze_after_s
            self.frozen = True
            self.paused = True
            return
        if self.current_time >= self.duration:
            self.ended = True
            self.paused = True
            self.reached_end += 1


class RateTracePage(FakeVideoPage):
    """假 page + 记录每次静音/倍速下发（T19 要断言 set_rate 的调用与读回值）。"""

    def __init__(self, video: FakeVideo, clock: FakeClock) -> None:
        super().__init__(video)
        self.clock = clock
        self.applied: list[tuple[float, float]] = []

    async def evaluate(self, expression: str, arg: Any = None) -> Any:
        if expression is JS_APPLY_SETTINGS:
            self.applied.append((self.clock.now(), float(arg[1])))
        return await super().evaluate(expression, arg)

    @property
    def applied_rates(self) -> list[float]:
        return [rate for _, rate in self.applied]


def _wall_clock_progress(clock: FakeClock, duration: float) -> Any:
    """平台进度模型：按墙钟记（真机 09:03:51 t=372s/98% 却只有 54% 的形态）。"""
    return lambda: min(100.0, clock.now() / duration * 100.0)


class CatchUpPlatform:
    """平台进度模型（真机形态）：平时按墙钟记，降速后才「补报」并把进度接到视频上。

    依据：真机 09:05:43 平台 80%、09:05:50 却直接读到 100%（aria-valuenow 不是实时值，
    会跳变）；这里把「降速后补报、追平后按内容计」建成可复现的假平台。
    """

    def __init__(self, clock: FakeClock, video: FakeVideo) -> None:
        self.clock = clock
        self.video = video
        self.reported = 0.0
        self.last = 0.0
        self.synced = False

    def percent(self) -> float:
        now = self.clock.now()
        duration = self.video.duration
        wall_pct = min(100.0, now / duration * 100.0)
        pos_pct = min(100.0, self.video.current_time / duration * 100.0)
        # T22 起播对齐会在 t=0 先读一次进度：此时还没下发倍速（rate 仍是初始 1.0），
        # 这次读不能算「降速后补报」，否则假平台一上来就切到「按内容计」模式。
        if now > 0.0 and (self.video.playback_rate or 1.0) <= 1.0 + 1e-9:
            self.synced = True  # 降速后平台补报：aria-valuenow 直接跳到视频进度
        if self.synced:
            self.reported = max(self.reported, pos_pct)
        else:
            self.reported = max(self.reported, wall_pct)
        self.last = now
        return min(100.0, max(0.0, self.reported))


async def test_lag_over_high_slows_down_and_reads_back(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """lag 超过 catch_up_high：目标倍速降到 catch_up_rate（1.0），且读回值确认生效。"""
    clock = FakeClock()
    video = RateAwareVideo(duration=20.0)
    clock.on_tick(video.tick)
    page = RateTracePage(video, clock)
    adapter = FakeAdapter(progress_fn=_wall_clock_progress(clock, video.duration))

    with caplog.at_level(logging.INFO, logger="core.playback.lesson_runner"):
        # retry_budget=0：只验证「降速」，不让后面的回退重播掺进来
        outcome = await learn_lesson(
            page, adapter, LESSON, make_config(clock, retry_budget=0), MemorySink()
        )

    # 视频在 1.0 倍速下播完时平台只到 80%（墙钟模型），不回退（预算 0）→ 失败结论
    assert outcome.status is LessonStatus.FAILED_PROGRESS
    # 首次下发目标倍速 1.8；lag 到 20 时降速到 1.0；读回也是 1.0（不是只「下发成功」）
    assert page.applied_rates[0] == pytest.approx(1.8)
    assert page.applied_rates[-1] == pytest.approx(1.0)
    assert video.playback_rate == pytest.approx(1.0)
    # 降速只发生一次：自愈不会把主动降速当成「被平台重置」又拉回 1.8
    assert sum(1 for rate in page.applied_rates if abs(rate - 1.0) < 1e-6) == 1
    assert all(abs(rate - 1.0) < 1e-6 for rate in page.applied_rates[1:])
    # 降速 INFO 带原因（lag 与阈值都能从日志回溯）
    aligned = [record.getMessage() for record in caplog.records if "倍速对齐" in record.getMessage()]
    assert any("临时降速" in line and "lag=" in line for line in aligned), aligned


async def test_lag_back_under_low_restores_target_rate(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """降速后平台追上来（lag <= catch_up_low）：恢复目标倍速 1.8，且读回确认。"""
    clock = FakeClock()
    video = RateAwareVideo(duration=20.0)
    clock.on_tick(video.tick)
    page = RateTracePage(video, clock)
    state = {"slow_at": 0.0, "reported": 0.0}

    def progress() -> float:
        now = clock.now()
        duration = video.duration
        wall_pct = min(100.0, now / duration * 100.0)
        if (video.playback_rate or 1.0) <= 1.0 + 1e-9:
            if state["slow_at"] == 0.0:
                state["slow_at"] = now
            # 平台侧补报：降速后按 1.5 倍墙钟速度追赶（真机 80% → 100% 的跳变形态）
            bonus = min(wall_pct, 1.5 * (now - state["slow_at"]) / duration * 100.0)
            state["reported"] = max(state["reported"], wall_pct + bonus)
        else:
            state["reported"] = max(state["reported"], wall_pct)
        return min(100.0, state["reported"])

    adapter = FakeAdapter(progress_fn=progress)

    def should_stop() -> bool:
        # 恢复 1.8（第 3 次下发）后立刻收尾：本用例只验证「降速 → 恢复」这条链
        return sum(1 for rate in page.applied_rates if abs(rate - 1.8) < 1e-6) >= 2

    with caplog.at_level(logging.INFO, logger="core.playback.lesson_runner"):
        outcome = await learn_lesson(
            page, adapter, LESSON, make_config(clock, should_stop=should_stop), MemorySink()
        )

    assert outcome.status is LessonStatus.ABORTED
    assert [round(rate, 2) for rate in page.applied_rates] == [1.8, 1.0, 1.8]
    assert video.playback_rate == pytest.approx(1.8)  # 读回值确实回到了目标倍速
    aligned = [record.getMessage() for record in caplog.records if "倍速对齐" in record.getMessage()]
    assert any("临时降速" in line for line in aligned), aligned
    assert any("恢复目标倍速" in line for line in aligned), aligned


async def test_slowing_down_avoids_all_retries(event_sink: MemorySink) -> None:
    """平台在降速后会补报：整节只靠降速追平，一次回退重播都不触发。"""
    clock = FakeClock()
    video = RateAwareVideo(duration=20.0)
    clock.on_tick(video.tick)
    page = RateTracePage(video, clock)
    platform = CatchUpPlatform(clock, video)
    adapter = FakeAdapter(progress_fn=platform.percent)

    outcome = await learn_lesson(page, adapter, LESSON, make_config(clock), event_sink)

    assert outcome.status is LessonStatus.COMPLETED
    assert outcome.retries == 0
    assert video.seek_calls == []  # 没有 seek，就没有「回退重播」
    assert "lesson.retry" not in event_sink.kinds()
    # 确实靠降速救回来的：整节至少降过一次速
    assert any(abs(rate - 1.0) < 1e-6 for rate in page.applied_rates)


async def test_diagnostic_line_has_lag_field(caplog: pytest.LogCaptureFixture) -> None:
    """运行期诊断行固定带 lag=，且视频确实跑在前面时 lag 为正（不是恒 0 的假字段）。"""
    clock = FakeClock()
    video = RateAwareVideo(duration=20.0)
    clock.on_tick(video.tick)
    page = RateTracePage(video, clock)
    adapter = FakeAdapter(progress_fn=_wall_clock_progress(clock, video.duration))

    with caplog.at_level(logging.INFO, logger="core.playback.lesson_runner"):
        await learn_lesson(
            page, adapter, LESSON, make_config(clock, retry_budget=0), MemorySink()
        )

    pattern = re.compile(
        r"^rate=1\.\d\d lag=-?\d+\.\d paused=(?:True|False) "
        r"t=\d+\.\d/\d+\.\d platform=\d+\.\d%$"
    )
    lines = [record.getMessage() for record in caplog.records if pattern.match(record.getMessage())]
    assert lines, [record.getMessage() for record in caplog.records]
    assert any(re.search(r"lag=(?:[1-9]\d*\.\d)", line) for line in lines), lines

async def test_lesson_progress_heartbeat_is_throttled_and_carries_readings(
    event_sink: MemorySink,
) -> None:
    """T27：lesson.progress 与诊断行同位置、按 progress_interval_s 节流，字段是真实读数。"""
    clock = FakeClock()
    video = FakeVideo(duration=20.0)
    clock.on_tick(video.tick)
    adapter = FakeAdapter(
        progress_fn=lambda: min(100.0, video.current_time / video.duration * 100.0)
    )

    outcome = await _play(
        clock,
        video,
        adapter,
        event_sink,
        poll_s=0.5,
        diagnostic_interval_s=5.0,
        progress_interval_s=5.0,
        stall_s=5.0,
    )

    assert outcome.status is LessonStatus.COMPLETED
    progress = [event for event in event_sink.events if event.kind == "lesson.progress"]
    # 20s / 1.8x ≈ 11s 播放，5s 一条 → 2~4 条；不是每 poll（~22 条）一条
    assert 2 <= len(progress) <= 4, progress
    first = progress[0]
    assert first.lesson_index == LESSON.index
    assert first.lesson_title == LESSON.title
    assert first.current_time_s is not None and first.current_time_s >= 0.0
    assert first.duration_s == pytest.approx(20.0)
    assert first.rate == pytest.approx(1.8)
    assert first.lag is not None
    # 平台到 100% 的那轮不发心跳（终态 lesson.done 带 100%，避免同一秒重复刷屏）
    assert all(
        event.platform_progress is None or event.platform_progress < 100.0
        for event in progress
    )
    # 真终态事件仍然只有一条 lesson.done（心跳不替代终态）
    assert event_sink.kinds().count("lesson.done") == 1


async def test_adaptive_rate_off_keeps_legacy_fixed_rate_behavior(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """adaptive_rate=False：回到 T16 的固定倍速（lag 再大也不降速），诊断格式不变。"""
    clock = FakeClock()
    video = RateAwareVideo(duration=20.0)
    clock.on_tick(video.tick)
    page = RateTracePage(video, clock)
    adapter = FakeAdapter(progress_fn=_wall_clock_progress(clock, video.duration))

    with caplog.at_level(logging.INFO, logger="core.playback.lesson_runner"):
        outcome = await learn_lesson(
            page,
            adapter,
            LESSON,
            make_config(clock, adaptive_rate=False, retry_budget=0),
            MemorySink(),
        )

    assert outcome.status is LessonStatus.FAILED_PROGRESS
    assert page.applied_rates == [pytest.approx(1.8)]  # 只有起播那一次下发
    assert video.playback_rate == pytest.approx(1.8)
    assert not [record for record in caplog.records if "倍速对齐" in record.getMessage()]
    # 关掉开关不改变诊断格式：lag= 仍然在
    assert any("lag=" in record.getMessage() for record in caplog.records)


# =============================================================================
# 11. T22 起播对齐：按平台进度把「上次播放位置」拉回来
# =============================================================================

#: 诊断行正则（与 format_diagnostic 的固定格式一致，只取 lag 数值）
_DIAGNOSTIC_RE = re.compile(
    r"^rate=\d\.\d\d lag=(-?\d+\.\d) paused=(?:True|False) "
    r"t=(\d+\.\d)/(\d+\.\d) platform=\d+\.\d%$"
)


def _alignment_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    """日志里所有「起播对齐」行（T22 唯一能回溯「有没有对齐」的凭据）。"""
    return [
        record.getMessage() for record in caplog.records if "起播对齐" in record.getMessage()
    ]


def _diagnostic_lags(caplog: pytest.LogCaptureFixture) -> list[float]:
    """从诊断行里按打印顺序取出 lag 数值。"""
    lags: list[float] = []
    for record in caplog.records:
        match = _DIAGNOSTIC_RE.match(record.getMessage())
        if match:
            lags.append(float(match.group(1)))
    return lags


def _diagnostic_positions(caplog: pytest.LogCaptureFixture) -> list[float]:
    """从诊断行里按打印顺序取出 currentTime（t=... 的第一个数）。"""
    positions: list[float] = []
    for record in caplog.records:
        match = _DIAGNOSTIC_RE.match(record.getMessage())
        if match:
            positions.append(float(match.group(2)))
    return positions


def test_start_align_defaults_are_production_values() -> None:
    """生产默认值：开关默认开、容差 10s（关掉立即回到现状行为）。"""
    config = PlaybackConfig()
    assert config.start_align is True
    assert config.start_align_tolerance_s == pytest.approx(10.0)
    assert PlaybackConfig(start_align=False).start_align is False


async def test_start_align_seeks_back_to_platform_progress(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """真机 2026-12-16：1188.4s 的课从 972.2s（81.8%）起播、平台只有 54% → seek 回 641.7s。

    这是本任务要修的原样现场：起播超前 330s 会让自适应立刻降到 1.0、白跑 330s 视频时间，
    所以对齐必须发生在「开始播放」之前，日志也要能一眼读出「谁超前、目标是多少」。
    """
    clock = FakeClock()
    video = FakeVideo(duration=1188.4)
    video.current_time = 972.2  # 浏览器记住的上次播放位置
    clock.on_tick(video.tick)

    def progress() -> float:
        # 对齐前平台只认 54%；对齐（seek 过）之后按内容记账，直到 100%
        if not video.seek_calls:
            return 54.0
        return min(100.0, video.current_time / video.duration * 100.0)

    adapter = FakeAdapter(progress_fn=progress)

    with caplog.at_level(logging.INFO, logger="core.playback.lesson_runner"):
        outcome = await _play(clock, video, adapter, MemorySink())

    target = 1188.4 * 0.54
    assert outcome.status is LessonStatus.COMPLETED
    assert outcome.retries == 0  # 对齐后不用再靠回退重播补
    assert len(video.seek_calls) == 1
    assert video.seek_calls[0] == pytest.approx(target, abs=0.05)
    # 读回确认：对齐后的第一行诊断 t= 就是目标位置（±2s），证明 seek 真的落到了那里
    positions = _diagnostic_positions(caplog)
    assert positions and positions[0] == pytest.approx(target, abs=2.0), positions
    lines = _alignment_lines(caplog)
    assert lines == [
        f"起播对齐：视频 972.2s 超前平台 54.0%（目标 {target:.1f}s），已回退对齐"
    ], lines


async def test_start_align_after_seek_first_diagnostic_lag_near_zero(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """对齐后的**第一行**诊断 lag 绝对值 < 3：起播就从 0 起算，不会立刻触发降速。"""
    clock = FakeClock()
    video = FakeVideo(duration=100.0)
    video.current_time = 81.8  # 视频在 81.8%，平台只有 54%
    clock.on_tick(video.tick)

    def progress() -> float:
        if not video.seek_calls:
            return 54.0
        return min(100.0, video.current_time / video.duration * 100.0)

    with caplog.at_level(logging.INFO, logger="core.playback.lesson_runner"):
        outcome = await _play(clock, video, FakeAdapter(progress_fn=progress), MemorySink())

    assert outcome.status is LessonStatus.COMPLETED
    assert video.seek_calls[0] == pytest.approx(54.0, abs=0.05)
    lags = _diagnostic_lags(caplog)
    assert lags, [record.getMessage() for record in caplog.records]
    assert abs(lags[0]) < 3.0, lags


async def test_start_align_keeps_position_when_already_aligned(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """视频位置与平台进度一致（差 < 容差）：不 seek，也不打「起播对齐」日志。"""
    clock = FakeClock()
    video = FakeVideo(duration=100.0)
    video.current_time = 54.0  # 与平台 54% 对齐
    clock.on_tick(video.tick)
    adapter = FakeAdapter(
        progress_fn=lambda: min(100.0, video.current_time / video.duration * 100.0)
    )

    with caplog.at_level(logging.INFO, logger="core.playback.lesson_runner"):
        outcome = await _play(clock, video, adapter, MemorySink())

    assert outcome.status is LessonStatus.COMPLETED
    assert video.seek_calls == []  # 不为几秒差异抖动
    assert _alignment_lines(caplog) == []


async def test_start_align_does_nothing_when_platform_progress_unreadable(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """平台进度读不到 → 保持当前位置（不猜、不 seek），后续按原逻辑失败。"""
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    video.current_time = 8.18
    clock.on_tick(video.tick)
    adapter = FakeAdapter(progress_fn=lambda: None)

    with caplog.at_level(logging.DEBUG, logger="core.playback.lesson_runner"):
        outcome = await _play(clock, video, adapter, MemorySink())

    assert video.seek_calls == []  # 读不到进度就没有对齐依据
    notes = [
        (record.levelno, record.getMessage())
        for record in caplog.records
        if "起播对齐" in record.getMessage()
    ]
    assert notes and all(level < logging.INFO for level, _ in notes)  # 只有 DEBUG 说明
    assert "读不到平台进度" in notes[0][1]  # 但要说清「为什么不猜」
    assert outcome.status is LessonStatus.FAILED_PROGRESS
    assert "读不到平台进度" in outcome.reason


async def test_start_align_seeks_forward_to_platform_progress(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """T24 真机 2026-12-16 13:14：起播 0.3s、平台已记 50.0%（目标 424.8s）→ 必须**前跳**。

    这段平台已经记成学过，按正常播放追等于白看一遍（真机在平台 50%→80% 期间视频才
    0→385s，白跑约 258s 墙钟）。日志要能一眼读出「谁落后、目标多少、已前跳」，并且
    前跳后必须读回确认（第一行诊断的 t= 就是目标位置）。
    """
    clock = FakeClock()
    video = FakeVideo(duration=849.6)
    video.current_time = 0.3  # 浏览器记住的位置（真机原样：0.3s）
    clock.on_tick(video.tick)

    def progress() -> float:
        # 前跳前平台只认 50%；seek 之后按内容记账，直到 100%
        if not video.seek_calls:
            return 50.0
        return min(100.0, video.current_time / video.duration * 100.0)

    with caplog.at_level(logging.INFO, logger="core.playback.lesson_runner"):
        outcome = await _play(clock, video, FakeAdapter(progress_fn=progress), MemorySink())

    target = 849.6 * 0.50
    assert outcome.status is LessonStatus.COMPLETED
    assert outcome.retries == 0  # 前跳后不用再靠回退重播补
    assert len(video.seek_calls) == 1
    assert video.seek_calls[0] == pytest.approx(target, abs=0.05)
    # 前跳读回确认：对齐后的第一行诊断 t= 就在目标位置（±2s），证明 seek 真的落过去了
    positions = _diagnostic_positions(caplog)
    assert positions and positions[0] == pytest.approx(target, abs=2.0), positions
    lags = _diagnostic_lags(caplog)
    assert lags and abs(lags[0]) < 3.0, lags
    lines = _alignment_lines(caplog)
    assert lines == [
        f"起播对齐：视频 0.3s 落后平台 50.0%（目标 {target:.1f}s），已前跳到平台位置"
    ], lines


async def test_start_align_three_states(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """三态回归：超前 → 回退；落后 → 前跳；容差内 → 不动（同一个假平台口径下依次验证）。"""
    cases = [
        # (起播位置, 平台进度, duration, 期望 seek 目标 or None, 期望日志关键词)
        (81.8, 54.0, 100.0, 54.0, "已回退对齐"),
        (0.3, 50.0, 100.0, 50.0, "已前跳到平台位置"),
        (52.0, 54.0, 100.0, None, ""),
    ]
    for current, percent, duration, expected_seek, keyword in cases:
        clock = FakeClock()
        video = FakeVideo(duration=duration)
        video.current_time = current
        clock.on_tick(video.tick)

        def progress(value: float = percent) -> float:
            return value

        with caplog.at_level(logging.INFO, logger="core.playback.lesson_runner"):
            await _play(
                clock,
                video,
                FakeAdapter(progress_fn=progress),
                MemorySink(),
                retry_budget=0,
                start_align_tolerance_s=5.0,
            )
        lines = _alignment_lines(caplog)
        caplog.clear()
        if expected_seek is None:
            assert video.seek_calls == [], (current, percent)
            assert lines == [], (current, percent, lines)
            continue
        assert video.seek_calls == [pytest.approx(expected_seek, abs=0.05)], (
            current,
            percent,
            video.seek_calls,
        )
        assert len(lines) == 1 and keyword in lines[0], (current, percent, lines)


async def test_start_align_off_falls_back_to_legacy_behavior(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """start_align=False：行为回到现状（不读进度决策、不 seek、无对齐日志）。"""
    clock = FakeClock()
    video = FakeVideo(duration=30.0)
    video.current_time = 25.0  # 83%，平台 54%
    clock.on_tick(video.tick)
    adapter = FakeAdapter(progress_fn=lambda: 54.0)

    with caplog.at_level(logging.INFO, logger="core.playback.lesson_runner"):
        outcome = await _play(
            clock,
            video,
            adapter,
            MemorySink(),
            retry_budget=0,
            start_align=False,
            start_align_tolerance_s=5.0,
        )

    assert video.seek_calls == []  # 回归：不 seek
    assert _alignment_lines(caplog) == []  # 回归：没有对齐日志
    assert outcome.status is LessonStatus.FAILED_PROGRESS  # 现状：从 83% 播完也补不上


async def test_start_align_does_not_trigger_catch_up_slowdown() -> None:
    """对齐后从 lag≈0 起算：不会刚起播就被 T19 误判成「视频跑太快」而降速。

    真机的浪费正是这一步：起播 lag=27.8 → 立刻降速到 1.0 → 白跑 330s 视频时间。
    这里断言全程只有起播那一次 1.8 下发（没有 1.0 的降速档）。
    """
    clock = FakeClock()
    video = RateAwareVideo(duration=100.0)
    video.current_time = 81.8  # 视频 81.8%，平台 54%
    clock.on_tick(video.tick)
    page = RateTracePage(video, clock)

    def progress() -> float:
        if not video.seek_calls:
            return 54.0
        return min(100.0, video.current_time / video.duration * 100.0)

    outcome = await learn_lesson(
        page, FakeAdapter(progress_fn=progress), LESSON, make_config(clock), MemorySink()
    )

    assert outcome.status is LessonStatus.COMPLETED
    assert outcome.retries == 0
    assert [round(rate, 2) for rate in page.applied_rates] == [1.8]  # 只有起播一次下发

