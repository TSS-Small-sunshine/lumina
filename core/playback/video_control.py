"""播放器控制：video.js ``<video>`` 元素的最小读写封装（需求 C1/C2/C4 的 IO 层）。

职责边界：

* **只碰 ``<video>`` 元素本身**：静音、倍速、play、seek、读 ``currentTime`` / ``duration``；
* **不等待、不重试、不做判定**：所有「等多久」与「算不算失败」都在
  :mod:`core.playback.lesson_runner`，这样「所有等待都有上限」只需审计 runner 一处；
* 解析层 :class:`VideoState` 是纯数据，单测可以只喂 dict（不需要浏览器）。

真机事实（2026-12-15 wisdom 实测）：播放器是 video.js，页面里就是原生 ``<video>``，
``vjs-*`` 只是控件外壳，所以定位只用标签名即可；播放器容器的 ``.vjs-progress-holder``
其 ``aria-valuenow`` 是 0~1 的**播放位置**，而平台进度看的是课时节点里的
``.el-progress[role=progressbar][aria-valuenow]``（0~100）——两者不是一回事，
所以本模块只读 ``<video>``，平台进度由适配器负责。

倍速存在「下发 ≠ 生效」的真机问题（2026-12-16 反馈：``--rate 1.8`` 可能被平台重置或
夹回自己的档位）：:class:`VideoState` 因此把 ``playbackRate`` 与 ``videoWidth`` 一起读回，
:func:`set_rate` 下发后**再读一次**确认（容差 :data:`RATE_TOLERANCE` = ±0.05）——
**读回值才是判定依据**，下发成功只代表脚本跑过去了。

JS 片段一律用模块常量暴露：假 page 按常量分发，测试因此能证明「跑的是同一段脚本」，
而不是另写一套假实现。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Final, Protocol, runtime_checkable

__all__ = [
    "DEFAULT_MAX_RATE",
    "DEFAULT_MIN_RATE",
    "JS_APPLY_SETTINGS",
    "JS_PLAY",
    "JS_READ_STATE",
    "JS_SEEK",
    "RATE_TOLERANCE",
    "RateApplyResult",
    "VideoPage",
    "VideoState",
    "apply_playback_settings",
    "clamp_rate",
    "play_video",
    "rates_match",
    "read_video_state",
    "seek_target_for_progress",
    "seek_to",
    "set_rate",
    "video_state_from_raw",
]

#: 倍速允许区间（需求 C1：≤1.8；下限沿用上游 limitSpeed 下限，见 spec/timing.yaml config_bounds）。
DEFAULT_MIN_RATE: Final = 0.5
DEFAULT_MAX_RATE: Final = 1.8

#: 倍速读到非法值时的兜底：正常速度（**不要**放大，慢放比快放安全）。
DEFAULT_RATE: Final = 1.0

#: 倍速「读回确认」的容差（需求 C1 的验证口径）：读回值与目标差 ≤ 该值才算真的生效。
#: 平台/播放器会把倍速夹到自己的档位（video.js 常见 0.25 步进），所以不能要求完全相等。
RATE_TOLERANCE: Final = 0.05


# ---------------------------------------------------------------------------
# JS 片段：一次 evaluate 一个动作，不在页面里写循环/等待
# ---------------------------------------------------------------------------

#: 读播放器状态；没有 ``<video>`` 时返回 ``null``（runner 据此判「播放器未就绪」）。
JS_READ_STATE: Final = """
() => {
  const v = document.querySelector('video');
  if (!v) return null;
  return {
    currentTime: Number.isFinite(v.currentTime) ? v.currentTime : 0,
    duration: Number.isFinite(v.duration) ? v.duration : 0,
    paused: Boolean(v.paused),
    ended: Boolean(v.ended),
    muted: Boolean(v.muted),
    playbackRate: Number.isFinite(v.playbackRate) ? v.playbackRate : null,
    readyState: Number.isFinite(v.readyState) ? v.readyState : 0,
    videoWidth: Number.isFinite(v.videoWidth) ? v.videoWidth : 0,
  };
}
"""

#: 静音 + 倍速一次下发（参数 ``[muted, rate]``）；返回是否找到了 ``<video>``。
JS_APPLY_SETTINGS: Final = """
([muted, rate]) => {
  const v = document.querySelector('video');
  if (!v) return false;
  v.muted = Boolean(muted);
  try {
    v.playbackRate = Number(rate);
  } catch (err) {
    return false;
  }
  return true;
}
"""

#: 播放：吞掉 ``play()`` 的 promise 拒绝（自动播放策略/权限报错不该冒成异常）。
JS_PLAY: Final = """
() => {
  const v = document.querySelector('video');
  if (!v) return false;
  const result = v.play();
  if (result && typeof result.catch === 'function') result.catch(() => {});
  return true;
}
"""

#: seek（参数 ``[seconds]``）：目标由调用方算好，这里只夹到非负。
JS_SEEK: Final = """
([seconds]) => {
  const v = document.querySelector('video');
  if (!v) return false;
  const target = Number(seconds);
  if (!Number.isFinite(target)) return false;
  v.currentTime = Math.max(0, target);
  return true;
}
"""


@runtime_checkable
class VideoPage(Protocol):
    """:mod:`core.playback.video_control` 需要的页面能力（Playwright ``Page`` 的子集）。

    单测可传只实现 ``evaluate`` 的假对象；真机传 Playwright ``Page``。
    """

    async def evaluate(self, expression: str, arg: Any = None) -> Any: ...


@dataclass(frozen=True, slots=True)
class VideoState:
    """``<video>`` 的一次快照（纯数据，可比较、可序列化）。

    Attributes:
        current_time: 播放位置（秒）。
        duration: 总时长（秒）；``0`` 表示还没拿到元数据。
        paused: 是否暂停。
        ended: 是否已播放到末尾。
        muted: 是否静音（读不到时为 ``False``，不影响判定）。
        playback_rate: 实际生效倍速（**读回值**，不是下发目标）；读不到为 ``None``。
        ready_state: ``HTMLMediaElement.readyState``（0~4）。
        video_width: ``videoWidth``（像素）；``0`` = 还没出画面（判断是否真的在播）。
    """

    current_time: float = 0.0
    duration: float = 0.0
    paused: bool = True
    ended: bool = False
    muted: bool = False
    playback_rate: float | None = None
    ready_state: int = 0
    video_width: int = 0

    @property
    def is_ready(self) -> bool:
        """``duration`` 有效 = 元数据到手（上游 F3「30s 拿不到 duration」的反面）。"""
        return self.duration > 0.0 and math.isfinite(self.duration)

    @property
    def is_playing(self) -> bool:
        """是否处于「在播」状态（未暂停、未播完）——不依赖 ``currentTime`` 是否在动。"""
        return not self.paused and not self.ended

    @property
    def is_really_playing(self) -> bool:
        """是否真的在出画面：在播 **且** ``videoWidth`` > 0（排除「没挂到视频源」）。"""
        return self.is_playing and self.video_width > 0

    @property
    def position_ratio(self) -> float | None:
        """播放位置占比 0~1；没就绪时返回 ``None``（不要拿 0 冒充）。"""
        if not self.is_ready:
            return None
        return min(max(self.current_time / self.duration, 0.0), 1.0)

    def is_at_end(self, tolerance_s: float = 1.0) -> bool:
        """是否到末尾。

        规则：``ended`` 可信就直接用；否则只有「距末尾 ≤ tolerance_s **且已暂停**」才算——
        仍在播放时不能提前判末尾，否则会早 1s 进入完成确认（真机上表现为「还差 1 秒就去
        回退重播」，与本文件要避免的「反复回退」相反）。
        """
        if self.ended:
            return True
        if not self.is_ready:
            return False
        if self.current_time < self.duration - max(0.0, tolerance_s):
            return False
        return self.paused


@dataclass(frozen=True, slots=True)
class RateApplyResult:
    """一次 :func:`set_rate` 的结果（读回确认后的数据，日志里能带上「实际生效值」）。

    Attributes:
        requested: 夹紧之后真正下发的目标倍速。
        observed: 下发后读回的倍速；页面没有 ``<video>`` 或读不到时为 ``None``。
        found: 页面上是否找到了 ``<video>``。
        tolerance: 判定「已生效」的容差（默认 :data:`RATE_TOLERANCE`）。
    """

    requested: float
    observed: float | None = None
    found: bool = False
    tolerance: float = RATE_TOLERANCE

    @property
    def applied(self) -> bool:
        """读回值是否在容差内：``False`` = 平台没接受该倍速（被重置 / 被夹档 / 被限制）。"""
        return self.found and rates_match(self.observed, self.requested, tolerance=self.tolerance)


def _as_float(raw: object, default: float = 0.0) -> float:
    """转 float；bool / 坏值 / NaN / Inf 一律退回 ``default``。"""
    if isinstance(raw, bool):
        return default
    try:
        value = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return value if math.isfinite(value) else default


def _as_bool(raw: object, *, default: bool = False) -> bool:
    return default if raw is None else bool(raw)


def video_state_from_raw(raw: object) -> VideoState | None:
    """evaluate 结果 → :class:`VideoState`；``None`` / 非映射（没找到 ``<video>``）→ ``None``。"""
    if not isinstance(raw, dict):
        return None
    rate_raw = raw.get("playbackRate")
    rate = _as_float(rate_raw, default=-1.0)
    return VideoState(
        current_time=max(0.0, _as_float(raw.get("currentTime"))),
        duration=max(0.0, _as_float(raw.get("duration"))),
        paused=_as_bool(raw.get("paused"), default=True),
        ended=_as_bool(raw.get("ended")),
        muted=_as_bool(raw.get("muted")),
        playback_rate=rate if rate >= 0.0 else None,
        ready_state=int(_as_float(raw.get("readyState"))),
        video_width=int(_as_float(raw.get("videoWidth"))),
    )


def clamp_rate(rate: object, *, minimum: float = DEFAULT_MIN_RATE, maximum: float = DEFAULT_MAX_RATE) -> float:
    """把倍速夹进 ``[0.5, 1.8]``（需求 C1）；非法值退回 1.0。"""
    value = _as_float(rate, default=DEFAULT_RATE)
    return min(max(value, minimum), maximum)


def rates_match(
    observed: float | None,
    target: float,
    *,
    tolerance: float = RATE_TOLERANCE,
) -> bool:
    """读回倍速是否可视为「已生效」：``|observed - target| <= tolerance``。

    读不到（``None``）/ NaN 一律 ``False``：无法证明生效就当没生效，由调用方决定是否重下发。
    """
    if observed is None or not math.isfinite(observed):
        return False
    return abs(observed - target) <= max(0.0, tolerance)


def seek_target_for_progress(percent: float, duration: float, margin_s: float = 0.0) -> float:
    """平台进度百分比 → 回退目标秒数（需求 C5：目标 = 进度对应时间 − margin）。

    结果夹在 ``[0, duration]``：进度 0 → 从头播；进度 100 → 末尾（调用方只在 <100 时回退）。
    """
    total = max(0.0, _as_float(duration))
    if total <= 0.0:
        return 0.0
    ratio = min(max(_as_float(percent), 0.0), 100.0) / 100.0
    target = total * ratio - max(0.0, _as_float(margin_s))
    return min(max(target, 0.0), total)


# ---------------------------------------------------------------------------
# IO 层：每个动作只发一次 evaluate，不重试、不等待
# ---------------------------------------------------------------------------


async def read_video_state(page: VideoPage) -> VideoState | None:
    """读 ``<video>`` 快照；页面上没有 ``<video>`` 时返回 ``None``。"""
    return video_state_from_raw(await page.evaluate(JS_READ_STATE))


async def apply_playback_settings(
    page: VideoPage,
    *,
    muted: bool = True,
    rate: float = DEFAULT_MAX_RATE,
) -> bool:
    """下发静音 + 倍速（倍速先夹进 0.5~1.8）；返回是否找到了 ``<video>``。"""
    return await page.evaluate(JS_APPLY_SETTINGS, [bool(muted), clamp_rate(rate)]) is True


async def play_video(page: VideoPage) -> bool:
    """请求播放（不校验结果，是否真的在播由 runner 读 ``currentTime`` 判断）。"""
    return await page.evaluate(JS_PLAY) is True


async def seek_to(page: VideoPage, seconds: float) -> bool:
    """跳到 ``seconds``（非负）；返回是否找到了 ``<video>``。"""
    return await page.evaluate(JS_SEEK, [max(0.0, _as_float(seconds))]) is True


async def set_rate(
    page: VideoPage,
    rate: float,
    *,
    tolerance: float = RATE_TOLERANCE,
) -> RateApplyResult:
    """只改倍速，并**读回确认**（容差 ±``tolerance``，需求 C1）。

    真机反馈「1.8 这个倍速档有问题」的可能形态都在这里暴露：平台把 rate 重置回 1.0、
    把 1.8 夹到自己的档位、或者设置了但被下一个 ``loadedmetadata`` 覆盖——
    调用方只能靠 :attr:`RateApplyResult.observed` / :attr:`RateApplyResult.applied` 判断。

    实现上用 ``JS_READ_STATE`` + ``JS_APPLY_SETTINGS``（后者同时设置 muted，所以用**当前**
    muted 重下发），不新增页面脚本：所有假 page 只需认识这两个已有常量即可测试。
    """
    target = clamp_rate(rate)
    state = await read_video_state(page)
    if state is None:
        return RateApplyResult(requested=target, observed=None, found=False, tolerance=tolerance)
    await apply_playback_settings(page, muted=state.muted, rate=target)
    after = await read_video_state(page)
    observed = after.playback_rate if after is not None else None
    return RateApplyResult(
        requested=target,
        observed=observed,
        found=True,
        tolerance=tolerance,
    )
