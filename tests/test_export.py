"""导出内核单测（T31）：CSV 的 BOM / 列数 / 转义、Anki 去重与截断、Markdown 落盘、原子写。

口径对齐 :mod:`core.report`：用同一批模型构造文件，断言「导出的内容 = 报告里的结论」，
所以这里不做重复的聚合断言，只盯文件本身（字节、行数、列数、转义、临时文件残留）。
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
    export_report_markdown,
)
from core.report import (
    QuizArchiveStatus,
    QuizKind,
    QuizRecord,
    RunRecord,
    build_report,
    render_markdown,
)

TS = datetime(2026, 12, 16, 9, 30, 15, tzinfo=UTC)
NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)


def _records() -> list[QuizRecord]:
    """四条弹题：答对 / 答错（题干带逗号引号换行）/ 无法判定 / 与第一条重复。"""
    return [
        QuizRecord(
            ts=TS,
            course_title="高等数学",
            lesson_title="1.1 极限",
            kind=QuizKind.JUDGE,
            question="数列极限唯一吗？",
            options=("对", "错"),
            chosen=(0,),
            correct_answer="对",
            status=QuizArchiveStatus.ANSWERED,
        ),
        QuizRecord(
            ts=TS,
            course_title="高等数学",
            lesson_title="1.2 连续",
            kind=QuizKind.SINGLE,
            question='题目里有逗号, 引号" 和换行\n第二行',
            options=("甲", "乙", "丙"),
            chosen=(0,),
            correct_answer="C",
            feedback="回答错误 正确答案: C",
            status=QuizArchiveStatus.ANSWERED_WITH_CLOSE,
        ),
        QuizRecord(
            ts=TS,
            course_title="线性代数",
            lesson_title="2.1 行列式",
            kind=QuizKind.SINGLE,
            question="二阶行列式等于？",
            options=("ad-bc", "ab-cd"),
            chosen=(1,),
            correct_answer="A",
            status=QuizArchiveStatus.NEED_HUMAN,
        ),
        # 与第一条完全同题（题干 + 选项相同）：CSV 全量导出，Anki 要去重
        QuizRecord(
            ts=TS,
            course_title="高等数学",
            lesson_title="1.9 复习",
            kind=QuizKind.JUDGE,
            question=" 数列极限唯一吗？ ",
            options=("对", "错"),
            chosen=(1,),
            correct_answer="对",
            status=QuizArchiveStatus.ANSWERED,
        ),
    ]


def _read_csv(path: Path) -> list[list[str]]:
    """按「Excel 的方式」读回来：utf-8-sig 去 BOM，newline="" 保留字段内换行。"""
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.reader(handle))


# ---------------------------------------------------------------------------
# 弹题 CSV
# ---------------------------------------------------------------------------


def test_export_quiz_csv_writes_bom_header_and_rows(tmp_path: Path) -> None:
    """BOM 存在、表头是契约十列、行数与数据一致、没有临时文件残留。"""
    path = tmp_path / "quiz.csv"
    result = export_quiz_csv(_records(), path)
    assert result.path == path
    assert result.rows == 4
    assert path.read_bytes().startswith(b"\xef\xbb\xbf"), "Excel 需要 UTF-8 BOM 才不乱码"
    rows = _read_csv(path)
    assert rows[0] == list(QUIZ_CSV_HEADER)
    assert len(rows) == 5  # 表头 + 4 行
    assert all(len(row) == len(QUIZ_CSV_HEADER) for row in rows)
    assert not list(tmp_path.glob("*.tmp"))
    # CRLF 行尾是 excel 方言；重复转换会变成 \r\r\n（Excel 里满屏空行）
    raw = path.read_bytes()
    assert b"\r\n" in raw
    assert b"\r\r\n" not in raw


def test_export_quiz_csv_keeps_chinese_and_escapes_specials(tmp_path: Path) -> None:
    """中文原样保留；逗号 / 引号 / 换行的题干读回来一字不差。"""
    path = tmp_path / "quiz.csv"
    export_quiz_csv(_records(), path)
    rows = _read_csv(path)
    assert rows[1][1] == "高等数学"
    assert rows[1][3] == "判断题"
    assert rows[1][5] == "A. 对 | B. 错"
    assert rows[1][6] == "A. 对"
    assert rows[2][4] == '题目里有逗号, 引号" 和换行\n第二行'
    # 未答上的题备注列要说清楚（否则用户以为程序坏了）
    assert rows[3][8] == "无法判定"
    assert "已转人工" in rows[3][9]
    # 答对 / 答错两态也各占一条
    assert rows[1][8] == "对"
    assert rows[2][8] == "错"
    assert "回答错误 正确答案: C" in rows[2][9]


def test_export_quiz_csv_empty_and_nested_dir(tmp_path: Path) -> None:
    """空数据只写表头（rows=0）；父目录不存在会自动创建。"""
    path = tmp_path / "导出" / "深一层" / "quiz.csv"
    result = export_quiz_csv([], path)
    assert result.rows == 0
    rows = _read_csv(path)
    assert rows == [list(QUIZ_CSV_HEADER)]


# ---------------------------------------------------------------------------
# Anki CSV
# ---------------------------------------------------------------------------


def test_export_anki_csv_dedupes_and_has_two_columns(tmp_path: Path) -> None:
    """同一题只导一条（4 条里 2 条同题 → 3 张卡）；正面题干+选项，背面答案+解析+来源。"""
    path = tmp_path / "anki.csv"
    result = export_anki_csv(_records(), path)
    assert result.rows == 3
    assert path.read_bytes().startswith(b"\xef\xbb\xbf")
    rows = _read_csv(path)
    assert rows[0] == list(ANKI_CSV_HEADER)
    assert len(rows) == 4  # 表头 + 3 张卡
    assert all(len(row) == 2 for row in rows)
    front, back = rows[1]
    assert front.startswith("数列极限唯一吗？")
    assert "A. 对" in front and "B. 错" in front
    assert "正确答案：对" in back
    assert "来源：高等数学 · 1.1 极限" in back
    # 去重保留第一条（课时 1.1），不是后面那条 1.9
    assert "1.9 复习" not in back
    # 答错那条带平台解析
    assert "解析：回答错误 正确答案: C" in rows[2][1]


def test_export_anki_csv_truncates_long_fields(tmp_path: Path) -> None:
    """超长字段按 max_chars 截断（补省略号，长度不超上限）。"""
    record = QuizRecord(
        question="长" * 6000,
        options=("甲", "乙"),
        chosen=(0,),
        correct_answer="A",
        feedback="解析" * 1000,
        status=QuizArchiveStatus.ANSWERED,
    )
    path = tmp_path / "anki.csv"
    result = export_anki_csv([record], path, max_chars=200)
    assert result.rows == 1
    rows = _read_csv(path)
    front, back = rows[1]
    assert len(front) == 200
    assert front.endswith("…")
    assert len(back) == 200
    assert back.endswith("…")


def test_export_anki_csv_skips_empty_question_and_can_drop_header(tmp_path: Path) -> None:
    """没有题干的记录不进 Anki；``header=False`` 只写两列数据。"""
    blank = QuizRecord(question="   ", options=("甲",))
    ok = QuizRecord(question="有题干", options=("甲",), correct_answer="A")
    path = tmp_path / "anki.csv"
    result = export_anki_csv([blank, ok], path, header=False)
    assert result.rows == 1
    rows = _read_csv(path)
    assert rows == [["有题干\nA. 甲", "正确答案：A\n来源：拾光 Lumina 弹题归档"]]


def test_export_anki_csv_rejects_bad_max_chars(tmp_path: Path) -> None:
    """``max_chars <= 0`` 是调用方写错了，直接抛 ValueError（不静默写出空卡片）。"""
    with pytest.raises(ValueError, match="max_chars"):
        export_anki_csv(_records(), tmp_path / "anki.csv", max_chars=0)


# ---------------------------------------------------------------------------
# 报告 Markdown
# ---------------------------------------------------------------------------


def test_export_report_markdown_matches_render(tmp_path: Path) -> None:
    """落盘内容与页面渲染完全一致，rows = 文本行数。"""
    report = build_report(
        [
            RunRecord(
                course_title="高等数学",
                started_at=datetime(2026, 12, 16, 8, 0, tzinfo=UTC),
                finished_at=datetime(2026, 12, 16, 8, 30, tzinfo=UTC),
                planned=3,
                completed=2,
                failed=1,
                duration_s=1800.0,
            )
        ],
        _records(),
        now=NOW,
    )
    path = tmp_path / "report.md"
    result = export_report_markdown(report, path)
    text = render_markdown(report)
    assert result.path == path
    assert result.rows == len(text.splitlines())
    assert path.read_text(encoding="utf-8") == text
    assert path.read_bytes()[:3] != b"\xef\xbb\xbf"  # Markdown 不要 BOM
    assert "## 高等数学" in text
    assert not list(tmp_path.glob("*.tmp"))


def test_export_overwrites_existing_file_atomically(tmp_path: Path) -> None:
    """重复导出覆盖旧文件（replace 是原子的：旧内容不会留下半截）。"""
    path = tmp_path / "quiz.csv"
    path.write_text("旧内容", encoding="utf-8")
    export_quiz_csv(_records(), path)
    rows = _read_csv(path)
    assert rows[0] == list(QUIZ_CSV_HEADER)
    assert len(rows) == 5
    assert "旧内容" not in path.read_text(encoding="utf-8-sig")
