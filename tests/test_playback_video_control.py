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
    VideoState,
    apply_playback_settings,
    clamp_rate,
    play_video,
    read_video_state,
    seek_target_for_progress,
    seek_to,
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
