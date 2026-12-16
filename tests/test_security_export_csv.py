"""F1 安全回归（S-02）：CSV 公式注入中和。

题干 / 选项 / 答案 / 反馈 / 课程名来自平台页面，是外部可控文本。导出的 CSV 面向 Excel / WPS
双击打开；以 = + - @ 或 Tab / CR 开头的单元格即使被 csv 模块加了引号也会被求值。
这里从最终文件读回，确认：
* 所有数据列中的危险单元格都被前置单引号；
* =cmd|...、+1、-1、@x、前导空格 / Tab / CR / LF 都覆盖；
* 正常中文、数字、A. 开头的选项文本不被改动；表头不变。
"""

from __future__ import annotations

import csv
from datetime import UTC, datetime
from pathlib import Path

import pytest

from core.export import (
    ANKI_CSV_HEADER,
    QUIZ_CSV_HEADER,
    export_anki_csv,
    export_quiz_csv,
)
from core.report import QuizArchiveStatus, QuizKind, QuizRecord

TS = datetime(2026, 12, 16, 9, 30, 15, tzinfo=UTC)


def _read_csv(path: Path) -> list[list[str]]:
    """按 Excel 的方式读回：utf-8-sig 去 BOM，newline="" 保留字段内换行。"""
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.reader(handle))


def _record(**overrides: object) -> QuizRecord:
    """一条默认正常的弹题，按需覆盖字段。"""
    base: dict[str, object] = {
        "ts": TS,
        "course_title": "高等数学",
        "lesson_title": "1.1 极限",
        "kind": QuizKind.SINGLE,
        "question": "普通题干",
        "options": ("甲", "乙"),
        "chosen": (0,),
        "correct_answer": "A",
        "feedback": "",
        "status": QuizArchiveStatus.ANSWERED,
    }
    base.update(overrides)
    return QuizRecord(**base)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "payload",
    [
        "=cmd|'/C calc'!A0",
        "+1",
        "-1",
        "@x",
        "=1+1",
        "=HYPERLINK(\"http://evil.example\",\"x\")",
        "\t=1+1",
        "\r=1+1",
        "\n=1+1",
        "   =1+1",
        "\tplain",
        "\rplain",
    ],
)
def test_quiz_csv_escapes_dangerous_leading_chars(tmp_path: Path, payload: str) -> None:
    """= + - @、Tab / CR / LF 开头，以及前导空格后接公式的题干都加前导单引号。"""
    path = tmp_path / "quiz.csv"
    export_quiz_csv([_record(question=payload)], path)
    rows = _read_csv(path)
    assert rows[0] == list(QUIZ_CSV_HEADER)
    assert len(rows) == 2
    assert len(rows[1]) == len(QUIZ_CSV_HEADER)
    assert rows[1][4] == "'" + payload


def test_quiz_csv_covers_all_platform_text_columns(tmp_path: Path) -> None:
    """课程 / 课时 / 题干 / 正确答案 / 备注（平台反馈）都来自平台，全部中和。"""
    record = _record(
        course_title='=HYPERLINK("http://evil.example","x")',
        lesson_title="+1",
        question="=cmd|'/C calc'!A0",
        options=("-1+1", "@SUM(1,1)"),
        chosen=(0, 1),
        correct_answer="-1",
        feedback='=WEBSERVICE("http://evil.example")',
        status=QuizArchiveStatus.ANSWERED,
    )
    path = tmp_path / "quiz.csv"
    export_quiz_csv([record], path)
    row = _read_csv(path)[1]
    assert row[1] == "'" + '=HYPERLINK("http://evil.example","x")'
    assert row[2] == "'+1"
    assert row[4] == "'=cmd|'/C calc'!A0"
    assert row[7] == "'-1"
    assert row[9] == "'" + '=WEBSERVICE("http://evil.example")'
    # 选项 / 我的答案两列固定以 "A. " / "B. " 开头，Excel 不会把它当公式；正文原样保留。
    assert row[5] == "A. -1+1 | B. @SUM(1,1)"
    assert "A. -1+1" in row[6]
    # 整张表没有任何原始单元格以公式字符或控制字符开头。
    for cell in row:
        stripped = cell.lstrip(" \t\r\n")
        assert not stripped.startswith(("=", "+", "-", "@", "\t", "\r", "\n"))
        assert cell == "" or not cell.startswith(("\t", "\r", "\n"))


@pytest.mark.parametrize(
    "payload",
    [
        "数列极限唯一吗？",
        "1+1=2",
        "A. 对 | B. 错",
        "正常中文，带标点。",
        "（无题干）",
        "hello world",
    ],
)
def test_quiz_csv_keeps_normal_text_unchanged(tmp_path: Path, payload: str) -> None:
    """正常中文 / 数字 / 选项标签原样保留，不乱加单引号。"""
    path = tmp_path / "quiz.csv"
    export_quiz_csv([_record(question=payload, options=("对", "错"))], path)
    assert _read_csv(path)[1][4] == payload


def test_anki_csv_front_is_neutralized(tmp_path: Path) -> None:
    """Anki 正面以题干开头，题干是公式时必须前置单引号；选项 / 背面文本保持可读。"""
    record = _record(
        question="=cmd|'/C calc'!A0",
        options=("=1+1", "-2"),
        correct_answer="+1",
        feedback="=WEBSERVICE(\"http://evil.example\")",
    )
    path = tmp_path / "anki.csv"
    result = export_anki_csv([record], path)
    assert result.rows == 1
    rows = _read_csv(path)
    assert rows[0] == list(ANKI_CSV_HEADER)
    front, back = rows[1]
    assert front == "'=cmd|'/C calc'!A0\nA. =1+1\nB. -2"
    assert back.startswith("正确答案：+1")
    assert "解析：=WEBSERVICE" in back


def test_anki_csv_leading_whitespace_question_is_neutralized_after_strip(tmp_path: Path) -> None:
    """题干首尾空白被 strip 后以 = 开头，仍会被中和。"""
    path = tmp_path / "anki.csv"
    export_anki_csv([_record(question="  =1+1  ", options=("甲",))], path)
    front = _read_csv(path)[1][0]
    assert front == "'=1+1\nA. 甲"


def test_anki_csv_truncation_keeps_leading_quote_within_limit(tmp_path: Path) -> None:
    """先中和再截断：单引号留在最前，字段长度仍不超过 max_chars。"""
    path = tmp_path / "anki.csv"
    export_anki_csv([_record(question="=" + "长" * 100, options=("甲",))], path, max_chars=20)
    front = _read_csv(path)[1][0]
    assert front.startswith("'=")
    assert front.endswith("…")
    assert len(front) == 20


def test_anki_csv_keeps_normal_question_unchanged(tmp_path: Path) -> None:
    path = tmp_path / "anki.csv"
    export_anki_csv([_record(question="数列极限唯一吗？", options=("甲",))], path)
    assert _read_csv(path)[1][0] == "数列极限唯一吗？\nA. 甲"


def test_headers_are_never_prefixed(tmp_path: Path) -> None:
    """表头是常量契约，不受公式中和影响。"""
    quiz_path = tmp_path / "quiz.csv"
    anki_path = tmp_path / "anki.csv"
    export_quiz_csv([_record()], quiz_path)
    export_anki_csv([_record()], anki_path)
    assert _read_csv(quiz_path)[0] == list(QUIZ_CSV_HEADER)
    assert _read_csv(anki_path)[0] == list(ANKI_CSV_HEADER)
