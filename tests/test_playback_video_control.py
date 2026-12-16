"""video_control 单测：纯函数 + IO 层（假 page，不启动浏览器）。

这层的价值是「解析与换算可以脱离浏览器验证」：进度→回退目标、倍速夹紧、状态解析、
末尾判定。IO 层用假 page 按 JS 常量分发，证明生产脚本与测试调用的是同一段代码。
"""

from __future__ import annotations

from typing import Any

import pytest

from core.playback.video_control import (
    DEFAULT_MAX_RATE,
    DEFAULT_MIN_RATE,
    JS_APPLY_SETTINGS,
    JS_PLAY,
    JS_READ_STATE,
    JS_SEEK,
    RATE_TOLERANCE,
    RateApplyResult,
    VideoState,
    apply_playback_settings,
    clamp_rate,
    play_video,
    rates_match,
    read_video_state,
    seek_target_for_progress,
    seek_to,
    set_rate,
    video_state_from_raw,
)


def test_clamp_rate_keeps_playback_within_bounds() -> None:
    """需求 C1：倍速必须夹在 0.5~1.8；坏值退回 1.0（不放大）。"""
    assert clamp_rate(1.5) == pytest.approx(1.5)
    assert clamp_rate(1.8) == pytest.approx(1.8)
    assert clamp_rate(9.0) == pytest.approx(DEFAULT_MAX_RATE)
    assert clamp_rate(0.1) == pytest.approx(DEFAULT_MIN_RATE)
    assert clamp_rate("1.25") == pytest.approx(1.25)
    assert clamp_rate(None) == pytest.approx(1.0)
    assert clamp_rate(float("nan")) == pytest.approx(1.0)


def test_video_state_from_raw_parses_and_rejects_bad_values() -> None:
    state = video_state_from_raw(
        {
            "currentTime": 3.5,
            "duration": 10.0,
            "paused": False,
            "ended": False,
            "muted": True,
            "playbackRate": 1.8,
            "readyState": 4,
        }
    )
    assert state is not None
    assert (state.current_time, state.duration) == (3.5, 10.0)
    assert state.is_ready is True
    assert state.position_ratio == pytest.approx(0.35)
    assert state.playback_rate == pytest.approx(1.8)
    assert state.is_at_end() is False
    # 没有 <video>：evaluate 返回 None
    assert video_state_from_raw(None) is None
    assert video_state_from_raw("oops") is None
    # duration 无效（还没拿到元数据）→ 未就绪；NaN 不能当真实时长
    assert video_state_from_raw({"duration": float("nan")}).is_ready is False
    assert video_state_from_raw({"duration": 0}).position_ratio is None
    # 缺字段用安全默认值
    fallback = video_state_from_raw({})
    assert fallback is not None and fallback.paused is True and fallback.is_ready is False


def test_is_at_end_only_fires_when_really_at_end() -> None:
    """还在播时不能因为「距末尾 1s」提前判末尾（否则会早 1s 回退重播）。"""
    playing_near_end = VideoState(current_time=9.5, duration=10.0, paused=False)
    assert playing_near_end.is_at_end() is False
    paused_near_end = VideoState(current_time=9.5, duration=10.0, paused=True)
    assert paused_near_end.is_at_end() is True
    ended = VideoState(current_time=9.2, duration=10.0, paused=True, ended=True)
    assert ended.is_at_end() is True
    assert VideoState(current_time=0.0, duration=0.0).is_at_end() is False


def test_seek_target_for_progress_matches_platform_percent_minus_margin() -> None:
    """需求 C5：回退目标 = 平台进度对应时间 − seek_back_margin_s，夹在 [0, duration]。"""
    assert seek_target_for_progress(65.0, 100.0, 2.0) == pytest.approx(63.0)
    assert seek_target_for_progress(50.0, 10.0, 0.0) == pytest.approx(5.0)
    assert seek_target_for_progress(0.0, 10.0, 2.0) == pytest.approx(0.0)
    assert seek_target_for_progress(100.0, 10.0, 2.0) == pytest.approx(8.0)
    assert seek_target_for_progress(65.0, 0.0, 2.0) == pytest.approx(0.0)
    assert seek_target_for_progress(120.0, 10.0, 2.0) == pytest.approx(8.0)  # 夹到 100%
    assert seek_target_for_progress(-5.0, 10.0, 2.0) == pytest.approx(0.0)


class _RecordingPage:
    """假 page：记录每次 evaluate，按 JS 常量返回编排好的结果。"""

    def __init__(self, state: dict[str, object] | None = None) -> None:
        self.state = state
        self.calls: list[tuple[str, Any]] = []

    async def evaluate(self, expression: str, arg: Any = None) -> Any:
        self.calls.append((expression, arg))
        if expression is JS_READ_STATE:
            return self.state
        if expression is JS_APPLY_SETTINGS:
            return self.state is not None
        if expression is JS_PLAY:
            return self.state is not None
        if expression is JS_SEEK:
            return self.state is not None
        raise AssertionError(f"未知 JS 脚本：{expression[:60]}")


async def test_io_layer_uses_the_documented_js_constants_and_clamps_rate() -> None:
    page = _RecordingPage(
        {"currentTime": 3.0, "duration": 10.0, "paused": False, "readyState": 4}
    )
    state = await read_video_state(page)
    assert state is not None and state.is_ready is True
    assert page.calls[-1][0] is JS_READ_STATE

    assert await apply_playback_settings(page, muted=True, rate=9.0) is True
    assert page.calls[-1] == (JS_APPLY_SETTINGS, [True, DEFAULT_MAX_RATE])

    assert await play_video(page) is True
    assert page.calls[-1][0] is JS_PLAY

    assert await seek_to(page, 4.5) is True
    assert page.calls[-1] == (JS_SEEK, [4.5])
    assert await seek_to(page, -3.0) is True
    assert page.calls[-1] == (JS_SEEK, [0.0])  # 负数夹到 0


async def test_io_layer_reports_missing_video_element() -> None:
    page = _RecordingPage(None)
    assert await read_video_state(page) is None
    assert await apply_playback_settings(page) is False
    assert await play_video(page) is False
    assert await seek_to(page, 1.0) is False


# =============================================================================
# 读回真实状态 + set_rate 的读回确认（T16：真机反馈「1.8 这个倍速档有问题」）
# =============================================================================


class _MutablePage:
    """假 page：``APPLY_SETTINGS`` 真的写回状态，用来验证「下发后读回确认」。

    ``accept_rate=False`` 模拟平台拒绝该倍速档（把 rate 夹回 1.0）——这正是
    「1.8 看起来设置了、实际没生效」的真机形态。
    """

    def __init__(self, state: dict[str, object], *, accept_rate: bool = True) -> None:
        self.state = dict(state)
        self.accept_rate = accept_rate
        self.applied: list[list[Any]] = []

    async def evaluate(self, expression: str, arg: Any = None) -> Any:
        if expression is JS_READ_STATE:
            return dict(self.state)
        if expression is JS_APPLY_SETTINGS:
            muted, rate = arg
            self.applied.append([muted, rate])
            self.state['muted'] = bool(muted)
            self.state['playbackRate'] = float(rate) if self.accept_rate else 1.0
            return True
        if expression is JS_PLAY:
            return True
        raise AssertionError(f"未知 JS 脚本：{expression[:60]}")


def test_video_state_exposes_video_width_and_playing_flags() -> None:
    """``videoWidth`` 用来判断「是不是真的在播」：暂停/没画面都不算。"""
    playing = video_state_from_raw(
        {"currentTime": 3.0, "duration": 10.0, "paused": False, "videoWidth": 1280}
    )
    assert playing is not None
    assert (playing.is_playing, playing.is_really_playing) == (True, True)
    no_picture = video_state_from_raw(
        {"currentTime": 3.0, "duration": 10.0, "paused": False, "videoWidth": 0}
    )
    assert no_picture is not None
    assert no_picture.is_playing is True and no_picture.is_really_playing is False
    paused = video_state_from_raw(
        {"currentTime": 3.0, "duration": 10.0, "paused": True, "videoWidth": 1280}
    )
    assert paused is not None
    assert (paused.is_playing, paused.is_really_playing) == (False, False)


def test_rates_match_uses_documented_tolerance() -> None:
    """容差 ±0.05：1.76 视为已生效，1.70 视为被平台改过；读不到一律不算生效。"""
    assert RATE_TOLERANCE == pytest.approx(0.05)
    assert rates_match(1.8, 1.8) is True
    assert rates_match(1.76, 1.8) is True
    assert rates_match(1.74, 1.8) is False
    assert rates_match(1.0, 1.8) is False
    assert rates_match(None, 1.8) is False
    assert rates_match(float('nan'), 1.8) is False


async def test_set_rate_confirms_readback_and_keeps_current_mute() -> None:
    """``set_rate`` 下发后读回确认：muted 保持原值，读回 1.8 → applied=True。"""
    page = _MutablePage(
        {"currentTime": 3.0, "duration": 10.0, "paused": False, "muted": True, "playbackRate": 1.0}
    )
    result = await set_rate(page, 1.8)
    assert isinstance(result, RateApplyResult)
    assert (result.requested, result.observed, result.found) == (pytest.approx(1.8), pytest.approx(1.8), True)
    assert result.applied is True
    # 只改倍速时用「当前 muted」重下发，不覆盖静音状态
    assert page.applied == [[True, pytest.approx(1.8)]]


async def test_set_rate_reports_when_platform_resets_the_rate() -> None:
    """平台把 1.8 夹回 1.0：``applied=False``，日志/诊断据此发现「1.8 没生效」。"""
    page = _MutablePage(
        {"duration": 10.0, "paused": False, "playbackRate": 1.0},
        accept_rate=False,
    )
    result = await set_rate(page, 9.0)  # 超界先夹到 1.8 再下发
    assert result.requested == pytest.approx(DEFAULT_MAX_RATE)
    assert result.observed == pytest.approx(1.0)
    assert result.found is True
    assert result.applied is False


async def test_set_rate_reports_missing_video_element() -> None:
    page = _RecordingPage(None)
    result = await set_rate(page, 1.8)
    assert (result.found, result.observed, result.applied) == (False, None, False)
