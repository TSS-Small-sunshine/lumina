"""课时状态机骨架：纯函数、无 IO、不依赖 Playwright（需求 C1/C2/C6/C8 的可测内核）。

状态（7 个）：

* ``IDLE`` —— 没有选中课时（运行前 / 切课程 / 整轮结束）；
* ``SELECTING`` —— 正在点目录进入课时；
* ``ACTIVE`` —— 已进入课时页、播放器就绪但还没确认在播；
* ``PLAYING`` —— 播放中（含恢复暂停、静音、倍速）；
* ``VERIFYING`` —— 结束校验/进度校验（C8 多路校验）或人机验证介入；
* ``COMPLETED`` —— 课时完成（终态，可进入下一节）；
* ``FAILED`` —— 课时失败（终态，有重试预算时回 ``SELECTING``）。

迁移表（``TRANSITIONS`` 是只读表，测试会逐项断言）：

| from | 允许去往 | 说明 |
| --- | --- | --- |
| IDLE | SELECTING | 选下一节 |
| SELECTING | ACTIVE / FAILED | 进入成功；点不中或超时失败 |
| ACTIVE | PLAYING / FAILED | 播放器就绪；播放器异常失败 |
| PLAYING | VERIFYING / FAILED | 进度到点去校验；停滞/报错失败 |
| VERIFYING | PLAYING / COMPLETED / FAILED | 验证中断恢复播放；校验通过完成；校验失败 |
| COMPLETED | SELECTING / IDLE | 有下一节继续；否则回 IDLE |
| FAILED | SELECTING / IDLE | 有重试预算回选课；否则放弃 |

约定：
* **不允许自环**：同一状态内的重复动作（继续轮询、重发上报）由 :func:`next_action`
  驱动，不靠自迁移表达；这样「状态没变」本身就是信号。
* 迁移表是**数据**，T5 的实现只负责「执行动作 + 按结果迁移」，不写 if/else 状态判断，
  这样一旦真站出现新分支，只改表 + 单测。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType

__all__ = [
    "TRANSITIONS",
    "TYPICAL_STALL_PATH",
    "TYPICAL_SUCCESS_PATH",
    "TYPICAL_VERIFY_RESUME_PATH",
    "InvalidTransition",
    "LessonAction",
    "LessonState",
    "PlaybackContext",
    "can_transition",
    "is_terminal",
    "is_valid_path",
    "next_action",
    "require_transition",
]


class LessonState(StrEnum):
    """课时生命周期状态。"""

    IDLE = "idle"
    SELECTING = "selecting"
    ACTIVE = "active"
    PLAYING = "playing"
    VERIFYING = "verifying"
    COMPLETED = "completed"
    FAILED = "failed"

    @property
    def is_terminal(self) -> bool:
        """终态：课时已有结论，等待上层决定下一步。"""
        return self in (LessonState.COMPLETED, LessonState.FAILED)


class LessonAction(StrEnum):
    """状态机给出的下一步动作（T5 的播放循环按它执行）。"""

    SELECT_LESSON = "select_lesson"
    ACTIVATE_LESSON = "activate_lesson"
    START_PLAYBACK = "start_playback"
    RESUME_PLAYBACK = "resume_playback"
    POLL_PROGRESS = "poll_progress"
    VERIFY_COMPLETION = "verify_completion"
    REQUEST_HUMAN = "request_human"
    MARK_COMPLETED = "mark_completed"
    RETRY = "retry"
    STOP = "stop"


@dataclass(frozen=True, slots=True)
class PlaybackContext:
    """:func:`next_action` 需要的纯上下文（全部由 runner 从真实状态填）。

    Attributes:
        remaining_lessons: 当前课程里还剩多少待学课时（含当前这节）。
        retry_budget: 当前课时还剩几次重试预算（C5：累计 ≤3 次）。
        human_required: 是否正在等人机验证/人工介入（D4/D5）。
        playback_paused: 播放器是否处于暂停（含遮罩导致的暂停，C6）。
        verified: 本次校验是否已经通过（C8：多路校验结果）。
    """

    remaining_lessons: int = 0
    retry_budget: int = 0
    human_required: bool = False
    playback_paused: bool = False
    verified: bool = False

    def __post_init__(self) -> None:
        if self.remaining_lessons < 0:
            raise ValueError(f"remaining_lessons 不能为负：{self.remaining_lessons}")
        if self.retry_budget < 0:
            raise ValueError(f"retry_budget 不能为负：{self.retry_budget}")


_TRANSITION_TABLE: dict[LessonState, frozenset[LessonState]] = {
    LessonState.IDLE: frozenset({LessonState.SELECTING}),
    LessonState.SELECTING: frozenset({LessonState.ACTIVE, LessonState.FAILED}),
    LessonState.ACTIVE: frozenset({LessonState.PLAYING, LessonState.FAILED}),
    LessonState.PLAYING: frozenset({LessonState.VERIFYING, LessonState.FAILED}),
    LessonState.VERIFYING: frozenset(
        {LessonState.PLAYING, LessonState.COMPLETED, LessonState.FAILED}
    ),
    LessonState.COMPLETED: frozenset({LessonState.SELECTING, LessonState.IDLE}),
    LessonState.FAILED: frozenset({LessonState.SELECTING, LessonState.IDLE}),
}

#: 只读迁移表：``当前状态 -> 允许的下一个状态``。
TRANSITIONS: Mapping[LessonState, frozenset[LessonState]] = MappingProxyType(_TRANSITION_TABLE)

#: 典型路径 1：正常完成一节，然后回 IDLE（没有下一节时）。
TYPICAL_SUCCESS_PATH: tuple[LessonState, ...] = (
    LessonState.IDLE,
    LessonState.SELECTING,
    LessonState.ACTIVE,
    LessonState.PLAYING,
    LessonState.VERIFYING,
    LessonState.COMPLETED,
    LessonState.IDLE,
)

#: 典型路径 2：停滞失败（PLAYING → FAILED），重试预算耗尽后回 IDLE。
TYPICAL_STALL_PATH: tuple[LessonState, ...] = (
    LessonState.IDLE,
    LessonState.SELECTING,
    LessonState.ACTIVE,
    LessonState.PLAYING,
    LessonState.FAILED,
    LessonState.IDLE,
)

#: 典型路径 3：验证中断后恢复（PLAYING → VERIFYING → PLAYING → 完成）。
TYPICAL_VERIFY_RESUME_PATH: tuple[LessonState, ...] = (
    LessonState.IDLE,
    LessonState.SELECTING,
    LessonState.ACTIVE,
    LessonState.PLAYING,
    LessonState.VERIFYING,
    LessonState.PLAYING,
    LessonState.VERIFYING,
    LessonState.COMPLETED,
)


class InvalidTransition(ValueError):
    """非法迁移（状态机骨架里用来尽早暴露实现错误）。"""

    def __init__(self, current: LessonState, target: LessonState) -> None:
        self.current = current
        self.target = target
        allowed = ", ".join(sorted(state.value for state in TRANSITIONS[current])) or "无"
        super().__init__(f"非法迁移：{current.value} -> {target.value}（允许：{allowed}）")


def can_transition(current: LessonState, target: LessonState) -> bool:
    """``current -> target`` 是否合法（纯函数，无副作用）。"""
    return target in TRANSITIONS[current]


def require_transition(current: LessonState, target: LessonState) -> LessonState:
    """合法则返回 ``target``，否则抛 :class:`InvalidTransition`。"""
    if not can_transition(current, target):
        raise InvalidTransition(current, target)
    return target


def is_terminal(state: LessonState) -> bool:
    """是否终态（COMPLETED / FAILED）。"""
    return state.is_terminal


def is_valid_path(path: Sequence[LessonState]) -> bool:
    """整条路径是否每步都合法（单测与 T5 回放都用它）。"""
    return all(
        can_transition(current, target) for current, target in zip(path, path[1:], strict=False)
    )


def next_action(
    state: LessonState,
    context: PlaybackContext | None = None,
) -> LessonAction:
    """按状态与上下文给出下一步动作（纯函数，不碰页面）。

    上下文缺省时按「还有下一节、无重试预算、不需要人工、不在暂停、未校验」处理，
    调用方（runner）必须传真实上下文，缺省值只服务于单测与文档。
    """
    ctx = context if context is not None else PlaybackContext()
    if state is LessonState.IDLE:
        return LessonAction.SELECT_LESSON if ctx.remaining_lessons > 0 else LessonAction.STOP
    if state is LessonState.SELECTING:
        return LessonAction.ACTIVATE_LESSON
    if state is LessonState.ACTIVE:
        return LessonAction.RESUME_PLAYBACK if ctx.playback_paused else LessonAction.START_PLAYBACK
    if state is LessonState.PLAYING:
        return LessonAction.POLL_PROGRESS
    if state is LessonState.VERIFYING:
        if ctx.human_required:
            return LessonAction.REQUEST_HUMAN
        return LessonAction.MARK_COMPLETED if ctx.verified else LessonAction.VERIFY_COMPLETION
    if state is LessonState.COMPLETED:
        return LessonAction.SELECT_LESSON if ctx.remaining_lessons > 0 else LessonAction.STOP
    if ctx.retry_budget > 0:
        return LessonAction.RETRY
    return LessonAction.STOP
