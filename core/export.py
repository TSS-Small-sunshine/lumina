"""导出内核（T31）：学习报告 / 弹题记录 → CSV（Excel、Anki）与 Markdown。

三件事，一套口径：

* :func:`export_quiz_csv`：给人看的全量弹题表（Excel 直接双击打开不乱码）；
* :func:`export_anki_csv`：两列 Anki 卡片（正面题干+选项，背面答案+解析+来源）；
* :func:`export_report_markdown`：把 :func:`core.report.render_markdown` 的结果落盘。

为什么 CSV 要带 BOM：Excel 打开 UTF-8 无 BOM 的 CSV 会把中文显示成乱码（GBK 猜码），
而 ``utf-8-sig`` 是「带 BOM 的 UTF-8」，Excel / WPS / pandas 都认。Anki 导入同样按 BOM
处理编码，不会把 BOM 写进字段。

写入一律**原子**：先写同目录 ``<name>.tmp`` 再 :meth:`Path.replace` 替换，导出中途崩溃
不会留下半个文件覆盖掉上一份好数据。所有函数返回 :class:`ExportResult`（路径 + 数据行数），
调用方据此提示「已导出 N 行」。

CSV 公式注入防护：题干 / 选项 / 答案 / 解析 / 课程名都是平台页面来的外部文本，Excel / WPS
会对以 ``= + - @``（或 Tab / CR）开头的单元格求值。写 CSV 前所有数据单元格先由
:func:`_csv_safe_cell` 前置一个单引号（当成纯文本）；表头是常量，不受影响。

「是否答对」「正确答案落选项」的口径全部复用 :func:`core.report.judge_answer`，导出文件与
页面报告不会各算一套。
"""

from __future__ import annotations

import csv
import io
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Final

from core.report import (
    QuizArchiveStatus,
    QuizKind,
    QuizRecord,
    QuizVerdict,
    StudyReport,
    judge_answer,
    render_markdown,
)

__all__ = [
    "ANKI_CSV_HEADER",
    "DEFAULT_ANKI_MAX_CHARS",
    "QUIZ_CSV_HEADER",
    "ExportResult",
    "export_anki_csv",
    "export_quiz_csv",
    "export_report_markdown",
]

#: CSV 列顺序（契约，改顺序等于改用户已有的表格模板）。
QUIZ_CSV_HEADER: Final = (
    "时间",
    "课程",
    "课时",
    "题型",
    "题干",
    "选项",
    "我的答案",
    "正确答案",
    "是否答对",
    "备注",
)
#: Anki 两列（正面 / 背面）；有了表头 Anki 导入时才会把字段名读成「正面 / 背面」。
ANKI_CSV_HEADER: Final = ("正面", "背面")
#: 单个字段的长度上限（默认值；Anki 卡片太长反而看不清，超长一律截断）。
DEFAULT_ANKI_MAX_CHARS: Final = 5000

#: CSV 行终止符：与 :mod:`csv` 的 excel 方言保持一致（Excel / Anki / pandas 都认）。
_CRLF: Final = "\r\n"
#: 题型 → 中文（表头是中文，取值也该是中文，不然表格里一半英文一半中文）。
_KIND_LABELS: Final = {
    QuizKind.JUDGE: "判断题",
    QuizKind.SINGLE: "单选题",
    QuizKind.MULTIPLE: "多选题",
    QuizKind.UNKNOWN: "未知题型",
}
#: 判定 → 中文（``unknown`` 明说「无法判定」，不写「错」）。
_VERDICT_LABELS: Final = {
    QuizVerdict.CORRECT: "对",
    QuizVerdict.WRONG: "错",
    QuizVerdict.UNKNOWN: "无法判定",
}
#: 没提交出去的两种状态在备注列里要说清楚（否则用户只看到「无法判定」会以为程序坏了）。
_STATUS_NOTES: Final = {
    QuizArchiveStatus.FAILED: "作答失败（转人工）",
    QuizArchiveStatus.NEED_HUMAN: "已转人工",
}
#: Excel / WPS 会当作公式起始的首字符（危险单元格前加单引号中和）。
_FORMULA_LEAD_CHARS: Final = ("=", "+", "-", "@")
#: 以这些控制字符开头也可能被 Excel 当成公式 / 特殊记录（OWASP 建议的 Tab / CR，这里连 LF 一起挡）。
_FORMULA_LEAD_CONTROLS: Final = ("\t", "\r", "\n")


@dataclass(frozen=True, slots=True)
class ExportResult:
    """一次导出的结果：写到哪个文件、写了多少**数据行**（不含表头）。

    Attributes:
        path: 落盘路径（就是调用方传进来的那个，只做 ``Path`` 归一化、不 resolve）。
        rows: 数据行数；Markdown 是文本行数（含空行）。
    """

    path: Path
    rows: int


def _letter(index: int) -> str:
    """选项下标 → 字母（0→A、25→Z、26→AA；选项多到 26 个也读得懂）。"""
    if index < 0:
        return "?"
    letters = ""
    value = index
    while True:
        letters = chr(ord("A") + value % 26) + letters
        value = value // 26 - 1
        if value < 0:
            return letters


def _fmt_ts(value: datetime | None) -> str:
    """时刻 → ``2026-12-16 15:40:12``（按归档里写的时区显示，不做换算）。"""
    return value.strftime("%Y-%m-%d %H:%M:%S") if value is not None else ""


def _options_text(options: Sequence[str]) -> str:
    """选项列表 → ``A. 对 | B. 错``（带序号，导出的表里能直接对照答案字母）。"""
    return " | ".join(f"{_letter(index)}. {text}" for index, text in enumerate(options))


def _picked_text(record: QuizRecord) -> str:
    """我的答案 → ``A. 对``（下标越界时只剩字母，不猜文案）。"""
    options = record.options
    picked = sorted({index for index in record.chosen if index >= 0})
    parts = []
    for index in picked:
        text = options[index] if index < len(options) else ""
        label = f"{_letter(index)}. {text}" if text else f"{_letter(index)}."
        parts.append(label)
    return "、".join(parts)


def _status_note(record: QuizRecord) -> str:
    """备注列：平台反馈 + （没答出去时）状态说明。"""
    parts = []
    feedback = " ".join((record.feedback or "").split())
    if feedback:
        parts.append(feedback)
    note = _STATUS_NOTES.get(record.status)
    if note:
        parts.append(note)
    return "；".join(parts)


def _quiz_row(record: QuizRecord) -> list[str]:
    """一条弹题 → CSV 的十列（顺序必须与 :data:`QUIZ_CSV_HEADER` 一致）。"""
    return [
        _fmt_ts(record.ts),
        record.course_title or "",
        record.lesson_title or "",
        _KIND_LABELS[record.kind],
        record.question or "",
        _options_text(record.options),
        _picked_text(record),
        (record.correct_answer or "").strip(),
        _VERDICT_LABELS[judge_answer(record)],
        _status_note(record),
    ]


def _truncate(text: str, max_chars: int) -> str:
    """截断到 ``max_chars`` 个字符（留一个省略号，长度仍是 ``max_chars``）。"""
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 1] + "…"


def _anki_front(record: QuizRecord) -> str:
    """正面：题干 + 逐行选项（Anki 字段里的换行原样保留）。"""
    lines = [(record.question or "").strip() or "（无题干）"]
    lines.extend(f"{_letter(index)}. {text}" for index, text in enumerate(record.options))
    return "\n".join(lines)


def _anki_back(record: QuizRecord) -> str:
    """背面：正确答案 + 平台解析 + 来源（课程 / 课时 / 时间）。"""
    answer = (record.correct_answer or "").strip()
    lines = [f"正确答案：{answer}" if answer else "正确答案：平台没给（需人工核对）"]
    feedback = " ".join((record.feedback or "").split())
    if feedback:
        lines.append(f"解析：{feedback}")
    source_parts = [part for part in (record.course_title, record.lesson_title) if part]
    source = " · ".join(source_parts) if source_parts else "拾光 Lumina 弹题归档"
    stamp = _fmt_ts(record.ts)
    lines.append(f"来源：{source}" + (f"（{stamp}）" if stamp else ""))
    return "\n".join(lines)


def _dedupe_key(record: QuizRecord) -> tuple[str, tuple[str, ...]]:
    """去重键：题干 + 选项（压空白后比较；同一题在不同课时重复弹只留第一条）。"""
    question = " ".join((record.question or "").split())
    options = tuple(" ".join(text.split()) for text in record.options)
    return (question, options)


def _write_text_atomic(path: Path, text: str, *, encoding: str) -> None:
    """原子写文本：先写同目录 ``<name>.tmp`` 再 replace；``newline=""`` 保留原始换行。

    ``newline=""`` 是关键：CSV 用 ``\r\n`` 行尾，Windows 上默认的换行转换会把它写成
    ``\r\r\n``（多一个空行，Excel 打开满屏空记录）。失败时清掉临时文件再抛 ``OSError``。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp")
    try:
        with tmp_path.open("w", encoding=encoding, newline="") as handle:
            handle.write(text)
        tmp_path.replace(path)
    except OSError:
        tmp_path.unlink(missing_ok=True)
        raise


def _csv_safe_cell(text: str) -> str:
    """中和 CSV 公式注入：危险开头的单元格前加一个单引号，让 Excel 当纯文本。

    题干 / 选项 / 答案 / 解析 / 课程名都来自平台页面（外部可控）。Excel / WPS 对带引号的
    单元格同样会求值以 ``= + - @`` 开头的公式；以 Tab / CR（这里也含 LF）开头也可能被解析。
    前导空格会被 Excel 忽略，所以先剥掉空白再看首字符。正常中文、数字、``A.`` 开头的选项原样保留。
    """
    if not text:
        return text
    if text[0] in _FORMULA_LEAD_CONTROLS:
        return "'" + text
    head = text.lstrip(" \t\r\n\ufeff")
    if head and head[0] in _FORMULA_LEAD_CHARS:
        return "'" + text
    return text


def _csv_text(header: Sequence[str] | None, rows: Iterable[Sequence[str]]) -> str:
    """把表头 + 数据行拼成 CSV 文本（引号 / 逗号 / 换行转义交给 :mod:`csv`）。

    所有**数据单元格**先过 :func:`_csv_safe_cell` 中和公式注入（公式只可能出现在数据里）；
    表头是常量，不处理。
    ``header=None`` 表示不写表头（Anki 也可以纯两列直接导入）。
    """
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator=_CRLF)
    if header is not None:
        writer.writerow(header)
    writer.writerows([_csv_safe_cell(cell) for cell in row] for row in rows)
    return buffer.getvalue()


def export_quiz_csv(quizzes: Iterable[QuizRecord], path: Path | str) -> ExportResult:
    """导出全量弹题表（UTF-8 BOM，Excel / WPS 双击即中文正常）。

    Args:
        quizzes: 归档里的弹题记录（顺序即输出顺序，**不去重**：这是全量流水）。
        path: 目标文件（父目录不存在会自动创建）。

    Returns:
        :class:`ExportResult`（``rows`` = 数据行数，不含表头）。
    """
    records = list(quizzes)
    text = _csv_text(QUIZ_CSV_HEADER, [_quiz_row(record) for record in records])
    target = Path(path)
    _write_text_atomic(target, text, encoding="utf-8-sig")
    return ExportResult(path=target, rows=len(records))


def export_anki_csv(
    quizzes: Iterable[QuizRecord],
    path: Path | str,
    *,
    max_chars: int = DEFAULT_ANKI_MAX_CHARS,
    header: bool = True,
) -> ExportResult:
    """导出 Anki 可导入的两列卡片（正面题干+选项，背面答案+解析+来源）。

    去重与截断：同一题（题干 + 选项归一化后相同）只导出**第一条**；没有题干的记录直接
    跳过（空卡片进 Anki 只是垃圾）。两列都按 ``max_chars`` 截断，超长补省略号。

    Args:
        quizzes: 弹题记录（顺序即输出顺序，先出现的留下）。
        path: 目标文件（父目录不存在会自动创建）。
        max_chars: 单字段长度上限；``<= 0`` 视为非法参数（抛 ``ValueError``）。
        header: 是否写 ``正面,背面`` 表头（Anki 靠它把字段命名对）。

    Returns:
        :class:`ExportResult`（``rows`` = 实际导出的卡片数，不含表头）。
    """
    if max_chars <= 0:
        raise ValueError(f"max_chars 必须为正数：{max_chars}")
    seen: set[tuple[str, tuple[str, ...]]] = set()
    rows: list[tuple[str, str]] = []
    for record in quizzes:
        if not (record.question or "").strip():
            continue
        key = _dedupe_key(record)
        if key in seen:
            continue
        seen.add(key)
        # 先中和公式注入再截断：前导单引号要留在单元格最前面，且截断后长度仍不超 max_chars。
        front = _truncate(_csv_safe_cell(_anki_front(record)), max_chars)
        back = _truncate(_csv_safe_cell(_anki_back(record)), max_chars)
        rows.append((front, back))
    text = _csv_text(ANKI_CSV_HEADER if header else None, rows)
    target = Path(path)
    _write_text_atomic(target, text, encoding="utf-8-sig")
    return ExportResult(path=target, rows=len(rows))


def export_report_markdown(report: StudyReport, path: Path | str) -> ExportResult:
    """把学习报告导出成 Markdown（内容与页面渲染完全一致）。

    Returns:
        :class:`ExportResult`（``rows`` = 文本行数，便于提示「已导出 N 行」）。
    """
    text = render_markdown(report)
    target = Path(path)
    _write_text_atomic(target, text, encoding="utf-8")
    return ExportResult(path=target, rows=len(text.splitlines()))
