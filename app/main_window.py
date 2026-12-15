"""主窗口：FluentWindow 派生、五页导航、主题装配与浅/深切换入口。

主题装配（需求 F5）保持 T3 交付时的三件事，不改变原有行为：

1. ``setThemeColor`` 星光蓝 ``#8ab4ff``，与 :data:`app.theme.design_tokens.BRAND_ACCENT` 同源；
2. ``setMicaEffectEnabled(True)`` 毛玻璃（Win11 生效，Win10 自动回退纯色；离屏截图传 ``mica=False``）；
3. :func:`app.theme.apply_theme` 渲染并套用当前主题的 QSS。

页面装配（需求 F1）：``addSubInterface`` 按「运行 / 课程 / 资料 / 设置 / 关于」挂五页。
切主题时除了重套 QSS，还会遍历子控件调 ``refresh_theme()``——进度环、日志面板这些
自绘控件不走 QSS，得按新 token 重画。

切换入口：标题栏「外观」按钮 + ``Ctrl+J`` + 设置页的「外观」开关（三处状态互相同步）。
"""

from __future__ import annotations

from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import QApplication, QWidget
from qfluentwidgets import (
    FluentIcon,
    FluentWindow,
    NavigationItemPosition,
    TransparentToolButton,
    setThemeColor,
)

from app.pages import AboutPage, CoursesPage, LibraryPage, RunPage, SettingsPage
from app.theme import apply_theme, is_dark
from app.theme.design_tokens import BRAND_ACCENT

APP_TITLE = "拾光 Lumina"
THEME_SHORTCUT = "Ctrl+J"

#: 默认窗口尺寸（原型截图 1440×1000 按 1180×800 收，留出侧栏与标题栏）
WINDOW_SIZE = (1180, 800)


class MainWindow(FluentWindow):
    """主窗口：主题装配 + 五页导航。"""

    def __init__(self, *, dark: bool | None = None, mica: bool = True) -> None:
        super().__init__()
        self.setObjectName("LuminaMainWindow")
        self.setWindowTitle(APP_TITLE)
        self.resize(*WINDOW_SIZE)

        # 1) 强调色：深色用星光蓝，浅色由 apply_theme 换成同色系加深的 #3f6fd8（对比度）
        setThemeColor(BRAND_ACCENT, save=False)
        # 2) Mica 毛玻璃（mica=False 只给离屏截图用：offscreen 没有 DWM，毛玻璃会退化成白块）
        self.setMicaEffectEnabled(mica)
        # 3) 套用 QSS（dark=None 时沿用当前全局主题）
        apply_theme(QApplication.instance(), dark=is_dark() if dark is None else dark)

        self.run_page = RunPage(self)
        self.courses_page = CoursesPage(self)
        self.library_page = LibraryPage(self)
        self.settings_page = SettingsPage(self)
        self.about_page = AboutPage(self)
        self.pages = [
            self.run_page,
            self.courses_page,
            self.library_page,
            self.settings_page,
            self.about_page,
        ]
        self._setup_navigation()

        self._theme_button = self._create_theme_button()
        self._theme_shortcut = QShortcut(QKeySequence(THEME_SHORTCUT), self)
        self._theme_shortcut.activated.connect(self.toggle_theme)
        self._sync_theme_tooltip()

        # 设置页「外观」开关与标题栏 / Ctrl+J 共用同一套主题逻辑
        self.settings_page.theme_switch.checkedChanged.connect(self._on_theme_switch)
        self._sync_theme_switch()

    def _setup_navigation(self) -> None:
        """按需求 F1 的顺序挂载五页（objectName 即路由键，见各页面 page_id）。"""
        for page, icon, text in (
            (self.run_page, FluentIcon.PLAY, "运行"),
            (self.courses_page, FluentIcon.EDUCATION, "课程"),
            (self.library_page, FluentIcon.LIBRARY, "资料"),
            (self.settings_page, FluentIcon.SETTING, "设置"),
            (self.about_page, FluentIcon.INFO, "关于"),
        ):
            self.addSubInterface(page, icon, text, NavigationItemPosition.TOP)
        # 原型是常驻展开的侧栏（图标 + 文字）；用户可以点汉堡按钮收回图标态
        nav = self.navigationInterface
        nav.expand(useAni=False)
        # 关掉指示条滑动动画：程序化切页时动画跑不完会留下「上一页高亮」，
        # 选中态改为立即切换（截图与测试也要确定性）
        nav.setIndicatorAnimationEnabled(False)
        self.stackedWidget.setCurrentWidget(self.run_page)

    def switch_to(self, page: QWidget | int, *, animated: bool = False) -> QWidget:
        """切页（传页面对象或 ``pages`` 下标），返回切换后的当前页。

        FluentWindow 的 ``StackedWidget`` 默认做 300ms 弹出动画，动画跑完才算真正
        切过去；程序化切页（托盘菜单、快捷键、测试）要的是立刻到位，所以默认把
        动画关掉，需要动画时显式传 ``animated=True``。
        """
        target = self.pages[page] if isinstance(page, int) else page
        if not animated:
            animation_enabled = self.stackedWidget.isAnimationEnabled()
            self.stackedWidget.setAnimationEnabled(False)
            try:
                self.stackedWidget.setCurrentWidget(target)
            finally:
                self.stackedWidget.setAnimationEnabled(animation_enabled)
        else:
            self.stackedWidget.setCurrentWidget(target)
        # 同步侧栏选中态：FluentWindow 只在点导航时自己同步，程序化切页得手动来
        self.navigationInterface.setCurrentItem(target.objectName())
        return self.stackedWidget.currentWidget()

    def toggle_theme(self) -> None:
        """浅/深主题切换（标题栏按钮、Ctrl+J 或设置页开关）。"""
        apply_theme(QApplication.instance(), dark=not is_dark())
        self._refresh_theme()
        self._sync_theme_tooltip()
        self._sync_theme_switch()

    def _refresh_theme(self) -> None:
        """让自绘控件（进度环、日志面板…）按新 token 重画。"""
        for widget in self.findChildren(QWidget):
            refresh = getattr(widget, "refresh_theme", None)
            if callable(refresh):
                refresh()

    def _create_theme_button(self) -> TransparentToolButton:
        """标题栏放一个「外观」按钮，点击即切主题。"""
        button = TransparentToolButton(FluentIcon.BRIGHTNESS, self)
        button.clicked.connect(self.toggle_theme)
        self.titleBar.hBoxLayout.insertWidget(1, button)
        return button

    def _on_theme_switch(self, checked: bool) -> None:
        """设置页「外观」开关：勾选 = 深色。"""
        if checked != is_dark():
            self.toggle_theme()

    def _sync_theme_switch(self) -> None:
        """把当前主题状态回写到设置页开关（不触发信号）。"""
        self.settings_page.set_theme_state(is_dark())

    def _sync_theme_tooltip(self) -> None:
        target = "浅色" if is_dark() else "深色"
        self._theme_button.setToolTip(f"切换到{target}主题（{THEME_SHORTCUT}）")


__all__ = ["APP_TITLE", "MainWindow", "THEME_SHORTCUT", "WINDOW_SIZE"]
