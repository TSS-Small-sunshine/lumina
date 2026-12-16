"""学习报告内核单测（T31）：聚合口径、正确率分母、时间线、容错读取、Markdown 渲染。

全部是纯函数级用例：造 JSON 字符串喂给 :func:`core.report.load_history` /
:func:`core.report.load_quiz_archive`，或直接造模型列表喂 :func:`core.report.build_report`，
不碰浏览器、不联网、不写仓库里的 userdata（临时文件一律 ``tmp_path``）。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from core.report import (
    NO_DATA_NOTE,
    QuizArchiveStatus,
    QuizKind,
    QuizRecord,
    QuizVerdict,
    RunRecord,
    build_report,
    judge_answer,
    load_history,
    load_quiz_archive,
    render_markdown,
)

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)


def _history_payload() -> dict[str, object]:
    """三条 run：跨天（22:00→次日 01:00）/ 连续失败停止 / 暂停（未结束）。"""
    return {
        "version": 1,
        "runs": [
            {
                "course_title": "高等数学",
                "platform_id": "legacy",
                "started_at": "2026-12-15T22:00:00+00:00",
                "finished_at": "2026-12-16T01:00:00+00:00",
                "mode": "learn",
                "planned": 4,
                "completed": 3,
                "failed": 0,
                "stop_cause": "time_limit",
                "duration_s": 10800.0,
            },
            {
                "course_title": "高等数学",
                "started_at": "2026-12-16T08:00:00+00:00",
                "finished_at": "2026-12-16T08:30:00+00:00",
                "mode": "learn",
                "planned": 3,
                "completed": 2,
                "failed": 1,
                "stop_cause": "consecutive_failures",
                "duration_s": 1800.0,
            },
            {
                "course_title": "线性代数",
                "started_at": "2026-12-16T09:00:00+00:00",
                "finished_at": None,
                "mode": "review",
                "planned": 2,
                "completed": 0,
                "failed": 0,
                "stop_cause": "user_stopped",
                "duration_s": 300.0,
            },
        ],
    }


def _archive_lines() -> list[str]:
    """三条有效弹题（答对 / 答错 / 无法判定）+ 两条坏行（不是 JSON / 字段类型不对）。"""
    records: list[dict[str, object]] = [
        {
            "ts": "2026-12-15T22:30:00+00:00",
            "course_title": "高等数学",
            "lesson_title": "1.1 极限",
            "kind": "judge",
            "question": "数列极限唯一吗？",
            "options": ["对", "错"],
            "chosen": [0],
            "correct_answer": "对",
            "feedback": None,
            "status": "answered",
        },
        {
            "ts": "2026-12-16T08:10:00+00:00",
            "course_title": "高等数学",
            "lesson_title": "1.2 连续",
            "kind": "single",
            "question": "下列哪个是连续函数？",
            "options": ["甲", "乙", "丙"],
            "chosen": [0],
            "correct_answer": "C",
            "feedback": "回答错误 正确答案: C",
            "status": "answered_with_close",
        },
        {
            "ts": "2026-12-16T09:10:00+00:00",
            "course_title": "线性代数",
            "lesson_title": "2.1 行列式",
            "kind": "single",
            "question": "二阶行列式等于？",
            "options": ["ad-bc", "ab-cd"],
            "chosen": [1],
            "correct_answer": None,
            "feedback": None,
            "status": "need_human",
        },
    ]
    return [
        *(json.dumps(record, ensure_ascii=False) for record in records),
        '{"ts": "坏行（不是 JSON）"',
        json.dumps({"question": "选项字段类型不对", "options": "不是数组"}),
    ]


def _write_history(tmp_path: Path, payload: object) -> Path:
    """把历史写进临时目录（故意不建 userdata，直接放 tmp_path 根）。"""
    path = tmp_path / "history.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def _write_archive(tmp_path: Path, lines: list[str]) -> Path:
    """把弹题归档写成 JSONL（末尾补换行，模拟真实追加写法）。"""
    path = tmp_path / "quiz-archive.jsonl"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _load(tmp_path: Path) -> tuple[list[RunRecord], list[QuizRecord]]:
    """读回测试用的两份归档（返回裸列表，喂 build_report 更直观）。"""
    history = load_history(_write_history(tmp_path, _history_payload()))
    archive = load_quiz_archive(_write_archive(tmp_path, _archive_lines()))
    return list(history.runs), list(archive.records)


# ---------------------------------------------------------------------------
# 读取容错
# ---------------------------------------------------------------------------


def test_load_missing_files_are_empty_not_errors(tmp_path: Path) -> None:
    """文件不存在 = 空结果 + 没有报警（首次使用不该弹错误）。"""
    history = load_history(tmp_path / "history.json")
    archive = load_quiz_archive(tmp_path / "quiz-archive.jsonl")
    assert history.runs == ()
    assert history.warnings == ()
    assert history.skipped == 0
    assert archive.records == ()
    assert archive.warnings == ()
    assert archive.skipped == 0


def test_load_history_broken_json_returns_empty_with_warning(tmp_path: Path) -> None:
    """整份 JSON 坏了：回空历史 + 一条人话 warning，不抛异常。"""
    path = tmp_path / "history.json"
    path.write_text("{ 这不是 JSON", encoding="utf-8")
    history = load_history(path)
    assert history.runs == ()
    assert len(history.warnings) == 1
    assert "JSON" in history.warnings[0]


def test_load_history_skips_bad_run_and_keeps_good_ones(tmp_path: Path) -> None:
    """一条 run 的字段类型不对：跳过并计数，其余照常可用。"""
    payload = _history_payload()
    runs = payload["runs"]
    assert isinstance(runs, list)
    runs.append(
        {"course_title": "坏课程", "planned": "很多", "started_at": "2026-12-16T10:00:00+00:00"}
    )
    history = load_history(_write_history(tmp_path, payload))
    assert len(history.runs) == 3
    assert history.skipped == 1
    assert "runs[3]" in history.warnings[0]


def test_load_history_accepts_bare_list_and_missing_fields(tmp_path: Path) -> None:
    """裸数组形态 + 缺字段（只有开始时间）也能读：不猜字段值，用默认值。"""
    path = tmp_path / "history.json"
    path.write_text(json.dumps([{"started_at": "2026-12-16T10:00:00+00:00"}]), encoding="utf-8")
    history = load_history(path)
    assert len(history.runs) == 1
    run = history.runs[0]
    assert run.course_title is None
    assert run.completed == 0
    assert run.mode.value == "learn"


def test_load_quiz_archive_skips_bad_lines_and_ignores_blank_lines(tmp_path: Path) -> None:
    """坏行跳过并计数，空行（含文件尾换行）直接忽略、不算坏行。"""
    lines = _archive_lines()
    lines.insert(1, "")
    path = _write_archive(tmp_path, lines)
    archive = load_quiz_archive(path)
    assert len(archive.records) == 3
    assert archive.skipped == 2
    assert len(archive.warnings) == 2
    assert all("行" in warning for warning in archive.warnings)


def test_load_quiz_archive_coerces_unknown_kind_and_status(tmp_path: Path) -> None:
    """没见过的题型 / 状态收成兜底值（历史数据不能因为新状态整条丢掉）。"""
    line = json.dumps(
        {
            "question": "未来题型",
            "kind": "code_review",
            "status": "click_blocked",
            "options": ["A"],
            "chosen": [0],
        },
        ensure_ascii=False,
    )
    archive = load_quiz_archive(_write_archive(tmp_path, [line]))
    assert len(archive.records) == 1
    assert archive.records[0].kind is QuizKind.UNKNOWN
    assert archive.records[0].status is QuizArchiveStatus.FAILED


# ---------------------------------------------------------------------------
# 答案判定
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("record", "expected"),
    [
        # 判断题：答案是「对」，选了第 0 项
        (
            QuizRecord(
                kind=QuizKind.JUDGE,
                question="对吗",
                options=("对", "错"),
                chosen=(0,),
                correct_answer="对",
                status=QuizArchiveStatus.ANSWERED,
            ),
            QuizVerdict.CORRECT,
        ),
        # 判断题同义词：答案是「正确」，选项写「对」
        (
            QuizRecord(
                kind=QuizKind.JUDGE,
                question="对吗",
                options=("对", "错"),
                chosen=(1,),
                correct_answer="正确",
                status=QuizArchiveStatus.ANSWERED,
            ),
            QuizVerdict.WRONG,
        ),
        # 单选：答案是字母 C，选的是 A
        (
            QuizRecord(
                kind=QuizKind.SINGLE,
                question="哪个对",
                options=("甲", "乙", "丙"),
                chosen=(0,),
                correct_answer="C",
                status=QuizArchiveStatus.ANSWERED_WITH_CLOSE,
            ),
            QuizVerdict.WRONG,
        ),
        # 多选：答案是 AB，选的是 0、1
        (
            QuizRecord(
                kind=QuizKind.MULTIPLE,
                question="选两个",
                options=("甲", "乙", "丙", "丁"),
                chosen=(1, 0),
                correct_answer="A,B",
                status=QuizArchiveStatus.ANSWERED,
            ),
            QuizVerdict.CORRECT,
        ),
        # 没有正确答案 → 判不了
        (
            QuizRecord(
                question="没答案",
                options=("甲", "乙"),
                chosen=(0,),
                status=QuizArchiveStatus.ANSWERED,
            ),
            QuizVerdict.UNKNOWN,
        ),
        # 转人工（没提交出去）→ 判不了，即使 chosen 和答案都在
        (
            QuizRecord(
                question="转人工",
                options=("甲", "乙"),
                chosen=(0,),
                correct_answer="A",
                status=QuizArchiveStatus.NEED_HUMAN,
            ),
            QuizVerdict.UNKNOWN,
        ),
        # chosen 越界（选项只有 2 个却选了 5）→ 判不了
        (
            QuizRecord(
                question="越界",
                options=("甲", "乙"),
                chosen=(5,),
                correct_answer="A",
                status=QuizArchiveStatus.ANSWERED,
            ),
            QuizVerdict.UNKNOWN,
        ),
        # 答案是「C. 丙」这种带序号的原文 → 落到选项上
        (
            QuizRecord(
                question="带序号",
                options=("甲", "乙", "丙"),
                chosen=(2,),
                correct_answer="C. 丙",
                status=QuizArchiveStatus.ANSWERED,
            ),
            QuizVerdict.CORRECT,
        ),
    ],
)
def test_judge_answer(record: QuizRecord, expected: QuizVerdict) -> None:
    """答案文本 / 字母 / 同义词 / 无法判定，各走一条分支。"""
    assert judge_answer(record) is expected


# ---------------------------------------------------------------------------
# 聚合
# ---------------------------------------------------------------------------


def test_build_report_aggregates_by_course(tmp_path: Path) -> None:
    """3 条 run + 3 条弹题 → 课程聚合、总览、正确率分母都对得上。"""
    runs, records = _load(tmp_path)
    report = build_report(runs, records, now=NOW)

    assert report.generated_at == NOW
    # 课程按名字排序，同名合并（两门课：线性代数 / 高等数学）
    assert [course.course_title for course in report.courses] == ["线性代数", "高等数学"]

    math = report.courses[1]
    assert math.lessons_done == 5  # 3 + 2
    assert math.lessons_failed == 1
    assert math.total_seconds == pytest.approx(10800.0 + 1800.0)
    assert len(math.runs) == 2
    assert math.quiz_total == 2
    assert math.quiz_correct == 1
    assert math.quiz_graded == 2  # 「无法判定」不算分母
    assert math.quiz_accuracy == pytest.approx(0.5)

    linear = report.courses[0]
    assert linear.lessons_done == 0
    assert linear.total_seconds == pytest.approx(300.0)
    assert linear.quiz_total == 1
    assert linear.quiz_graded == 0
    assert linear.quiz_accuracy is None  # 没有可判定的题 ≠ 正确率 0%

    totals = report.totals
    assert totals.course_count == 2
    assert totals.run_count == 3
    assert totals.day_count == 2
    assert totals.lessons_done == 5
    assert totals.lessons_failed == 1
    assert totals.total_seconds == pytest.approx(12900.0)
    assert totals.quiz_total == 3
    assert totals.quiz_correct == 1
    assert totals.quiz_graded == 2
    assert totals.quiz_accuracy == pytest.approx(0.5)


def test_timeline_is_grouped_by_start_day(tmp_path: Path) -> None:
    """时间线按天汇总：跨天的那轮记在**开始那天**，不拆成两天。"""
    runs, records = _load(tmp_path)
    report = build_report(runs, records, now=NOW)
    math = report.courses[1]
    assert [
        (day.day.isoformat(), day.lessons_done, day.lessons_failed) for day in math.timeline
    ] == [
        ("2026-12-15", 3, 0),
        ("2026-12-16", 2, 1),
    ]
    assert math.timeline[0].seconds == pytest.approx(10800.0)
    assert math.timeline[1].seconds == pytest.approx(1800.0)
    # 暂停那轮（未结束）也进时间线，时长取记录的 duration_s
    linear = report.courses[0]
    assert [(day.day.isoformat(), day.seconds) for day in linear.timeline] == [
        ("2026-12-16", pytest.approx(300.0)),
    ]


def test_build_report_accepts_loader_results(tmp_path: Path) -> None:
    """build_report 既吃裸列表，也吃 load_* 的结果（UI 侧直接传更省事）。"""
    history = load_history(_write_history(tmp_path, _history_payload()))
    archive = load_quiz_archive(_write_archive(tmp_path, _archive_lines()))
    report = build_report(history, archive, now=NOW)
    assert report.totals.run_count == 3
    assert report.totals.quiz_total == 3


def test_build_report_merges_unnamed_course(tmp_path: Path) -> None:
    """课程名缺失（None）与空串合并成一门「未命名课程」，不当两门课。"""
    runs = [
        RunRecord(started_at=datetime(2026, 12, 16, 8, 0, tzinfo=UTC), completed=1),
        RunRecord(
            course_title="", started_at=datetime(2026, 12, 16, 9, 0, tzinfo=UTC), completed=2
        ),
    ]
    report = build_report(runs, [QuizRecord(course_title=None, question="题")], now=NOW)
    assert len(report.courses) == 1
    course = report.courses[0]
    assert course.course_title == "（未命名课程）"
    assert course.lessons_done == 3
    assert course.quiz_total == 1


def test_run_without_started_at_skips_timeline_but_counts(tmp_path: Path) -> None:
    """没有开始时间的 run：仍计入课时 / 时长，但不进时间线（没日期就不猜）。"""
    runs = [RunRecord(course_title="高等数学", planned=2, completed=2, duration_s=600.0)]
    report = build_report(runs, [], now=NOW)
    course = report.courses[0]
    assert course.lessons_done == 2
    assert course.total_seconds == pytest.approx(600.0)
    assert course.timeline == ()


def test_duration_falls_back_to_started_and_finished() -> None:
    """duration_s 缺失时用起止时间推算（起止都没有才是 0）。"""
    run = RunRecord(
        started_at=datetime(2026, 12, 16, 8, 0, tzinfo=UTC),
        finished_at=datetime(2026, 12, 16, 8, 20, tzinfo=UTC),
    )
    assert run.effective_duration_s == pytest.approx(1200.0)
    assert RunRecord().effective_duration_s == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# Markdown 渲染
# ---------------------------------------------------------------------------


def test_render_markdown_contains_key_lines(tmp_path: Path) -> None:
    """报告里该有的人话：标题、总览、每课小结、时间线、正确率分母。"""
    runs, records = _load(tmp_path)
    text = render_markdown(build_report(runs, records, now=NOW))
    assert text.startswith("# 学习报告\n")
    assert "生成时间：2026-12-16 12:00" in text
    assert "## 总览" in text
    assert "| 完成课时 | 5 |" in text
    assert "| 失败课时 | 1 |" in text
    assert "| 学习时长 | 3 小时 35 分 |" in text
    assert "## 高等数学" in text
    assert "## 线性代数" in text
    assert "50.0%（1/2 题可判定）" in text
    assert "**时间线**" in text
    assert "| 2026-12-15 | 3 | 0 | 3 小时 0 分 |" in text
    # 每课一句话小结（人话，表格之外再给一句）
    assert "共 2 轮运行，完成 5 节、失败 1 节" in text


def test_render_markdown_empty_report_has_clear_text() -> None:
    """空数据：给明确文案，不留一张空表。"""
    report = build_report([], [], now=NOW)
    assert report.courses == ()
    assert report.totals.run_count == 0
    assert report.totals.quiz_accuracy is None
    text = render_markdown(report)
    assert NO_DATA_NOTE in text
    assert "| 完成课时 |" not in text


def test_render_markdown_escapes_pipe_in_course_title() -> None:
    """课程名里有竖线不能把表格截断。"""
    report = build_report(
        [RunRecord(course_title="线性代数 | 重修班", completed=1)],
        [],
        now=NOW,
    )
    text = render_markdown(report)
    assert "线性代数 \\| 重修班" in text
    assert "\\|" in text
