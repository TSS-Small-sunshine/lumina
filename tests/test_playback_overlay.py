"""T20 · 激活被验证层阻断 → 转人工等待 + 证据采集（假页 + 虚拟时钟，不启动浏览器）。

真机背景（2026-12-16 09:37，`learn_course --max-lessons 1 --rate 1.5`）：

    激活课时失败（大模型定义和发展历程）：课时激活被阻断：页面有需要人工处理的干扰层
    （captcha：易盾安全验证（overlays.yaml VERIFY_YIDUN））
    → 整节课 0.7s 记失败（activate_timeout）

人机验证**不是失败**：用户在场时等两分钟、把滑块拖过去，课程就正常播了。本组用例断言：

1. 阻断 → overlay.detected + human.required（timeout_s = overlay_wait_s）+ 窗口前置 →
   遮挡消失 → 重试 activate 成功 → 播放完成；人工等待不计入停滞/耗时；
2. 等满 overlay_wait_s（300s）→ INTERRUPTED_OVERLAY，失败原因是 HUMAN_TIMEOUT 而**不是**
   PLAYBACK_ERROR，并留下超时现场截图；
3. 首次阻断落证据到 _诊断/overlay-<时间戳>/（page.png / overlay.html / meta.json，含每个候选
   的 rect + 视口 + 可见性判定），后续轮次节流不重复建目录；
4. 控制中止（should_stop）/ 普通激活异常 / 不带 overlay 的 blocked 都不被误当人工等待。

测试设计：`FakeClock` 虚拟时钟 + `config.sleep` 替换，所以「每 2s 轮询、最多 300s」在测试里
瞬时完成；整组用例真实耗时 < 2s（最后一条用例显式断言）。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from core.events import (
    FailureReason,
    HumanRequired,
    LessonFailed,
    MemorySink,
    OverlayDetected,
    OverlayKind,
)
from core.platform.base import Lesson, Overlay, PlatformProgress, ProgressSource
from core.playback.lesson_runner import (
    JS_PAUSE_VIDEO,
    OVERLAY_EVIDENCE_SCHEMA,
    LessonStatus,
    PlaybackConfig,
    default_overlay_dump_root,
    learn_lesson,
    new_overlay_dump_dir,
)
from core.playback.video_control import (
    JS_APPLY_SETTINGS,
    JS_PLAY,
    JS_READ_STATE,
    JS_SEEK,
)

COURSE_URL = "https://studywisdomh5.zhihuishu.com/study/index?recruitAndCourseId=7&token=SECRET"
LESSON = Lesson(index=0, title="大模型定义和发展历程", level=3, duration_s=10.0)
CAPTCHA = Overlay(
    kind=OverlayKind.CAPTCHA,
    handle=".yidun_popup .yidun_modal",
    detail="易盾安全验证（overlays.yaml VERIFY_YIDUN）",
    blocking=True,
)


# =============================================================================
# 假对象：虚拟时钟 / 假 video / 假 page / 假适配器 / blocked 异常
# =============================================================================


class FakeClock:
    """虚拟时钟：sleep 只推进虚拟时间并通知 ticker（300s 等待在测试里瞬时完成）。"""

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
    """假 <video>：按虚拟时钟前进，可编排「播完」。"""

    def __init__(self, *, duration: float = 10.0) -> None:
        self.duration = duration
        self.current_time = 0.0
        self.paused = True
        self.ended = False
        self.muted = False
        self.playback_rate = 1.0
        self.play_calls = 0
        self.pause_calls = 0

    def tick(self, elapsed: float) -> None:
        if self.paused or self.ended:
            return
        self.current_time = min(self.duration, self.current_time + elapsed)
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
        }


class FakeVideoPage:
    """假 page：播放器脚本按常量分发 + 截图 / 整页 HTML / 窗口前置。"""

    def __init__(self, video: FakeVideo) -> None:
        self.video = video
        self.url = COURSE_URL
        self.front_calls = 0
        self.screenshots: list[dict[str, object]] = []
        self.page_html = (
            "<html><body><div class='yidun_modal'>整页 HTML 里的遮挡节点</div>"
            "<script>alert(1)</script></body></html>"
        )

    async def evaluate(self, expression: str, arg: Any = None) -> Any:
        if expression == JS_READ_STATE:
            return self.video.snapshot()
        if expression == JS_APPLY_SETTINGS:
            muted, rate = arg
            self.video.muted = bool(muted)
            self.video.playback_rate = float(rate)
            return True
        if expression == JS_PLAY:
            return self.video.play()
        if expression == JS_PAUSE_VIDEO:
            self.video.pause()
            return True
        if expression == JS_SEEK:
            self.video.seek(float(arg[0]))
            return True
        raise AssertionError(f"假 page 收到未知脚本：{expression[:60]}")

    async def screenshot(self, path: str | None = None, full_page: bool = False) -> None:
        self.screenshots.append({"path": path, "full_page": full_page})
        if path is not None:
            Path(path).write_bytes(b"PNG")

    async def content(self) -> str:
        return self.page_html

    async def bring_to_front(self) -> None:
        self.front_calls += 1


def evidence_payload(*, overlay_html: str | None = None) -> dict[str, Any]:
    """造一份与 wisdom.collect_overlay_evidence 同 schema 的现场证据。"""
    if overlay_html is None:
        overlay_html = (
            "<div class='yidun_modal'><script>x()</script>"
            "<div class='yidun_title'>请完成安全验证</div></div>"
        )
    return {
        "schema": "lumina.overlay-probe/1",
        "captured_at": "2026-12-16T01:37:07Z",
        "note": "点击课时前检测到遮挡",
        "url": COURSE_URL,
        "viewport": {"width": 1440, "height": 900},
        "blocking": [
            {
                "kind": "captcha",
                "selector": CAPTCHA.handle,
                "detail": CAPTCHA.detail,
            }
        ],
        "rules": [
            {
                "selector": CAPTCHA.handle,
                "kind": "captcha",
                "detail": CAPTCHA.detail,
                "blocking": True,
                "probe_ok": True,
                "hit_count": 1,
                "visible_count": 1,
                "candidates": [
                    {
                        "index": 0,
                        "rect": {"x": 420.0, "y": 300.0, "width": 600.0, "height": 300.0},
                        "visible": True,
                        "reason": "rect 与视口相交且样式可见（rect=x=420,y=300,600x300，视口=1440x900）",
                        "display": "block",
                        "visibility": "visible",
                        "opacity": 1.0,
                        "position": "fixed",
                        "transform": "none",
                        "ancestors": [],
                    }
                ],
            },
            {
                "selector": "[id^='tcaptcha_transform']",
                "kind": "captcha",
                "detail": "易盾验证容器（overlays.yaml VERIFY_YIDUN）",
                "blocking": True,
                "probe_ok": True,
                "hit_count": 1,
                "visible_count": 0,
                "candidates": [
                    {
                        "index": 0,
                        "rect": {"x": 0.0, "y": -1000000.0, "width": 300.0, "height": 153.0},
                        "visible": False,
                        "reason": "rect 与视口不相交（y=-1e+06）",
                        "display": "block",
                        "visibility": "visible",
                        "opacity": 1.0,
                        "position": "static",
                        "transform": "none",
                        "ancestors": [],
                    }
                ],
            },
        ],
        "selector_hits": {CAPTCHA.handle: 1},
        "overlay_html": overlay_html,
        "warnings": [],
    }


class FakeBlockedError(RuntimeError):
    """与 wisdom.WisdomActivateBlockedError 同接口：overlays + evidence（鸭子类型约定）。"""

    def __init__(
        self,
        reason: str = "页面有需要人工处理的干扰层（captcha：易盾安全验证）",
        *,
        overlays: tuple[Overlay, ...] = (CAPTCHA,),
        evidence: dict[str, Any] | None = None,
    ) -> None:
        self.reason = reason
        self.overlays = tuple(overlays)
        self.evidence = evidence_payload() if evidence is None else evidence
        super().__init__(f"课时激活被阻断：{reason}")


class FakeAdapter:
    """假适配器：可编排「前 N 次 activate 抛 blocked」与「遮挡何时消失」。"""

    id = "fake"
    display_name = "假适配器"
    url_hints: tuple[str, ...] = ()
    probe_markers: tuple[str, ...] = ()
    exclusive = False

    def __init__(
        self,
        *,
        clock: FakeClock | None = None,
        block_rounds: int = 0,
        fail_after_block: int = 0,
        overlay_until: float | None = None,
        progress_fn: Any = None,
        activation_error: Exception | None = None,
        blocked_error: FakeBlockedError | None = None,
        evidence: dict[str, Any] | None = None,
        overlays_always: bool = False,
    ) -> None:
        self.clock = clock or FakeClock()
        self.block_rounds = block_rounds
        self.fail_after_block = fail_after_block
        self.overlay_until = overlay_until
        self.overlays_always = overlays_always
        self._progress_fn = progress_fn or (lambda: 100.0)
        self.activation_error = activation_error
        self.blocked_error = blocked_error or FakeBlockedError(evidence=evidence)
        self.active = False
        self.activate_calls = 0
        self.progress_calls = 0
        self.overlay_calls = 0

    async def catalog(self, page: Any) -> Any:
        raise NotImplementedError("播放内核单测不需要目录采集")

    async def activate(self, page: Any, lesson: Lesson) -> None:
        self.activate_calls += 1
        if self.activation_error is not None:
            raise self.activation_error
        if self.activate_calls <= self.block_rounds:
            raise self.blocked_error
        if self.activate_calls - self.block_rounds <= self.fail_after_block:
            raise RuntimeError("点击后 current 没跳到目标课时")
        self.active = True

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
        if self.overlays_always:
            return (CAPTCHA,)
        if self.overlay_until is not None and self.clock.now() < self.overlay_until:
            return (CAPTCHA,)
        return ()


def make_config(clock: FakeClock, **overrides: Any) -> PlaybackConfig:
    """测试用配置：超时压小，轮询/人工等待全部走虚拟时钟（真实耗时仍为 0）。"""
    defaults: dict[str, Any] = {
        "rate": 1.5,
        "poll_s": 0.05,
        "stall_s": 0.5,
        "confirm_s": 0.1,
        "overlay_wait_s": 10.0,
        "overlay_human_poll_s": 2.0,
        "activate_retries": 3,
        "activate_retry_interval_s": 1.0,
        "activation_timeout_s": 0.2,
        "video_ready_timeout_s": 0.1,
        "clock": clock.now,
        "sleep": clock.sleep,
    }
    defaults.update(overrides)
    return PlaybackConfig(**defaults)


async def _learn(
    clock: FakeClock,
    video: FakeVideo,
    adapter: FakeAdapter,
    sink: MemorySink,
    **kwargs: Any,
):
    page = kwargs.pop("page", None) or FakeVideoPage(video)
    return await learn_lesson(page, adapter, LESSON, make_config(clock, **kwargs), sink)


# =============================================================================
# 1. 阻断 → human.required → 遮挡消失 → 重试激活成功 → 播放完成
# =============================================================================


async def test_activation_blocked_waits_for_human_then_plays(tmp_path: Path) -> None:
    """人机验证不是失败：等人工处理掉再重试，课时正常播完；等待不计入耗时。"""
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    clock.on_tick(video.tick)
    adapter = FakeAdapter(clock=clock, block_rounds=1, overlay_until=3.0)
    page = FakeVideoPage(video)
    sink = MemorySink()

    outcome = await _learn(clock, video, adapter, sink, page=page, overlay_dump_root=tmp_path)

    assert outcome.status is LessonStatus.COMPLETED
    assert outcome.ok is True
    assert adapter.activate_calls == 2  # 首次被挡 + 人工处理后重试成功
    assert page.front_calls == 1  # 窗口前置，让用户看见验证
    # 事件顺序：start → overlay.detected(await_human) → human.required →
    #           overlay.detected(resolved) → done
    # T27：播放循环里会有 lesson.progress 心跳；这里过滤掉，只断言课时级事件顺序。
    assert tuple(kind for kind in sink.kinds() if kind != "lesson.progress") == (
        "lesson.start",
        "overlay.detected",
        "human.required",
        "overlay.detected",
        "lesson.done",
    )
    detected = [event for event in sink if isinstance(event, OverlayDetected)]
    assert [event.action for event in detected] == ["await_human", "resolved"]
    assert detected[0].overlay_kind is OverlayKind.CAPTCHA
    assert "激活课时被阻断" in (detected[0].detail or "")
    assert "易盾安全验证" in (detected[0].detail or "")
    human = next(event for event in sink if isinstance(event, HumanRequired))
    assert human.timeout_s == pytest.approx(10.0)
    assert "captcha" in human.reason
    assert "最多等" in (human.hint or "")
    # 人工等待 4s（每 2s 轮询一次，t=4 时遮挡已消失）不计入 elapsed
    assert outcome.human_wait_s == pytest.approx(4.0)
    assert outcome.elapsed_s == pytest.approx(1.0)  # 只剩重试间隔 1s
    assert "lesson.failed" not in sink.kinds()


async def test_activation_blocked_reappears_then_recovers(tmp_path: Path) -> None:
    """人工处理掉后平台又弹一次：再等一轮（有上限），最终仍能播完。"""
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    clock.on_tick(video.tick)
    adapter = FakeAdapter(clock=clock, block_rounds=2, overlay_until=3.0)
    sink = MemorySink()

    outcome = await _learn(clock, video, adapter, sink, overlay_dump_root=tmp_path)

    assert outcome.status is LessonStatus.COMPLETED
    assert adapter.activate_calls == 3  # 挡 / 挡 / 成功
    humans = [event for event in sink if isinstance(event, HumanRequired)]
    assert len(humans) == 2
    # 两轮人工等待：4s + 2s（第二轮遮挡一开始就已消失，只等一个 poll）
    assert outcome.human_wait_s == pytest.approx(6.0)

# =============================================================================
# 2. 等满 overlay_wait_s → INTERRUPTED_OVERLAY（HUMAN_TIMEOUT，不是 PLAYBACK_ERROR）
# =============================================================================


async def test_activation_overlay_timeout_interrupted_not_playback_error(
    tmp_path: Path,
) -> None:
    """人一直不在：等满上限 → INTERRUPTED_OVERLAY + HUMAN_TIMEOUT + 现场截图。"""
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    clock.on_tick(video.tick)
    adapter = FakeAdapter(clock=clock, block_rounds=99, overlays_always=True)
    page = FakeVideoPage(video)
    sink = MemorySink()

    outcome = await _learn(
        clock,
        video,
        adapter,
        sink,
        page=page,
        overlay_wait_s=6.0,
        overlay_dump_root=tmp_path,
    )

    assert outcome.status is LessonStatus.INTERRUPTED_OVERLAY
    assert outcome.ok is False and outcome.aborted is False
    assert outcome.human_wait_s == pytest.approx(6.0)
    assert outcome.elapsed_s == pytest.approx(0.0)  # 等人工的 6s 已从耗时剔除
    assert adapter.activate_calls == 1  # 没消失就不可能重试激活
    failed = sink.events[-1]
    assert isinstance(failed, LessonFailed)
    assert failed.reason is FailureReason.HUMAN_TIMEOUT
    assert failed.reason is not FailureReason.PLAYBACK_ERROR
    assert "验证层" in (failed.detail or "")
    # 超时保留现场：截图落在证据目录里
    dirs = sorted(tmp_path.glob("overlay-*"))
    assert len(dirs) == 1
    assert (dirs[0] / "page-timeout.png").is_file()
    assert (dirs[0] / "page.png").is_file()

# =============================================================================
# 3b. 跨层契约：真 wisdom.WisdomActivateBlockedError 也能被当成「可等人工」
# =============================================================================


async def test_real_wisdom_blocked_error_contract_is_waitable(tmp_path: Path) -> None:
    """播放层靠鸭子类型读 overlays / evidence：用真 wisdom 异常锁住这个跨层契约。

    wisdom 与 lesson_runner 之间没有 import 关系（播放内核不认课型），所以属性名一旦改错
    就会「静默变回 FAILED_ACTIVATION」。这条用例拿真实的 WisdomActivateBlockedError 跑一遍。
    """
    from core.platform.adapters.wisdom import WisdomActivateBlockedError

    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    clock.on_tick(video.tick)
    blocked = WisdomActivateBlockedError(
        "页面有需要人工处理的干扰层（captcha：易盾安全验证（overlays.yaml VERIFY_YIDUN））",
        (CAPTCHA,),
        evidence_payload(),
    )
    adapter = FakeAdapter(
        clock=clock, block_rounds=1, overlay_until=1.0, blocked_error=blocked
    )
    sink = MemorySink()

    outcome = await _learn(clock, video, adapter, sink, overlay_dump_root=tmp_path)

    assert outcome.status is LessonStatus.COMPLETED
    assert "human.required" in sink.kinds()
    assert adapter.activate_calls == 2
    dump = next(tmp_path.glob("overlay-*"))
    meta = json.loads((dump / "meta.json").read_text(encoding="utf-8"))
    assert meta["probe"]["schema"] == "lumina.overlay-probe/1"

# =============================================================================
# 3. 证据采集：目录结构 / meta 字段 / 首次阻断节流
# =============================================================================


async def test_activation_blocked_dumps_evidence_once(tmp_path: Path) -> None:
    """首次阻断落 page.png + overlay.html + meta.json；第二轮阻断不再建新目录。"""
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    clock.on_tick(video.tick)
    adapter = FakeAdapter(clock=clock, block_rounds=2, overlay_until=3.0)
    sink = MemorySink()

    outcome = await _learn(clock, video, adapter, sink, overlay_dump_root=tmp_path)

    assert outcome.status is LessonStatus.COMPLETED
    dirs = sorted(tmp_path.glob("overlay-*"))
    assert len(dirs) == 1, f"证据应只采一次（节流），实际：{dirs}"
    dump = dirs[0]
    assert dump.name.startswith("overlay-")
    assert (dump / "page.png").is_file()
    assert (dump / "overlay.html").is_file()
    assert (dump / "meta.json").is_file()

    html = (dump / "overlay.html").read_text(encoding="utf-8")
    assert "<script" not in html  # 去 script
    assert "请完成安全验证" in html

    meta = json.loads((dump / "meta.json").read_text(encoding="utf-8"))
    assert meta["schema"] == OVERLAY_EVIDENCE_SCHEMA
    assert meta["captured_at"]
    assert meta["url"].startswith("https://studywisdomh5")
    assert "SECRET" not in meta["url"]  # URL 脱敏后才可以外发
    assert "recruitAndCourseId=7" in meta["url"]
    assert meta["overlays"][0]["kind"] == "captcha"
    assert meta["files"] == {"screenshot": "page.png", "html": "overlay.html"}
    probe = meta["probe"]
    assert probe["viewport"] == {"width": 1440, "height": 900}
    rules = {rule["selector"]: rule for rule in probe["rules"]}
    modal = rules[".yidun_popup .yidun_modal"]
    candidate = modal["candidates"][0]
    assert candidate["rect"] == {"x": 420.0, "y": 300.0, "width": 600.0, "height": 300.0}
    assert candidate["visible"] is True
    assert "视口" in candidate["reason"]
    offscreen = rules["[id^='tcaptcha_transform']"]["candidates"][0]
    assert offscreen["visible"] is False
    assert "视口不相交" in offscreen["reason"]


async def test_evidence_dump_falls_back_to_page_html_without_adapter_evidence(
    tmp_path: Path,
) -> None:
    """适配器没带证据时仍能落盘：退回整页 HTML，并在 warnings 里说清楚。"""
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    clock.on_tick(video.tick)
    blocked = FakeBlockedError(evidence={})  # 空证据（等价于没有探针数据）
    adapter = FakeAdapter(clock=clock, block_rounds=1, overlay_until=1.0, blocked_error=blocked)
    sink = MemorySink()

    outcome = await _learn(clock, video, adapter, sink, overlay_dump_root=tmp_path)

    assert outcome.status is LessonStatus.COMPLETED
    dump = next(tmp_path.glob("overlay-*"))
    html = (dump / "overlay.html").read_text(encoding="utf-8")
    assert "整页 HTML 里的遮挡节点" in html
    meta = json.loads((dump / "meta.json").read_text(encoding="utf-8"))
    assert meta["probe"] is None
    assert any("整页 HTML" in warning for warning in meta["warnings"])

# =============================================================================
# 4. 不误当人工等待：普通激活异常 / 不带 overlay 的 blocked / 控制中止
# =============================================================================


async def test_plain_activation_error_still_fails_activation(tmp_path: Path) -> None:
    """普通异常（点不中课时）不是「等人」，仍按 FAILED_ACTIVATION 收尾。"""
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    clock.on_tick(video.tick)
    adapter = FakeAdapter(clock=clock, activation_error=RuntimeError("点不中课时节点"))
    sink = MemorySink()

    outcome = await _learn(clock, video, adapter, sink, overlay_dump_root=tmp_path)

    assert outcome.status is LessonStatus.FAILED_ACTIVATION
    assert "点不中课时节点" in outcome.reason
    assert "human.required" not in sink.kinds()
    assert list(tmp_path.glob("overlay-*")) == []


async def test_blocked_error_without_overlays_is_not_waitable(tmp_path: Path) -> None:
    """blocked 但没带 overlay（点击被遮罩吃掉 / 页面被踢走）→ 等也不会好，直接失败。"""
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    clock.on_tick(video.tick)
    blocked = FakeBlockedError("点击点被遮挡层挡住", overlays=(), evidence=None)
    adapter = FakeAdapter(clock=clock, block_rounds=1, blocked_error=blocked)
    sink = MemorySink()

    outcome = await _learn(clock, video, adapter, sink, overlay_dump_root=tmp_path)

    assert outcome.status is LessonStatus.FAILED_ACTIVATION
    assert adapter.activate_calls == 1
    assert "human.required" not in sink.kinds()


async def test_post_block_activation_retries_are_bounded(tmp_path: Path) -> None:
    """人工处理掉验证、但重试激活一直失败：最多重试 activate_retries 次后 FAILED_ACTIVATION。"""
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    clock.on_tick(video.tick)
    adapter = FakeAdapter(
        clock=clock, block_rounds=1, fail_after_block=99, overlay_until=1.0
    )
    sink = MemorySink()

    outcome = await _learn(
        clock, video, adapter, sink, activate_retries=3, overlay_dump_root=tmp_path
    )

    assert outcome.status is LessonStatus.FAILED_ACTIVATION
    assert "重试激活 3 次仍未成功" in outcome.reason
    assert adapter.activate_calls == 4  # 首次被挡 + 3 次有界重试
    assert "human.required" in sink.kinds()  # 确实先等过人工
    # 重试仍然有界：总耗时 = 人工等待 2s + 3 次间隔 1s，远小于任何死等
    assert outcome.human_wait_s == pytest.approx(2.0)
    assert outcome.elapsed_s == pytest.approx(3.0)

async def test_should_stop_during_activation_human_wait_aborts(tmp_path: Path) -> None:
    """等人工期间用户按停止：ABORTED（不是 INTERRUPTED_OVERLAY，不算失败）。"""
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    clock.on_tick(video.tick)
    adapter = FakeAdapter(clock=clock, block_rounds=99, overlays_always=True)
    sink = MemorySink()

    def should_stop() -> bool:
        return adapter.overlay_calls >= 2

    outcome = await _learn(
        clock,
        video,
        adapter,
        sink,
        overlay_dump_root=tmp_path,
        should_stop=should_stop,
    )

    assert outcome.status is LessonStatus.ABORTED
    assert outcome.aborted is True
    assert "human.required" in sink.kinds()  # 已经提示过要人工处理
    assert "lesson.failed" not in sink.kinds()  # 控制中止不是失败
    assert outcome.human_wait_s == pytest.approx(4.0)

# =============================================================================
# 5. 配置：T20 的新参数有生产默认值、非法值拒绝、目录命名
# =============================================================================


def test_config_defaults_include_t20_fields() -> None:
    config = PlaybackConfig()
    assert config.overlay_wait_s == 300.0  # 等人工的上限：5 分钟
    assert config.overlay_human_poll_s == 2.0  # 每 2s 看一次遮挡还在不在
    assert config.activate_retries == 3  # 消失后最多重试 3 次激活
    assert config.activate_retry_interval_s == 1.0
    assert config.overlay_dump_root is None  # None = 仓库下 _诊断
    with pytest.raises(ValueError):
        PlaybackConfig(overlay_human_poll_s=0)
    with pytest.raises(ValueError):
        PlaybackConfig(activate_retry_interval_s=-1.0)
    with pytest.raises(ValueError):
        PlaybackConfig(activate_retries=-1)


def test_overlay_dump_dir_naming_collision_and_default_root(tmp_path: Path) -> None:
    from datetime import datetime

    stamp = datetime(2026, 12, 16, 9, 37, 7)
    first = new_overlay_dump_dir(tmp_path, now=stamp)
    assert first.name == "overlay-20261216-093707"
    assert first.parent == tmp_path
    assert not first.exists()  # 只命名不创建
    first.mkdir()
    second = new_overlay_dump_dir(tmp_path, now=stamp)
    assert second.name == "overlay-20261216-093707-2"

    root = default_overlay_dump_root()
    assert root.name == "_诊断"
    assert root.parent.name == "01-仓库"

# =============================================================================
# 6. 所有等待都有上限：整组新场景真实耗时 < 2s（虚拟时钟）
# =============================================================================


async def test_overlay_wait_paths_are_fast_wall_clock(tmp_path: Path) -> None:
    """人工等待 / 重试 / 超时截图全部走虚拟时钟：最坏场景真实耗时 < 2s。"""
    started = time.perf_counter()
    statuses: list[LessonStatus] = []

    # (a) 等满 300s 才超时（虚拟时间）
    clock = FakeClock()
    video = FakeVideo(duration=100.0)
    clock.on_tick(video.tick)
    adapter = FakeAdapter(clock=clock, block_rounds=99, overlays_always=True)
    outcome = await _learn(
        clock,
        video,
        adapter,
        MemorySink(),
        overlay_wait_s=300.0,
        overlay_dump_root=tmp_path / "timeout-case",
    )
    statuses.append(outcome.status)
    assert outcome.human_wait_s == pytest.approx(300.0)

    # (b) 挡两次后人工处理掉并播完
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    clock.on_tick(video.tick)
    adapter = FakeAdapter(clock=clock, block_rounds=2, overlay_until=3.0)
    outcome = await _learn(
        clock, video, adapter, MemorySink(), overlay_dump_root=tmp_path / "recover-case"
    )
    statuses.append(outcome.status)

    assert statuses == [LessonStatus.INTERRUPTED_OVERLAY, LessonStatus.COMPLETED]
    assert time.perf_counter() - started < 2.0

