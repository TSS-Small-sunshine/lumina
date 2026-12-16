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
| INTERRUPTED_OVERLAY | 干扰（验证码/弹窗）在 ``overlay_wait_s`` 内没消失（含激活阶段的验证层，T20） | ``lesson.failed`` / ``FailureReason.HUMAN_TIMEOUT`` |
| FAILED_ACTIVATION | 选课/激活超时 | ``lesson.failed`` / ``FailureReason.ACTIVATE_TIMEOUT`` |
| FAILED_PLAYER | ``<video>`` 不就绪 / 播放期异常（上游 F3/F8） | ``lesson.failed`` / ``FailureReason.PLAYBACK_ERROR`` |
| ABORTED | 上层控制（停止 / 暂停 / 时长上限）在课时内命中 | **不发** ``lesson.failed``（不计失败统计） |

事件契约：只发 :mod:`core.events` 里**已有**的事件（lesson.start / lesson.retry / lesson.done /
lesson.failed / overlay.detected / human.required），不新增 kind、不改字段。

## 倍速自愈 / 诊断 / 人工等待（T16，真机反馈 2026-12-16）

真机反馈三连之一：``--rate 1.8`` 报「1.8 这个倍速档有问题」——而旧实现只在进课时
``apply_playback_settings`` 下发一次、**之后不再校验**，所以「下发成功」被当成了
「真的按 1.8 在播」。另一条：课中弹题人工答完后没有自检播放状态，视频还暂停着，
最后被判停滞。本模块的修法（全部有节流、有上限）：

* **读回真实状态**：每 poll 都拿 ``playbackRate / paused / currentTime / duration``
  （见 :mod:`core.playback.video_control`）；倍速读回值与目标差 > :data:`RATE_TOLERANCE`
  （0.05）→ 视为「被平台重置」，重新下发；非预期 ``paused=True`` → 重新 play +
  恢复静音/倍速。动作按 ``rate_check_interval_s``（默认 2s）节流，暂停恢复次数复用
  ``recover_attempts``，日志里带「目标 vs 读回」。
* **诊断行**：默认每 ``diagnostic_interval_s``（5s）一条，格式固定为
  ``rate=1.80 paused=False t=123.4/1188.0 platform=68.0%``——下次真机跑就能一眼看出
  1.8 到底有没有生效（这是本任务唯一能闭环「1.8 不生效」的证据）。
* **人工等待与停滞解耦**：``should_stop`` 未置位时检测到 overlay（弹题/验证）→ 记
  「人工等待开始」并暂停停滞计时；overlay 消失后**重新 play + 恢复静音/倍速**并读回
  确认；等待时长从 ``elapsed_s`` 里剔除（``human_wait_excludes_stall``，默认 True）。

## 课中弹题（T17）

干扰层里 ``OverlayKind.QUIZ`` 的那一条不再直接交人工：先调 :mod:`core.playback.quiz`
做「探测 → 规则作答 → 校验 selected → 提交 → 确认弹层消失」，成功就恢复播放继续本课；
失败 / 解析不到选项 / 提交后弹层不消失 → 记一条 ``overlay.detected``（action=rule_answer_failed）
+ 窗口前置 + 发 ``human.required``，再走原有的有界人工等待（超时 INTERRUPTED_OVERLAY）。

首次命中还会把弹层 DOM 落盘到 ``<quiz_dump_root>/quiz-<时间戳>/``（默认仓库下 ``_诊断``）：
这是「真机上一次都没采过弹题 DOM」的补丁——下次再遇到弹题，把那个目录发回来就能定选择器。

## 弹题内容异步加载 + 关闭失败重载续播（T21，真机 2026-12-16 10:09）

真机：弹层出现瞬间容器里的 ``.ques`` 是空的（题目内容异步加载），T18 抢跑解析必然 0 选项，
「点关闭后 5s 没消失」也很可能是内容没就绪；整轮最后卡在人工等待 300s（白跑 11 分钟）。

1. 探测改用 ``detect_quiz(page, wait_ready=True)``：先等容器内 ``.ques .item`` /
   ``.options .option`` > 0（上限 ``quiz_ready_wait_s``，默认 8s），就绪后重新解析；
2. 关闭按 T21 四级策略升级（见 :mod:`core.playback.quiz`）；
3. 关闭全失败且是 AI 随堂练习 → **重载课程页 + 重新激活当前课时**续播（页面 ``reload``
   用鸭子类型取；激活走 ``adapter.activate`` + ``is_active``，每课时最多一次），
   重载后弹层仍在才转人工——不再白等 300s。

## 倍速与平台进度对齐（T19，真机 2026-12-16 09:00 实测）

真机结论：``rate=1.80`` 全程生效、没被平台重置，但**平台进度按墙钟记**——视频 t=372s
（98%）时平台只有 54%；380s 的课播完平台 55%，回退两次才补到 100%，327s 里 2/3 花在
回退重播。本模块的自适应对齐（``adaptive_rate``，默认开）：

* 每个 poll 算 ``lag = 视频进度% - 平台进度%``（视频进度 = ``currentTime / duration * 100``）；
* ``lag >= catch_up_high``（默认 20）→ 目标倍速临时降到 ``catch_up_rate``（默认 1.0），
  等 ``lag <= catch_up_low``（默认 8）再恢复目标倍速（迟滞区间避免 1.8/1.0 反复横跳）；
* 回退重播次数达到 ``retry_budget // 2`` 且 lag 仍在高位 → 本课剩余固定 ``catch_up_rate``，
  不再冲高（把回退预算留给真正追不上来的平台，而不是追自己）；
* 自愈（T16）以「当前目标倍速」为准，不会把主动降速误判成被平台重置又拉回 1.8；
* 诊断行新增 ``lag=``：``rate=1.80 lag=18.3 paused=False t=123.4/380.0 platform=45.0%``；
  降速/恢复各打一条 INFO（含 lag 与阈值，真机日志可回溯）。

## 激活被验证层阻断 → 转人工等待（T20，真机 2026-12-16 09:37）

真机：``learn_course --max-lessons 1 --rate 1.5`` 在 0.7s 内把整节课记成
``activate_timeout``——``adapter.activate()`` 看见易盾验证就直接抛 blocked，播放层当成失败。
**这是错的处理方式**：人机验证是给「人」解的，用户把滑块拖过去就能继续。现在的处理
（全部有上限、有事件、有证据）：

1. 捕获激活阶段的 blocked 异常（适配器约定：异常带 ``overlays``，非空 = 可以等人工）：
   发 ``overlay.detected``（kind/detail）+ ``human.required``（``timeout_s=overlay_wait_s``）；
2. ``page.bring_to_front()`` 前置窗口 + WARNING 日志「需要你处理验证：…，最多等 N 秒」；
3. 每 ``overlay_human_poll_s``（默认 2s）轮询遮挡是否消失，上限 ``overlay_wait_s``
   （默认 300s）；
4. 消失后重试 activate（≤ ``activate_retries`` 次，间隔 ``activate_retry_interval_s`` = 1s），
   成功就继续播放；又弹出来就再等一轮（轮数也有上限）；
5. 等满上限 → ``INTERRUPTED_OVERLAY`` / ``HUMAN_TIMEOUT``（**不是** ``playback_error``），
   并把超时现场截图留在证据目录里。

人工等待不计入停滞/耗时（复用 T16 语义）：等待时长累加进 ``run.human_wait_s``，
``elapsed_s`` 按 ``human_wait_excludes_stall`` 剔除；等待期间 ``should_stop`` 命中时按
``ABORTED`` 收尾不记失败。

首次阻断还会落证据到 ``_诊断/overlay-<时间戳>/``（``page.png`` / ``overlay.html`` /
``meta.json``）：用来判「真验证弹窗 vs 离屏容器误报」——离屏容器的 ``y=-1000000`` 与祖先
``transform: translate(-1000000px)`` 会直接写在 meta 里。证据由适配器提供（谁懂 DOM 谁采），
播放内核只负责落盘。

## 起播对齐：按平台进度把「上次播放位置」拉回来（T22，真机 2026-12-16 11:36；T24 补前跳）

真机：课时 ``3.1 大模型定义和发展历程``（1188.4s）起播的**第一行**诊断就是
``rate=1.80 lag=27.8 t=972.2/1188.4 platform=54.0%``——浏览器记住了上次的播放位置，
视频从 972.2s（81.8%）起播，平台只认 54%（641.7s）。lag 从起播就 27.8 → 自适应立刻把
倍速降到 1.0，白跑约 330s 视频时间，最后仍靠一次回退重播才补到 100%（总耗时 322s）。

修法：在「激活完成 + ``<video>`` 就绪 + 开始播放」之前做一次**起播对齐**
（``start_align``，默认开；``start_align_tolerance_s``，默认 10s）：

* 读平台进度与 ``duration``；**读不到进度就不动**（不能猜位置）；
* ``target_s = platform% / 100 * duration``；
* ``currentTime > target_s + 容差`` → ``seek(target_s)`` 并读回确认（±2s），日志
  ``起播对齐：视频 972.2s 超前平台 54.0%（目标 641.7s），已回退对齐``；
* ``currentTime < target_s - 容差`` → **前跳** ``seek(target_s)``（T24，真机
  2026-12-16 13:14：起播 0.3s、平台 50%（目标 424.8s），旧口径「不前跳」导致之后约 258s
  墙钟白看平台已记为学过的内容）；日志
  ``起播对齐：视频 0.3s 落后平台 50.0%（目标 424.8s），已前跳到平台位置``，同样读回确认；
* ``|currentTime - target_s| <= 容差`` → **不动**（不为几秒差异抖动）；
* 对齐后复位 lag 基准（``run.last_progress`` / 自适应状态），避免刚对齐就被 T19 误判成
  「视频跑太快」而立刻降速。

按真机回放段的平台记账效率（回退后 99.5s 内平台 +28 点）推算，54%→100% 约 160s 墙钟
即可完成，省掉首轮那 223s 的空耗（平台每记 1 点约 3.5s 墙钟），且对齐后不再消耗回退预算。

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
import inspect
import json
import logging
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Final

from core.diagnose.snapshot import redact_url, strip_scripts_from_html
from core.events import (
    EventSink,
    FailureReason,
    HumanRequired,
    LessonDone,
    LessonFailed,
    LessonProgress,
    LessonRetry,
    LessonStart,
    OverlayDetected,
    OverlayKind,
)
from core.platform.base import CourseAdapter, Lesson, Overlay, PlatformProgress
from core.playback.quiz import (
    QuizStatus,
    answer_quiz,
    capture_quiz,
    detect_quiz,
    new_quiz_dump_dir,
)
from core.playback.state_machine import LessonState, can_transition, require_transition
from core.playback.video_control import (
    RATE_TOLERANCE,
    VideoPage,
    VideoState,
    apply_playback_settings,
    clamp_rate,
    play_video,
    rates_match,
    read_video_state,
    seek_target_for_progress,
    seek_to,
    set_rate,
)
from core.quiz_archive import write_quiz_result

__all__ = [
    "JS_PAUSE_VIDEO",
    "OVERLAY_DUMP_DIRNAME",
    "OVERLAY_EVIDENCE_SCHEMA",
    "START_ALIGN_READBACK_TOLERANCE_S",
    "LessonCarry",
    "LessonOutcome",
    "LessonStatus",
    "OverlayDump",
    "PlaybackConfig",
    "capture_overlay_evidence",
    "default_overlay_dump_root",
    "format_diagnostic",
    "learn_lesson",
    "new_overlay_dump_dir",
    "progress_lag",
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

#: 起播对齐后读回 ``currentTime`` 的确认容差（秒，T22）：超出只告警，不重复 seek
#: （平台/播放器对 seek 的落点可能有几百毫秒误差，2s 足够区分「跳过去了」与「没跳」）。
START_ALIGN_READBACK_TOLERANCE_S: Final = 2.0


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


@dataclass(slots=True)
class LessonCarry:
    """跨「暂停 → 重入同一课时」保留的每课累计预算（R-04）。

    Runner 在同一课时重入时把同一个对象放进 ``PlaybackConfig.lesson_carry``：
    ``learn_lesson`` 开始时读入、结束时写回，于是暂停再继续不会把下面的计数清零：

    * ``retries``：已用回退次数（C5 单课累计 ≤ ``retry_budget``）；
    * ``quiz_reloaded``：本课时是否已用掉「弹题重载续播」那一次（T21 每课最多一次）；
    * ``overlay_dumped`` / ``quiz_dumped``：首次证据采集已做过就不再重复落盘；
    * ``overlay_episodes``：干扰「出现-消失」轮数（``overlay_episode_limit`` 跨重入累计）；
    * ``catch_up_locked`` / ``progress_at_retry``：自适应降速锁定与回退进度基线。
    """

    retries: int = 0
    quiz_reloaded: bool = False
    overlay_dumped: bool = False
    quiz_dumped: bool = False
    overlay_episodes: int = 0
    catch_up_locked: bool = False
    progress_at_retry: float | None = None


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
        start_align: 起播对齐（T22/T24，默认 True）：开始播放前按平台进度对齐视频位置——
            视频**超前**平台就回退，**落后**平台就前跳（T24：落后那段平台已记为学过，
            按正常播放追等于白看）；平台进度读不到就不动。
        start_align_tolerance_s: 起播对齐的容差（秒，T22，默认 10.0）：与平台位置相差不到
            该值视为已对齐，不做 seek，避免为几秒差异抖动。
        video_ready_timeout_s: 等 ``<video>`` 就绪（``duration`` > 0）的上限（替代上游 24h）。
        recover_attempts: 停滞时 ``play()`` 恢复的最大次数。
        end_tolerance_s: 判「到末尾」的容差（与上游 1.0s 一致）。
        duration_epsilon_s: ``duration`` 变化超过该值即视为切课/换源。
        motion_epsilon_s: ``currentTime`` 判「有推进」的最小步长。
        overlay_episode_limit: 单课干扰「出现-消失」次数的上限（防抖动型死循环）。
        rate_check_interval_s: 倍速/暂停自愈的检查节流间隔（秒，T16）：读回 rate 漂移或
            非预期暂停时重新下发，最快每个间隔一次，避免和平台「每轮改回去」对打。
        diagnostic_interval_s: 播放诊断行的打印间隔（秒，T16），默认每 5s 一行：
            ``rate=1.80 paused=False t=123.4/1188.0 platform=68.0%``。
        progress_interval_s: 单课时进度心跳（``lesson.progress`` 事件，T27）的发送间隔
            （秒，默认 5s，与诊断行同频、同位置发送）：视频读到 100% 的那一轮不发
            （终态 ``lesson.done`` 会带 100%），回退重播 / 完成时不额外补发，避免刷屏。
        human_wait_excludes_stall: 人工等待（弹题/验证）时长是否从 ``elapsed_s`` 中剔除
            （T16，默认 True）；停滞计时在人工等待期间本来就暂停。
        adaptive_rate: 是否按「视频进度 - 平台进度」自适应调整倍速（T19，默认 True）：
            平台追不上视频时临时降速，追上后恢复；关掉即回到 T16 的固定倍速行为。
        catch_up_high: 触发降速的 lag 阈值（百分点，T19，默认 20）。
        catch_up_low: 恢复目标倍速的 lag 阈值（百分点，T19，默认 8）：降速后要等平台追到
            这个距离内才重新提速（迟滞区间，防抖动）。
        catch_up_rate: 降速档（T19，默认 1.0，即真实速度）——平台按墙钟计时时先把 lag 冻住、
            不再扩大；需要更快追平可调小（下限仍按 0.5 夹紧）。
        quiz_auto_answer: 检测到课中弹题时是否先尝试规则作答（T17，默认 True）：
            成功 → 恢复播放继续本课；失败/解析不到 → 发 ``human.required`` 交人工。
        quiz_dump_root: 弹题 DOM 采集的根目录（T17；默认 None = 仓库下 ``_诊断``）。
            本课第一次遇到弹题时会把弹层 outerHTML/截图/候选选择器命中数写到
            ``<root>/quiz-<时间戳>/``，供之后定选择器；不写就不写，绝不影响播放。
        quiz_ready_wait_s: 弹题内容异步加载的等待上限（秒，T21，默认 8.0）：真机弹层出现
            瞬间 ``.ques`` 是空的，先等容器内 ``.ques .item`` / ``.options .option`` > 0
            再解析（就绪后重新解析一次）；0 = 不等待。
        quiz_prefer_close_non_ai: 非 AI 普通弹题是否**先尝试关闭**（T23，默认 False）：
            默认两种弹题都直接作答（需求基线 D08「弹题自动作答默认开启」；真机实测关闭入口
            全部无效）；置 True 时普通弹题先走 T21 四级关闭策略，关不掉再重载续播/作答。
            AI 随堂练习永远不关闭，这个开关对它无效。
        overlay_human_poll_s: 激活被验证层阻断后「遮挡是否消失」的轮询间隔（T20，默认
            2.0s）：间隔太短会一直抢 CDP，太长用户处理完也要干等。
        activate_retries: 遮挡消失后重试 activate 的最多次数（T20，默认 3）：
            人工解完验证后平台偶尔还会再弹一次，给几次重试但不无限循环。
        activate_retry_interval_s: 每次重试之间的间隔（T20，默认 1.0s）：
            给页面一点时间把弹层状态落下去。
        overlay_dump_root: 遮挡证据（T20）落盘的根目录；None = 仓库下 ``_诊断``。
            本课第一次阻断时写 ``<root>/overlay-<时间戳>/``（page.png / overlay.html /
            meta.json），后续阻断不再重复采集（节流）。
        clock: 时间源（默认 ``time.monotonic``，测试注入虚拟时钟）。
        sleep: 等待函数（默认 ``asyncio.sleep``，测试注入快进实现）。
        should_stop: 控制注入（B9）：每个 poll 周期查一次，返回 ``True`` 表示上层要求
            停止 / 暂停 / 到达时长上限；命中后优雅收尾（暂停播放、不再等待）并返回
            :attr:`LessonStatus.ABORTED`；``None`` = 不查（M1 单独使用时的默认）。
        on_poll: 每个 poll 周期回调一次（供上层做时长统计）；抛异常只记 warning。
        lesson_carry: 跨「暂停 → 重入同一课时」保留的每课累计预算（R-04）；``None`` =
            每次 ``learn_lesson`` 从零开始（M1 单独使用的默认）。Runner 在同一课时重入时
            传同一个 :class:`LessonCarry` 对象，retry_budget / quiz_reloaded / 干扰次数 /
            首次 dump 节流不会因为暂停再继续而清零。
        course_title: 当前课程名（只用于弹题归档的 ``course_title`` 字段；Runner 传入）。
        quiz_archive_path: 弹题归档文件路径（``None`` = :mod:`core.quiz_archive` 的仓库
            ``userdata/quiz-archive.jsonl`` 默认；Runner / worker 传入真实 userdata 路径）。
        on_human_wait: 人工等待（验证码 / 弹题等人工处理）开始/结束时各回调一次
            （``True`` = 开始等待，``False`` = 结束；R-05：Runner 据此把人工等待从时长
            上限里剔除）。抛异常只记 warning。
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
    start_align: bool = True
    start_align_tolerance_s: float = 10.0
    video_ready_timeout_s: float = 30.0
    recover_attempts: int = 2
    end_tolerance_s: float = 1.0
    duration_epsilon_s: float = 1.0
    motion_epsilon_s: float = 0.05
    overlay_episode_limit: int = 20
    rate_check_interval_s: float = 2.0
    diagnostic_interval_s: float = 5.0
    progress_interval_s: float = 5.0
    human_wait_excludes_stall: bool = True
    adaptive_rate: bool = True
    catch_up_high: float = 20.0
    catch_up_low: float = 8.0
    catch_up_rate: float = 1.0
    quiz_auto_answer: bool = True
    quiz_dump_root: Path | None = None
    quiz_ready_wait_s: float = 8.0
    quiz_prefer_close_non_ai: bool = False
    overlay_human_poll_s: float = 2.0
    activate_retries: int = 3
    activate_retry_interval_s: float = 1.0
    overlay_dump_root: Path | None = None
    clock: ClockFn = _default_clock
    sleep: SleepFn = _default_sleep
    should_stop: Callable[[], bool] | None = None
    on_poll: Callable[[], None] | None = None
    lesson_carry: LessonCarry | None = None
    course_title: str | None = None
    quiz_archive_path: Path | None = None
    on_human_wait: Callable[[bool], None] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "rate", clamp_rate(self.rate))
        object.__setattr__(self, "catch_up_rate", clamp_rate(self.catch_up_rate))
        for name in (
            "stall_s",
            "poll_s",
            "confirm_s",
            "overlay_wait_s",
            "activation_timeout_s",
            "video_ready_timeout_s",
            "duration_epsilon_s",
            "rate_check_interval_s",
            "diagnostic_interval_s",
            "progress_interval_s",
            "catch_up_high",
            "overlay_human_poll_s",
            "activate_retry_interval_s",
        ):
            value = float(getattr(self, name))
            if value <= 0.0:
                raise ValueError(f"PlaybackConfig.{name} 必须是正数：{value!r}")
        for name in (
            "retry_budget",
            "recover_attempts",
            "overlay_episode_limit",
            "activate_retries",
        ):
            value = int(getattr(self, name))
            if value < 0:
                raise ValueError(f"PlaybackConfig.{name} 不能为负：{value!r}")
        for name in (
            "progress_gain_threshold",
            "seek_back_margin_s",
            "end_tolerance_s",
            "motion_epsilon_s",
            "catch_up_low",
            "quiz_ready_wait_s",
            "start_align_tolerance_s",
        ):
            value = float(getattr(self, name))
            if value < 0.0:
                raise ValueError(f"PlaybackConfig.{name} 不能为负：{value!r}")
        if self.catch_up_high <= self.catch_up_low:
            raise ValueError(
                "PlaybackConfig.catch_up_high 必须大于 catch_up_low（迟滞区间）："
                f"{self.catch_up_high!r} <= {self.catch_up_low!r}"
            )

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
        human_wait_s: 人工等待累计（秒，T16）；``elapsed_s`` 已按配置剔除它。
    """

    status: LessonStatus
    reason: str = ""
    platform_progress: float | None = None
    elapsed_s: float = 0.0
    retries: int = 0
    duration_s: float = 0.0
    human_wait_s: float = 0.0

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
    #: 人工等待累计（秒，T16）：只在 overlay 消失时记账，用于 elapsed 剔除与日志。
    human_wait_s: float = 0.0
    #: 倍速被重置后重新下发的次数（T16：日志/诊断用，不参与判定）。
    rate_fixes: int = 0
    #: 连续「非预期暂停」恢复次数；恢复成功后清零，上限复用 recover_attempts。
    resume_attempts: int = 0
    #: T19 当前目标倍速（None = 用 config.rate）：自适应对齐会把目标临时改成
    #: catch_up_rate；自愈/人工恢复都以它为准，否则会把主动降速又拉回目标倍速。
    desired_rate: float | None = None
    #: T19 是否正处于「降速追赶」状态（进入/退出只由 _align_rate 维护）。
    catching_up: bool = False
    #: T19 是否已锁定「本课剩余固定 catch_up_rate」（回退次数过半且 lag 仍在高位）。
    catch_up_locked: bool = False
    #: T19 本课降速/恢复的切换次数（日志与结课汇总用，不参与判定）。
    catch_up_switches: int = 0
    #: T20 本课是否已经落过遮挡证据（首次阻断才采集，后续轮次只截图，避免刷目录）。
    overlay_dumped: bool = False
    #: T21 本课是否已经用「重载课程页 + 重新激活」兜过弹题关闭失败（每课时最多一次）。
    quiz_reloaded: bool = False
    #: R-04：本课干扰「出现-消失」累计轮数（原先在 _play_loop 里是局部变量，暂停重入会清零）。
    overlay_episodes: int = 0
    #: R-04：本课首次弹题 DOM 是否已采集（原局部变量，暂停重入会重复落盘）。
    quiz_dumped: bool = False
    #: R-04：上一次回退时的平台进度（回退进展门槛的基线；跨重入保留）。
    progress_at_retry: float | None = None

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


def _notify_human_wait(config: PlaybackConfig, waiting: bool) -> None:
    """通知上层「人工等待开始/结束」（R-05）；回调抛异常只记 warning。

    Runner 用它把验证码 / 弹题等待从时长上限里剔除（只算活跃学习时长）。
    """
    callback = config.on_human_wait
    if callback is None:
        return
    try:
        callback(waiting)
    except Exception as err:
        LOGGER.warning("on_human_wait 回调抛异常（忽略）：%r", err)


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


async def _read_overlays(
    adapter: CourseAdapter, page: VideoPage
) -> tuple[Overlay, ...] | None:
    """枚举干扰层；返回 ``None`` = 查询失败（**不是**「确认没有干扰」）。

    R-08：旧实现把异常吞成 ``()``，上层会把一次瞬时 evaluate 失败当作「遮挡已消失」，
    提前结束人工等待并发一条假的 ``overlay.detected(action=resolved)``。现在调用方必须
    区分 ``None``（查询失败，维持上一轮状态 / 继续等）与 ``()``（确认没有）。
    """
    try:
        return tuple(await adapter.overlays(page))
    except Exception as err:
        LOGGER.warning("枚举干扰层失败（按「未知」继续，不当作已消失）：%s", err)
        return None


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
        # R-06：一次瞬时 evaluate 异常不能判 FAILED_PLAYER，安全读按「尚未就绪」继续等
        state = await _read_video_state_safe(page)
        if state is not None and state.is_ready:
            return state
        remaining = deadline - config.now()
        if remaining <= 0.0:
            return None
        await config.wait(min(config.poll_s, remaining))


async def _align_start_position(
    page: VideoPage,
    adapter: CourseAdapter,
    lesson: Lesson,
    config: PlaybackConfig,
    run: _LessonRun,
) -> VideoState | None:
    """起播对齐（T22/T24）：按平台进度把「浏览器记住的上次播放位置」对齐过来。

    T22 真机 2026-12-16：1188.4s 的课时起播时 ``currentTime`` 就是 972.2s（81.8%，上次的
    播放位置），平台只认 54.0%（641.7s）→ 第一行诊断 lag=27.8 → 自适应立刻降到 1.0，
    白跑约 330s 视频时间。

    T24 真机 2026-12-16 13:14（``_诊断/run-20261216-131441/run.log``）：849.6s 的课时起播
    只有 0.3s、平台却已记 50.0%（424.8s）；旧逻辑「落后不前跳」→ 之后约 258s 墙钟都在
    白看平台早已记成学过的 0→385s。所以视频落后也要**前跳**到平台位置。

    三态规则（只对齐到平台进度，不猜）：

    * 平台进度读不到（``None``）或 ``<video>`` 不就绪 → 返回 ``None``（保持现状）；
    * ``current_time > target + start_align_tolerance_s`` → seek 到 ``target``，
      读回 ``currentTime`` 确认（±:data:`START_ALIGN_READBACK_TOLERANCE_S`），
      INFO 日志「起播对齐：视频 972.2s 超前平台 54.0%（目标 641.7s），已回退对齐」；
    * ``current_time < target - tolerance`` → **前跳**到 ``target``（T24：视频落后平台时
      按正常播放追等于白看一遍平台已记为学过的内容），读回确认，INFO 日志
      「起播对齐：视频 0.3s 落后平台 50.0%（目标 424.8s），已前跳到平台位置」；
    * ``abs(current_time - target) <= tolerance`` → **不动**（不为几秒差异抖动）；
    * 对齐成功后复位 lag 基准（``run.last_progress`` / 自适应状态），避免刚对齐就被
      T19 判成「视频跑太快」立刻降速。

    Returns:
        对齐后的播放器快照（``_play_loop`` 用它算停滞/位置基准）；没动返回 ``None``。
    """
    if not config.start_align:
        return None
    progress = await _read_progress(adapter, page, lesson)
    percent = progress.lesson_percent if progress is not None else None
    if percent is None:
        # 读不到平台进度就不能对齐：猜一个位置比照旧播更危险（可能跳进没看过的内容）
        LOGGER.debug("起播对齐：读不到平台进度，保持当前位置（不猜）")
        return None
    # R-06：安全读——读不到 / 瞬时报错都按「不就绪」保持现状，不抛给上层
    state = await _read_video_state_safe(page)
    if state is None or not state.is_ready:
        return None
    duration = state.duration
    current = state.current_time
    target = min(max(percent, 0.0), 100.0) / 100.0 * duration
    tolerance = config.start_align_tolerance_s
    if abs(current - target) <= tolerance:
        # 容差内视为已对齐：不为几秒差异抖动
        return None
    forward = current < target
    try:
        await seek_to(page, target)
    except Exception as err:  # noqa: BLE001 - 对齐是尽力而为，写失败保持原位置继续
        LOGGER.warning("起播对齐 seek 失败（保持当前位置继续播放）：%s", err)
        return None
    after = await _read_video_state_safe(page)
    if forward:
        # T24：平台进度领先视频 → 前跳（这段平台已记为学过，按正常播放追纯属白看）
        LOGGER.info(
            "起播对齐：视频 %.1fs 落后平台 %s（目标 %.1fs），已前跳到平台位置",
            current,
            _format_percent(percent),
            target,
        )
    else:
        LOGGER.info(
            "起播对齐：视频 %.1fs 超前平台 %s（目标 %.1fs），已回退对齐",
            current,
            _format_percent(percent),
            target,
        )
    if after is not None:
        drift = abs(after.current_time - target)
        if drift > START_ALIGN_READBACK_TOLERANCE_S:
            LOGGER.warning(
                "起播对齐后读回位置 %.1fs 与目标 %.1fs 相差 %.1fs（> %.1fs）："
                "播放器可能没接受这次 seek，仍按读回位置继续播",
                after.current_time,
                target,
                drift,
                START_ALIGN_READBACK_TOLERANCE_S,
            )
    # 对齐后复位 lag 基准：平台进度就是新起点，不能让旧位置/旧的自适应状态参与判定
    run.last_progress = percent
    run.desired_rate = None
    run.catching_up = False
    return after if after is not None else replace(state, current_time=target)


async def _start_playback(
    page: VideoPage,
    config: PlaybackConfig,
    rate: float | None = None,
) -> None:
    """静音 + 倍速 + play（一次下发；失败往上抛，由 :func:`learn_lesson` 兜底）。

    下发后立刻读回一次并记日志（T16）：真机「1.8 被平台重置」从这一行就能看出端倪，
    后续每 ``rate_check_interval_s`` 的自愈负责把它纠回来。``rate`` 默认 ``config.rate``；
    T19 的自适应对齐会给它临时目标（例如 ``catch_up_rate``），切课时沿用当前目标。
    """
    target = config.rate if rate is None else clamp_rate(rate)
    await apply_playback_settings(page, muted=config.mute, rate=target)
    await play_video(page)
    state = await read_video_state(page)
    if state is not None:
        LOGGER.info(
            "初始播放已下发：目标 rate=%.2f，读回 rate=%s，paused=%s",
            target,
            "?" if state.playback_rate is None else f"{state.playback_rate:.2f}",
            state.paused,
        )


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
# 倍速自愈 / 诊断 / 人工等待（T16）
# ---------------------------------------------------------------------------


def _target_rate(config: PlaybackConfig, run: _LessonRun) -> float:
    """当前目标倍速（T19）：自适应对齐可能把目标临时改成 catch_up_rate。"""
    return config.rate if run.desired_rate is None else run.desired_rate


def progress_lag(video: VideoState | None, percent: float | None) -> float | None:
    """lag = 视频进度% - 平台进度%（T19）；任一侧读不到返回 None。

    视频进度用 currentTime / duration * 100（与播放器自报一致）；lag > 0 表示视频跑在
    平台前面（平台还没把这个进度记上），正数越大越可能需要降速等平台。
    """
    if video is None or percent is None:
        return None
    ratio = video.position_ratio
    if ratio is None:
        return None
    return ratio * 100.0 - percent


def format_diagnostic(video: VideoState | None, percent: float | None) -> str:
    """把一次读到的播放器状态压成一行诊断（真机日志直接可读）。

    形如 rate=1.80 lag=18.3 paused=False t=123.4/380.0 platform=45.0%：rate 是**读回值**
    （不是下发的目标值），这是判断「1.8 到底有没有生效」的唯一凭据；lag 是视频进度减
    平台进度（T19），降速/恢复的原因都能从这一行回溯。
    """
    if video is None:
        return f"rate=? lag=? paused=? t=?/? platform={_format_percent(percent)}"
    rate = "?" if video.playback_rate is None else f"{video.playback_rate:.2f}"
    return (
        f"rate={rate} lag={_format_lag(progress_lag(video, percent))} "
        f"paused={video.paused} "
        f"t={video.current_time:.1f}/{video.duration:.1f} "
        f"platform={_format_percent(percent)}"
    )


def _format_lag(lag: float | None) -> str:
    """lag -> 18.3；读不到用 ?（负值表示平台比视频还快，照实打印）。"""
    return "?" if lag is None else f"{lag:.1f}"


def _format_percent(percent: float | None) -> str:
    """平台进度 → ``68.0%``；读不到用 ``?``（不要拿 0 冒充）。"""
    return "?" if percent is None else f"{percent:.1f}%"


def _emit_progress(
    sink: EventSink,
    lesson: Lesson,
    video: VideoState | None,
    percent: float | None,
) -> None:
    """发一条 ``lesson.progress`` 心跳（T27）：UI 据此实时更新本节进度。

    各读数读不到就是 ``None``（不拿 0 冒充）；``platform_progress`` 夹进 0~100 后发出。
    只发心跳、不发终态；``lesson.done`` / ``lesson.failed`` 仍由 :func:`learn_lesson` 收尾。
    """
    sink.emit(
        LessonProgress(
            lesson_index=lesson.index,
            lesson_title=lesson.title,
            platform_progress=None if percent is None else min(100.0, max(0.0, percent)),
            current_time_s=None if video is None else video.current_time,
            duration_s=None if video is None else video.duration,
            rate=None if video is None else video.playback_rate,
            lag=progress_lag(video, percent),
        )
    )


def _rate_is_off(video: VideoState, target: float) -> bool:
    """读回倍速与**当前目标**差 > :data:`RATE_TOLERANCE`；读不到返回 False（无法判断就不瞎改）。

    T19：主动降速时目标就是 catch_up_rate，不能拿固定的 config.rate 比，否则自愈会把
    我们刚降下来的倍速又拉回目标档，降速永远不生效。
    """
    observed = video.playback_rate
    if observed is None:
        return False
    return abs(observed - target) > RATE_TOLERANCE


def _paused_unexpectedly(video: VideoState, config: PlaybackConfig) -> bool:
    """非预期暂停：不是播到末尾（``ended`` / 末尾容差内），也不是人工等待或控制中止。"""
    if not video.paused:
        return False
    return not video.ended and not video.is_at_end(config.end_tolerance_s)


async def _reapply_playback_settings(
    page: VideoPage,
    config: PlaybackConfig,
    rate: float,
    *,
    rate_only: bool,
) -> float | None:
    """按当前目标倍速重新下发（rate_only = 只改倍速、保留当前 muted），返回读回倍速。"""
    if rate_only:
        return (await set_rate(page, rate)).observed
    await apply_playback_settings(page, muted=config.mute, rate=rate)
    state = await read_video_state(page)
    return state.playback_rate if state is not None else None


async def _self_heal(
    page: VideoPage,
    config: PlaybackConfig,
    video: VideoState | None,
    run: _LessonRun,
) -> VideoState | None:
    """倍速漂移 / 非预期暂停的自愈：重下发并读回确认，返回恢复后的读数（没动返回 ``None``）。

    调用方按 ``rate_check_interval_s`` 节流；暂停恢复次数复用 ``recover_attempts``，
    避免「平台一直暂停」时每轮空转 ``play()``（真正卡死仍由停滞判定收尾）。
    """
    if video is None or not video.is_ready:
        return None
    target = _target_rate(config, run)
    rate_off = _rate_is_off(video, target)
    paused = _paused_unexpectedly(video, config)
    if not rate_off and not paused:
        run.resume_attempts = 0
        return None
    if paused and run.resume_attempts >= config.recover_attempts:
        if run.resume_attempts == config.recover_attempts:
            LOGGER.warning(
                "视频被暂停，play 恢复 %d 次仍无效（可能被遮挡或平台限制），交给停滞判定",
                config.recover_attempts,
            )
            run.resume_attempts += 1
        return None
    if paused:
        run.resume_attempts += 1
    observed = await _reapply_playback_settings(page, config, target, rate_only=not paused)
    if paused:
        await play_video(page)
    if rate_off:
        run.rate_fixes += 1
    after = await read_video_state(page)
    LOGGER.info(
        "播放自愈：%s（目标 rate=%.2f，重下发后读回 rate=%s，paused=%s）",
        "视频被暂停 → 重新 play + 恢复静音/倍速" if paused else "倍速被平台重置 → 重新下发",
        target,
        "?" if observed is None else f"{observed:.2f}",
        "?" if after is None else after.paused,
    )
    if rate_off and after is not None and not rates_match(after.playback_rate, target):
        LOGGER.warning(
            "倍速重下发后仍未生效（读回 %s，目标 %.2f）：平台可能限制了这个倍速档，"
            "继续按 %ss 节流重试；这是判断「1.8 被平台拒绝」的直接证据",
            "?" if after.playback_rate is None else f"{after.playback_rate:.2f}",
            target,
            f"{config.rate_check_interval_s:g}",
        )
    return after


async def _read_video_state_safe(page: VideoPage) -> VideoState | None:
    """读播放器状态：``<video>`` 不在 / evaluate 抛错都返回 ``None``（不抛给播放循环）。

    T23：真机 2026-12-16 12:10 人工等待结束后读状态返回 None，旧代码直接
    ``video.current_time`` → AttributeError → 整节课判 ``playback_error``。读状态这种事
    本来就可能失败（弹层重绘/换源/页面跳转），失败要变成结论而不是异常。
    """
    try:
        return await read_video_state(page)
    except Exception as err:  # noqa: BLE001 - 读状态失败按「不可读」处理，由调用方决定重试/失败
        # debug 级别：播放循环每 poll 都会读一次，页面坏掉时 warning 会刷屏；
        # 真正的「一直读不到」由恢复路径的 warning + FAILED_PLAYER 结论兜底。
        LOGGER.debug("读视频状态失败（按不可读处理）：%s", err)
        return None


async def _read_video_state_retry(
    page: VideoPage,
    config: PlaybackConfig,
    *,
    attempts: int = 2,
) -> VideoState | None:
    """读视频状态，失败重试一次（中间等 ``poll_s``）；仍读不到返回 ``None``（T23）。"""
    total = max(1, int(attempts))
    for index in range(total):
        state = await _read_video_state_safe(page)
        if state is not None:
            return state
        if index + 1 < total:
            await config.wait(config.poll_s)
    return None


async def _restore_after_human_wait(
    page: VideoPage,
    config: PlaybackConfig,
    run: _LessonRun,
    waited_s: float,
) -> VideoState | None:
    """人工等待结束：重新 play + 恢复静音/倍速并读回确认（T16 的正题）。

    顺序很重要：先下发静音/倍速、再 ``play()``（平台可能在起播后重置 rate），最后再读一次；
    读回不在容差内只记 warning（下一轮自愈会继续尝试），不影响课时结论。

    T23 容错：每一步都可能读不到（弹层重绘 / 换源 / 页面跳转），读不到只记「?」并返回
    ``None``，**绝不**在这里解引用；到底要不要判失败由调用方（播放循环）用
    :func:`_read_video_state_retry` 再确认一次后决定。
    """
    waited = max(0.0, waited_s)
    # 无论是否从 elapsed 剔除都记账：这是诊断「人工介入占了多少」的唯一数据源
    run.human_wait_s += waited
    target = _target_rate(config, run)
    try:
        await apply_playback_settings(page, muted=config.mute, rate=target)
    except Exception as err:  # noqa: BLE001 - 下发失败也要继续尝试恢复播放
        LOGGER.warning("人工等待后重新下发静音/倍速失败（继续恢复播放）：%s", err)
    state = await _read_video_state_retry(page, config)
    if state is not None and not state.is_at_end(config.end_tolerance_s):
        try:
            await play_video(page)
        except Exception as err:  # noqa: BLE001 - play 失败不炸；下一轮自愈/停滞判定兜底
            LOGGER.warning("人工等待后重新 play 失败（交给下一轮自愈）：%s", err)
    after = await _read_video_state_retry(page, config)
    observed = "?" if after is None or after.playback_rate is None else f"{after.playback_rate:.2f}"
    paused_text = "?" if after is None else after.paused
    position_text = "?" if after is None else f"{after.current_time:.1f}"
    duration_text = "?" if after is None else f"{after.duration:.1f}"
    ready_text = "?" if after is None else after.ready_state
    LOGGER.info(
        "人工等待 %.1fs 结束：重新下发静音/倍速 + play（读回 rate=%s，paused=%s，t=%s/%s，"
        "readyState=%s）",
        waited,
        observed,
        paused_text,
        position_text,
        duration_text,
        ready_text,
    )
    if after is None:
        LOGGER.warning(
            "人工等待结束后视频状态不可读（<video> 不在页面上或读状态失败）：先交给播放循环重试一次"
        )
        return None
    if not rates_match(after.playback_rate, target):
        LOGGER.warning(
            "人工等待后倍速仍未生效（读回 %s，目标 %.2f）：平台可能限制了该倍速档，下轮自愈会再试",
            observed,
            target,
        )
    return after


# ---------------------------------------------------------------------------
# T19 自适应倍速对齐：视频跑太快、平台追不上时临时降速
# ---------------------------------------------------------------------------


async def _apply_aligned_rate(
    page: VideoPage,
    config: PlaybackConfig,
    run: _LessonRun,
    desired: float,
    reason: str,
) -> VideoState | None:
    """按对齐结论重新下发倍速并读回（T19）；返回读回后的播放器快照。

    只由 :func:`_align_rate` 在状态切换时调用（不是每 poll 下发）；读回不在容差内
    只记 warning，真正的纠偏仍交给 T16 的自愈（它以 run.desired_rate 为目标）。
    """
    run.desired_rate = desired
    run.catch_up_switches += 1
    result = await set_rate(page, desired)
    observed = result.observed
    LOGGER.info(
        "倍速对齐：%s（下发 %.2f，读回 %s）",
        reason,
        desired,
        "?" if observed is None else f"{observed:.2f}",
    )
    if observed is not None and not rates_match(observed, desired):
        LOGGER.warning(
            "倍速对齐下发后未生效（读回 %.2f，目标 %.2f）：平台可能拒绝了这个档位，"
            "下轮自愈会以该目标继续重试",
            observed,
            desired,
        )
    return await read_video_state(page)


async def _align_rate(
    page: VideoPage,
    config: PlaybackConfig,
    run: _LessonRun,
    video: VideoState | None,
    percent: float | None,
) -> VideoState | None:
    """自适应倍速对齐（T19）：按 lag = 视频进度 - 平台进度 调整目标倍速。

    规则（真机 2026-12-16：1.8 生效、但平台按墙钟记，lag 一路涨到 44）：

    * lag >= catch_up_high（默认 20）→ 目标倍速临时降到 catch_up_rate（默认 1.0）；
    * 降到 lag <= catch_up_low（默认 8）→ 恢复目标倍速（迟滞区间，避免 1.8/1.0 横跳）；
    * 回退重播次数达到 retry_budget // 2 且 lag 仍在高位 → 本课剩余固定降速档，不再冲高
      （回退预算应该留给平台真追不上来的课，而不是用来追自己放出去的进度）。

    只在状态切换时下发一次倍速；返回读回后的快照，没动返回 None。
    adaptive_rate=False 时直接返回 None（行为完全回到 T16 的固定倍速）。
    """
    if not config.adaptive_rate or run.catch_up_locked:
        return None
    lag = progress_lag(video, percent)
    if lag is None:
        return None
    target = _target_rate(config, run)
    catch_up = config.catch_up_rate
    threshold = config.retry_budget // 2
    if threshold > 0 and run.retries >= threshold and lag >= config.catch_up_high:
        run.catch_up_locked = True
        if run.catching_up:
            LOGGER.info(
                "倍速对齐：本课已回退 %d 次（预算 %d）且 lag=%.1f 仍 >= %.1f，"
                "剩余时间固定按 %.2f 倍速播放、不再提速",
                run.retries,
                config.retry_budget,
                lag,
                config.catch_up_high,
                catch_up,
            )
            return None
        run.catching_up = True
        return await _apply_aligned_rate(
            page,
            config,
            run,
            catch_up,
            f"回退 {run.retries} 次（预算 {config.retry_budget}）后 lag={lag:.1f} >= "
            f"{config.catch_up_high:g}，本课剩余固定按 {catch_up:.2f} 播放、不再冲高",
        )
    if not run.catching_up and lag >= config.catch_up_high:
        run.catching_up = True
        return await _apply_aligned_rate(
            page,
            config,
            run,
            catch_up,
            f"lag={lag:.1f} >= {config.catch_up_high:g}（视频进度快于平台），"
            f"临时降速 {target:.2f} -> {catch_up:.2f}",
        )
    if run.catching_up and lag <= config.catch_up_low:
        run.catching_up = False
        return await _apply_aligned_rate(
            page,
            config,
            run,
            config.rate,
            f"lag={lag:.1f} <= {config.catch_up_low:g}（平台已追上），"
            f"恢复目标倍速 {catch_up:.2f} -> {config.rate:.2f}",
        )
    return None


# ---------------------------------------------------------------------------
# T17 课中弹题：规则作答 + DOM 采集（失败/解析不到就交人工）
# ---------------------------------------------------------------------------


def _has_quiz(overlays: tuple[Overlay, ...]) -> bool:
    """干扰层里是否有课中弹题（只有 QUIZ 才尝试自动作答，验证码/弹窗仍走原路径）。"""
    return any(overlay.kind is OverlayKind.QUIZ for overlay in overlays)


async def _bring_page_to_front(page: object) -> None:
    """把浏览器窗口/标签前置（要人工处理弹题时先让用户看到现场）；失败只记 debug。"""
    method = getattr(page, "bring_to_front", None)
    if method is None:
        return
    try:
        result = method()
        if inspect.isawaitable(result):
            await result
    except Exception as err:  # noqa: BLE001 - 前置失败不能影响播放
        LOGGER.debug("窗口前置失败（忽略）：%r", err)


async def _reload_and_reactivate(
    page: VideoPage,
    adapter: CourseAdapter,
    lesson: Lesson,
    config: PlaybackConfig,
) -> bool:
    """T21：重载课程页 + 重新激活当前课时（``True`` = 两步都成功）。

    用**鸭子类型**取页面能力（``getattr(page, "reload", None)``）而不是硬编码 wisdom：
    任何提供 ``reload`` 的浏览器页都能用；激活仍走适配器（``activate`` + ``is_active``），
    进度在服务端，所以重载不等于丢进度。每一步都有上限/兜底，失败返回 False（由上层转人工）。
    """
    reload = getattr(page, "reload", None)
    if reload is None:
        LOGGER.info("播放页不支持 reload（不是浏览器页？），跳过重载续播")
        return False
    try:
        reloaded = reload()
        if inspect.isawaitable(reloaded):
            await reloaded
    except Exception as err:  # noqa: BLE001 - 重载失败按「不可用」处理
        LOGGER.warning("重载课程页失败：%s", err)
        return False
    try:
        await adapter.activate(page, lesson)
    except Exception as err:  # noqa: BLE001 - 激活失败同样按「不可用」处理
        LOGGER.warning("重载后重新激活课时失败（%s）：%s", lesson.title, err)
        return False
    try:
        activated = await _wait_activated(page, adapter, lesson, config)
    except Exception as err:  # noqa: BLE001 - 等 active 失败不抛给播放循环
        LOGGER.warning("重载后等课时 active 失败（%s）：%s", lesson.title, err)
        return False
    if not activated:
        LOGGER.warning(
            "重载后 %gs 内课时没有变成 active（%s）",
            config.activation_timeout_s,
            lesson.title,
        )
        return False
    LOGGER.warning("已重载课程页并重新激活当前课时（%s），续播以服务端进度为准", lesson.title)
    return True


async def _answer_quiz_once(
    page: VideoPage,
    adapter: CourseAdapter,
    lesson: Lesson,
    config: PlaybackConfig,
    run: _LessonRun,
    sink: EventSink,
    *,
    dump_dir: Path | None,
) -> bool:
    """T17/T21/T23：探测（等内容就绪）+ 规则作答（默认不关闭）+ 可选关闭/重载续播；True = 处理掉了。

    只在干扰层被识别成 QUIZ 时调用；所有等待由 core.playback.quiz.answer_quiz 自己的
    上限（关闭每步 2s / 等弹层消失 10s / 单次点击 3s）兜住，这里不再加一层无界等待。

    T23（真机 2026-12-16 12:10）：AI 随堂练习的 4 种关闭策略全无效且会触发平台重绘，
    所以默认**两种弹题都直接作答**；普通弹题想先关可置 ``config.quiz_prefer_close_non_ai``。

    Args:
        page: 播放页（同时满足 VideoPage 与 quiz.QuizPage 的投影）。
        adapter: 课型适配器（重载续播用它重新激活课时）。
        lesson: 当前课时。
        config: 播放参数（内容等待上限 / 时钟 / 等待函数）。
        run: 本课内部进度（记录「重载续播已用过一次」）。
        sink: 事件出口（发 overlay.detected：rule_answer / quiz_reload_resume / rule_answer_failed）。
        dump_dir: 本课首次命中时的采集目录（None = 不再采集，避免刷出一堆目录）。

    Returns:
        ``True`` = 弹题已被关闭 / 作答 / 重载续播处理掉；``False`` = 需要人工。
    """
    started = config.now()

    def cancel_requested() -> bool:
        """R-03：弹题处理各等待点都查同一个控制回调（停止 / 暂停 / 时长上限）。"""
        return _stop_requested(config)

    quiz = await detect_quiz(
        page,  # type: ignore[arg-type]
        wait_ready=True,
        ready_wait_s=config.quiz_ready_wait_s,
        poll_s=config.poll_s,
        clock=config.now,
        sleep=config.wait,
        should_cancel=cancel_requested,
    )
    if quiz is None:
        if cancel_requested():
            LOGGER.info("弹题内容等待被停止/暂停指令中断（不计失败）：%s", lesson.title)
            return False
        LOGGER.info("干扰层被标记为 quiz，但弹层结构解析不到（探针 0 命中）：直接交人工")
        return False
    LOGGER.info(
        "弹题命中：容器 %s（%s），content_ready=%s，容器内题/选项=%s/%s，解析到 %d 个选项",
        quiz.matched_selector or quiz.container_selector,
        quiz.evidence or "unknown",
        quiz.content_ready,
        quiz.container_item_count,
        quiz.container_option_count,
        len(quiz.options),
    )
    if dump_dir is not None:
        try:
            dump = await capture_quiz(page, dump_dir)
        except Exception as err:  # noqa: BLE001 - 采集失败不影响作答
            LOGGER.warning("弹题 DOM 采集失败（继续作答）：%s", err)
        else:
            LOGGER.info(
                "弹题首次命中：DOM 已落盘到 %s（把该目录发回即可定选择器）", dump.out_dir
            )

    async def reload_resume() -> bool:
        """T21：关闭全失败时重载课程页 + 重新激活当前课时（每课时最多一次）。"""
        if run.quiz_reloaded:
            LOGGER.info("本课时已经重载续播过一次，不再重载（避免死循环）：%s", lesson.title)
            return False
        run.quiz_reloaded = True
        return await _reload_and_reactivate(page, adapter, lesson, config)

    result = await answer_quiz(
        page,
        quiz,
        strategy="rule",
        prefer_close_non_ai=config.quiz_prefer_close_non_ai,
        reload_resume=reload_resume,
        clock=config.now,  # 注入时钟/等待：测试是虚拟时钟，生产是单调时钟 + asyncio.sleep
        sleep=config.wait,
        should_cancel=cancel_requested,
    )
    elapsed = max(0.0, config.now() - started)
    if result.status is QuizStatus.CANCELLED:
        # R-03：被停止/暂停打断不是「作答失败」，不发 rule_answer_failed、不归档、不转人工；
        # 播放循环在 _answer_quiz_once 返回后会立刻检查 _stop_requested 并优雅收尾。
        LOGGER.info("弹题自动处理被停止/暂停指令中断（不计失败）：%s", lesson.title)
        return False
    # P1-1：弹题处理得出结果（无论成功/失败）都追加一行归档；写盘失败只警告，绝不影响播放。
    archive_record = write_quiz_result(
        result,
        quiz=result.quiz or quiz,
        course_title=config.course_title,
        lesson_title=lesson.title,
        path=config.quiz_archive_path,
    )
    if archive_record is not None:
        LOGGER.info(
            "弹题归档已写入（status=%s）：%s",
            archive_record.status.value,
            config.quiz_archive_path or "userdata/quiz-archive.jsonl",
        )
    if result.status is QuizStatus.RELOAD_RESUMED:
        action = "quiz_reload_resume"
    else:
        action = "rule_answer" if result.ok else "rule_answer_failed"
    sink.emit(
        OverlayDetected(
            overlay_kind=OverlayKind.QUIZ,
            action=action,
            detail=f"{result.reason}（用时 {elapsed:.1f}s，解析到 {len(quiz.options)} 个选项）",
            blocking=True,
        )
    )
    if result.ok:
        LOGGER.info("课中弹题已自动处理（%.1fs，%s）：%s", elapsed, result.status.value, result.reason)
        return True
    LOGGER.warning("课中弹题自动处理失败（转人工）：%s", result.reason)
    await _bring_page_to_front(page)
    return False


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
# T20 激活被验证层阻断：转人工等待 + 证据采集
#
# 真机现象（2026-12-16 09:37，learn_course --max-lessons 1 --rate 1.5）：
#   激活课时失败（大模型定义和发展历程）：课时激活被阻断：页面有需要人工处理的干扰层
#   （captcha：易盾安全验证（overlays.yaml VERIFY_YIDUN）） → 整节课 0.7s 记失败。
# 人机验证**不是失败**：用户在场时等两分钟、把滑块拖过去，课程就正常播了。所以激活阶段
# 遇到「带 overlay 的 blocked」时：
#
#   1. 发 overlay.detected（kind/detail）+ human.required（沿用已有事件契约）；
#   2. 窗口前置 + 醒目日志（需要你处理验证：…，最多等 N 秒）；
#   3. 每 overlay_human_poll_s（默认 2s）轮询遮挡是否消失，上限 overlay_wait_s（默认 300s）；
#   4. 消失后重试 activate（≤ activate_retries 次，间隔 activate_retry_interval_s），
#      成功就继续播放；又弹出来就再等一轮（轮数同样有上限）；
#   5. 等满上限 → INTERRUPTED_OVERLAY / HUMAN_TIMEOUT，并把超时现场截图留在证据目录里。
#
# 人工等待**不计入停滞 / 耗时**（复用 T16 语义）：等待时长累加进 run.human_wait_s，
# learn_lesson 按 human_wait_excludes_stall 从 elapsed_s 里剔除；停滞计时在激活阶段
# 本来就还没开始（播放循环才起），所以这里只影响耗时统计。
#
# 证据采集（首次阻断，节流）：_诊断/overlay-<时间戳>/ 下写 page.png（整页截图）、
# overlay.html（遮挡节点 outerHTML，去 script / 行内 on*）、meta.json（时间 / URL 脱敏 /
# 命中的规则 / 选择器命中数 / **每个候选节点的 rect 与视口、可见性判定原因、祖先链**）。
# 这份证据就是用来定「真验证弹窗 vs 离屏容器误报」的：离屏容器的 y=-1000000 会直接写在
# meta.json 里。证据内容由适配器提供（谁懂 DOM 谁采），本模块只负责落盘——播放内核
# 不认课型，不硬编码任何平台选择器。
# ---------------------------------------------------------------------------

#: 遮挡证据目录名前缀（默认落在仓库根的 _诊断 下，与 quiz-* / run-* 同级）。
OVERLAY_DUMP_DIRNAME: Final = "_诊断"
#: 证据包 schema（meta.json 第一个字段就能看出是哪一版结构）。
OVERLAY_EVIDENCE_SCHEMA: Final = "lumina.overlay-evidence/1"
#: 证据里 overlay.html 的字符上限（与 quiz dump 同量级，别把 JSON/HTML 撑爆）。
OVERLAY_DUMP_HTML_LIMIT: Final = 200_000
#: 仓库根（默认证据目录的父目录）。
_REPO_ROOT: Final = Path(__file__).resolve().parents[2]
#: blocked 异常上携带「命中的阻塞干扰层」的属性名（鸭子类型：播放内核不依赖具体适配器）。
BLOCKED_OVERLAYS_ATTR: Final = "overlays"
#: blocked 异常上携带「现场证据」的属性名。
BLOCKED_EVIDENCE_ATTR: Final = "evidence"


@dataclass(frozen=True, slots=True)
class OverlayDump:
    """一次遮挡证据落盘的结果（路径都存在，方便日志 / 事件里直接贴）。"""

    out_dir: Path
    screenshot_path: Path | None = None
    html_path: Path | None = None
    meta_path: Path | None = None
    warnings: tuple[str, ...] = ()


def default_overlay_dump_root() -> Path:
    """默认证据根目录：仓库根下的 _诊断（与 quiz / tools 的采集目录同源）。"""
    return _REPO_ROOT / OVERLAY_DUMP_DIRNAME


def new_overlay_dump_dir(
    root: str | Path | None = None, *, now: datetime | None = None
) -> Path:
    """生成 _诊断/overlay-<时间戳> 目录（**只命名不创建**；重名追加 -2 / -3，不覆盖旧证据）。"""
    base = Path(root) if root is not None else default_overlay_dump_root()
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    target = base / f"overlay-{stamp}"
    suffix = 2
    while target.exists():
        target = base / f"overlay-{stamp}-{suffix}"
        suffix += 1
    return target


def _read_page_url(page: object) -> str:
    """读页面 URL（异常时返回空串，不打断落盘）。"""
    try:
        return str(getattr(page, "url", "") or "").strip()
    except Exception:
        return ""


async def _save_page_screenshot(page: object, path: Path, warnings: list[str]) -> Path | None:
    """整页截图；页面不支持 / 截图失败只记 warning（截图不是落盘的硬前提）。"""
    method = getattr(page, "screenshot", None)
    if method is None:
        warnings.append("页面对象不支持 screenshot，跳过截图")
        return None
    try:
        result = method(path=str(path), full_page=True)
        if inspect.isawaitable(result):
            await result
    except Exception as err:  # noqa: BLE001 - 截图失败只少一份证据，不能影响播放
        warnings.append(f"截图失败：{type(err).__name__}: {err}")
        return None
    return path if path.exists() else None


async def capture_overlay_evidence(
    page: object,
    out_dir: str | Path | None = None,
    *,
    overlays: Sequence[Overlay] = (),
    evidence: Mapping[str, object] | None = None,
    note: str = "",
) -> OverlayDump:
    """把「激活被验证层挡住」的现场落成 page.png + overlay.html + meta.json。

    真机价值（T20）：2026-12-16 09:37 那次 captcha 到底是真验证弹窗，还是易盾 SDK 预创建
    的离屏容器误报，光看日志判不了。这份证据里每个候选节点都带 rect / 视口 / 可见性判定 /
    祖先链（见 :func:`core.platform.adapters.wisdom.collect_overlay_evidence`），再加一张
    整页截图就能一眼定案；meta 里的 URL 已脱敏，可以安全外发。

    Args:
        page: 播放页（只用到可选的 screenshot / content，缺了也能落 meta）。
        out_dir: 输出目录（默认 _诊断/overlay-<时间戳>；不存在会创建）。
        overlays: 命中的阻塞干扰层（写进 meta，方便对照是哪个规则阻断的）。
        evidence: 适配器采好的现场证据（含 overlay_html）；没有就退回整页 HTML。
        note: 备注（调用方保证不含凭证）。
    """
    target = Path(out_dir) if out_dir is not None else new_overlay_dump_dir()
    target.mkdir(parents=True, exist_ok=True)
    warnings: list[str] = []
    payload = dict(evidence) if evidence is not None else None
    raw_html = ""
    if payload is not None:
        candidate_html = payload.pop("overlay_html", "")
        if isinstance(candidate_html, str):
            raw_html = candidate_html
        captured = payload.get("warnings")
        if isinstance(captured, Sequence) and not isinstance(captured, (str, bytes)):
            warnings.extend(str(item) for item in captured)
    if not raw_html:
        content = getattr(page, "content", None)
        if content is not None:
            try:
                result = content()
                if inspect.isawaitable(result):
                    result = await result
            except Exception as err:  # noqa: BLE001 - 采集要尽力而为
                warnings.append(f"读整页 HTML 失败：{type(err).__name__}: {err}")
            else:
                if isinstance(result, str) and result:
                    raw_html = result
                    warnings.append(
                        "blocked 异常没带 overlay.html，退回整页 HTML（看 meta 的 rules[].candidates）"
                    )
    if not raw_html:
        raw_html = "<!-- 没有抓到遮挡节点 HTML（页面已关闭 / 遮挡已消失 / 适配器未提供证据） -->"
        warnings.append("没有任何 HTML 可取")
    html_path = target / "overlay.html"
    html_path.write_text(
        strip_scripts_from_html(raw_html)[:OVERLAY_DUMP_HTML_LIMIT], encoding="utf-8"
    )
    screenshot_path = await _save_page_screenshot(page, target / "page.png", warnings)
    probe_url = ""
    if payload is not None and isinstance(payload.get("url"), str):
        probe_url = str(payload["url"])
    meta: dict[str, object] = {
        "schema": OVERLAY_EVIDENCE_SCHEMA,
        "captured_at": datetime.now(UTC).isoformat(),
        "note": note,
        "url": redact_url(probe_url or _read_page_url(page)),
        "overlays": [
            {
                "kind": overlay.kind.value,
                "handle": overlay.handle,
                "detail": overlay.detail,
                "blocking": overlay.blocking,
            }
            for overlay in overlays
        ],
        "probe": payload,
        "files": {
            "screenshot": screenshot_path.name if screenshot_path is not None else None,
            "html": html_path.name,
        },
        "warnings": warnings,
    }
    meta_path = target / "meta.json"
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return OverlayDump(
        out_dir=target,
        screenshot_path=screenshot_path,
        html_path=html_path,
        meta_path=meta_path,
        warnings=tuple(warnings),
    )


def _blocked_overlay_info(
    err: BaseException,
) -> tuple[tuple[Overlay, ...], Mapping[str, object] | None]:
    """从激活异常里取「命中的阻塞干扰层 + 现场证据」（鸭子类型，不依赖具体适配器）。

    约定（见 wisdom.WisdomActivateBlockedError）：blocked 类异常把自己命中的
    :class:`core.platform.base.Overlay` 放在 overlays 属性上、证据放在 evidence 属性上。
    **overlays 为空就不算「可等人工」**（点击被遮罩吃掉 / 页面被踢走，等也不会好），
    仍然按 FAILED_ACTIVATION 处理。
    """
    raw_overlays = getattr(err, BLOCKED_OVERLAYS_ATTR, None)
    overlays: tuple[Overlay, ...] = ()
    if isinstance(raw_overlays, Sequence) and not isinstance(raw_overlays, (str, bytes)):
        overlays = tuple(item for item in raw_overlays if isinstance(item, Overlay))
    raw_evidence = getattr(err, BLOCKED_EVIDENCE_ATTR, None)
    evidence = (
        dict(raw_evidence) if isinstance(raw_evidence, Mapping) and raw_evidence else None
    )
    return overlays, evidence


async def _blocking_overlays(
    adapter: CourseAdapter, page: VideoPage
) -> tuple[Overlay, ...] | None:
    """当前还在的阻塞干扰层；``None`` = 这次查询失败（不能当作已经消失）。"""
    overlays = await _read_overlays(adapter, page)
    if overlays is None:
        return None
    return tuple(overlay for overlay in overlays if overlay.blocking)


async def _capture_timeout_screenshot(
    page: object, config: PlaybackConfig, dump_dir: Path | None
) -> Path | None:
    """超时后保留现场：截一张 page-timeout.png（首次证据目录优先，没有就新建一个）。"""
    target = dump_dir if dump_dir is not None else new_overlay_dump_dir(config.overlay_dump_root)
    try:
        target.mkdir(parents=True, exist_ok=True)
    except Exception as err:  # noqa: BLE001 - 建不了目录就放弃截图，不能因此改变结论
        LOGGER.warning("创建超时截图目录失败（跳过截图）：%s", err)
        return None
    warnings: list[str] = []
    path = await _save_page_screenshot(page, target / "page-timeout.png", warnings)
    for warning in warnings:
        LOGGER.warning("超时截图：%s", warning)
    return path


async def _wait_human_overlay(
    page: VideoPage,
    adapter: CourseAdapter,
    lesson: Lesson,
    config: PlaybackConfig,
    sink: EventSink,
    run: _LessonRun,
    overlays: tuple[Overlay, ...],
    evidence: Mapping[str, object] | None,
    *,
    round_index: int,
) -> LessonOutcome | None:
    """激活阶段被验证层挡住 → 前置窗口 + human.required + 限时等人处理。

    返回 ``None`` = 遮挡已消失（调用方重试 activate）；返回结论 = 超时
    （INTERRUPTED_OVERLAY / HUMAN_TIMEOUT）或控制中止（ABORTED）。

    状态机说明：本阶段停在 ``SELECTING``（迁移表里 SELECTING 只能去 ACTIVE / FAILED，
    没有「等待人工」这一态；与 ABORTED 一样，人工等待只体现在结论与事件上，不硬造迁移）。
    """
    started = config.now()
    kinds = "、".join(sorted({overlay.kind.value for overlay in overlays}))
    detail_text = "；".join(overlay.detail or overlay.handle for overlay in overlays)
    for overlay in overlays:
        sink.emit(
            OverlayDetected(
                overlay_kind=overlay.kind,
                action="await_human",
                detail=f"激活课时被阻断：{overlay.detail or overlay.handle}",
                blocking=True,
            )
        )
    sink.emit(
        HumanRequired(
            reason=f"激活课时被验证层阻断：{kinds}",
            hint=(
                f"请在浏览器里完成验证（第 {round_index} 轮）：窗口已前置，程序每 "
                f"{config.overlay_human_poll_s:g}s 检查一次、最多等 "
                f"{config.overlay_wait_s:g}s；验证消失后会自动重试激活并继续播放，超时会保留现场"
            ),
            timeout_s=config.overlay_wait_s,
        )
    )
    await _bring_page_to_front(page)
    LOGGER.warning(
        "需要你处理验证：%s，最多等 %gs（第 %d 轮；窗口已前置，处理完自动继续）：%s",
        detail_text,
        config.overlay_wait_s,
        round_index,
        lesson.title,
    )
    dump_path: Path | None = None
    if not run.overlay_dumped:
        run.overlay_dumped = True
        try:
            dump = await capture_overlay_evidence(
                page,
                new_overlay_dump_dir(config.overlay_dump_root),
                overlays=overlays,
                evidence=evidence,
                note=f"激活课时被阻断（第 {round_index} 轮）：{detail_text}",
            )
        except Exception as err:  # noqa: BLE001 - 证据只是排障材料，不能影响等人/重试
            LOGGER.warning("遮挡证据采集失败（不影响人工等待与重试）：%s", err)
        else:
            dump_path = dump.out_dir
            LOGGER.info(
                "遮挡首次命中：证据已落盘到 %s（page.png 整页截图 / overlay.html 遮挡节点 / "
                "meta.json 含每个候选的 rect+视口+可见性判定）",
                dump.out_dir,
            )
    LOGGER.info(
        "人工等待开始（不计入停滞/耗时，上限 %gs）：%s", config.overlay_wait_s, lesson.title
    )
    _notify_human_wait(config, True)
    try:
        while True:
            _poll_tick(config)
            if _stop_requested(config):
                run.human_wait_s += max(0.0, config.now() - started)
                return await _abort_gracefully(page, run, _CONTROL_ABORT_REASON)
            remaining = started + config.overlay_wait_s - config.now()
            if remaining <= 0.0:
                waited = max(0.0, config.now() - started)
                run.human_wait_s += waited
                shot = await _capture_timeout_screenshot(page, config, dump_path)
                where = f"，现场截图：{shot}" if shot is not None else ""
                return _failure(
                    run,
                    LessonStatus.INTERRUPTED_OVERLAY,
                    f"{kinds} 验证层 {config.overlay_wait_s:g}s 内没有被人工处理掉"
                    f"（人工等待 {waited:.1f}s 已从耗时里剔除）{where}",
                )
            await config.wait(min(config.overlay_human_poll_s, remaining))
            blocking = await _blocking_overlays(adapter, page)
            if blocking is None:
                # R-08：查询失败 ≠ 遮挡已消失：继续等到 deadline，不能提前发 resolved
                continue
            if not blocking:
                break
    finally:
        _notify_human_wait(config, False)
    waited = max(0.0, config.now() - started)
    run.human_wait_s += waited
    LOGGER.info(
        "遮挡已消失（人工等待 %.1fs，第 %d 轮；不计入停滞/耗时）：%s",
        waited,
        round_index,
        lesson.title,
    )
    _emit_overlay_resolved(sink, overlays)
    return None


async def _activate_lesson(
    page: VideoPage,
    adapter: CourseAdapter,
    lesson: Lesson,
    config: PlaybackConfig,
    sink: EventSink,
    run: _LessonRun,
) -> LessonOutcome | None:
    """激活课时；被验证层阻断就转人工等待。返回 ``None`` = 已激活（可以继续播放）。

    返回结论的三种情形：普通激活失败（FAILED_ACTIVATION）、验证等待超时 / 反复弹
    （INTERRUPTED_OVERLAY / HUMAN_TIMEOUT）、控制中止（ABORTED）。

    重试口径（T20）：**只有出现过「可等人工的 blocked」之后才重试**——普通课程点不中
    课时仍然一次就报 FAILED_ACTIVATION（保持原有「所有等待都有上限、不死等」的行为）。
    出现 blocked 之后，每次「人工处理掉 → 重试激活」都有独立上限：

    * blocked 轮数 ≤ ``activate_retries``（又弹出来就再等一轮，轮数有上限）；
    * 重试激活的尝试次数 ≤ ``activate_retries``，每次间隔 ``activate_retry_interval_s``。
    """
    blocked_rounds = 0
    attempts_after_block = 0
    failure = ""
    while True:
        _poll_tick(config)
        if _stop_requested(config):
            return await _abort_gracefully(page, run, _CONTROL_ABORT_REASON)
        try:
            await adapter.activate(page, lesson)
        except Exception as err:
            overlays, evidence = _blocked_overlay_info(err)
            if overlays:
                blocked_rounds += 1
                if blocked_rounds > config.activate_retries:
                    kinds = "、".join(sorted({overlay.kind.value for overlay in overlays}))
                    return _failure(
                        run,
                        LessonStatus.INTERRUPTED_OVERLAY,
                        f"验证层被人工处理 {blocked_rounds - 1} 次后仍然反复出现（{kinds}），"
                        "放弃自动重试以免无限等待",
                    )
                outcome = await _wait_human_overlay(
                    page,
                    adapter,
                    lesson,
                    config,
                    sink,
                    run,
                    overlays,
                    evidence,
                    round_index=blocked_rounds,
                )
                if outcome is not None:
                    return outcome
                # 遮挡已消失：隔 activate_retry_interval_s 再重试激活（给页面落状态的时间）
                await config.wait(config.activate_retry_interval_s)
                continue
            LOGGER.warning("激活课时失败（%s）：%s", lesson.title, err)
            failure = f"激活课时失败：{err!r}"
        else:
            try:
                activated = await _wait_activated(page, adapter, lesson, config)
            except Exception as err:
                LOGGER.warning("激活课时失败（%s）：%s", lesson.title, err)
                failure = f"激活课时失败：{err!r}"
            else:
                if activated:
                    return None
                if _stop_requested(config):
                    return await _abort_gracefully(page, run, _CONTROL_ABORT_REASON)
                failure = (
                    f"{config.activation_timeout_s}s 内课时没有变成 active（current 标记未出现）"
                )
        # 走到这里 = 这次尝试没成功且不是「又弹出验证」。没等过人工就直接失败（老行为）。
        if blocked_rounds == 0:
            return _failure(run, LessonStatus.FAILED_ACTIVATION, failure)
        attempts_after_block += 1
        if attempts_after_block >= config.activate_retries:
            return _failure(
                run,
                LessonStatus.FAILED_ACTIVATION,
                f"人工处理掉验证后重试激活 {attempts_after_block} 次仍未成功：{failure}",
            )
        LOGGER.info(
            "人工处理掉验证后重试激活（第 %d 次，间隔 %gs）：%s",
            attempts_after_block,
            config.activate_retry_interval_s,
            lesson.title,
        )
        await config.wait(config.activate_retry_interval_s)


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
    ended_deadline: float | None = None
    overlay_deadline: float | None = None
    overlay_episode: tuple[Overlay, ...] = ()
    # T16：人工等待起点（None = 不在人工等待）、诊断/自愈的节流时间戳
    human_wait_started: float | None = None
    last_diagnostic_at: float | None = None
    # T27：lesson.progress 心跳的节流时间戳（与诊断行分开，间隔各自可配）
    last_progress_at: float | None = None
    last_heal_at = config.now()
    # R-08：最近一次成功读到的干扰层（查询失败时沿用，不能当「已消失」）
    last_overlays: tuple[Overlay, ...] = ()

    while True:
        # 控制注入（B9）：每个 poll 周期先查停止/暂停/时长上限，命中即优雅收尾。
        _poll_tick(config)
        if _stop_requested(config):
            if human_wait_started is not None:  # 只有确实在等人时才发 False（不重复回调）
                _notify_human_wait(config, False)
                human_wait_started = None
            return await _abort_gracefully(page, run, _CONTROL_ABORT_REASON)
        now = config.now()
        # T23：读状态本身可能失败（<video> 被换掉 / evaluate 抛错）→ 按 None 处理，
        # 循环里所有 video 使用点都有 None 保护；恢复路径另有 FAILED_PLAYER 明确结论。
        video = await _read_video_state_safe(page)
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
            # T19：换源后从当前目标倍速重新起步（锁定降速则继续用 catch_up_rate）
            if not run.catch_up_locked:
                run.desired_rate = None
                run.catching_up = False
            await _start_playback(page, config, _target_rate(config, run))
            video = await _read_video_state_safe(page) or video
            stall_position = video.current_time
            stall_progress = run.last_progress
            stall_at = config.now()
            last_heal_at = config.now()

        overlays = await _read_overlays(adapter, page)
        if overlays is None:
            # R-08：查询失败 ≠ 已消失 —— 沿用上一轮已知状态，不恢复播放、不发假 resolved。
            overlays = last_overlays
        else:
            last_overlays = overlays
        if overlays:
            if overlay_deadline is None:
                run.overlay_episodes += 1
                if run.overlay_episodes > config.overlay_episode_limit:
                    return _failure(
                        run,
                        LessonStatus.INTERRUPTED_OVERLAY,
                        f"本课干扰反复出现超过 {config.overlay_episode_limit} 次，放弃自动等待人工",
                    )
                overlay_deadline = now + config.overlay_wait_s
                overlay_episode = overlays
                human_wait_started = now
                _notify_human_wait(config, True)
                LOGGER.info(
                    "人工等待开始（停滞计时暂停，上限 %gs）：%s",
                    config.overlay_wait_s,
                    "、".join(sorted({overlay.kind.value for overlay in overlays})),
                )
                run.advance(LessonState.VERIFYING)
                # T17 课中弹题：先自动规则作答；成功就不进人工等待，恢复播放继续本课。
                # 放在这里（human.required 之前）是为了「答得掉就不打扰人」；答不掉再走
                # 下面原有的人工等待路径（human_wait_started 已置位，语义与验证码一致）。
                if config.quiz_auto_answer and _has_quiz(overlays):
                    dump_dir = None
                    if not run.quiz_dumped:
                        run.quiz_dumped = True
                        dump_dir = new_quiz_dump_dir(config.quiz_dump_root)
                    answered = await _answer_quiz_once(
                        page, adapter, lesson, config, run, sink, dump_dir=dump_dir
                    )
                    if _stop_requested(config):
                        # R-03：弹题处理被停止/暂停打断（或刚返回时就命中）→ 立即优雅收尾，
                        # 绝不能先 _restore_after_human_wait（重新下发倍速 + play）再回到循环顶部。
                        _notify_human_wait(config, False)
                        return await _abort_gracefully(page, run, _CONTROL_ABORT_REASON)
                    if answered:
                        overlay_deadline = None
                        overlay_episode = ()
                        waited = max(0.0, config.now() - now)
                        human_wait_started = None
                        _notify_human_wait(config, False)
                        _emit_overlay_resolved(
                            sink, tuple(o for o in overlays if o.kind is OverlayKind.QUIZ)
                        )
                        run.advance(LessonState.PLAYING)
                        current = await _restore_after_human_wait(page, config, run, waited)
                        if current is None:
                            current = await _read_video_state_retry(page, config, attempts=2)
                        if current is None:
                            return _failure(
                                run,
                                LessonStatus.FAILED_PLAYER,
                                "人工等待结束后视频状态不可读（<video> 不在页面上或读状态失败，"
                                "重试一次仍读不到），停止本课以免误判",
                            )
                        video = current
                        stall_position = video.current_time
                        stall_progress = run.last_progress
                        stall_at = config.now()
                        last_heal_at = config.now()
                        run.resume_attempts = 0
                        continue
                _emit_overlay(sink, overlays, config)
            if config.now() >= overlay_deadline:
                # 超时前最后复读一次：干扰期间平台可能已经把进度补到 100
                final = await _read_progress(adapter, page, lesson)
                if final is not None and final.lesson_percent is not None:
                    run.last_progress = final.lesson_percent
                    if final.lesson_percent >= 100.0:
                        _notify_human_wait(config, False)
                        return _success(run)
                kinds = "、".join(sorted({overlay.kind.value for overlay in overlay_episode}))
                _notify_human_wait(config, False)
                return _failure(
                    run,
                    LessonStatus.INTERRUPTED_OVERLAY,
                    f"{kinds} 干扰 {config.overlay_wait_s}s 内没有消失，需要人工处理",
                )
            await config.wait(min(config.poll_s, overlay_deadline - config.now()))
            continue

        if overlay_deadline is not None:
            # 干扰消失：重新 play + 恢复静音/倍速，人工等待时长不计入停滞（C6 与 D3 联动）
            overlay_deadline = None
            waited = 0.0 if human_wait_started is None else max(0.0, now - human_wait_started)
            human_wait_started = None
            _notify_human_wait(config, False)
            _emit_overlay_resolved(sink, overlay_episode)
            overlay_episode = ()
            run.advance(LessonState.PLAYING)
            current = await _restore_after_human_wait(page, config, run, waited)
            if current is None:
                current = await _read_video_state_retry(page, config, attempts=2)
            if current is None:
                return _failure(
                    run,
                    LessonStatus.FAILED_PLAYER,
                    "人工等待结束后视频状态不可读（<video> 不在页面上或读状态失败，"
                    "重试一次仍读不到），停止本课以免误判",
                )
            video = current
            stall_position = video.current_time
            stall_progress = run.last_progress
            stall_at = config.now()
            last_heal_at = config.now()
            run.resume_attempts = 0

        progress = await _read_progress(adapter, page, lesson)
        percent = progress.lesson_percent if progress is not None else None
        if percent is not None:
            run.last_progress = percent

        # T16 诊断行（节流，默认每 diagnostic_interval_s 一条）：真机判断 1.8 是否真的生效
        if last_diagnostic_at is None or now - last_diagnostic_at >= config.diagnostic_interval_s:
            LOGGER.info("%s", format_diagnostic(video, percent))
            last_diagnostic_at = now
        # T27 进度心跳：与诊断行同一位置、按 progress_interval_s 节流发给 UI。
        # 平台已 100% 的这轮不发（终态 lesson.done 会带 100%）；回退重播 / 完成时也不补发，
        # 保证事件流里不会有「progress+retry」「progress+done」两组重复刷屏。
        if (percent is None or percent < 100.0) and (
            last_progress_at is None
            or now - last_progress_at >= config.progress_interval_s
        ):
            _emit_progress(sink, lesson, video, percent)
            last_progress_at = now

        # T19 自适应倍速对齐：lag 超阈值就临时降速、平台追上再恢复（只在下发时打日志）
        aligned = await _align_rate(page, config, run, video, percent)
        if aligned is not None:
            video = aligned

        # T16 倍速/暂停自愈（节流，默认每 rate_check_interval_s 检查一次）
        if now - last_heal_at >= config.rate_check_interval_s:
            healed = await _self_heal(page, config, video, run)
            if healed is not None:
                video = healed
            last_heal_at = now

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
            baseline = run.progress_at_retry if run.progress_at_retry is not None else 0.0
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
            run.progress_at_retry = percent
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

    激活阶段单独交给 :func:`_activate_lesson`（T20）：它把「被验证层阻断」从失败里拆出来，
    转成有上限的人工等待 + 重试，只有等满上限才返回 INTERRUPTED_OVERLAY。

    ``<video>`` 就绪后、``play()`` 之前先做一次 ``起播对齐``（T22，
    :func:`_align_start_position`）：浏览器会沿用上次的播放位置，视频可能一上来就超前
    平台几百秒，对齐后 lag 从 0 起算（读不到平台进度则保持现状）。
    """
    if _stop_requested(config):
        return await _abort_gracefully(page, run, _CONTROL_ABORT_REASON)
    run.advance(LessonState.SELECTING)
    activation = await _activate_lesson(page, adapter, lesson, config, sink, run)
    if activation is not None:
        return activation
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
    # T22 起播对齐：浏览器可能沿用上次的播放位置（真机 972.2s/81.8%，平台只有 54%），
    # 先按平台进度把位置拉回来再起播；读不到进度就不动（不猜）。
    aligned = await _align_start_position(page, adapter, lesson, config, run)
    if aligned is not None:
        video = aligned
        run.duration_s = video.duration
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
    1. ``adapter.activate`` → 轮询 ``is_active``（≤ ``activation_timeout_s``）；激活被验证层
       阻断（带 overlay 的 blocked 异常）→ 前置窗口 + ``human.required`` + 限时等人处理
       （每 ``overlay_human_poll_s`` 轮询、上限 ``overlay_wait_s``）→ 消失后重试 activate
       （≤ ``activate_retries`` 次）→ 超时 ``INTERRUPTED_OVERLAY``（T20）；
    2. 等 ``<video>`` 就绪（``duration`` > 0，≤ ``video_ready_timeout_s``）；
    2b. 起播对齐（T22/T24）：读平台进度算目标位置 = ``进度% × duration``；视频**超前**
        目标 + ``start_align_tolerance_s`` 就 seek 回去、**落后**就前跳到目标（T24：
        落后那段平台已记为学过），都读回确认（±2s）——真机「浏览器记住上次位置 → 起播
        就 lag=27.8 → 立刻降速白跑 330s」与「起播 0.3s、平台 50% → 白看 258s」的修法；
        与目标相差在容差内不动；平台进度读不到就不动（不猜）；
    3. 静音 + 倍速 + play；
    4. 轮询（``poll_s``）：读 currentTime/duration 与平台进度；``duration`` 变了就复位基准；
       同时读回真实 ``playbackRate`` / ``paused``（T16）：倍速漂移或非预期暂停就重下发并
       读回确认（``rate_check_interval_s`` 节流），并每 ``diagnostic_interval_s`` 打一行诊断；
       自适应倍速对齐（T19）：``lag = 视频进度% - 平台进度%`` 超过 ``catch_up_high`` 就降到
       ``catch_up_rate``，等 ``lag <= catch_up_low`` 再恢复；``adaptive_rate=False`` 关闭；
    5. 平台 ≥100 → COMPLETED；视频到末尾再复读 ``confirm_s`` 秒仍不足 → 有界回退重播（C5）
       或 FAILED_PROGRESS；
    6. 停滞（``stall_s`` 内 currentTime 与平台进度都不动）→ ``play()`` 最多 2 次 → FAILED_STALL；
    7. 干扰（验证码/弹窗/弹题）→ ``overlay.detected`` + ``human.required``，限时等消失；
       人工等待期间暂停停滞计时，消失后重新 play + 恢复静音/倍速，等待时长从 elapsed 剔除
       （T16），超时 → INTERRUPTED_OVERLAY。其中**课中弹题**（T17）先按规则自动作答
       （``quiz_auto_answer``，默认开）：成功则恢复播放继续本课，失败/解析不到才发
       ``human.required`` 交人工（并把窗口前置）。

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
    # R-04：同一个课时因暂停重入时，Runner 传入同一个 carry 对象 → 累计预算不归零。
    carry = config.lesson_carry
    if carry is not None:
        run.retries = carry.retries
        run.quiz_reloaded = carry.quiz_reloaded
        run.overlay_dumped = carry.overlay_dumped
        run.quiz_dumped = carry.quiz_dumped
        run.overlay_episodes = carry.overlay_episodes
        run.catch_up_locked = carry.catch_up_locked
        run.progress_at_retry = carry.progress_at_retry
    try:
        outcome = await _drive_lesson(page, adapter, lesson, config, sink, run)
    except Exception as err:
        # 不抛给上层：单课失败不能毁整轮（需求 E6），但要留可读原因
        LOGGER.warning("播放课时出现未分类异常（%s）：%s", lesson.title, err)
        outcome = _failure(run, LessonStatus.FAILED_PLAYER, f"播放过程中出现异常：{err!r}")
    if carry is not None:
        carry.retries = run.retries
        carry.quiz_reloaded = run.quiz_reloaded
        carry.overlay_dumped = run.overlay_dumped
        carry.quiz_dumped = run.quiz_dumped
        carry.overlay_episodes = run.overlay_episodes
        carry.catch_up_locked = run.catch_up_locked
        carry.progress_at_retry = run.progress_at_retry
    if run.rate_fixes:
        LOGGER.info(
            "本课倍速被平台重置并自愈 %d 次（目标 rate=%.2f）：%s",
            run.rate_fixes,
            config.rate,
            lesson.title,
        )
    if run.catch_up_switches:
        LOGGER.info(
            "本课自适应倍速调整 %d 次（目标 rate=%.2f，降速档 %.2f，锁定降速=%s）：%s",
            run.catch_up_switches,
            config.rate,
            config.catch_up_rate,
            run.catch_up_locked,
            lesson.title,
        )
    elapsed = max(0.0, config.now() - started_at)
    if config.human_wait_excludes_stall:
        # T16：人工等待（弹题/验证）不算课时的有效播放时长（停滞计时期间已暂停）
        elapsed = max(0.0, elapsed - run.human_wait_s)
    outcome = replace(outcome, elapsed_s=elapsed, human_wait_s=run.human_wait_s)
    _emit_terminal(sink, lesson, outcome)
    return outcome
