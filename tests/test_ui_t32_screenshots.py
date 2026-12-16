"""T32 交付截图（离屏）：资料页（含问答）/ 弹题归档 tab / 学习报告 tab。

为什么单独一个文件：截图要「有数据的样子」（真实入库的资料、真实检索片段、
真实回答正文、真实归档表），所以先往临时 userdata 里灌一份数据再拍，
不污染真实 ``userdata/``，也不联网（AI 未配置 → 走离线分支）。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QFont, QFontDatabase
from PySide6.QtWidgets import QApplication

from app.main_window import MainWindow
from app.pages.run_page import TAB_QUIZ, TAB_REPORT
from core.library import LibraryIndex

REPO_ROOT = Path(__file__).resolve().parents[1]
SCREENSHOT_DIR = REPO_ROOT / "_诊断"

#: offscreen 平台没有字体目录：不注册系统字体，截图全是方块（与 test_pages 同一份清单）
UI_FONTS = (
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/msyhbd.ttc",
    "C:/Windows/Fonts/segoeui.ttf",
    "C:/Windows/Fonts/consola.ttf",
    "C:/Windows/Fonts/CascadiaCode.ttf",
    "C:/Windows/Fonts/SegoeIcons.ttf",
)

_fonts_ready = False


def _prepare_fonts() -> None:
    """离屏渲染前注册系统字体（幂等）。"""
    global _fonts_ready
    if _fonts_ready:
        return
    for path in UI_FONTS:
        if Path(path).exists():
            QFontDatabase.addApplicationFont(path)
    app = QApplication.instance()
    if app is not None:
        app.setFont(QFont("Microsoft YaHei UI", 9))
    _fonts_ready = True


def _seed_library(db_path: Path) -> None:
    """灌三份资料进临时库（数据跟「真实入库」完全同一条路径）。"""
    with LibraryIndex(db_path=db_path) as index:
        index.add_document(
            "中国饮食文化·鲁菜.md",
            text=(
                "鲁菜讲究咸鲜，代表菜有葱烧海参、九转大肠。鲁菜是八大菜系之首，"
                "讲究火候与刀工，汤品尤其见长。"
            ),
        )
        index.add_document(
            "中国饮食文化·川菜.md",
            text="川菜讲究麻辣，代表菜有麻婆豆腐、回锅肉。川菜味型丰富，善用花椒与辣椒。",
        )
        index.add_document(
            "中国饮食文化·粤菜.md",
            text="粤菜注重原味，清蒸与煲汤见长，代表菜有白切鸡、老火靓汤。",
        )


def _seed_records(data_dir: Path) -> None:
    """灌运行历史与弹题归档（报告 / 归档 tab 要有内容可看）。"""
    runs = [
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
        }
    ]
    (data_dir / "history.json").write_text(
        json.dumps({"version": 1, "runs": runs}, ensure_ascii=False), encoding="utf-8"
    )
    quizzes = [
        {
            "ts": "2026-12-16T09:12:00+08:00",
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
            "ts": "2026-12-16T09:20:00+08:00",
            "course_title": "中国饮食文化",
            "lesson_title": "1.2 鲁菜",
            "kind": "single",
            "question": "葱烧海参属于哪个菜系？",
            "options": ["川菜", "鲁菜", "粤菜"],
            "chosen": [1],
            "correct_answer": "B",
            "status": "answered",
        },
        {
            "ts": "2026-12-16T09:31:00+08:00",
            "course_title": "中国饮食文化",
            "lesson_title": "1.3 川菜",
            "kind": "single",
            "question": "麻婆豆腐属于哪个菜系？",
            "options": ["川菜", "鲁菜", "粤菜"],
            "chosen": [0],
            "correct_answer": "B",
            "status": "answered",
        },
        {
            "ts": "2026-12-16T09:44:00+08:00",
            "course_title": "中国饮食文化",
            "lesson_title": "1.4 粤菜",
            "kind": "multiple",
            "question": "粤菜的特点是？",
            "options": ["清淡", "麻辣", "重油"],
            "chosen": [0],
            "correct_answer": "A",
            "status": "need_human",
        },
    ]
    (data_dir / "quiz-archive.jsonl").write_text(
        "\n".join(json.dumps(record, ensure_ascii=False) for record in quizzes) + "\n",
        encoding="utf-8",
    )


def test_t32_screenshots(qapp: QApplication, qtbot, tmp_path: Path) -> None:
    """拍三张图留档：``_诊断/ui-t32-library.png`` / ``-quiz.png`` / ``-report.png``。"""
    _prepare_fonts()
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    data_dir = tmp_path / "userdata"
    data_dir.mkdir(parents=True, exist_ok=True)
    _seed_library(data_dir / "library.db")
    _seed_records(data_dir)

    window = MainWindow(dark=True, mica=False, config_path=data_dir / "config.json")
    try:
        window.resize(1180, 1000)
        window.show()
        qapp.processEvents()

        # 资料页：列表三项 + 一次真实检索 + 一次离线问答（未配置 AI）
        page = window.library_page
        page.refresh_documents()
        page.search("鲁菜")
        with qtbot.waitSignal(page.answer_ready, timeout=5000):
            page.ask("鲁菜")
        window.switch_to(page)
        qapp.processEvents()
        image = window.grab()
        assert not image.isNull()
        library_shot = SCREENSHOT_DIR / "ui-t32-library.png"
        assert image.save(str(library_shot))
        assert library_shot.stat().st_size > 10_000

        # 弹题归档 tab
        run_page = window.run_page
        run_page.set_tab(TAB_QUIZ)
        window.switch_to(run_page)
        for _ in range(3):
            qapp.processEvents()
        quiz_shot = SCREENSHOT_DIR / "ui-t32-quiz.png"
        assert window.grab().save(str(quiz_shot))
        assert quiz_shot.stat().st_size > 10_000

        # 学习报告 tab（先点生成，图里才有 Markdown）
        run_page.set_tab(TAB_REPORT)
        run_page.report_panel.generate()
        qapp.processEvents()
        report_shot = SCREENSHOT_DIR / "ui-t32-report.png"
        assert window.grab().save(str(report_shot))
        assert report_shot.stat().st_size > 10_000

        # 设置页「AI 服务」分组（滚到这张卡再拍）
        settings_page = window.settings_page
        window.switch_to(settings_page)
        qapp.processEvents()
        settings_page.ensureWidgetVisible(settings_page.ai_card)
        qapp.processEvents()
        settings_shot = SCREENSHOT_DIR / "ui-t32-settings-ai.png"
        assert window.grab().save(str(settings_shot))
        assert settings_shot.stat().st_size > 10_000
    finally:
        window.close()
        window.deleteLater()
        qapp.processEvents()
