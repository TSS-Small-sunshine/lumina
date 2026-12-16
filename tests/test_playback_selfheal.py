"""T16 倍速自愈 + 播放自愈单测：假 page + 虚拟时钟，不启动浏览器、不联网。

覆盖真机反馈（2026-12-16 08:00 实测）里的 ① 与 ③：

1. 倍速被平台重置回 1.0 → 一个自愈周期内重新下发回 1.8（断言下发次数 + 读回值）；
2. 非预期 ``paused=True`` → 恢复播放（既不是控制中止，也不是播到末尾）；
3. overlay（弹题）出现 → 人工答完消失 → 自动 play + 恢复静音/倍速；
4. 人工等待 130s（虚拟）→ 不触发停滞失败，且等待时长从 ``elapsed_s`` 剔除；
5. 诊断行节流（默认每 5s 一条、格式固定），真机下次跑能一眼看出 1.8 是否生效。

设计：沿用 ``test_playback_lesson.py`` 的思路——虚拟时钟 + 按 JS 常量分发的假 page，
所有超时压到毫秒级、时间靠 ``FakeClock`` 快进，整组用例真实耗时 < 2s。
"""

from __future__ import annotations

import logging
import re
from typing import Any

import pytest

from core.events import MemorySink, OverlayKind
from core.platform.base import Lesson, Overlay, PlatformProgress, ProgressSource
from core.playback.lesson_runner import (
    JS_PAUSE_VIDEO,
    LessonStatus,
    PlaybackConfig,
    format_diagnostic,
    learn_lesson,
    progress_lag,
)
from core.playback.video_control import (
    JS_APPLY_SETTINGS,
    JS_PLAY,
    JS_READ_STATE,
    JS_SEEK,
    VideoState,
)

# =============================================================================
# 假对象：虚拟时钟 / 可编排的假 video / 假 page / 假适配器（全部不碰浏览器）
# =============================================================================


class FakeClock:
    """虚拟时钟：``sleep`` 只推进虚拟时间，并把每次前进通知给 FakeVideo。"""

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


class ScriptedVideo:
    """可按「虚拟播放位置」编排事件的假 ``<video>``。

    ``script`` 里每条是 ``(currentTime, action)``，action 只支持两种真机现象：

    * ``"reset_rate"``：平台把播放倍速重置回 1.0（真机「1.8 档位有问题」的形态）；
    * ``"platform_pause"``：平台/页面把视频暂停（弹题、遮罩、连播限制的形态）。
    """

    def __init__(self, *, duration: float = 4.0) -> None:
        self.duration = duration
        self.current_time = 0.0
        self.paused = True
        self.ended = False
        self.muted = False
        self.playback_rate = 1.0
        self.video_width = 1280
        self.play_calls = 0
        self.pause_calls = 0
        self.script: list[list[Any]] = []
        self.reset_at: list[float] = []
        self.paused_at: list[float] = []

    def at(self, when: float, action: str) -> ScriptedVideo:
        self.script.append([when, action])
        return self

    def tick(self, elapsed: float) -> None:
        if self.paused or self.ended:
            return
        self.current_time = min(self.duration, self.current_time + elapsed)
        for entry in list(self.script):
            when, action = entry
            if self.current_time < when:
                continue
            self.script.remove(entry)
            if action == "reset_rate":
                self.playback_rate = 1.0
                self.reset_at.append(when)
            elif action == "platform_pause":
                self.paused = True
                self.paused_at.append(when)
        if self.current_time >= self.duration:
            self.ended = True
            self.paused = True

    def play(self) -> bool:
        self.play_calls += 1
        if self.ended:
            self.current_time = 0.0
            self.ended = False
        self.paused = False
        return True

    def pause(self) -> None:
        self.pause_calls += 1
        self.paused = True

    def seek(self, seconds: float) -> None:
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
            "videoWidth": self.video_width,
        }


class ScriptedPage:
    """假 page：只实现 ``evaluate``，按 JS 常量分发并记录每次静音/倍速下发。"""

    def __init__(self, video: ScriptedVideo, clock: FakeClock, *, accept_rate: bool = True) -> None:
        self.video = video
        self.clock = clock
        #: ``False`` = 平台拒绝该倍速档（把 rate 夹回 1.0），复现「1.8 不生效」
        self.accept_rate = accept_rate
        self.settings_calls = 0
        #: 每次下发 (虚拟时刻, 倍速) —— 用来断言「一个周期内重下发」
        self.settings_at: list[tuple[float, float]] = []
        self.play_requests = 0
        self.pause_requests = 0

    async def evaluate(self, expression: str, arg: Any = None) -> Any:
        if expression is JS_READ_STATE:
            return self.video.snapshot()
        if expression is JS_APPLY_SETTINGS:
            muted, rate = arg
            self.settings_calls += 1
            self.settings_at.append((self.clock.now(), float(rate)))
            self.video.muted = bool(muted)
            self.video.playback_rate = float(rate) if self.accept_rate else 1.0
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

    def __init__(self, *, progress_fn: Any = None, overlay_fn: Any = None) -> None:
        self._progress_fn = progress_fn or (lambda: 0.0)
        self._overlay_fn = overlay_fn or (lambda: ())
        self.progress_calls = 0

    async def catalog(self, page: Any) -> Any:
        raise NotImplementedError("自愈单测不需要目录采集")

    async def activate(self, page: Any, lesson: Lesson) -> None:
        return None

    async def is_active(self, page: Any, lesson: Lesson) -> bool:
        return True

    async def progress(self, page: Any, lesson: Lesson | None = None) -> PlatformProgress:
        self.progress_calls += 1
        percent = self._progress_fn()
        if percent is None:
            return PlatformProgress()
        return PlatformProgress(lesson_percent=float(percent), source=ProgressSource.DOM)

    async def overlays(self, page: Any) -> tuple[Overlay, ...]:
        return tuple(self._overlay_fn())


LESSON = Lesson(index=0, title="1.1.1 判别式/生成式AI", level=3, duration_s=10.0)
QUESTION = Overlay(kind=OverlayKind.QUIZ, handle=".topic-title", detail="课中弹题", blocking=True)


def make_config(clock: FakeClock, **overrides: Any) -> PlaybackConfig:
    """测试用配置：超时压到毫秒级，自愈/诊断间隔也压小（时钟是虚拟的，真实耗时为 0）。"""
    defaults: dict[str, Any] = {
        "mute": True,
        "rate": 1.8,
        "poll_s": 0.05,
        "stall_s": 0.5,
        "confirm_s": 0.1,
        "overlay_wait_s": 0.3,
        "activation_timeout_s": 0.2,
        "video_ready_timeout_s": 0.1,
        "rate_check_interval_s": 0.1,
        "diagnostic_interval_s": 0.5,
        "clock": clock.now,
        "sleep": clock.sleep,
    }
    defaults.update(overrides)
    return PlaybackConfig(**defaults)


async def _play(
    clock: FakeClock,
    video: ScriptedVideo,
    adapter: FakeAdapter,
    **kwargs: Any,
) -> tuple[Any, ScriptedPage]:
    """跑一次 learn_lesson，返回 (结论, 假 page)（page 用来断言下发次数）。"""
    page = ScriptedPage(video, clock)
    config = make_config(clock, **kwargs)
    outcome = await learn_lesson(page, adapter, LESSON, config, MemorySink())
    return outcome, page


def test_selfheal_config_defaults_and_validation() -> None:
    """T16 三个新配置项都有生产默认值，并且非法值在构造期就拒绝（不要静默）。"""
    config = PlaybackConfig()
    assert config.rate_check_interval_s == pytest.approx(2.0)
    assert config.diagnostic_interval_s == pytest.approx(5.0)
    assert config.human_wait_excludes_stall is True
    with pytest.raises(ValueError):
        PlaybackConfig(rate_check_interval_s=0)
    with pytest.raises(ValueError):
        PlaybackConfig(diagnostic_interval_s=-1.0)

# =============================================================================
# 1. 倍速被平台重置 → 一个自愈周期内重新下发回 1.8
# =============================================================================


async def test_rate_reset_by_platform_is_reapplied_within_one_cycle() -> None:
    """播到 0.5s 时平台把 rate 重置回 1.0：``rate_check_interval_s`` 内必须重下发回 1.8。"""
    clock = FakeClock()
    video = ScriptedVideo(duration=10.0)
    video.at(0.5, "reset_rate")
    clock.on_tick(video.tick)
    # 平台进度在 4s 到 100，视频还没播完：断言「仍在播」才不会被播完的 paused=True 干扰
    adapter = FakeAdapter(progress_fn=lambda: min(100.0, video.current_time * 25.0))

    outcome, page = await _play(clock, video, adapter)

    assert outcome.status is LessonStatus.COMPLETED
    assert video.reset_at == [0.5]  # 平台确实重置过一次
    # 下发次数：首次 1 次 + 被重置后自愈 1 次 = 2（节流生效，没有每 poll 反复下发）
    assert page.settings_calls == 2
    assert page.settings_at[0][1] == pytest.approx(1.8)
    # 重置之后的第一次 1.8 下发必须落在「一个自愈周期」内（+ 一个 poll 的发现延迟）
    fixes = [at for at, rate in page.settings_at if at > 0.0 and rate == pytest.approx(1.8)]
    assert fixes, "平台重置后没有重新下发倍速"
    latency = min(fixes) - video.reset_at[0]
    assert 0.0 <= latency <= 0.1 + 0.05 + 1e-6
    # 读回值（不是下发值）最终是 1.8：这才是「真的生效」
    assert video.playback_rate == pytest.approx(1.8)


async def test_platform_refusing_the_rate_is_reported_without_blocking_playback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """平台始终把 1.8 夹回 1.0：程序要发现并告警（不静默），但不能因此不播放/不完成。"""
    clock = FakeClock()
    video = ScriptedVideo(duration=10.0)
    clock.on_tick(video.tick)
    adapter = FakeAdapter(progress_fn=lambda: min(100.0, video.current_time * 25.0))
    page = ScriptedPage(video, clock, accept_rate=False)
    config = make_config(clock, rate_check_interval_s=1.0, diagnostic_interval_s=5.0)

    with caplog.at_level(logging.WARNING, logger='core.playback.lesson_runner'):
        outcome = await learn_lesson(page, adapter, LESSON, config, MemorySink())

    assert outcome.status is LessonStatus.COMPLETED
    assert video.playback_rate == pytest.approx(1.0)  # 平台就是不接受 1.8
    refused = [r.getMessage() for r in caplog.records if "倍速重下发后仍未生效" in r.getMessage()]
    assert refused, "平台拒绝倍速时没有任何告警：真机上就只能靠用户自己发现"
    assert len(refused) <= 6  # 按 rate_check_interval_s 节流，不是每 poll 刷屏

# =============================================================================
# 2. 非预期暂停 → 恢复播放
# =============================================================================


async def test_unexpected_pause_is_resumed() -> None:
    """播到 0.5s 时视频被平台暂停（不是播完、也不是控制中止）：自愈把它播回来。"""
    clock = FakeClock()
    video = ScriptedVideo(duration=10.0)
    video.at(0.5, "platform_pause")
    clock.on_tick(video.tick)
    adapter = FakeAdapter(progress_fn=lambda: min(100.0, video.current_time * 25.0))

    outcome, page = await _play(clock, video, adapter)

    assert outcome.status is LessonStatus.COMPLETED
    assert video.paused_at == [0.5]
    assert video.paused is False  # 自愈后继续在播
    assert video.play_calls >= 2  # 首次 play + 自愈 play
    assert page.pause_requests == 0  # 自愈是播放，不是暂停
    assert video.playback_rate == pytest.approx(1.8)


# =============================================================================
# 3. overlay（弹题）出现 → 人工答完 → 自动恢复 play 且倍速正确
# =============================================================================


async def test_overlay_clears_then_playback_and_rate_are_restored() -> None:
    """弹题出现期间视频被平台暂停/倍速被重置；答完后必须自动 play + 恢复静音/1.8。"""
    clock = FakeClock()
    video = ScriptedVideo(duration=10.0)
    video.at(0.5, "platform_pause").at(0.5, "reset_rate")
    clock.on_tick(video.tick)

    def overlays() -> tuple[Overlay, ...]:
        return (QUESTION,) if 0.5 <= clock.now() < 1.0 else ()

    adapter = FakeAdapter(
        progress_fn=lambda: min(100.0, video.current_time * 25.0),
        overlay_fn=overlays,
    )

    outcome, page = await _play(clock, video, adapter, overlay_wait_s=5.0)

    assert outcome.status is LessonStatus.COMPLETED
    assert video.muted is True
    assert video.playback_rate == pytest.approx(1.8)
    assert video.paused is False
    # 首次 play + 弹题消失后的恢复 play
    assert video.play_calls >= 2
    # 人工等待开始时视频是暂停的，恢复后必须重新下发静音/倍速
    assert page.settings_calls >= 2
    assert outcome.human_wait_s > 0.0


# =============================================================================
# 4. 人工等待 130s（虚拟）→ 不触发停滞失败，且不计入 elapsed
# =============================================================================


async def test_human_wait_longer_than_stall_does_not_fail() -> None:
    """弹题等 130s（> stall_s=120）才被答完：停滞计时在人工等待期间暂停，不判停滞。"""
    clock = FakeClock()
    video = ScriptedVideo(duration=600.0)
    clock.on_tick(video.tick)

    def overlays() -> tuple[Overlay, ...]:
        return (QUESTION,) if 0.5 <= clock.now() < 130.5 else ()

    def progress() -> float:
        return 100.0 if clock.now() >= 130.5 else 30.0

    adapter = FakeAdapter(progress_fn=progress, overlay_fn=overlays)

    outcome, _ = await _play(
        clock,
        video,
        adapter,
        poll_s=0.5,
        stall_s=120.0,
        overlay_wait_s=200.0,
        rate_check_interval_s=2.0,
        diagnostic_interval_s=5.0,
    )

    assert outcome.status is LessonStatus.COMPLETED
    assert outcome.status is not LessonStatus.FAILED_STALL
    # 人工等待约 130s：已从 elapsed 里剔除（配置默认 True）
    assert outcome.human_wait_s >= 125.0
    assert outcome.elapsed_s < 10.0


async def test_human_wait_counts_in_elapsed_when_exclusion_disabled() -> None:
    """``human_wait_excludes_stall=False``：结论不变，但 elapsed 如实包含人工等待。"""
    clock = FakeClock()
    video = ScriptedVideo(duration=600.0)
    clock.on_tick(video.tick)

    def overlays() -> tuple[Overlay, ...]:
        return (QUESTION,) if 0.5 <= clock.now() < 130.5 else ()

    def progress() -> float:
        return 100.0 if clock.now() >= 130.5 else 30.0

    adapter = FakeAdapter(progress_fn=progress, overlay_fn=overlays)

    outcome, _ = await _play(
        clock,
        video,
        adapter,
        poll_s=0.5,
        stall_s=120.0,
        overlay_wait_s=200.0,
        rate_check_interval_s=2.0,
        diagnostic_interval_s=5.0,
        human_wait_excludes_stall=False,
    )

    assert outcome.status is LessonStatus.COMPLETED
    assert outcome.human_wait_s >= 125.0
    assert outcome.elapsed_s >= 120.0  # 不剔除：如实反映围观人工等待的时间


# =============================================================================
# 5. 诊断行：格式固定 + 按 diagnostic_interval_s 节流（不刷屏）
# =============================================================================


def test_format_diagnostic_is_the_documented_line() -> None:
    """诊断行格式（T19 起固定带 lag）：rate=1.80 lag=-57.6 paused=... platform=68.0%。"""
    video = VideoState(
        current_time=123.4, duration=1188.0, paused=False, playback_rate=1.8, video_width=1280
    )
    # 视频进度 10.4%（123.4/1188），平台 68% → lag = -57.6（平台比视频还快，照实打印）
    assert format_diagnostic(video, 68.0) == (
        "rate=1.80 lag=-57.6 paused=False t=123.4/1188.0 platform=68.0%"
    )
    # 读不到：用 ? 占位，不拿 0 冒充
    unknown = format_diagnostic(VideoState(), None)
    assert "rate=?" in unknown and "platform=?" in unknown and "lag=?" in unknown
    assert format_diagnostic(None, None) == "rate=? lag=? paused=? t=?/? platform=?"


def test_progress_lag_is_video_progress_minus_platform() -> None:
    """lag = 视频进度% - 平台进度%（T19 的定义，正数 = 视频跑在平台前面）。"""
    video = VideoState(current_time=372.1, duration=379.9, paused=False, playback_rate=1.8)
    assert progress_lag(video, 54.0) == pytest.approx(372.1 / 379.9 * 100.0 - 54.0, abs=0.05)
    assert progress_lag(video, None) is None
    assert progress_lag(VideoState(duration=0.0), 10.0) is None  # 没就绪不硬算
    assert progress_lag(None, 10.0) is None


async def test_diagnostic_line_is_throttled(caplog: pytest.LogCaptureFixture) -> None:
    """20s 虚拟播放、每 5s 一条：约 5 行诊断，而不是每 poll 一行（40 行）。"""
    clock = FakeClock()
    video = ScriptedVideo(duration=20.0)
    clock.on_tick(video.tick)
    adapter = FakeAdapter(progress_fn=lambda: min(100.0, video.current_time / video.duration * 100))

    with caplog.at_level(logging.INFO, logger="core.playback.lesson_runner"):
        outcome, _ = await _play(
            clock,
            video,
            adapter,
            poll_s=0.5,
            stall_s=5.0,
            diagnostic_interval_s=5.0,
            rate_check_interval_s=2.0,
        )

    assert outcome.status is LessonStatus.COMPLETED
    pattern = re.compile(
        r"^rate=1\.80 lag=-?\d+\.\d paused=False t=\d+\.\d/20\.0 platform=\d+\.\d%$"
    )
    lines = [record.getMessage() for record in caplog.records if pattern.match(record.getMessage())]
    assert 4 <= len(lines) <= 6, f"诊断行数量异常（{len(lines)}）：{lines}"
    # 40 个 poll 若每轮一条会是 40 行；这里断言「节流生效」而不是只断言「有输出」
    assert len(lines) < 10
