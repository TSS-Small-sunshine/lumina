"""离屏 UI 冒烟：主窗口五页导航、页面标题、关键控件与主题契约。

全部在 ``QT_QPA_PLATFORM=offscreen`` 下跑，不弹真窗口；顺带把五页按成
``_诊断/ui-smoke*.png``，方便人工核对版式（截图是交付物之一）。
"""

from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtGui import QFont, QFontDatabase, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QLabel,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QWidget,
)
from qfluentwidgets import Slider, SwitchButton
from qfluentwidgets.components.navigation.navigation_widget import NavigationTreeWidget

from app.components import LogEntry, LogPanel, ProgressRing, StatusBadge
from app.main_window import MainWindow
from app.pages import AboutPage, CoursesPage, LibraryPage, RunPage, SettingsPage
from app.theme import is_dark

REPO_ROOT = Path(__file__).resolve().parents[1]
SCREENSHOT_DIR = REPO_ROOT / "_诊断"

#: offscreen 平台没有字体目录（Qt 6 不再自带字体），不手动注册的话截图全是方块
UI_FONTS = (
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/msyhbd.ttc",
    "C:/Windows/Fonts/segoeui.ttf",
    "C:/Windows/Fonts/consola.ttf",
    "C:/Windows/Fonts/CascadiaCode.ttf",
    "C:/Windows/Fonts/SegoeIcons.ttf",
)

#: 五页与导航标题（需求 F1 的顺序）
EXPECTED_TITLES: dict[type, str] = {
    RunPage: "运行",
    CoursesPage: "课程",
    LibraryPage: "资料",
    SettingsPage: "设置",
    AboutPage: "关于",
}

#: 五页的 objectName（FluentWindow 的导航路由键）
EXPECTED_NAMES = ["RunPage", "CoursesPage", "LibraryPage", "SettingsPage", "AboutPage"]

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


@pytest.fixture(scope="module")
def window(qapp: QApplication, tmp_path_factory: pytest.TempPathFactory) -> MainWindow:
    """整个模块共用一个主窗口（深色主题，离屏显示）。

    刻意用 module 作用域：``apply_theme`` 每次都会重设应用级样式表，Qt 会把已有
    控件全部重新 polish 一遍——每造一个新窗口都要多花 0.4s 且线性变慢，17 个用例
    各造一个就要 70s。共用一个窗口只付一次代价，用例里只读断言，改动状态自己还原。

    配置路径注入临时目录：设置页落盘的 config.json 与运行页的 history.json 都进临时
    目录（T30 起「最近运行」读真实历史，不隔离的话会读到本机 userdata 里的旧记录）。
    """
    _prepare_fonts()
    config_path = tmp_path_factory.mktemp("lumina-ui-pages") / "config.json"
    win = MainWindow(dark=True, config_path=config_path)
    win.resize(1180, 860)
    win.show()
    qapp.processEvents()
    yield win
    win.close()
    win.deleteLater()
    qapp.processEvents()


# ---------- 导航与页面骨架 ----------


def test_main_window_has_five_pages(window: MainWindow) -> None:
    """需求 F1：五页导航，顺序固定。"""
    assert len(window.pages) == 5
    assert [type(page) for page in window.pages] == [
        RunPage,
        CoursesPage,
        LibraryPage,
        SettingsPage,
        AboutPage,
    ]
    assert [page.objectName() for page in window.pages] == EXPECTED_NAMES
    assert len({page.objectName() for page in window.pages}) == 5
    assert window.stackedWidget.count() >= 5


def test_every_page_switches(window: MainWindow, qapp: QApplication) -> None:
    """五页都能切到，且切换后 stackedWidget 的当前页正确。"""
    for index, page in enumerate(window.pages):
        assert window.switch_to(index) is page
        qapp.processEvents()
        assert window.stackedWidget.currentWidget() is page
    assert window.switch_to(window.about_page) is window.about_page


def test_switch_to_updates_navigation_selection(window: MainWindow, qapp: QApplication) -> None:
    """切页时侧栏选中态跟着走（导航指示条动画已关，选中态立即生效）。"""
    items = window.navigationInterface.findChildren(NavigationTreeWidget)
    assert len(items) == 5
    for page in window.pages:
        window.switch_to(page)
        qapp.processEvents()
        selected = [item.text() for item in items if item.isSelected]
        assert selected == [EXPECTED_TITLES[type(page)]]
    window.switch_to(0)


def test_every_page_has_contract_root_and_titles(window: MainWindow) -> None:
    """主题契约：#PageRoot 根容器 + #PageTitle / #PageSubtitle 页头。"""
    for page in window.pages:
        assert page.findChild(QFrame, "PageRoot") is not None
        title = page.findChild(QLabel, "PageTitle")
        assert title is not None
        assert title.text() == EXPECTED_TITLES[type(page)]
        assert page.findChild(QLabel, "PageSubtitle") is not None


def test_ctrl_j_shortcut_is_installed(window: MainWindow) -> None:
    """Ctrl+J 主题快捷键没被页面装配弄丢。"""
    keys = {shortcut.key().toString() for shortcut in window.findChildren(QShortcut)}
    assert "Ctrl+J" in keys


# ---------- 运行页 ----------


def test_run_page_controls(window: MainWindow) -> None:
    """空闲态：当前运行卡结构齐全，但进度全 0、只有「开始」可点（T27 去假数据）。"""
    page = window.run_page
    assert page.findChild(QFrame, "HeroCard") is not None

    ring = page.findChild(ProgressRing)
    assert ring is not None
    assert ring.value() == 0

    bars = page.findChildren(QProgressBar, "Progress")
    assert len(bars) >= 2
    assert {bar.value() for bar in bars} == {0}

    texts = {label.text() for label in page.findChildren(QLabel)}
    assert "今日已学" in texts
    assert "待学课时" in texts
    assert "本次运行" in texts
    assert "未开始" in texts
    assert "等待开始" in texts

    assert page.start_button.isEnabled()
    assert not page.pause_button.isEnabled()
    assert not page.stop_button.isEnabled()
    assert not page.skip_button.isEnabled()

    primary = {button.text() for button in page.findChildren(QPushButton, "PrimaryButton")}
    secondary = {button.text() for button in page.findChildren(QPushButton, "SecondaryButton")}
    assert "暂停" in primary
    # UI-03：按钮文案与实际语义统一（core 的 skip 在课时边界跳过的是「下一节」）
    assert {"停止", "跳过下一节"} <= secondary
    assert "跳过本节" not in secondary

    pill = page.findChild(QLabel, "StatusPill")
    assert pill is not None
    assert pill.property("state") == "info"
    assert "未开始" in pill.text()


def test_run_page_log_panel_and_recent_runs(window: MainWindow) -> None:
    """空闲态日志为空、最近运行「暂无记录」（T27：启动时不显示假日志 / 假课程）。"""
    page = window.run_page
    assert page.findChild(QFrame, "LogPanel") is page.log_panel
    assert page.log_panel.entries() == []
    assert page.findChildren(QLabel, "LogLevel") == []
    assert page.findChildren(QLabel, "LogTime") == []

    recent_texts = {label.text() for label in page.findChildren(QLabel)}
    assert "最近运行" in recent_texts
    assert "暂无记录" in recent_texts
    assert page.recent_rows == []
    # 假课程名 / 假「最近运行」都不该出现在首屏
    assert "中国饮食文化" not in recent_texts
    assert "人工智能与信息社会" not in recent_texts


# ---------- 课程页 ----------


def test_courses_page_cards(window: MainWindow) -> None:
    """T28：首屏是空状态（没有任何假课程），只有「还没有课程数据」+「刷新课程列表」。"""
    page = window.courses_page
    assert page.course_cards == []
    assert page.course_names == []
    assert not page.empty_card.isHidden()
    assert len(page.summary_chips) == 4
    # 四个汇总 chip 全是「—」（没数据之前不编数字）
    assert [label.text() for label in page.summary_values] == ["—", "—", "—", "—"]
    assert page.findChildren(QProgressBar, "Progress") == []

    texts = {label.text() for label in page.findChildren(QLabel)}
    assert "还没有课程数据" in texts
    # 旧版那三张演示卡与它们的假数据都不该再出现
    assert "中国饮食文化" not in texts
    assert "人工智能与信息社会" not in texts
    assert "大学生心理健康" not in texts

    primary = {button.text() for button in page.findChildren(QPushButton, "PrimaryButton")}
    assert "刷新课程列表" in primary
    assert "全部开始" not in primary
    # 「用这门课开始」只在真实课程卡里出现
    assert "用这门课开始" not in primary


# ---------- 资料页 ----------


def test_library_page_is_wired(window: MainWindow) -> None:
    """T32：资料页不再是占位壳——添加入库 / 列表 / 检索 / 问答都可用。"""
    page = window.library_page
    texts = {label.text() for label in page.findChildren(QLabel)}
    assert "资料列表" in texts
    assert any("引用" in text for text in texts)
    assert any("PDF" in text for text in texts)
    # 空库提示（主窗口用临时配置目录，库是空的）
    assert any("还没有资料" in text for text in texts)

    primary = {button.text() for button in page.findChildren(QPushButton, "PrimaryButton")}
    assert {"添加资料", "提问"} <= primary

    # 检索框与问题框都能用（占位时代是全部 disabled 的）
    inputs = page.findChildren(QWidget, "FormInput")
    assert len(inputs) == 2
    assert all(widget.isEnabled() for widget in inputs)
    assert page.search_button.isEnabled()
    assert page.ask_button.isEnabled()
    # 回答区（等宽只读文本）与状态行都在
    assert page.findChild(QPlainTextEdit) is not None
    assert page.status_label.text()


# ---------- 设置页 ----------


def test_settings_page_has_six_groups(window: MainWindow) -> None:
    """T32 的信息架构：外观 / 播放 / 运行 / 数据 / AI 服务 / 关于（六组，顺序固定）。"""
    page = window.settings_page
    kickers = [label.text() for label in page.findChildren(QLabel, "SectionKicker")]
    group_titles = ["外观", "播放", "运行", "数据", "AI 服务", "关于"]
    assert set(group_titles) <= set(kickers)
    positions = [kickers.index(title) for title in group_titles]
    assert positions == sorted(positions), kickers
    # 组内二级小标题：浏览器与账号 / 调度并进「运行」，AI 与日志并进「数据」
    assert {
        "浏览器与账号",
        "调度",
        "问答模型 · chat",
        "向量模型 · embedding",
        "请求参数",
        "连通性",
        "日志与诊断",
    } <= set(kickers)


def test_settings_page_controls(window: MainWindow) -> None:
    """控件按契约用 qfluentwidgets：SwitchButton / ComboBox / Slider / LineEdit。"""
    page = window.settings_page
    assert len(page.findChildren(QWidget, "FormCombo")) >= 4
    # 运行两行 + AI 三行（接口地址 / 模型 / 密钥）+ 向量模型一行 = 5 起，别再往下掉
    assert len(page.findChildren(QWidget, "FormInput")) >= 5
    assert page.ai_test_button.text() == "测试连接"
    assert len(page.findChildren(QWidget, "FormSpin")) >= 2
    assert len(page.findChildren(SwitchButton)) >= 8
    assert len(page.findChildren(Slider)) >= 1
    assert len(page.findChildren(QPushButton, "SecondaryButton")) >= 2
    assert len(page.findChildren(QPushButton, "DangerButton")) >= 1

    # UI-08：两套「播放倍速」合成一个 rate_slider（默认 1.5 / 1.0~1.8），不再有第二套 speed_slider
    assert not hasattr(page, "speed_slider")
    assert page.rate_slider.minimum() == 100
    assert page.rate_slider.maximum() == 180
    page.rate_slider.setValue(150)
    assert page.rate_value.text() == "1.5x"


def test_ai_group_defaults_to_off(window: MainWindow) -> None:
    """需求 D07：AI 默认关闭，关闭时 chat / embedding 字段都不可用。"""
    page = window.settings_page
    assert page.ai_switch.isChecked() is False
    assert not page.chat_base_input.isEnabled()
    assert not page.embedding_model_input.isEnabled()
    texts = [label.text() for label in page.findChildren(QLabel)]
    assert any("默认关闭" in text for text in texts)

    page.ai_switch.setChecked(True)
    assert page.chat_key_input.isEnabled()
    assert page.embedding_model_input.isEnabled()

    page.ai_switch.setChecked(False)
    assert not page.chat_key_input.isEnabled()


# ---------- 关于页 ----------


def test_about_page_license_and_disclaimer(window: MainWindow) -> None:
    """需求 H4：GPLv3、第三方组件、LGPL 可替换、24 小时声明都要在界面里。"""
    page = window.about_page
    assert len(page.notice_lines) == 5
    joined = "\n".join(label.text() for label in page.findChildren(QLabel))
    assert "GPL-3.0-or-later" in joined
    assert "LGPLv3" in joined
    assert "THIRD-PARTY-NOTICES" in joined
    assert "Autovisor" in joined
    assert "24 小时" in joined

    states = {badge.property("state") for badge in page.findChildren(QLabel, "Badge")}
    assert "ok" in states
    # UI-16：Python / PySide6 版本读运行环境真值（不再写死）
    import platform

    assert platform.python_version() in joined


# ---------- T32：页面接线 ----------


def test_run_page_has_record_tabs(window: MainWindow, qapp: QApplication) -> None:
    """运行页多了「弹题归档 / 学习报告」两个 tab（同页切换，不新增导航）。"""
    page = window.run_page
    try:
        assert page.set_tab("quiz") == "quiz"
        qapp.processEvents()
        assert not page.quiz_panel.isHidden()
        assert page.status_card.isHidden()
        assert page.set_tab("report") == "report"
        qapp.processEvents()
        assert not page.report_panel.isHidden()
        assert page.quiz_panel.isHidden()
    finally:
        page.set_tab("current")
        qapp.processEvents()
    assert page.quiz_panel.isHidden()
    assert not page.status_card.isHidden()


def test_settings_ai_save_refreshes_library_hint(window: MainWindow) -> None:
    """设置页保存 AI 配置 → 资料页提示行立刻更新（不用重启）。"""
    settings = window.settings_page
    library = window.library_page
    try:
        assert "未配置 AI" in library.ai_hint_label.text()
        settings.ai_switch.setChecked(True)
        assert "AI 已启用" in library.ai_hint_label.text()
    finally:
        settings.ai_switch.setChecked(False)
    assert "未配置 AI" in library.ai_hint_label.text()


def test_library_page_uses_temporary_database(window: MainWindow) -> None:
    """资料库跟着配置目录走：测试不会读写真实 userdata/library.db。"""
    index = window.library_page.index
    assert index is not None
    assert index.db_path is not None
    assert "userdata" not in str(index.db_path)

# ---------- 主题切换 ----------


def test_theme_toggle_keeps_pages(window: MainWindow) -> None:
    """Ctrl+J 走 toggle_theme：换主题、页面都在、设置页开关跟着同步。"""
    page = window.pages[3]
    window.switch_to(page)

    window.toggle_theme()
    assert is_dark() is False
    assert window.settings_page.theme_switch.isChecked() is False

    window.toggle_theme()
    assert is_dark() is True
    assert window.settings_page.theme_switch.isChecked() is True

    assert len(window.pages) == 5
    assert window.stackedWidget.currentWidget() is page


# ---------- 截图与组件级用例 ----------


def test_offscreen_screenshot(
    window: MainWindow, qapp: QApplication, tmp_path: Path
) -> None:
    """离屏截图留档：``_诊断/ui-smoke.png``（运行页）+ 其余四页各一张。

    offscreen 平台没有 DWM，Mica 毛玻璃会退化成纯白块（侧栏选中项、标题栏按钮周围
    出现白底），所以截图时临时关掉 Mica，拍完再开回来——真实窗口里 Mica 是开的。
    """
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    # offscreen 平台没有 DWM，Mica 毛玻璃会退化成纯白块（侧栏选中项、标题栏按钮周围）
    # 所以专门开一个 mica=False 的窗口拍照；真实窗口里 Mica 仍是开的。
    shot = MainWindow(dark=is_dark(), mica=False, config_path=tmp_path / "config.json")
    # 比默认窗口高一点，单张图能多露出下面的分组/卡片，方便人工核对
    shot.resize(1180, 1000)
    shot.show()
    qapp.processEvents()
    names = ("run", "courses", "library", "settings", "about")
    try:
        for name, page in zip(names, shot.pages, strict=True):
            shot.switch_to(page)
            qapp.processEvents()
            image = shot.grab()
            assert not image.isNull()
            target = SCREENSHOT_DIR / (
                "ui-smoke.png" if name == "run" else f"ui-smoke-{name}.png"
            )
            assert image.save(str(target)), f"截图保存失败：{target}"
            assert target.stat().st_size > 10_000
    finally:
        shot.close()
        shot.deleteLater()
        qapp.processEvents()


def test_progress_ring_clamps_value(qapp: QApplication) -> None:
    """进度环越界值夹到 0–100。"""
    ring = ProgressRing(150)
    assert ring.value() == 100
    ring.setValue(-3)
    assert ring.value() == 0


def test_badge_accepts_known_states_only(qapp: QApplication) -> None:
    """徽章 state 只认主题 QSS 里定义的四态 + info。"""
    badge = StatusBadge("学习中", state="running")
    assert badge.property("state") == "running"
    with pytest.raises(ValueError, match="未知徽章状态"):
        badge.setState("nope")


def test_log_panel_caps_lines(qapp: QApplication) -> None:
    """日志面板行数有上限，超出后丢最旧的。"""
    panel = LogPanel(body_height=120, max_lines=3)
    for index in range(5):
        panel.append("info", f"line {index}", "10:00:00")
    assert len(panel.entries()) == 3
    assert panel.entries()[-1].message == "line 4"


# ---------- T30：三档宽度 / 自适应 / 折叠 ----------


@pytest.mark.parametrize(
    ("width", "expected"),
    [(1180, "compact"), (1440, "normal"), (1600, "wide")],
    ids=["1180-compact", "1440-normal", "1600-wide"],
)
def test_no_horizontal_overflow_at_three_widths(
    window: MainWindow, qapp: QApplication, width: int, expected: str
) -> None:
    """T30 硬要求：三档宽度下四页都没有横向滚动条（真机 1180 右侧被裁的直接验收）。"""
    try:
        window.resize(width, 900)
        qapp.processEvents()
        pages = (
            window.run_page,
            window.settings_page,
            window.about_page,
            window.library_page,
        )
        for page in pages:
            window.switch_to(page)
            qapp.processEvents()
            qapp.processEvents()
            assert page.breakpoint == expected, f"{type(page).__name__} 档位不对"
            assert page.horizontalScrollBar().maximum() == 0, (
                f"{type(page).__name__} 在 {width}px 宽下出现横向溢出"
            )
    finally:
        window.resize(1180, 860)
        qapp.processEvents()


def test_run_log_panel_collapses(window: MainWindow) -> None:
    """T30：实时日志能折叠 / 展开，折叠不丢行（窄窗口先把纵向空间让给进度卡）。"""
    panel = window.run_page.log_panel
    try:
        assert panel.is_collapsed() is False
        panel.set_entries([LogEntry("10:00:00", "info", "第一行")])
        panel.toggle_collapsed()
        assert panel.is_collapsed() is True
        assert panel.view.isHidden()
        assert len(panel.entries()) == 1
        panel.toggle_collapsed()
        assert panel.is_collapsed() is False
        assert not panel.view.isHidden()
        assert len(panel.entries()) == 1
        assert "已订阅内核事件流" in panel.footer_left.text()
    finally:
        panel.set_collapsed(False)
        panel.clear()


def test_settings_rows_stack_only_when_compact(
    window: MainWindow, qapp: QApplication
) -> None:
    """compact（< 1200）时设置行改成「标签在上、控件在下」，其余档位左右排。"""
    page = window.settings_page
    try:
        # 隐藏页在 resize 时不一定收到 resizeEvent，切到它再断言（切页会触发 showEvent 补算）
        window.switch_to(page)
        window.resize(1180, 860)
        qapp.processEvents()
        window.switch_to(page)
        qapp.processEvents()
        assert page.breakpoint == "compact"
        assert page._rows, "设置行没登记"
        assert all(row.is_compact for row in page._rows)

        window.resize(1440, 860)
        qapp.processEvents()
        assert page.breakpoint == "normal"
        assert not any(row.is_compact for row in page._rows)
    finally:
        window.resize(1180, 860)
        qapp.processEvents()


def test_run_page_idle_shows_guidance_not_blank(window: MainWindow) -> None:
    """空状态不留白：未开始时进度卡里有引导文案。"""
    page = window.run_page
    assert not page.empty_hint.isHidden()
    assert "开始" in page.empty_hint.text()
