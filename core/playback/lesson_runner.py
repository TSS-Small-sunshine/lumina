"""M1 播放内核：单课时播放循环（需求 C1/C2/C4/C5/C6/C8 + D3/D4）。

**一句话**：进来一节、播到平台 100%；期间每个等待都有上限、失败都有结论、绝不反复回退死循环。

上游 3.18.4 的四个致命问题与本文修法：

| 上游问题 | 上游位置 | 本文修法 |
| --- | --- | --- |
| 页面默认超时 24h、多处无上限等待 | ``Autovisor.py:154`` | 所有等待都由 :class:`PlaybackConfig` 的秒数上限驱动，循环里没有裸 ``while True`` 等待 |
| 播完但平台只记 65%，``retry_count`` 被「进度 +1%」清零 → 死循环 | ``modules/course_playback.py:142-145`` | 有效进展门槛：回退之后必须比「上次回退时的平台进度」多 ≥ ``progress_gain_threshold`` 才允许再回退，总次数 ≤ ``retry_budget``（C5） |
| 停滞检测被弹窗每轮重置 → 永久挂起 | ``modules/course_playback.py:117-121`` | 干扰等待独立计时、独立上限 ``overlay_wait_s``；干扰消失后才重置停滞基准，且每课干扰次数另有上限 |
| 切课 ``duration`` 残留 → 误判「播完还在等」 | issue #193 | ``duration`` 变化 > ``duration_epsilon_s`` 视为换源：更新基准 + 复位停滞计时 + 重新下发静音/倍速/播放 |

完成判定（C8）：**平台进度 ≥100 是唯一硬条件**；视频到末尾只是「进入确认窗口」的信号，
窗口内复读 ``confirm_s`` 秒仍不足 100 才按上报失败处理（上游「finish 图标命中即 100」
在这里降级为辅助证据，不参与判定）。

失败分类（需求 B10）与事件映射：

| :class:`LessonStatus` | 含义 | 发出的事件 reason |
| --- | --- | --- |
| COMPLETED | 平台进度 ≥100 | ``lesson.done`` |
| FAILED_STALL | 播放停滞且 play 恢复无效 | ``lesson.failed`` / ``FailureReason.STALLED`` |
| FAILED_PROGRESS | 播完但平台进度上不去 / 有效进展不足 | ``lesson.failed`` / ``FailureReason.PROGRESS_REGRESSED`` |
| INTERRUPTED_OVERLAY | 干扰（验证码/弹窗）在 ``overlay_wait_s`` 内没消失 | ``lesson.failed`` / ``FailureReason.HUMAN_TIMEOUT`` |
| FAILED_ACTIVATION | 选课/激活超时 | ``lesson.failed`` / ``FailureReason.ACTIVATE_TIMEOUT`` |
| FAILED_PLAYER | ``<video>`` 不就绪 / 播放期异常（上游 F3/F8） | ``lesson.failed`` / ``FailureReason.PLAYBACK_ERROR`` |
| ABORTED | 上层控制（停止 / 暂停 / 时长上限）在课时内命中 | **不发** ``lesson.failed``（不计失败统计） |

事件契约：只发 :mod:`core.events` 里**已有**的事件（lesson.start / lesson.retry / lesson.done /
lesson.failed / overlay.detected / human.required），不新增 kind、不改字段。

## 控制注入：课时内即时生效（需求 B9）

M2 的 ``Runner.pause/stop`` 与时长上限原本只能在课时边界生效（最长延迟 = 当前课时剩余
时长）。本模块给 :class:`PlaybackConfig` 增加两个可注入回调：

* ``should_stop: Callable[[], bool] | None`` —— **每个 poll 周期**查一次，覆盖：等激活、
  等 ``<video>`` 就绪、干扰等待、播完后的确认窗口、回退重播前后、停滞恢复；
  命中即**优雅收尾**：暂停 ``<video>``、不再读进度/不再等待、返回
  :attr:`LessonStatus.ABORTED`，**不向上抛异常**；
* ``on_poll: Callable[[], None] | None`` —— 每个 poll 周期回调一次，供上层做时长统计
  （回调抛异常只记 warning，绝不影响播放）。

``ABORTED`` 与 ``FAILED_*`` 的区别（上层记账口径依赖它）：

* ``ABORTED`` = **上层主动叫停**（用户按停止/暂停、或到达时长上限），不是平台侧的失败：
  不发 ``lesson.failed``、不进失败计数，由上层决定「暂停等待后重入该课时」还是「结束整轮」；
* ``FAILED_*`` = 播放内核自己判定的失败：发 ``lesson.failed`` 并带 ``FailureReason``，
  计入失败统计。

中止时**不迁移内部 ``LessonState``**（state_machine 只有 7 个状态，本任务不新增）：
状态停在当前阶段，中止只体现在 ``LessonOutcome.status`` 上（结论级状态，不是状态机状态）。

状态机：内部按 :mod:`core.playback.state_machine` 的 ``LessonState`` 逐步迁移
（SELECTING → ACTIVE → PLAYING → VERIFYING → COMPLETED / FAILED）；
阶段迁移用 :func:`require_transition`（写错就抛 ``InvalidTransition``，它在测试里就是
「实现与 state-machine.md 不一致」的报警器），失败路径用 :meth:`_LessonRun.mark_failed`
（尽力推到 FAILED，不因为状态守卫把真实失败原因吞掉）。
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Final

from core.events import (
    EventSink,
    FailureReason,
    HumanRequired,
    LessonDone,
    LessonFailed,
    LessonRetry,
    LessonStart,
    OverlayDetected,
)
from core.platform.base import CourseAdapter, Lesson, Overlay, PlatformProgress
from core.playback.state_machine import LessonState, can_transition, require_transition
from core.playback.video_control import (
    VideoPage,
    VideoState,
    apply_playback_settings,
    clamp_rate,
    play_video,
    read_video_state,
    seek_target_for_progress,
    seek_to,
)

__all__ = [
    "JS_PAUSE_VIDEO",
    "LessonOutcome",
    "LessonStatus",
    "PlaybackConfig",
    "learn_lesson",
]

LOGGER = logging.getLogger(__name__)

#: 时间源：单调秒（测试注入虚拟时钟）。
ClockFn = Callable[[], float]
#: 等待函数（测试注入「立刻返回 + 快进虚拟时钟」的实现）。
SleepFn = Callable[[float], Awaitable[None]]


def _default_clock() -> float:
    return time.monotonic()


async def _default_sleep(delay: float) -> None:
    await asyncio.sleep(delay)


#: 控制中止时暂停 ``<video>``（优雅收尾用；JS 片段与 video_control 的常量同风格暴露，
#: 假 page 按常量分发即可证明测试跑的是同一段脚本）。
JS_PAUSE_VIDEO: Final = """
() => {
  const v = document.querySelector('video');
  if (!v) return false;
  if (!v.paused) v.pause();
  return true;
}
"""

#: 控制中止的人话原因（ABORTED 结论里统一用它，具体触发方由上层解释）。
_CONTROL_ABORT_REASON = "上层请求中止（停止 / 暂停 / 到达时长上限），课时内立即收尾"


class LessonStatus(StrEnum):
    """单课时的结论（需求 B10：每次停止都要能读出一句人话）。"""

    COMPLETED = "completed"
    FAILED_STALL = "failed_stall"
    FAILED_PROGRESS = "failed_progress"
    INTERRUPTED_OVERLAY = "interrupted_overlay"
    FAILED_ACTIVATION = "failed_activation"
    #: 补充项：``<video>`` 未就绪或播放期出现未分类异常（对应上游 F3/F8）。
    FAILED_PLAYER = "failed_player"
    #: 控制中止（B9）：上层 ``should_stop`` 命中（停止 / 暂停 / 时长上限）后的优雅收尾。
    #: **不是失败**：不发 ``lesson.failed``、不计入失败统计，由上层决定重入还是结束整轮。
    ABORTED = "aborted"


#: 失败状态 → 事件里的 ``FailureReason``（复用 core.events 已有词汇，不新增）。
_FAILURE_REASON: dict[LessonStatus, FailureReason] = {
    LessonStatus.FAILED_STALL: FailureReason.STALLED,
    LessonStatus.FAILED_PROGRESS: FailureReason.PROGRESS_REGRESSED,
    LessonStatus.INTERRUPTED_OVERLAY: FailureReason.HUMAN_TIMEOUT,
    LessonStatus.FAILED_ACTIVATION: FailureReason.ACTIVATE_TIMEOUT,
    LessonStatus.FAILED_PLAYER: FailureReason.PLAYBACK_ERROR,
}


@dataclass(frozen=True, slots=True)
class PlaybackConfig:
    """单课时播放的全部可调参数（**全部可注入**，默认值即生产值）。

    Attributes:
        mute: 是否静音播放（默认静音，避免打扰）。
        rate: 倍速，构造时夹进 0.5~1.8（需求 C1）。
        stall_s: 停滞判定窗口：``currentTime`` 与平台进度在这段时间内都没推进才算停滞。
        poll_s: 轮询间隔。
        confirm_s: 视频到末尾后的确认窗口（期间复读平台进度，需求 C8）。
        retry_budget: 单课最多回退重播次数（需求 C5：累计 ≤3 次）。
        progress_gain_threshold: 有效进展门槛（百分点）：回退后进展不足就不许再回退。
        overlay_wait_s: 干扰（验证码/弹窗）消失的等待上限（需求 D3/D6）。
        activation_timeout_s: 点击课时后等 active 的上限。
        seek_back_margin_s: 回退目标 = 平台进度对应时间 − 该余量（秒）。
        video_ready_timeout_s: 等 ``<video>`` 就绪（``duration`` > 0）的上限（替代上游 24h）。
        recover_attempts: 停滞时 ``play()`` 恢复的最大次数。
        end_tolerance_s: 判「到末尾」的容差（与上游 1.0s 一致）。
        duration_epsilon_s: ``duration`` 变化超过该值即视为切课/换源。
        motion_epsilon_s: ``currentTime`` 判「有推进」的最小步长。
        overlay_episode_limit: 单课干扰「出现-消失」次数的上限（防抖动型死循环）。
        clock: 时间源（默认 ``time.monotonic``，测试注入虚拟时钟）。
        sleep: 等待函数（默认 ``asyncio.sleep``，测试注入快进实现）。
        should_stop: 控制注入（B9）：每个 poll 周期查一次，返回 ``True`` 表示上层要求
            停止 / 暂停 / 到达时长上限；命中后优雅收尾（暂停播放、不再等待）并返回
            :attr:`LessonStatus.ABORTED`；``None`` = 不查（M1 单独使用时的默认）。
        on_poll: 每个 poll 周期回调一次（供上层做时长统计）；抛异常只记 warning。
    """

    mute: bool = True
    rate: float = 1.8
    stall_s: float = 120.0
    poll_s: float = 0.5
    confirm_s: float = 5.0
    retry_budget: int = 3
    progress_gain_threshold: float = 5.0
    overlay_wait_s: float = 300.0
    activation_timeout_s: float = 15.0
    seek_back_margin_s: float = 2.0
    video_ready_timeout_s: float = 30.0
    recover_attempts: int = 2
    end_tolerance_s: float = 1.0
    duration_epsilon_s: float = 1.0
    motion_epsilon_s: float = 0.05
    overlay_episode_limit: int = 20
    clock: ClockFn = _default_clock
    sleep: SleepFn = _default_sleep
    should_stop: Callable[[], bool] | None = None
    on_poll: Callable[[], None] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "rate", clamp_rate(self.rate))
        for name in (
            "stall_s",
            "poll_s",
            "confirm_s",
            "overlay_wait_s",
            "activation_timeout_s",
            "video_ready_timeout_s",
            "duration_epsilon_s",
        ):
            value = float(getattr(self, name))
            if value <= 0.0:
                raise ValueError(f"PlaybackConfig.{name} 必须是正数：{value!r}")
        for name in ("retry_budget", "recover_attempts", "overlay_episode_limit"):
            value = int(getattr(self, name))
            if value < 0:
                raise ValueError(f"PlaybackConfig.{name} 不能为负：{value!r}")
        for name in (
            "progress_gain_threshold",
            "seek_back_margin_s",
            "end_tolerance_s",
            "motion_epsilon_s",
        ):
            value = float(getattr(self, name))
            if value < 0.0:
                raise ValueError(f"PlaybackConfig.{name} 不能为负：{value!r}")

    def now(self) -> float:
        """当前时刻（秒，单调时钟；测试注入虚拟时钟）。"""
        return self.clock()

    async def wait(self, delay: float) -> None:
        """限时等待；``delay <= 0`` 立即返回（避免 ``sleep(0)`` 空转）。"""
        if delay > 0.0:
            await self.sleep(delay)


@dataclass(frozen=True, slots=True)
class LessonOutcome:
    """一节课的结论（上层据此决定下一节 / 记 checkpoint / 展示原因）。

    Attributes:
        status: 结论分类（见 :class:`LessonStatus`）。
        reason: 人话原因（失败时必填，成功时给依据）。
        platform_progress: 最后一次读到的平台进度百分比；读不到为 ``None``。
        elapsed_s: 本课实际耗时（秒，用注入时钟算，测试里是虚拟时间）。
        retries: 实际回退重播次数（≤ ``retry_budget``）。
        duration_s: 最后一次读到的视频时长（秒）。
    """

    status: LessonStatus
    reason: str = ""
    platform_progress: float | None = None
    elapsed_s: float = 0.0
    retries: int = 0
    duration_s: float = 0.0

    @property
    def ok(self) -> bool:
        """是否成功完成（唯一成功态是 COMPLETED）。"""
        return self.status is LessonStatus.COMPLETED

    @property
    def aborted(self) -> bool:
        """是否因上层控制（停止 / 暂停 / 时长上限）优雅中止。

        **不是失败**：``aborted`` 与 ``ok`` 都返回 ``False`` 的是失败；``aborted`` 为
        ``True`` 时上层不应把它计入失败统计（见 :class:`LessonStatus.ABORTED`）。
        """
        return self.status is LessonStatus.ABORTED


@dataclass(slots=True)
class _LessonRun:
    """单次播放的内部进度（异常分支要能带出部分结果，所以是可变的内部对象）。"""

    state: LessonState = LessonState.IDLE
    retries: int = 0
    last_progress: float | None = None
    duration_s: float = 0.0

    def advance(self, target: LessonState) -> None:
        """阶段迁移：按 state-machine.md 的迁移表走，非法迁移直接抛 ``InvalidTransition``。"""
        self.state = require_transition(self.state, target)

    def mark_completed(self) -> None:
        """推到 COMPLETED（PLAYING 需先经 VERIFYING，与迁移表一致）。"""
        if self.state is LessonState.COMPLETED:
            return
        if self.state is LessonState.PLAYING:
            self.state = LessonState.VERIFYING
        if can_transition(self.state, LessonState.COMPLETED):
            self.state = LessonState.COMPLETED

    def mark_failed(self) -> None:
        """尽力推到 FAILED：真实失败原因比状态守卫更重要，推不过去只记 debug。"""
        if self.state.is_terminal:
            return
        if self.state is LessonState.PLAYING:
            self.state = LessonState.VERIFYING
        if can_transition(self.state, LessonState.FAILED):
            self.state = LessonState.FAILED
        else:
            LOGGER.debug("状态 %s 不能迁移到 failed，跳过状态收尾", self.state)


def _success(run: _LessonRun) -> LessonOutcome:
    """构造成功结论（平台进度 ≥100；读不到时按 100 记，因为完成判定就是它）。"""
    run.mark_completed()
    progress = 100.0 if run.last_progress is None else min(100.0, run.last_progress)
    return LessonOutcome(
        status=LessonStatus.COMPLETED,
        reason=f"平台进度 {progress:.1f}%，已确认完成",
        platform_progress=progress,
        retries=run.retries,
        duration_s=run.duration_s,
    )


def _failure(run: _LessonRun, status: LessonStatus, reason: str) -> LessonOutcome:
    """构造失败结论并收尾状态机。"""
    run.mark_failed()
    return LessonOutcome(
        status=status,
        reason=reason,
        platform_progress=run.last_progress,
        retries=run.retries,
        duration_s=run.duration_s,
    )


# ---------------------------------------------------------------------------
# 控制注入（B9）：should_stop / on_poll 的读取与优雅收尾
# ---------------------------------------------------------------------------


def _stop_requested(config: PlaybackConfig) -> bool:
    """查一次控制回调：未注入 = 不停止；回调抛异常按「未请求」处理（不能由回调炸掉播放）。"""
    callback = config.should_stop
    if callback is None:
        return False
    try:
        return bool(callback())
    except Exception as err:
        LOGGER.warning("should_stop 回调抛异常（按未请求停止继续）：%r", err)
        return False


def _poll_tick(config: PlaybackConfig) -> None:
    """通知上层一个轮询周期；回调抛异常只记 warning（统计不能影响播放）。"""
    callback = config.on_poll
    if callback is None:
        return
    try:
        callback()
    except Exception as err:
        LOGGER.warning("on_poll 回调抛异常（忽略）：%r", err)


async def _pause_video(page: VideoPage) -> bool:
    """暂停 ``<video>``（优雅收尾用）；错误 / 页面上没有播放器都不抛给上层。"""
    try:
        return await page.evaluate(JS_PAUSE_VIDEO) is True
    except Exception as err:
        LOGGER.warning("控制中止时暂停播放失败（忽略，继续收尾）：%r", err)
        return False


def _aborted(run: _LessonRun, reason: str) -> LessonOutcome:
    """构造控制中止结论：**不迁移内部状态机、不发 lesson.failed**（不计失败统计）。"""
    return LessonOutcome(
        status=LessonStatus.ABORTED,
        reason=reason,
        platform_progress=run.last_progress,
        retries=run.retries,
        duration_s=run.duration_s,
    )


async def _abort_gracefully(page: VideoPage, run: _LessonRun, reason: str) -> LessonOutcome:
    """优雅收尾：暂停播放 → 返回 ABORTED（不再等待、不抛异常）。"""
    paused = await _pause_video(page)
    LOGGER.info("课时内控制中止（暂停播放=%s）：%s", paused, reason)
    return _aborted(run, reason)


# ---------------------------------------------------------------------------
# 适配器调用：辅助信息读取失败要降级，不能因为一次读失败毁掉整节课
# ---------------------------------------------------------------------------


async def _read_progress(
    adapter: CourseAdapter,
    page: VideoPage,
    lesson: Lesson,
) -> PlatformProgress | None:
    """读平台进度；适配器抛异常时按「读不到」降级（进度会走停滞判定兜底）。"""
    try:
        return await adapter.progress(page, lesson)
    except Exception as err:
        LOGGER.warning("读取平台进度失败（按未知继续）：%s", err)
        return None


async def _read_overlays(adapter: CourseAdapter, page: VideoPage) -> tuple[Overlay, ...]:
    """枚举干扰层；适配器抛异常时按「没有干扰」降级（停滞判定仍然兜底）。"""
    try:
        return tuple(await adapter.overlays(page))
    except Exception as err:
        LOGGER.warning("枚举干扰层失败（按无干扰继续）：%s", err)
        return ()


# ---------------------------------------------------------------------------
# 各阶段（每个阶段都有明确上限）
# ---------------------------------------------------------------------------


async def _wait_activated(
    page: VideoPage,
    adapter: CourseAdapter,
    lesson: Lesson,
    config: PlaybackConfig,
) -> bool:
    """轮询 ``is_active``，上限 ``activation_timeout_s``（替代上游「再点一次再说」）。

    每个 poll 周期都查 :attr:`PlaybackConfig.should_stop`：命中返回 ``False``，
    由调用方用 :func:`_stop_requested` 区分「控制在等激活时命中」与「激活超时」。
    """
    deadline = config.now() + config.activation_timeout_s
    while True:
        _poll_tick(config)
        if _stop_requested(config):
            return False
        if await adapter.is_active(page, lesson):
            return True
        remaining = deadline - config.now()
        if remaining <= 0.0:
            return False
        await config.wait(min(config.poll_s, remaining))


async def _wait_video_ready(page: VideoPage, config: PlaybackConfig) -> VideoState | None:
    """等 ``<video>`` 就绪（``duration`` > 0），上限 ``video_ready_timeout_s``。

    每个 poll 周期都查 ``should_stop``：命中返回 ``None``（调用方据此判 ABORTED，
    而不是 ``FAILED_PLAYER``）。
    """
    deadline = config.now() + config.video_ready_timeout_s
    while True:
        _poll_tick(config)
        if _stop_requested(config):
            return None
        state = await read_video_state(page)
        if state is not None and state.is_ready:
            return state
        remaining = deadline - config.now()
        if remaining <= 0.0:
            return None
        await config.wait(min(config.poll_s, remaining))


async def _start_playback(page: VideoPage, config: PlaybackConfig) -> None:
    """静音 + 倍速 + play（一次下发；失败往上抛，由 :func:`learn_lesson` 兜底）。"""
    await apply_playback_settings(page, muted=config.mute, rate=config.rate)
    await play_video(page)


async def _recover_playback(
    page: VideoPage,
    config: PlaybackConfig,
    position: float,
) -> float | None:
    """停滞恢复：``play()`` 最多 ``recover_attempts`` 次，返回恢复后的新位置（失败 ``None``）。"""
    if config.recover_attempts <= 0:
        return None
    for _ in range(config.recover_attempts):
        _poll_tick(config)
        if _stop_requested(config):
            # 控制命中：别把「用户叫停」误判成 FAILED_STALL，交给调用方走 ABORTED
            return None
        await play_video(page)
        await config.wait(config.poll_s * 2)
        state = await read_video_state(page)
        if state is not None and state.current_time > position + config.motion_epsilon_s:
            return state.current_time
    return None


# ---------------------------------------------------------------------------
# 事件（只用 core.events 已有契约）
# ---------------------------------------------------------------------------


def _emit_overlay(sink: EventSink, overlays: tuple[Overlay, ...], config: PlaybackConfig) -> None:
    """干扰出现：逐个发 overlay.detected + 一条 human.required（带等待上限）。"""
    for overlay in overlays:
        sink.emit(
            OverlayDetected(
                overlay_kind=overlay.kind,
                action="await_human",
                detail=overlay.detail or overlay.handle,
                blocking=overlay.blocking,
            )
        )
    kinds = "、".join(sorted({overlay.kind.value for overlay in overlays}))
    sink.emit(
        HumanRequired(
            reason=f"检测到课中干扰：{kinds}",
            hint="请在弹窗/验证里手动处理，程序会自动续播；超时会保留现场并判本课失败",
            timeout_s=config.overlay_wait_s,
        )
    )


def _emit_overlay_resolved(sink: EventSink, overlays: tuple[Overlay, ...]) -> None:
    """干扰消失：再发一条 overlay.detected（action=resolved），日志里能看出「何时恢复」。"""
    for overlay in overlays:
        sink.emit(
            OverlayDetected(
                overlay_kind=overlay.kind,
                action="resolved",
                detail=overlay.detail or overlay.handle,
                blocking=overlay.blocking,
            )
        )


def _emit_terminal(sink: EventSink, lesson: Lesson, outcome: LessonOutcome) -> None:
    """发终态事件：成功 → lesson.done；失败 → lesson.failed（带 FailureReason）。

    ``ABORTED`` **不发任何课时终态事件**：控制中止不是失败，发 ``lesson.failed`` 会把
    用户叫停混进失败统计；它也不是完成，发 ``lesson.done`` 会虚报进度。事件流里表现为
    ``lesson.start`` 后直接接上层事件（与 skip 的处理口径一致，见 core/runner.py）。
    """
    if outcome.status is LessonStatus.ABORTED:
        LOGGER.info("课时被上层控制中止，不发 lesson.failed（不计失败统计）：%s", lesson.title)
        return
    if outcome.status is LessonStatus.COMPLETED:
        sink.emit(
            LessonDone(
                lesson_index=lesson.index,
                lesson_title=lesson.title,
                platform_progress=min(100.0, max(0.0, outcome.platform_progress or 100.0)),
                duration_s=max(0.0, outcome.duration_s),
            )
        )
        return
    sink.emit(
        LessonFailed(
            lesson_index=lesson.index,
            reason=_FAILURE_REASON[outcome.status],
            lesson_title=lesson.title,
            detail=outcome.reason or None,
            attempts=max(1, outcome.retries + 1),
        )
    )


# ---------------------------------------------------------------------------
# 播放循环
# ---------------------------------------------------------------------------


def _progress_failure_reason(
    config: PlaybackConfig,
    run: _LessonRun,
    percent: float | None,
    baseline: float,
    gained: float,
) -> str:
    """把「播完但进度上不去」翻译成人话（需求 B10 / C7 的卡点诊断入口）。"""
    if percent is None:
        return "视频已播完但读不到平台进度，无法确认上报（按进度未确认处理）"
    if run.retries >= config.retry_budget:
        return (
            f"视频播完、已回退 {run.retries} 次（预算 {config.retry_budget}）后平台仍只有"
            f" {percent:.1f}%，停止重播（需求 C5 有界重试）"
        )
    return (
        f"平台进度回退后只从 {baseline:.1f}% 涨到 {percent:.1f}%"
        f"（有效进展 {gained:.1f} < {config.progress_gain_threshold:g} 个百分点），"
        "判定上报无效，停止回退以免死循环（上游 65% 死循环的修法）"
    )


async def _play_loop(
    page: VideoPage,
    adapter: CourseAdapter,
    lesson: Lesson,
    config: PlaybackConfig,
    sink: EventSink,
    run: _LessonRun,
    video: VideoState,
) -> LessonOutcome:
    """播放主循环：每轮都读 currentTime / 平台进度 / 干扰，任何一个等待都有上限。"""
    duration = video.duration
    stall_position = video.current_time
    stall_progress = run.last_progress
    stall_at = config.now()
    progress_at_retry: float | None = None
    ended_deadline: float | None = None
    overlay_deadline: float | None = None
    overlay_episode: tuple[Overlay, ...] = ()
    overlay_episodes = 0

    while True:
        # 控制注入（B9）：每个 poll 周期先查停止/暂停/时长上限，命中即优雅收尾。
        _poll_tick(config)
        if _stop_requested(config):
            return await _abort_gracefully(page, run, _CONTROL_ABORT_REASON)
        now = config.now()
        video = await read_video_state(page)
        if (
            video is not None
            and video.is_ready
            and abs(video.duration - duration) > config.duration_epsilon_s
        ):
            # SPA 复用播放器后 duration 变了：更新基准 + 复位停滞计时 + 重新下发播放参数（上游 #193）
            duration = video.duration
            run.duration_s = duration
            ended_deadline = None
            LOGGER.info("课时 duration 变为 %.1fs，复位播放基准：%s", duration, lesson.title)
            await _start_playback(page, config)
            video = await read_video_state(page) or video
            stall_position = video.current_time
            stall_progress = run.last_progress
            stall_at = config.now()

        overlays = await _read_overlays(adapter, page)
        if overlays:
            if overlay_deadline is None:
                overlay_episodes += 1
                if overlay_episodes > config.overlay_episode_limit:
                    return _failure(
                        run,
                        LessonStatus.INTERRUPTED_OVERLAY,
                        f"本课干扰反复出现超过 {config.overlay_episode_limit} 次，放弃自动等待人工",
                    )
                overlay_deadline = now + config.overlay_wait_s
                overlay_episode = overlays
                run.advance(LessonState.VERIFYING)
                _emit_overlay(sink, overlays, config)
            if config.now() >= overlay_deadline:
                # 超时前最后复读一次：干扰期间平台可能已经把进度补到 100
                final = await _read_progress(adapter, page, lesson)
                if final is not None and final.lesson_percent is not None:
                    run.last_progress = final.lesson_percent
                    if final.lesson_percent >= 100.0:
                        return _success(run)
                kinds = "、".join(sorted({overlay.kind.value for overlay in overlay_episode}))
                return _failure(
                    run,
                    LessonStatus.INTERRUPTED_OVERLAY,
                    f"{kinds} 干扰 {config.overlay_wait_s}s 内没有消失，需要人工处理",
                )
            await config.wait(min(config.poll_s, overlay_deadline - config.now()))
            continue

        if overlay_deadline is not None:
            # 干扰消失：恢复播放；人工等待时间不计入停滞（需求 C6 与 D3 的联动）
            overlay_deadline = None
            _emit_overlay_resolved(sink, overlay_episode)
            overlay_episode = ()
            run.advance(LessonState.PLAYING)
            current = await read_video_state(page)
            if current is not None and not current.is_at_end(config.end_tolerance_s):
                await play_video(page)
            stall_position = current.current_time if current is not None else stall_position
            stall_progress = run.last_progress
            stall_at = config.now()

        progress = await _read_progress(adapter, page, lesson)
        percent = progress.lesson_percent if progress is not None else None
        if percent is not None:
            run.last_progress = percent

        # 完成判定：平台进度 ≥100 是唯一硬条件（C8）
        if percent is not None and percent >= 100.0:
            return _success(run)

        if video is not None and video.is_at_end(config.end_tolerance_s):
            if ended_deadline is None:
                ended_deadline = now + config.confirm_s
            if config.now() < ended_deadline:
                await config.wait(min(config.poll_s, ended_deadline - config.now()))
                continue
            # 确认窗口过后平台仍未到 100：有界回退重播（需求 C5）
            baseline = progress_at_retry if progress_at_retry is not None else 0.0
            gained = (percent if percent is not None else 0.0) - baseline
            can_retry = (
                percent is not None
                and run.retries < config.retry_budget
                and gained >= config.progress_gain_threshold
            )
            if not can_retry:
                return _failure(
                    run,
                    LessonStatus.FAILED_PROGRESS,
                    _progress_failure_reason(config, run, percent, baseline, gained),
                )
            if _stop_requested(config):
                # 回退重播前再查一次：别在用户叫停后又 seek/play 一轮
                return await _abort_gracefully(page, run, _CONTROL_ABORT_REASON)
            run.retries += 1
            progress_at_retry = percent
            target = seek_target_for_progress(percent, duration, config.seek_back_margin_s)
            sink.emit(
                LessonRetry(
                    lesson_index=lesson.index,
                    attempt=run.retries,
                    reason=f"视频播完但平台只有 {percent:.1f}%，回退到 {target:.1f}s 重播",
                    budget_left=max(0, config.retry_budget - run.retries),
                    lesson_title=lesson.title,
                )
            )
            LOGGER.info(
                "课时回退重播 #%d（平台 %.1f%% → %.1fs）：%s",
                run.retries,
                percent,
                target,
                lesson.title,
            )
            await seek_to(page, target)
            await play_video(page)
            ended_deadline = None
            stall_position = target
            stall_progress = percent
            stall_at = config.now()
            continue

        # 停滞检测（需求 C6）：currentTime 与平台进度都不推进才算
        moved = False
        if video is not None and video.current_time > stall_position + config.motion_epsilon_s:
            moved = True
        if percent is not None and (stall_progress is None or percent > stall_progress):
            moved = True
        if moved:
            if video is not None:
                stall_position = video.current_time
            if percent is not None:
                stall_progress = percent
            stall_at = now
        elif now - stall_at >= config.stall_s:
            recovered = await _recover_playback(page, config, stall_position)
            if _stop_requested(config):
                # 停在恢复探测期间被叫停：按控制中止收尾，不能误判成 FAILED_STALL
                return await _abort_gracefully(page, run, _CONTROL_ABORT_REASON)
            if recovered is not None:
                stall_position = recovered
                stall_at = config.now()
                continue
            return _failure(
                run,
                LessonStatus.FAILED_STALL,
                f"{config.stall_s}s 内 currentTime 与平台进度都没有推进，"
                f"play 恢复 {config.recover_attempts} 次仍不动",
            )
        await config.wait(config.poll_s)


async def _drive_lesson(
    page: VideoPage,
    adapter: CourseAdapter,
    lesson: Lesson,
    config: PlaybackConfig,
    sink: EventSink,
    run: _LessonRun,
) -> LessonOutcome:
    """跑完一节课的全部阶段，只返回结论；终态事件由 :func:`learn_lesson` 统一发。

    每个「等」的阶段（激活 / 播放器就绪 / 播放循环）都查 ``should_stop``：命中时
    优雅收尾成 ``ABORTED``，不会被误判成 ``FAILED_ACTIVATION`` / ``FAILED_PLAYER``。
    """
    if _stop_requested(config):
        return await _abort_gracefully(page, run, _CONTROL_ABORT_REASON)
    run.advance(LessonState.SELECTING)
    try:
        await adapter.activate(page, lesson)
        activated = await _wait_activated(page, adapter, lesson, config)
    except Exception as err:
        LOGGER.warning("激活课时失败（%s）：%s", lesson.title, err)
        return _failure(run, LessonStatus.FAILED_ACTIVATION, f"激活课时失败：{err!r}")
    if not activated:
        if _stop_requested(config):
            return await _abort_gracefully(page, run, _CONTROL_ABORT_REASON)
        return _failure(
            run,
            LessonStatus.FAILED_ACTIVATION,
            f"{config.activation_timeout_s}s 内课时没有变成 active（current 标记未出现）",
        )
    run.advance(LessonState.ACTIVE)
    video = await _wait_video_ready(page, config)
    if video is None:
        if _stop_requested(config):
            return await _abort_gracefully(page, run, _CONTROL_ABORT_REASON)
        return _failure(
            run,
            LessonStatus.FAILED_PLAYER,
            f"{config.video_ready_timeout_s}s 内 <video> 没有就绪（duration 无效或元素不存在）",
        )
    run.duration_s = video.duration
    run.advance(LessonState.PLAYING)
    if _stop_requested(config):
        return await _abort_gracefully(page, run, _CONTROL_ABORT_REASON)
    await _start_playback(page, config)
    return await _play_loop(page, adapter, lesson, config, sink, run, video)


async def learn_lesson(
    page: VideoPage,
    adapter: CourseAdapter,
    lesson: Lesson,
    config: PlaybackConfig,
    sink: EventSink,
) -> LessonOutcome:
    """把一节课播到平台 100%（或给出有界的失败结论）。

    流程（每步都有上限）：

    0. 每个 poll 周期先查 ``config.should_stop``：停止 / 暂停 / 时长上限命中 → 暂停播放、
       不再等待，返回 ``ABORTED``（不发 ``lesson.failed``、不计失败统计，需求 B9）；
    1. ``adapter.activate`` → 轮询 ``is_active``（≤ ``activation_timeout_s``）；
    2. 等 ``<video>`` 就绪（``duration`` > 0，≤ ``video_ready_timeout_s``）；
    3. 静音 + 倍速 + play；
    4. 轮询（``poll_s``）：读 currentTime/duration 与平台进度；``duration`` 变了就复位基准；
    5. 平台 ≥100 → COMPLETED；视频到末尾再复读 ``confirm_s`` 秒仍不足 → 有界回退重播（C5）
       或 FAILED_PROGRESS；
    6. 停滞（``stall_s`` 内 currentTime 与平台进度都不动）→ ``play()`` 最多 2 次 → FAILED_STALL；
    7. 干扰（验证码/弹窗）→ ``overlay.detected`` + ``human.required``，限时等消失，
       超时 → INTERRUPTED_OVERLAY。

    Args:
        page: 播放页（Playwright ``Page`` 或同构假对象）。
        adapter: 课型适配器（提供 activate / is_active / progress / overlays）。
        lesson: 目标课时。
        config: 播放参数（全部可调；测试注入虚拟时钟与极小超时）。
        sink: 事件出口（UI / JSONL / 测试收集器）。

    Returns:
        :class:`LessonOutcome`；**不抛异常**（播放期异常统一归为 FAILED_PLAYER），
        便于上层做失败隔离（需求 E6）。控制回调命中时返回 ``ABORTED``（``ok`` 与
        ``aborted`` 属性可区分三种结论：成功 / 失败 / 控制中止）。

    示例::

        outcome = await learn_lesson(page, WisdomAdapter(), lesson, PlaybackConfig(), sink)
        if outcome.ok:
            print(f"完成，用时 {outcome.elapsed_s:.1f}s，回退 {outcome.retries} 次")
        else:
            print(f"失败 {outcome.status}：{outcome.reason}（平台 {outcome.platform_progress}%）")
    """
    started_at = config.now()
    sink.emit(LessonStart(lesson_index=lesson.index, lesson_title=lesson.title))
    run = _LessonRun()
    try:
        outcome = await _drive_lesson(page, adapter, lesson, config, sink, run)
    except Exception as err:
        # 不抛给上层：单课失败不能毁整轮（需求 E6），但要留可读原因
        LOGGER.warning("播放课时出现未分类异常（%s）：%s", lesson.title, err)
        outcome = _failure(run, LessonStatus.FAILED_PLAYER, f"播放过程中出现异常：{err!r}")
    outcome = replace(outcome, elapsed_s=max(0.0, config.now() - started_at))
    _emit_terminal(sink, lesson, outcome)
    return outcome