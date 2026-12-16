"""运行页「弹题归档」「学习报告」tab +「导出诊断包」（T32）离屏 UI 单测。

覆盖：

* 归档表格行数 / 顶部统计（共 N 题 · 可判定 M · 正确率 X%）；
* 导出 CSV / Anki（走内核导出，断言文件存在且行数 > 0）；
* 报告生成（Markdown 有内容）与导出；
* tab 切换时运行视图隐藏、记录视图独占；
* 「导出诊断包」接线（含脱敏）；
* 三档宽度下两个新 tab 都没有横向滚动条。
"""

from __future__ import annotations

import json
import os
import zipfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication, QFileDialog

from app.config import AppConfig, save_config
from app.pages.run_page import TAB_CURRENT, TAB_QUIZ, TAB_REPORT, RunPage

#: 四条归档：两对一错一「无法判定」（正确率 = 2/3 = 67%）
QUIZ_RECORDS: list[dict[str, object]] = [
    {
        "ts": "2026-12-16T10:00:00+08:00",
        "course_title": "中国饮食文化",
        "lesson_title": "1.1 绪论",
        "kind": "judge",
        "question": "鲁菜讲究咸鲜。",
        "options": ["对", "错"],
        "chosen": [0],
        "correct_answer": "对",
        "status": "answered",
    },
    {
        "ts": "2026-12-16T10:05:00+08:00",
        "course_title": "中国饮食文化",
        "lesson_title": "1.2 鲁菜",
        "kind": "single",
        "question": "葱烧海参属于哪个菜系？",
        "options": ["川菜", "鲁菜", "粤菜"],
        "chosen": [1],
        "correct_answer": "B",
        "status": "answered_with_close",
    },
    {
        "ts": "2026-12-16T10:08:00+08:00",
        "course_title": "中国饮食文化",
        "lesson_title": "1.2 鲁菜",
        "kind": "single",
        "question": "麻婆豆腐属于哪个菜系？",
        "options": ["川菜", "鲁菜", "粤菜"],
        "chosen": [0],
        "correct_answer": "B",
        "status": "answered",
    },
    {
        "ts": "2026-12-16T10:12:00+08:00",
        "course_title": "中国饮食文化",
        "lesson_title": "1.3 粤菜",
        "kind": "multiple",
        "question": "粤菜的特点是？",
        "options": ["清淡", "麻辣", "重油"],
        "chosen": [0],
        "correct_answer": "A",
        "status": "need_human",
    },
]

#: 两条运行历史（报告里要有课、有课时、有正确率）
HISTORY_RUNS: list[dict[str, object]] = [
    {
        "course_title": "中国饮食文化",
        "platform_id": "wisdom",
        "started_at": "2026-12-16T09:00:00+08:00",
        "finished_at": "2026-12-16T09:40:00+08:00",
        "mode": "learn",
        "planned": 10,
        "completed": 8,
        "failed": 1,
        "stop_cause": None,
        "duration_s": 2400.0,
    },
    {
        "course_title": "中国饮食文化",
        "platform_id": "wisdom",
        "started_at": "2026-12-16T14:00:00+08:00",
        "finished_at": "2026-12-16T14:20:00+08:00",
        "mode": "review",
        "planned": 4,
        "completed": 4,
        "failed": 0,
        "stop_cause": None,
        "duration_s": 1200.0,
    },
]


@pytest.fixture()
def data_dir(tmp_path: Path) -> Path:
    """造一套 userdata：config.json（带密钥，验脱敏）+ history + quiz-archive。"""
    save_config(AppConfig(rate=1.5), tmp_path / "config.json")
    (tmp_path / "config.json").write_text(
        json.dumps({"course_url": "https://example.test/", "rate": 1.5, "api_key": "sk-should-not-leak"}),
        encoding="utf-8",
    )
    (tmp_path / "history.json").write_text(
        json.dumps({"version": 1, "runs": HISTORY_RUNS}, ensure_ascii=False), encoding="utf-8"
    )
    lines = [json.dumps(record, ensure_ascii=False) for record in QUIZ_RECORDS]
    (tmp_path / "quiz-archive.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return tmp_path


@pytest.fixture()
def page(qapp: QApplication, data_dir: Path):
    """独立运行页：配置 / 历史 / 归档全在临时目录（不碰真实 userdata）。"""
    widget = RunPage(config_path=data_dir / "config.json")
    yield widget
    widget.close()
    widget.deleteLater()
    qapp.processEvents()


# ---------------------------------------------------------------- 归档


def test_quiz_tab_lists_rows_and_stats(page: RunPage, qapp: QApplication) -> None:
    """归档 tab：4 行、顶部统计「共 4 题 · 可判定 3 · 正确率 67%」。"""
    page.set_tab(TAB_QUIZ)
    qapp.processEvents()
    panel = page.quiz_panel
    assert not panel.isHidden()
    assert page.status_card.isHidden()
    assert len(panel.records) == 4
    assert len(panel.rows) == 4
    assert panel.stats_label.text() == "共 4 题 · 可判定 3 · 正确率 67%"
    assert panel.archive_path.name == "quiz-archive.jsonl"


def test_quiz_export_csv_and_anki(page: RunPage, tmp_path: Path) -> None:
    """「导出 CSV」「导出 Anki」都落到文件里，行数 > 0 且与归档一致。"""
    page.set_tab(TAB_QUIZ)
    csv_result = page.quiz_panel.export_csv(tmp_path / "quiz.csv")
    assert csv_result is not None
    assert csv_result.path.exists()
    assert csv_result.rows == 4
    assert "已导出 CSV" in page.quiz_panel.status_label.text()
    anki_result = page.quiz_panel.export_anki(tmp_path / "anki.csv")
    assert anki_result is not None
    assert anki_result.path.exists()
    assert anki_result.rows > 0
    assert "已导出 Anki" in page.quiz_panel.status_label.text()
    header = (tmp_path / "quiz.csv").read_text(encoding="utf-8-sig").splitlines()[0]
    assert "题干" in header and "正确答案" in header


def test_quiz_export_buttons_open_save_dialog(
    page: RunPage, tmp_path: Path, monkeypatch
) -> None:
    """按钮走系统保存对话框（测试里把它换成固定路径）。"""
    target = tmp_path / "from-dialog.csv"
    monkeypatch.setattr(
        QFileDialog, "getSaveFileName", lambda *args, **kwargs: (str(target), "CSV (*.csv)")
    )
    page.set_tab(TAB_QUIZ)
    page.quiz_panel.export_csv_button.click()
    assert target.exists()
    assert target.stat().st_size > 0


def test_quiz_tab_empty_archive_shows_hint(
    qapp: QApplication, tmp_path: Path
) -> None:
    """归档文件不存在时不报错：空状态文案 + 导出按钮禁用。"""
    page = RunPage(config_path=tmp_path / "empty" / "config.json")
    try:
        page.set_tab(TAB_QUIZ)
        qapp.processEvents()
        assert page.quiz_panel.records == ()
        assert not page.quiz_panel.empty_label.isHidden()
        assert not page.quiz_panel.export_csv_button.isEnabled()
    finally:
        page.close()
        page.deleteLater()


# ---------------------------------------------------------------- 报告


def test_report_tab_generates_markdown(page: RunPage, qapp: QApplication) -> None:
    """「生成报告」→ Markdown 有内容（标题 / 总览 / 课程名）。"""
    page.set_tab(TAB_REPORT)
    qapp.processEvents()
    assert not page.report_panel.isHidden()
    markdown = page.report_panel.generate()
    assert markdown.startswith("# 学习报告")
    assert "总览" in markdown
    assert "中国饮食文化" in markdown
    assert "中国饮食文化" in page.report_panel.view.toPlainText()
    assert "已生成" in page.report_panel.status_label.text()


def test_report_export_markdown(page: RunPage, tmp_path: Path) -> None:
    """「导出 Markdown」生成文件，内容与屏幕一致（都来自同一个渲染函数）。"""
    page.set_tab(TAB_REPORT)
    result = page.report_panel.export_markdown(tmp_path / "report.md")
    assert result is not None
    assert result.path.exists()
    text = (tmp_path / "report.md").read_text(encoding="utf-8")
    assert text.startswith("# 学习报告")
    assert text == page.report_panel.markdown
    assert result.rows > 0


def test_report_without_data_gives_explicit_note(
    qapp: QApplication, tmp_path: Path
) -> None:
    """没有历史与归档时给 NO_DATA_NOTE，而不是一张空表。"""
    page = RunPage(config_path=tmp_path / "none" / "config.json")
    try:
        page.set_tab(TAB_REPORT)
        markdown = page.report_panel.generate()
        assert "还没有学习记录" in markdown
        assert "还没有学习记录" in page.report_panel.status_label.text()
    finally:
        page.close()
        page.deleteLater()


# ---------------------------------------------------------------- tab 切换


def test_tab_switch_hides_run_view_and_restores(page: RunPage, qapp: QApplication) -> None:
    """切到记录 tab 时运行视图隐藏，切回「当前运行」恢复。"""
    page.set_tab(TAB_QUIZ)
    qapp.processEvents()
    assert page.status_card.isHidden()
    assert page.main_area.isHidden()
    assert page.recent_card.isHidden()
    page.set_tab(TAB_CURRENT)
    qapp.processEvents()
    assert not page.status_card.isHidden()
    assert not page.main_area.isHidden()
    assert not page.recent_card.isHidden()
    assert page.quiz_panel.isHidden()
    assert page.report_panel.isHidden()


def test_invalid_tab_falls_back_to_current(page: RunPage) -> None:
    """非法路由键回落到「当前运行」，不把整页切空。"""
    assert page.set_tab("nope") == TAB_CURRENT


# ---------------------------------------------------------------- 诊断包


def test_export_diagnostics_writes_redacted_zip(page: RunPage, tmp_path: Path) -> None:
    """「导出诊断包」：条目齐全，config.json 里的 api_key 明文不进包。"""
    result = page.export_diagnostics(tmp_path / "diag.zip")
    assert result is not None
    assert result.path.exists()
    with zipfile.ZipFile(result.path) as archive:
        names = set(archive.namelist())
        config = archive.read("config.json").decode("utf-8")
        environment = archive.read("environment.txt").decode("utf-8")
    assert {"environment.txt", "config.json", "history.json", "quiz-archive.jsonl"} <= names
    assert "sk-should-not-leak" not in config
    assert json.loads(config)["api_key"] == "***"
    assert "Edge：" in environment
    assert "诊断包已导出" in "\n".join(entry.message for entry in page.log_panel.entries())


def test_export_diagnostics_cancelled_writes_log(page: RunPage, monkeypatch) -> None:
    """用户取消保存对话框：不写文件，只在日志里留一行。"""
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args, **kwargs: ("", ""))
    assert page.export_diagnostics() is None
    messages = "\n".join(entry.message for entry in page.log_panel.entries())
    assert "已取消导出诊断包" in messages


# ---------------------------------------------------------------- 三档宽度


@pytest.mark.parametrize("width", [1180, 1440, 1600], ids=["1180", "1440", "1600"])
def test_record_tabs_have_no_horizontal_overflow(
    page: RunPage, qapp: QApplication, width: int
) -> None:
    """三档宽度下归档表与报告页都没有横向滚动条。"""
    page.resize(width, 900)
    page.show()
    qapp.processEvents()
    page.set_tab(TAB_QUIZ)
    qapp.processEvents()
    assert page.horizontalScrollBar().maximum() == 0
    page.set_tab(TAB_REPORT)
    page.report_panel.generate()
    qapp.processEvents()
    assert page.horizontalScrollBar().maximum() == 0

