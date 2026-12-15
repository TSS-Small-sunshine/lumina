"""主窗口：FluentWindow 派生、主题装配、浅/深切换入口（骨架占位）。

主题装配（需求 F5）只做三件事：

1. ``setThemeColor`` 星光蓝 ``#8ab4ff``，与 :data:`app.theme.design_tokens.BRAND_ACCENT` 同源；
2. ``setMicaEffectEnabled(True)`` 毛玻璃（Win11 生效，Win10 自动回退纯色）；
3. :func:`app.theme.apply_theme` 渲染并套用当前主题的 QSS。

切换入口：标题栏「外观」按钮 + ``Ctrl+J``（最小实现，先不做设置页与托盘）。
页面装配（addSubInterface）留给后续任务，本文件不碰 pages/。
"""

from __future__ import annotations

from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import QApplication
from qfluentwidgets import FluentIcon, FluentWindow, TransparentToolButton, setThemeColor

from app.theme import apply_theme, is_dark
from app.theme.design_tokens import BRAND_ACCENT

APP_TITLE = "拾光 Lumina"
THEME_SHORTCUT = "Ctrl+J"


class MainWindow(FluentWindow):
    """主窗口：主题装配 + 空的 Fluent 窗口骨架。"""

    def __init__(self, *, dark: bool | None = None) -> None:
        super().__init__()
        self.setObjectName("LuminaMainWindow")
        self.setWindowTitle(APP_TITLE)
        self.resize(1080, 720)

        # 1) 强调色：深色用星光蓝，浅色由 apply_theme 换成同色系加深的 #3f6fd8（对比度）
        setThemeColor(BRAND_ACCENT, save=False)
        # 2) Mica 毛玻璃
        self.setMicaEffectEnabled(True)
        # 3) 套用 QSS（dark=None 时沿用当前全局主题）
        apply_theme(QApplication.instance(), dark=is_dark() if dark is None else dark)

        self._theme_button = self._create_theme_button()
        self._theme_shortcut = QShortcut(QKeySequence(THEME_SHORTCUT), self)
        self._theme_shortcut.activated.connect(self.toggle_theme)
        self._sync_theme_tooltip()

    def _create_theme_button(self) -> TransparentToolButton:
        """标题栏放一个「外观」按钮，点击即切主题。"""
        button = TransparentToolButton(FluentIcon.BRIGHTNESS, self)
        button.clicked.connect(self.toggle_theme)
        self.titleBar.hBoxLayout.insertWidget(1, button)
        return button

    def toggle_theme(self) -> None:
        """浅/深主题切换（标题栏按钮或 Ctrl+J）。"""
        apply_theme(QApplication.instance(), dark=not is_dark())
        self._sync_theme_tooltip()

    def _sync_theme_tooltip(self) -> None:
        target = "浅色" if is_dark() else "深色"
        self._theme_button.setToolTip(f"切换到{target}主题（{THEME_SHORTCUT}）")


__all__ = ["APP_TITLE", "MainWindow", "THEME_SHORTCUT"]
