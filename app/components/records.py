"""记录与报告面板（T32）：运行页「弹题归档」「学习报告」两个 tab 的内容。

数据全部来自内核，面板只负责「读 → 画 → 选路径」：

* 归档：:func:`core.report.load_quiz_archive` 读 ``userdata/quiz-archive.jsonl``，
  对错用 :func:`core.report.judge_answer`（**与导出文件同一口径**，不自己再算一套）；
* 导出：:func:`core.export.export_quiz_csv` / :func:`core.export.export_anki_csv`；
* 报告：:func:`core.report.build_report` + :func:`core.report.render_markdown`，
  导出走 :func:`core.export.export_report_markdown`（页面显示的与落盘的必然一致）。

路径约定：给了 ``config_path`` 就落在**同一目录**（测试注入临时配置 → 归档也进临时目录），
否则落到仓库 ``userdata/``。这里刻意不 import :mod:`app.pages.base`（会与 pages 包形成
循环导入），版式助手在本模块内自带一份最小实现。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from core.export import (
    ExportResult,
    export_anki_csv,
    export_quiz_csv,
    export_report_markdown,
)
from core.report import (
    NO_DATA_NOTE,
    QuizKind,
    QuizRecord,
    QuizVerdict,
    build_report,
    judge_answer,
    load_history,
    load_quiz_archive,
    render_markdown,
)

__all__ = [
    "QUIZ_COLUMNS",
    "QUIZ_KIND_LABELS",
    "VERDICT_LABELS",
    "ArchiveStats",
    "QuizArchivePanel",
    "RecordPanel",
    "ReportPanel",
    "mono_font",
    "resolve_data_path",
    "summarize",
]

LOGGER = logging.getLogger(__name__)

#: 仓库根（``app/components/records.py`` 往上两级）。
REPO_ROOT: Final = Path(__file__).resolve().parents[2]
#: 运行期数据目录（没给 ``config_path`` 时的落点）。
USERDATA_DIR: Final = REPO_ROOT / "userdata"

#: 题型 → 中文（与导出 CSV 的表头用词一致，不另立一套叫法）。
QUIZ_KIND_LABELS: Final[dict[QuizKind, str]] = {
    QuizKind.JUDGE: "判断题",
    QuizKind.SINGLE: "单选题",
    QuizKind.MULTIPLE: "多选题",
    QuizKind.UNKNOWN: "未知题型",
}
#: 判定 → 中文（``unknown`` 写「无法判定」，不写「错」）。
VERDICT_LABELS: Final[dict[QuizVerdict, str]] = {
    QuizVerdict.CORRECT: "对",
    QuizVerdict.WRONG: "错",
    QuizVerdict.UNKNOWN: "无法判定",
}

#: 归档表格列：(表头, 固定宽度, 是否吃剩余宽度)。0 表示该列靠 squeeze 收窄。
QUIZ_COLUMNS: Final[tuple[tuple[str, int, bool], ...]] = (
    ("时间", 84, False),
    ("课程", 88, False),
    ("课时", 88, False),
    ("题型", 48, False),
    ("题干", 0, True),
    ("我的答案", 56, False),
    ("正确答案", 56, False),
    ("对错", 48, False),
)


def resolve_data_path(name: str, config_path: Path | str | None = None) -> Path:
    """数据文件路径：跟着配置文件走，没给配置就落到 ``userdata/``。

    Args:
        name: 文件名（``quiz-archive.jsonl`` / ``history.json``）。
        config_path: 配置文件路径（测试注入临时文件时，归档也进临时目录）。

    Returns:
        数据文件路径（不保证存在）。
    """
    base = Path(config_path).parent if config_path is not None else USERDATA_DIR
    return base / name


def _label(text: str, object_name: str | None = None, *, wrap: bool = False) -> QLabel:
    """建一个标签（``object_name`` 填主题 QSS 的选择器名）。"""
    label = QLabel(text)
    if object_name:
        label.setObjectName(object_name)
    label.setWordWrap(wrap)
    return label


def _card() -> tuple[QFrame, QVBoxLayout]:
    """建一张 ``#Card`` 卡片与它的纵向布局。"""
    card = QFrame()
    card.setObjectName("Card")
    layout = QVBoxLayout(card)
    layout.setContentsMargins(20, 14, 20, 16)
    layout.setSpacing(6)
    return card, layout


def _divider() -> QFrame:
    """1px 分隔线（``#Divider``）。"""
    line = QFrame()
    line.setObjectName("Divider")
    line.setFixedHeight(1)
    return line


def _button(text: str, object_name: str) -> QPushButton:
    """按主题契约建按钮（``#PrimaryButton`` / ``#SecondaryButton``）。"""
    button = QPushButton(text)
    button.setObjectName(object_name)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    return button


def mono_font(pixel_size: int = 11) -> QFont:
    """等宽字体（报告与表格里的时间 / 数字都靠它对齐）。"""
    font = QFont("Consolas")
    font.setPixelSize(pixel_size)
    return font


def _clip(text: str, limit: int) -> str:
    """超长文本截断加省略号（表格一行放不下时唯一的处理方式）。"""
    value = (text or "").strip().replace("\n", " ")
    if limit <= 0 or len(value) <= limit:
        return value
    return value[: limit - 1] + "…"


def _letter(index: int) -> str:
    """选项下标 → 字母（0→A，25→Z；越界给 ``?``）。"""
    if index < 0:
        return "?"
    letters = ""
    value = index
    while True:
        letters = chr(ord("A") + value % 26) + letters
        value = value // 26 - 1
        if value < 0:
            return letters


def _picked_text(record: QuizRecord) -> str:
    """「我的答案」列：选项下标 → 字母（多选逗号分隔；没作答显示 ``—``）。"""
    if not record.chosen:
        return "—"
    letters = [_letter(index) for index in record.chosen if 0 <= index < len(record.options)]
    return ", ".join(letters) if letters else "—"


def _timestamp_text(record: QuizRecord) -> str:
    """归档时刻 → 本地 ``MM-DD HH:MM``（没有时刻显示 ``—``）。"""
    if record.ts is None:
        return "—"
    try:
        return record.ts.astimezone().strftime("%m-%d %H:%M")
    except (OSError, ValueError):  # 极端时区问题也不该让表格空一行
        return "—"


@dataclass(frozen=True, slots=True)
class ArchiveStats:
    """弹题归档的汇总（总数 / 可判定 / 答对），正确率口径与内核一致。

    Attributes:
        total: 归档条数。
        graded: 可判定的条数（正确答案与我的答案都能落到选项上）。
        correct: 判定为对的条数。
    """

    total: int = 0
    graded: int = 0
    correct: int = 0

    @property
    def accuracy(self) -> float | None:
        """正确率（0~1）；没有可判定的题时为 ``None``（不拿 0 冒充）。"""
        if self.graded <= 0:
            return None
        return self.correct / self.graded

    def text(self) -> str:
        """顶部统计文案：「共 N 题 · 可判定 M · 正确率 X%」。"""
        if self.total <= 0:
            return "共 0 题 · 可判定 0 · 正确率 —"
        accuracy = self.accuracy
        percent = "—" if accuracy is None else f"{accuracy * 100:.0f}%"
        return f"共 {self.total} 题 · 可判定 {self.graded} · 正确率 {percent}"


def summarize(records: tuple[QuizRecord, ...]) -> ArchiveStats:
    """统计归档：总数 / 可判定 / 答对（判定一律走 :func:`core.report.judge_answer`）。"""
    graded = 0
    correct = 0
    for record in records:
        verdict = judge_answer(record)
        if verdict is QuizVerdict.UNKNOWN:
            continue
        graded += 1
        if verdict is QuizVerdict.CORRECT:
            correct += 1
    return ArchiveStats(total=len(records), graded=graded, correct=correct)


class QuizArchivePanel(QWidget):
    """弹题归档 tab：顶部统计 + 表格 + 「导出 CSV / 导出 Anki」。

    表格一行一条归档，列顺序与导出 CSV 对齐（时间 / 课程 / 课时 / 题型 / 题干 /
    我的答案 / 正确答案 / 对错）；对错用 ``judge_answer`` 判，无法判定显示「无法判定」，
    既不算对也不算错（与报告的分子分母同一口径）。
    """

    #: 导出完成（载荷是 :class:`core.export.ExportResult`，运行页拿它写一行日志）
    exported = Signal(object)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        config_path: Path | str | None = None,
        archive_path: Path | str | None = None,
    ) -> None:
        """``archive_path`` 省略时跟着 ``config_path`` 走（测试注入临时目录）。"""
        super().__init__(parent)
        self._archive_path = (
            Path(archive_path)
            if archive_path is not None
            else resolve_data_path("quiz-archive.jsonl", config_path)
        )
        #: 当前读到的归档（导出直接用这份，避免再一次读盘读到半截文件）
        self.records: tuple[QuizRecord, ...] = ()
        #: 表格行控件（测试断言行数用）
        self.rows: list[QWidget] = []
        #: 顶部统计（总数 / 可判定 / 正确率）
        self.stats = ArchiveStats()
        #: 读盘时的告警（坏行跳过后内核会给出说明）
        self.warnings: tuple[str, ...] = ()

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(10)
        self.card, layout = _card()

        head = QHBoxLayout()
        head.setSpacing(12)
        head.addWidget(_label("弹题归档", "CardTitle"), 1)
        self.stats_label = _label(self.stats.text(), "Muted")
        self.stats_label.setFont(mono_font(11))
        head.addWidget(
            self.stats_label, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        layout.addLayout(head)
        layout.addWidget(
            _label(
                "来自 userdata/quiz-archive.jsonl：每答完一道课中弹题就追加一行，坏行自动跳过",
                "CardSubtitle",
                wrap=True,
            )
        )
        layout.addWidget(_divider())
        layout.addWidget(self._header_row())
        layout.addWidget(_divider())

        self.rows_box = QVBoxLayout()
        self.rows_box.setContentsMargins(0, 2, 0, 2)
        self.rows_box.setSpacing(6)
        layout.addLayout(self.rows_box)
        self.empty_label = _label(
            "还没有弹题记录：跑一轮课程后，这里会出现课中弹题、我的答案与是否正确。",
            "Muted",
            wrap=True,
        )
        layout.addWidget(self.empty_label)

        footer = QHBoxLayout()
        footer.setSpacing(9)
        self.export_csv_button = _button("导出 CSV", "SecondaryButton")
        self.export_anki_button = _button("导出 Anki", "SecondaryButton")
        self.export_csv_button.clicked.connect(lambda: self.export_csv())
        self.export_anki_button.clicked.connect(lambda: self.export_anki())
        self.status_label = _label("", "Muted", wrap=True)
        footer.addWidget(self.export_csv_button, 0)
        footer.addWidget(self.export_anki_button, 0)
        footer.addWidget(self.status_label, 1)
        layout.addLayout(footer)

        outer.addWidget(self.card)
        self.reload()

    @property
    def archive_path(self) -> Path:
        """归档文件路径（测试 / 诊断用）。"""
        return self._archive_path

    @staticmethod
    def _header_row() -> QWidget:
        """表头（列宽与数据行一致，窄窗口也不会被撑出横向滚动条）。"""
        header = QWidget()
        layout = QHBoxLayout(header)
        layout.setContentsMargins(0, 2, 0, 2)
        layout.setSpacing(12)
        for title, width, stretch in QUIZ_COLUMNS:
            label = _label(title, "TableHeader")
            if stretch:
                layout.addWidget(label, 1)
            else:
                label.setFixedWidth(width)
                layout.addWidget(label, 0)
        return header

    def _row(self, record: QuizRecord) -> QWidget:
        """一条归档 → 一行表格。"""
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        verdict = judge_answer(record)
        values = (
            _timestamp_text(record),
            _clip(record.course_title or "（未命名课程）", 8),
            _clip(record.lesson_title or "—", 8),
            QUIZ_KIND_LABELS.get(record.kind, "未知题型"),
            _clip(record.question or "（无题干）", 26),
            _picked_text(record),
            _clip(record.correct_answer or "—", 8),
            VERDICT_LABELS.get(verdict, "无法判定"),
        )
        for (title, width, stretch), text in zip(QUIZ_COLUMNS, values, strict=True):
            object_name = "CardTitle" if title == "题干" else "Muted"
            label = _label(text, object_name)
            if title == "时间":
                label.setFont(mono_font(11))
            if stretch:
                layout.addWidget(label, 1)
            else:
                label.setFixedWidth(width)
                layout.addWidget(label, 0)
        return row

    def _clear_rows(self) -> None:
        """清空表格行（重读前先拆，避免重复追加）。"""
        for row in self.rows:
            self.rows_box.removeWidget(row)
            row.setParent(None)
            row.deleteLater()
        self.rows.clear()

    def reload(self) -> ArchiveStats:
        """重新读归档并重建表格（打开 tab / 跑完一轮 / 手动刷新都走这里）。"""
        loaded = load_quiz_archive(self._archive_path)
        self.records = loaded.records
        self.warnings = loaded.warnings
        self.stats = summarize(self.records)
        self.stats_label.setText(self.stats.text())
        self._clear_rows()
        for record in self.records:
            row = self._row(record)
            self.rows_box.addWidget(row)
            self.rows.append(row)
        self.empty_label.setVisible(not self.records)
        has_records = bool(self.records)
        self.export_csv_button.setEnabled(has_records)
        self.export_anki_button.setEnabled(has_records)
        if not has_records:
            self.status_label.setText("先跑一轮课程，归档为空时导不出文件")
        elif loaded.skipped:
            self.status_label.setText(f"共 {len(self.records)} 条 · 跳过 {loaded.skipped} 行坏数据")
        else:
            self.status_label.setText(f"共 {len(self.records)} 条记录")
        return self.stats

    def _ask_path(self, title: str, default_name: str, file_filter: str) -> Path | None:
        """弹系统保存对话框；用户取消返回 ``None``。"""
        selected, _ = QFileDialog.getSaveFileName(
            self, title, str(Path.home() / default_name), file_filter
        )
        return Path(selected) if selected else None

    def export_csv(self, dest: Path | str | None = None) -> ExportResult | None:
        """导出全量弹题 CSV（``dest`` 为空时弹保存对话框；取消返回 ``None``）。"""
        if not self.records:
            self.status_label.setText("没有可导出的弹题记录")
            return None
        path = self._ask_path("导出弹题 CSV", "quiz-archive.csv", "CSV 表格 (*.csv)") if dest is None else Path(dest)
        if path is None:
            self.status_label.setText("已取消导出")
            return None
        result = export_quiz_csv(self.records, path)
        self.status_label.setText(f"已导出 CSV：{result.rows} 行 → {result.path.name}")
        self.exported.emit(result)
        return result

    def export_anki(self, dest: Path | str | None = None) -> ExportResult | None:
        """导出 Anki 两列卡片（同一题只导一次，去重由内核负责）。"""
        if not self.records:
            self.status_label.setText("没有可导出的弹题记录")
            return None
        path = (
            self._ask_path("导出 Anki 卡片", "anki-cards.csv", "CSV 表格 (*.csv)")
            if dest is None
            else Path(dest)
        )
        if path is None:
            self.status_label.setText("已取消导出")
            return None
        result = export_anki_csv(self.records, path)
        self.status_label.setText(f"已导出 Anki：{result.rows} 张卡片 → {result.path.name}")
        self.exported.emit(result)
        return result


class ReportPanel(QWidget):
    """学习报告 tab：「生成报告」把历史 + 归档聚合成 Markdown，「导出 Markdown」落盘。

    展示用 ``QPlainTextEdit``（只读 + 等宽）：Markdown 原文按行看最稳，不会被富文本
    渲染吃掉表格对齐；导出的文件与屏幕上的内容逐字一致（内核只有一份渲染函数）。
    """

    #: 报告生成完成（载荷是 :class:`core.report.StudyReport`，运行页拿它写一行日志）
    generated = Signal(object)
    #: 导出完成（载荷是 :class:`core.export.ExportResult`）
    exported = Signal(object)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        config_path: Path | str | None = None,
        history_path: Path | str | None = None,
        archive_path: Path | str | None = None,
    ) -> None:
        """三个路径都可注入；省略时跟着 ``config_path`` 走（测试注入临时目录）。"""
        super().__init__(parent)
        self._history_path = (
            Path(history_path)
            if history_path is not None
            else resolve_data_path("history.json", config_path)
        )
        self._archive_path = (
            Path(archive_path)
            if archive_path is not None
            else resolve_data_path("quiz-archive.jsonl", config_path)
        )
        #: 最近一次渲染出的 Markdown（导出前必须先有它）
        self._markdown = ""
        #: 最近一次生成的报告对象（测试断言统计用）
        self.report: object | None = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(10)
        self.card, layout = _card()

        head = QHBoxLayout()
        head.setSpacing(12)
        head.addWidget(_label("学习报告", "CardTitle"), 1)
        layout.addLayout(head)
        layout.addWidget(
            _label(
                "把 userdata/history.json 的运行记录与弹题归档汇总成一页；导出 Markdown 可存档",
                "CardSubtitle",
                wrap=True,
            )
        )
        # 状态单独占一行：内容较长（课程数 / 运行次数 / 正确率），挤在标题右边会折成一团
        self.status_label = _label("还没生成", "Muted", wrap=True)
        layout.addWidget(self.status_label)
        layout.addWidget(_divider())

        self.view = QPlainTextEdit()
        self.view.setObjectName("LogView")
        self.view.setReadOnly(True)
        self.view.setFont(mono_font(12))
        self.view.setMinimumHeight(280)
        self.view.setMaximumHeight(460)
        self.view.setPlaceholderText("点「生成报告」按最近的学习记录汇总（没有记录时给出明确文案）")
        layout.addWidget(self.view)

        footer = QHBoxLayout()
        footer.setSpacing(9)
        self.generate_button = _button("生成报告", "PrimaryButton")
        self.export_button = _button("导出 Markdown", "SecondaryButton")
        self.generate_button.clicked.connect(lambda: self.generate())
        self.export_button.clicked.connect(lambda: self.export_markdown())
        footer.addWidget(self.generate_button, 0)
        footer.addWidget(self.export_button, 0)
        footer.addStretch(1)
        layout.addLayout(footer)

        outer.addWidget(self.card)

    @property
    def history_path(self) -> Path:
        """运行历史文件路径（测试 / 诊断用）。"""
        return self._history_path

    @property
    def markdown(self) -> str:
        """最近一次渲染出的 Markdown（还没生成时是空串）。"""
        return self._markdown

    def generate(self) -> str:
        """读两份数据 → 聚合 → 渲染 Markdown → 显示；返回 Markdown 原文。"""
        history = load_history(self._history_path)
        archive = load_quiz_archive(self._archive_path)
        report = build_report(history, archive)
        markdown = render_markdown(report)
        self.report = report
        self._markdown = markdown
        self.view.setPlainText(markdown)
        totals = report.totals
        if not report.courses:
            # 空数据不留一张空表：直接给 NO_DATA_NOTE（与导出文件里的文案同一句）
            self.status_label.setText(NO_DATA_NOTE)
        else:
            accuracy = totals.quiz_accuracy
            percent = "—" if accuracy is None else f"{accuracy * 100:.0f}%"
            self.status_label.setText(
                f"已生成：{totals.course_count} 门课 · {totals.run_count} 次运行 · "
                f"弹题 {totals.quiz_total} 题（正确率 {percent}）"
            )
        self.generated.emit(report)
        return markdown

    def export_markdown(self, dest: Path | str | None = None) -> ExportResult | None:
        """导出 Markdown；还没生成时先生成（导出的必须与屏幕一致）。"""
        if not self._markdown:
            self.generate()
        path = (
            self._ask_path(
                "导出学习报告", "lumina-report.md", "Markdown 文件 (*.md)"
            )
            if dest is None
            else Path(dest)
        )
        if path is None:
            self.status_label.setText("已取消导出")
            return None
        report = self.report
        if report is None:
            return None
        result = export_report_markdown(report, path)
        self.status_label.setText(f"已导出 Markdown：{result.rows} 行 → {result.path.name}")
        self.exported.emit(result)
        return result

    def _ask_path(self, title: str, default_name: str, file_filter: str) -> Path | None:
        """弹系统保存对话框；用户取消返回 ``None``。"""
        selected, _ = QFileDialog.getSaveFileName(
            self, title, str(Path.home() / default_name), file_filter
        )
        return Path(selected) if selected else None


#: 兼容别名：运行页按「记录面板」称呼这两个 tab 的容器
RecordPanel = QuizArchivePanel
