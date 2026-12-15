'''tools/learn_course.py 的 CLI 单测（复用 test_learn_one 的假会话/假适配器，不启浏览器）。

覆盖：--dry-run 只打计划表（不 activate、不播放、不写事件）、真跑退出码 0 且事件齐全、
连续失败退出码 5、空计划退出码 4、课型未识别 3、登录超时 2、复习模式全量。
'''

from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
_TOOLS_DIR = _REPO_ROOT / 'tools'
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

import learn_course  # noqa: E402

from core.events import parse_event  # noqa: E402
from core.playback.lesson_runner import LessonStatus  # noqa: E402
from core.runner import RunState, RunStopCause  # noqa: E402
from tests.test_learn_one import (  # noqa: E402
    LOGIN_URL,
    WISDOM_COURSE,
    FakeAdapter,
    FakePage,
    FakeRegistry,
    FakeSession,
    LearnRecorder,
    _lessons,
)


@pytest.fixture(autouse=True)
def _no_real_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    '''登录探针 / 打开课程页 / 目录重试的真实等待统一归零。'''
    monkeypatch.setattr(learn_course.learn_one, '_PROBE_SETTLE_S', 0.0)
    monkeypatch.setattr(learn_course.learn_one, '_PAGE_SETTLE_S', 0.0)
    monkeypatch.setattr(learn_course.learn_one, 'CATALOG_RETRY_S', 0.0)


def _args(tmp_path: Path, *extra: str) -> Any:
    '''拼一份 CLI 参数（--out 指到 tmp_path，别写到仓库 _诊断/）。'''
    argv = ['--url', WISDOM_COURSE, '--out', str(tmp_path / 'out'), *extra]
    return learn_course.build_parser().parse_args(argv)


def _read_events(path: Path) -> list[dict[str, Any]]:
    '''读 events.jsonl，每行都用 core.events.parse_event 校验契约。'''
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding='utf-8').splitlines():
        if not line.strip():
            continue
        parse_event(line)
        rows.append(json.loads(line))
    return rows


async def test_dry_run_prints_plan_and_writes_no_events(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    '''--dry-run：计划表有内容、不 activate、不播放、不写事件文件。'''
    page = FakePage()
    session = FakeSession(page)
    adapter = FakeAdapter()
    learner = LearnRecorder()

    code = await learn_course.run_course(
        _args(tmp_path, '--dry-run'),
        session_factory=lambda config: session,
        registry=FakeRegistry(adapter),
        learner=learner,
    )

    assert code == learn_course.EXIT_OK == 0
    assert learner.calls == []  # 绝不进播放
    assert adapter.activations == []  # dry-run 不 activate
    assert not (tmp_path / 'out' / 'events.jsonl').exists()  # 不播放就不写事件
    out = capsys.readouterr().out
    assert '计划：2 节' in out  # 第 2 条已完成 → 学习模式跳过
    assert '1.1.1' in out and '1.1.3' in out
    assert '预计耗时' in out
    assert 'dry-run 结束' in out
    assert session.closed


async def test_real_run_returns_0_and_writes_full_events(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    '''真跑：学习模式跳过已完成 → 退出码 0，事件含 lesson.start/done/course.done/run.finished。'''
    page = FakePage()
    session = FakeSession(page)
    adapter = FakeAdapter()
    learner = LearnRecorder()

    code = await learn_course.run_course(
        _args(tmp_path),
        session_factory=lambda config: session,
        registry=FakeRegistry(adapter),
        learner=learner,
    )

    assert code == learn_course.EXIT_OK
    assert [index for index, _config in learner.calls] == [0, 2]
    events = _read_events(tmp_path / 'out' / 'events.jsonl')
    assert [event['kind'] for event in events] == [
        'catalog.detected',
        'lesson.start',
        'lesson.done',
        'lesson.start',
        'lesson.done',
        'course.done',
        'run.finished',
    ]
    assert events[-1]['lessons_done'] == 2
    out = capsys.readouterr().out
    assert '汇总表' in out
    assert '完成 2' in out
    assert '总耗时' in out


async def test_consecutive_failures_returns_5(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    '''连续 2 节失败 → 停止整轮，退出码 5，不再跑第 3 节。'''
    page = FakePage()
    session = FakeSession(page)
    adapter = FakeAdapter()
    learner = LearnRecorder(status=LessonStatus.FAILED_PROGRESS)

    code = await learn_course.run_course(
        _args(tmp_path),
        session_factory=lambda config: session,
        registry=FakeRegistry(adapter),
        learner=learner,
    )

    assert code == learn_course.EXIT_CONSECUTIVE_FAILURES == 5
    assert [index for index, _config in learner.calls] == [0, 2]  # 计划里只有 2 节待学
    out = capsys.readouterr().out
    assert '连续 2 节' in out
    assert '结束原因：consecutive_failures' in out


async def test_empty_plan_returns_4(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    '''学习模式全已完成 → 课时选择为空（退出码 4），并提示改用 --mode review。'''
    all_done = tuple(replace(lesson, is_complete=True) for lesson in _lessons())
    page = FakePage()
    session = FakeSession(page)
    adapter = FakeAdapter(lessons=all_done)
    learner = LearnRecorder()

    code = await learn_course.run_course(
        _args(tmp_path),
        session_factory=lambda config: session,
        registry=FakeRegistry(adapter),
        learner=learner,
    )

    assert code == learn_course.EXIT_EMPTY_PLAN == 4
    assert learner.calls == []
    out = capsys.readouterr().out
    assert '课时选择为空' in out
    assert '--mode review' in out


async def test_start_from_not_found_returns_4_with_sort_no_preview(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    '''--start-from 指到不存在的课时 → 退出码 4，并打印可用 sort_no。'''
    page = FakePage()
    session = FakeSession(page)
    learner = LearnRecorder()

    code = await learn_course.run_course(
        _args(tmp_path, '--start-from', '9.9.9'),
        session_factory=lambda config: session,
        registry=FakeRegistry(FakeAdapter()),
        learner=learner,
    )

    assert code == learn_course.EXIT_EMPTY_PLAN
    assert learner.calls == []
    out = capsys.readouterr().out
    assert '9.9.9' in out
    assert '1.1.1' in out  # 可用 sort_no 预览


async def test_unrecognized_platform_returns_3(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    '''课型识别不到 → 退出码 3，不采目录、不播放。'''
    page = FakePage()
    session = FakeSession(page)
    learner = LearnRecorder()

    code = await learn_course.run_course(
        _args(tmp_path),
        session_factory=lambda config: session,
        registry=FakeRegistry(None),
        learner=learner,
    )

    assert code == learn_course.EXIT_UNRECOGNIZED == 3
    assert learner.calls == []
    out = capsys.readouterr().out
    assert '课型未识别' in out


async def test_login_timeout_returns_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    '''需要登录且等待超时 → 退出码 2，不继续进课。'''
    page = FakePage(home_url=LOGIN_URL)
    session = FakeSession(page)
    learner = LearnRecorder()

    code = await learn_course.run_course(
        _args(tmp_path, '--login-timeout', '0.15'),
        session_factory=lambda config: session,
        registry=FakeRegistry(FakeAdapter()),
        learner=learner,
    )

    assert code == learn_course.EXIT_LOGIN_TIMEOUT == 2
    assert learner.calls == []
    assert session.saved == 0
    out = capsys.readouterr().out
    assert '需要人工登录' in out


async def test_review_mode_runs_all_lessons(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    '''--mode review：已完成课时也跑（全量 3 节）。'''
    page = FakePage()
    session = FakeSession(page)
    adapter = FakeAdapter()
    learner = LearnRecorder()

    code = await learn_course.run_course(
        _args(tmp_path, '--mode', 'review', '--dry-run'),
        session_factory=lambda config: session,
        registry=FakeRegistry(adapter),
        learner=learner,
    )

    assert code == learn_course.EXIT_OK
    out = capsys.readouterr().out
    assert '计划：3 节' in out
    assert '复习模式' in out


@pytest.mark.parametrize(
    ('cause', 'expected'),
    [
        (RunStopCause.COMPLETED, 0),
        (RunStopCause.TIME_LIMIT, 0),
        (RunStopCause.USER_STOPPED, 0),
        (RunStopCause.EMPTY_PLAN, 4),
        (RunStopCause.NO_COURSES, 4),
        (RunStopCause.CONSECUTIVE_FAILURES, 5),
        (RunStopCause.UNSUPPORTED, 3),
        (RunStopCause.FATAL_ERROR, 1),
    ],
)
def test_exit_code_mapping(cause: RunStopCause, expected: int) -> None:
    '''RunState.stop_cause → 退出码（时长上限=0、连续失败=5、其它错误=1）。'''
    state = RunState()
    state.stop_cause = cause
    assert learn_course._exit_code(state) == expected


def test_validate_args_rejects_bad_input() -> None:
    '''参数校验：缺 URL / 非法 URL / 负时长上限都会以退出码 1 结束。'''
    parser = learn_course.build_parser()
    assert learn_course._validate_args(parser.parse_args([])) is not None
    assert (
        learn_course._validate_args(parser.parse_args(['--url', 'ftp://x'])) is not None
    )
    assert (
        learn_course._validate_args(
            parser.parse_args(['--url', WISDOM_COURSE, '--limit-minutes', '-1'])
        )
        is not None
    )
    assert (
        learn_course._validate_args(parser.parse_args(['--url', WISDOM_COURSE, '--dry-run']))
        is None
    )
