"""P1-1 弹题归档写入方（core.quiz_archive）回归：字段符合 QuizRecord schema，report/export 可直接读。"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from core.events import MemorySink
from core.export import export_anki_csv, export_quiz_csv
from core.playback.lesson_runner import LessonStatus, learn_lesson
from core.playback.quiz import QuizInfo, QuizKind, QuizOption, QuizResult, QuizStatus
from core.quiz_archive import (
    DEFAULT_QUIZ_ARCHIVE_PATH,
    append_quiz_record,
    archive_status_for,
    default_quiz_archive_path,
    quiz_archive_path,
    record_from_result,
    write_quiz_result,
)
from core.report import (
    QuizArchiveStatus,
    QuizRecord,
    build_report,
    load_quiz_archive,
)
from core.report import QuizKind as ReportQuizKind
from tests.test_playback_quiz import LESSON as QUIZ_LESSON
from tests.test_playback_quiz import (
    SINGLE_CHOICE_HTML,
    UNPARSEABLE_QUIZ_HTML,
    FakeClock,
    FakeVideo,
    QuizAdapter,
    QuizVideoPage,
    make_config,
)


def _info(**overrides: Any) -> QuizInfo:
    defaults: dict[str, Any] = {
        "kind": QuizKind.SINGLE,
        "question": "下列哪项属于判别式模型？",
        "options": (
            QuizOption(index=0, text="逻辑回归"),
            QuizOption(index=1, text="生成对抗网络"),
        ),
        "correct_answer": "A",
        "feedback_text": "回答错误 正确答案: A",
    }
    defaults.update(overrides)
    return QuizInfo(**defaults)


def _result(status: QuizStatus = QuizStatus.ANSWERED, **overrides: Any) -> QuizResult:
    defaults: dict[str, Any] = {
        "status": status,
        "reason": "测试结论",
        "quiz": _info(),
        "selected": (0,),
    }
    defaults.update(overrides)
    return QuizResult(**defaults)


# ---------------------------------------------------------------------------
# 1) 纯函数：QuizResult → QuizRecord 字段/schema
# ---------------------------------------------------------------------------


def test_record_from_result_fills_all_quiz_record_fields() -> None:
    """字段一一对应 core.report.QuizRecord schema（ts/课程/课时/题型/题面/选项/选择/答案/反馈/状态）。"""
    ts = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    result = _result(QuizStatus.ANSWERED_WITH_CLOSE, selected=(1,))
    record = record_from_result(
        result,
        course_title="人工智能通识基础",
        lesson_title="1.1.1 判别式/生成式AI",
        ts=ts,
    )

    assert isinstance(record, QuizRecord)
    assert record.ts == ts
    assert record.course_title == "人工智能通识基础"
    assert record.lesson_title == "1.1.1 判别式/生成式AI"
    assert record.kind is ReportQuizKind.SINGLE
    assert record.question == "下列哪项属于判别式模型？"
    assert record.options == ("逻辑回归", "生成对抗网络")
    assert record.chosen == (1,)
    assert record.correct_answer == "A"
    assert record.feedback == "回答错误 正确答案: A"
    assert record.status is QuizArchiveStatus.ANSWERED_WITH_CLOSE


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (QuizStatus.ANSWERED, QuizArchiveStatus.ANSWERED),
        (QuizStatus.ANSWERED_WITH_CLOSE, QuizArchiveStatus.ANSWERED_WITH_CLOSE),
        (QuizStatus.NEED_HUMAN, QuizArchiveStatus.NEED_HUMAN),
        (QuizStatus.CLICK_BLOCKED, QuizArchiveStatus.FAILED),
        (QuizStatus.CLICK_FAILED, QuizArchiveStatus.FAILED),
        (QuizStatus.STALE, QuizArchiveStatus.FAILED),
        (QuizStatus.REDRAWN, QuizArchiveStatus.FAILED),
        (QuizStatus.SUBMIT_FAILED, QuizArchiveStatus.FAILED),
        (QuizStatus.NOT_DISMISSED, QuizArchiveStatus.FAILED),
        (QuizStatus.ERROR, QuizArchiveStatus.FAILED),
        (QuizStatus.DISMISSED, QuizArchiveStatus.FAILED),
        (QuizStatus.RELOAD_RESUMED, QuizArchiveStatus.FAILED),
        (QuizStatus.CANCELLED, QuizArchiveStatus.FAILED),
    ],
)
def test_archive_status_mapping_covers_all_runtime_statuses(
    status: QuizStatus, expected: QuizArchiveStatus
) -> None:
    assert archive_status_for(status) is expected
    # 所有运行期状态都有归档落点（不会出现未知枚举）
    assert archive_status_for(status.value) is expected


# ---------------------------------------------------------------------------
# 2) 写盘 + report / export 直接读
# ---------------------------------------------------------------------------


def test_append_and_load_roundtrip_matches_quiz_record_schema(tmp_path: Path) -> None:
    """写一行 JSONL → load_quiz_archive 原样解析 → build_report 计入 quiz_total。"""
    path = tmp_path / "userdata" / "quiz-archive.jsonl"
    record = record_from_result(
        _result(),
        course_title="课程A",
        lesson_title="1.1 课时",
    )
    assert append_quiz_record(record, path) is True

    raw = path.read_text(encoding="utf-8")
    lines = [line for line in raw.splitlines() if line.strip()]
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert set(payload) == {
        "ts",
        "course_title",
        "lesson_title",
        "kind",
        "question",
        "options",
        "chosen",
        "correct_answer",
        "feedback",
        "status",
    }
    assert payload["status"] == "answered"
    assert payload["kind"] == "single"
    assert payload["chosen"] == [0]
    assert payload["options"] == ["逻辑回归", "生成对抗网络"]

    loaded = load_quiz_archive(path)
    assert loaded.skipped == 0 and not loaded.warnings
    assert len(loaded.records) == 1
    got = loaded.records[0]
    assert got.course_title == "课程A"
    assert got.lesson_title == "1.1 课时"
    assert got.question == record.question
    assert got.options == record.options
    assert got.chosen == (0,)
    assert got.status is QuizArchiveStatus.ANSWERED

    report = build_report([], loaded.records)
    assert report.totals.quiz_total == 1
    assert len(report.courses) == 1
    assert report.courses[0].course_title == "课程A"
    assert report.courses[0].quiz_total == 1


def test_written_archive_exports_to_csv_and_anki(tmp_path: Path) -> None:
    """写端产出的归档 → CSV / Anki 导出有内容（不再是 0 行）。"""
    path = tmp_path / "quiz-archive.jsonl"
    write_quiz_result(
        _result(QuizStatus.ANSWERED),
        course_title="课程A",
        lesson_title="1.1",
        path=path,
    )
    records = load_quiz_archive(path).records
    assert len(records) == 1

    csv_path = tmp_path / "quiz.csv"
    result = export_quiz_csv(records, csv_path)
    assert result.rows == 1
    text = csv_path.read_text(encoding="utf-8-sig")
    assert "下列哪项属于判别式模型？" in text
    assert "课程A" in text

    anki_path = tmp_path / "anki.csv"
    anki = export_anki_csv(records, anki_path)
    assert anki.rows == 1
    assert "下列哪项属于判别式模型？" in anki_path.read_text(encoding="utf-8-sig")


def test_append_multiple_records_and_bad_path_never_raises(tmp_path: Path) -> None:
    """追加不覆盖旧记录；写不进去（路径是目录）只返回 False，绝不抛异常。"""
    path = tmp_path / "quiz-archive.jsonl"
    first = _result(QuizStatus.ANSWERED)
    second = _result(QuizStatus.NEED_HUMAN, selected=())
    assert write_quiz_result(first, course_title="A", lesson_title="l1", path=path) is not None
    assert write_quiz_result(second, course_title="A", lesson_title="l2", path=path) is not None
    records = load_quiz_archive(path).records
    assert [r.status for r in records] == [QuizArchiveStatus.ANSWERED, QuizArchiveStatus.NEED_HUMAN]
    assert [r.lesson_title for r in records] == ["l1", "l2"]

    directory = tmp_path / "not-a-file"
    directory.mkdir()
    assert append_quiz_record(records[0], directory) is False  # 不抛


def test_default_paths_are_repo_userdata_without_importing_app(tmp_path: Path) -> None:
    """默认路径 = 仓库 userdata/quiz-archive.jsonl；也可由调用方传 userdata 目录/文件路径。"""
    assert DEFAULT_QUIZ_ARCHIVE_PATH.name == "quiz-archive.jsonl"
    assert DEFAULT_QUIZ_ARCHIVE_PATH.parent.name == "userdata"
    assert default_quiz_archive_path() == DEFAULT_QUIZ_ARCHIVE_PATH
    assert quiz_archive_path(None) == DEFAULT_QUIZ_ARCHIVE_PATH
    assert quiz_archive_path(tmp_path) == tmp_path / "quiz-archive.jsonl"
    explicit = tmp_path / "custom.jsonl"
    assert quiz_archive_path(explicit) == explicit


# ---------------------------------------------------------------------------
# 3) 端到端：learn_lesson 弹题出结果 → 自动追加归档（成功与失败都写）
# ---------------------------------------------------------------------------


async def test_lesson_runner_writes_archive_on_quiz_success(tmp_path: Path) -> None:
    """答对（提交+消失）→ quiz-archive.jsonl 出现一行可被 report/export 直接读。"""
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    clock.on_tick(video.tick)
    page = QuizVideoPage(video, html_text=SINGLE_CHOICE_HTML)
    adapter = QuizAdapter(page)
    sink = MemorySink()
    archive = tmp_path / "userdata" / "quiz-archive.jsonl"
    config = make_config(
        clock,
        quiz_dump_root=tmp_path / "dumps",
        quiz_archive_path=archive,
        course_title="人工智能通识基础（大模型篇）",
    )

    outcome = await learn_lesson(page, adapter, QUIZ_LESSON, config, sink)

    assert outcome.status is LessonStatus.COMPLETED
    assert archive.is_file()
    loaded = load_quiz_archive(archive)
    assert len(loaded.records) == 1
    record = loaded.records[0]
    assert record.course_title == "人工智能通识基础（大模型篇）"
    assert record.lesson_title == QUIZ_LESSON.title
    assert record.status is QuizArchiveStatus.ANSWERED
    assert record.kind is ReportQuizKind.SINGLE
    assert record.question == "下列哪项属于判别式模型？"
    assert record.options == ("A、逻辑回归", "B、生成对抗网络")
    assert record.chosen == (0,)
    assert record.ts is not None
    # report / export 直接消费
    report = build_report([], loaded.records)
    assert report.totals.quiz_total == 1
    exported = export_quiz_csv(loaded.records, tmp_path / "out.csv")
    assert exported.rows == 1


async def test_lesson_runner_writes_archive_on_quiz_failure(tmp_path: Path) -> None:
    """答不掉（解析不到选项 → 转人工）也要归档一行失败记录。"""
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    clock.on_tick(video.tick)
    page = QuizVideoPage(video, html_text=UNPARSEABLE_QUIZ_HTML)
    adapter = QuizAdapter(page)
    sink = MemorySink()
    archive = tmp_path / "quiz-archive.jsonl"
    config = make_config(
        clock,
        quiz_dump_root=tmp_path / "dumps",
        quiz_archive_path=archive,
        course_title="课程A",
    )

    outcome = await learn_lesson(page, adapter, QUIZ_LESSON, config, sink)

    assert outcome.status is LessonStatus.INTERRUPTED_OVERLAY
    assert "human.required" in sink.kinds()
    loaded = load_quiz_archive(archive)
    assert len(loaded.records) == 1
    record = loaded.records[0]
    assert record.course_title == "课程A"
    assert record.lesson_title == QUIZ_LESSON.title
    assert record.status in (QuizArchiveStatus.FAILED, QuizArchiveStatus.NEED_HUMAN)
    assert record.status is not QuizArchiveStatus.ANSWERED
