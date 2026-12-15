"""状态机单测：迁移表合法性、典型路径、next_action 分支、纯函数性。"""

from __future__ import annotations

import json

import pytest

from core.playback.state_machine import (
    TRANSITIONS,
    TYPICAL_STALL_PATH,
    TYPICAL_SUCCESS_PATH,
    TYPICAL_VERIFY_RESUME_PATH,
    InvalidTransition,
    LessonAction,
    LessonState,
    PlaybackContext,
    can_transition,
    is_terminal,
    is_valid_path,
    next_action,
    require_transition,
)

ALL_STATES = set(LessonState)

EXPECTED_TRANSITIONS = {
    LessonState.IDLE: {LessonState.SELECTING},
    LessonState.SELECTING: {LessonState.ACTIVE, LessonState.FAILED},
    LessonState.ACTIVE: {LessonState.PLAYING, LessonState.FAILED},
    LessonState.PLAYING: {LessonState.VERIFYING, LessonState.FAILED},
    LessonState.VERIFYING: {LessonState.PLAYING, LessonState.COMPLETED, LessonState.FAILED},
    LessonState.COMPLETED: {LessonState.SELECTING, LessonState.IDLE},
    LessonState.FAILED: {LessonState.SELECTING, LessonState.IDLE},
}


def test_seven_states_are_declared() -> None:
    assert len(ALL_STATES) == 7
    assert {state.value for state in ALL_STATES} == {
        "idle",
        "selecting",
        "active",
        "playing",
        "verifying",
        "completed",
        "failed",
    }


def test_transition_table_is_exactly_as_designed() -> None:
    """迁移表是数据契约：改了表就必须改这条测试（并说明理由）。"""
    assert set(TRANSITIONS) == ALL_STATES
    for state, expected in EXPECTED_TRANSITIONS.items():
        assert set(TRANSITIONS[state]) == expected, f"{state} 迁移与设计不符"


def test_transition_table_is_readonly() -> None:
    with pytest.raises(TypeError):
        TRANSITIONS[LessonState.IDLE] = frozenset()


def test_no_self_loops() -> None:
    """同一状态的重复动作由 next_action 驱动，不靠自迁移表达。"""
    for state in ALL_STATES:
        assert state not in TRANSITIONS[state]


def test_terminal_states_never_reenter_playing() -> None:
    for terminal in (LessonState.COMPLETED, LessonState.FAILED):
        assert is_terminal(terminal)
        assert not can_transition(terminal, LessonState.PLAYING)
        assert not can_transition(terminal, LessonState.VERIFYING)
        assert can_transition(terminal, LessonState.SELECTING)
    for state in ALL_STATES - {LessonState.COMPLETED, LessonState.FAILED}:
        assert not is_terminal(state)


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (LessonState.IDLE, LessonState.SELECTING),
        (LessonState.SELECTING, LessonState.ACTIVE),
        (LessonState.ACTIVE, LessonState.PLAYING),
        (LessonState.PLAYING, LessonState.VERIFYING),
        (LessonState.VERIFYING, LessonState.COMPLETED),
        (LessonState.VERIFYING, LessonState.PLAYING),
        (LessonState.COMPLETED, LessonState.SELECTING),
        (LessonState.FAILED, LessonState.SELECTING),
    ],
)
def test_legal_transitions(current: LessonState, target: LessonState) -> None:
    assert can_transition(current, target)
    assert require_transition(current, target) is target


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (LessonState.IDLE, LessonState.PLAYING),
        (LessonState.IDLE, LessonState.COMPLETED),
        (LessonState.SELECTING, LessonState.PLAYING),
        (LessonState.ACTIVE, LessonState.COMPLETED),
        (LessonState.PLAYING, LessonState.COMPLETED),
        (LessonState.COMPLETED, LessonState.PLAYING),
        (LessonState.FAILED, LessonState.COMPLETED),
        (LessonState.VERIFYING, LessonState.SELECTING),
    ],
)
def test_illegal_transitions_are_rejected(current: LessonState, target: LessonState) -> None:
    assert not can_transition(current, target)
    with pytest.raises(InvalidTransition) as excinfo:
        require_transition(current, target)
    assert excinfo.value.current is current
    assert excinfo.value.target is target
    assert current.value in str(excinfo.value)


@pytest.mark.parametrize(
    "path",
    [TYPICAL_SUCCESS_PATH, TYPICAL_STALL_PATH, TYPICAL_VERIFY_RESUME_PATH],
)
def test_typical_paths_are_valid(path: tuple[LessonState, ...]) -> None:
    """三条典型路径：正常完成 / 停滞失败 / 验证中断后恢复。"""
    assert path[0] is LessonState.IDLE
    assert is_valid_path(path)


def test_verify_interruption_recovers_and_completes() -> None:
    """验证中断（人机验证）后能回 PLAYING 继续，最终 COMPLETED。"""
    path = TYPICAL_VERIFY_RESUME_PATH
    assert path.count(LessonState.VERIFYING) == 2
    assert is_valid_path(path)
    assert not can_transition(LessonState.VERIFYING, LessonState.IDLE)
    human = PlaybackContext(remaining_lessons=1, human_required=True)
    assert next_action(LessonState.VERIFYING, human) is LessonAction.REQUEST_HUMAN
    resumed = PlaybackContext(remaining_lessons=1, human_required=False)
    assert next_action(LessonState.PLAYING, resumed) is LessonAction.POLL_PROGRESS


def test_all_states_reachable_from_idle() -> None:
    """没有孤立状态：从 IDLE 出发能走到每一个状态（否则实现永远到不了）。"""
    reachable = {LessonState.IDLE}
    frontier = [LessonState.IDLE]
    while frontier:
        current = frontier.pop()
        for target in TRANSITIONS[current]:
            if target not in reachable:
                reachable.add(target)
                frontier.append(target)
    assert reachable == ALL_STATES


@pytest.mark.parametrize(
    ("state", "context", "expected"),
    [
        (LessonState.IDLE, PlaybackContext(), LessonAction.STOP),
        (LessonState.IDLE, PlaybackContext(remaining_lessons=2), LessonAction.SELECT_LESSON),
        (LessonState.SELECTING, PlaybackContext(), LessonAction.ACTIVATE_LESSON),
        (LessonState.ACTIVE, PlaybackContext(), LessonAction.START_PLAYBACK),
        (
            LessonState.ACTIVE,
            PlaybackContext(playback_paused=True),
            LessonAction.RESUME_PLAYBACK,
        ),
        (LessonState.PLAYING, PlaybackContext(remaining_lessons=1), LessonAction.POLL_PROGRESS),
        (
            LessonState.VERIFYING,
            PlaybackContext(remaining_lessons=1),
            LessonAction.VERIFY_COMPLETION,
        ),
        (
            LessonState.VERIFYING,
            PlaybackContext(remaining_lessons=1, verified=True),
            LessonAction.MARK_COMPLETED,
        ),
        (
            LessonState.VERIFYING,
            PlaybackContext(remaining_lessons=1, verified=True, human_required=True),
            LessonAction.REQUEST_HUMAN,
        ),
        (
            LessonState.COMPLETED,
            PlaybackContext(remaining_lessons=3),
            LessonAction.SELECT_LESSON,
        ),
        (LessonState.COMPLETED, PlaybackContext(), LessonAction.STOP),
        (LessonState.FAILED, PlaybackContext(retry_budget=1), LessonAction.RETRY),
        (LessonState.FAILED, PlaybackContext(), LessonAction.STOP),
    ],
)
def test_next_action_matrix(
    state: LessonState, context: PlaybackContext, expected: LessonAction
) -> None:
    assert next_action(state, context) is expected


def test_next_action_without_context_uses_documented_defaults() -> None:
    """缺省上下文：没有剩余课时、无重试预算 → 终态一律 STOP。"""
    assert next_action(LessonState.IDLE) is LessonAction.STOP
    assert next_action(LessonState.COMPLETED) is LessonAction.STOP
    assert next_action(LessonState.FAILED) is LessonAction.STOP


def test_playback_context_rejects_negative_budget() -> None:
    with pytest.raises(ValueError):
        PlaybackContext(remaining_lessons=-1)
    with pytest.raises(ValueError):
        PlaybackContext(retry_budget=-2)


def test_state_machine_functions_are_pure() -> None:
    """纯函数：反复调用不改变迁移表，入参不被改写。"""
    before = {state: frozenset(targets) for state, targets in TRANSITIONS.items()}
    ctx = PlaybackContext(remaining_lessons=1, retry_budget=2)
    for state in ALL_STATES:
        next_action(state, ctx)
        for target in ALL_STATES:
            can_transition(state, target)
    after = {state: frozenset(targets) for state, targets in TRANSITIONS.items()}
    assert before == after
    assert ctx.remaining_lessons == 1 and ctx.retry_budget == 2


def test_state_and_action_are_json_serializable_strings() -> None:
    """状态/动作要进事件与 JSONL，必须是可序列化的字符串枚举。"""
    payload = json.dumps({"state": LessonState.PLAYING, "action": LessonAction.POLL_PROGRESS})
    assert payload == '{"state": "playing", "action": "poll_progress"}'


def test_invalid_transition_message_lists_allowed_states() -> None:
    with pytest.raises(InvalidTransition) as excinfo:
        require_transition(LessonState.IDLE, LessonState.COMPLETED)
    message = str(excinfo.value)
    assert "idle -> completed" in message
    assert "selecting" in message
