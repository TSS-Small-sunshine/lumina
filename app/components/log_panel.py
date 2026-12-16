"""日志面板：页头（标题/文件名）+ 逐行日志（时间/级别/正文）+ 页脚。

主题契约（``resources/qss/*/log_panel.qss``）给的是：

* ``QFrame#LogPanel`` 面板底；``QFrame#LogHeader`` / ``#LogFooter`` 上下分隔线；
* ``QLabel#LogLevel[level="info|ok|warn|error"]`` 级别着色；
* ``QLabel#LogTime`` 等宽灰色时间戳；``QLabel#LogMessage`` 正文。

所以日志**逐行用 QLabel 拼**而不是塞进一个 ``QPlainTextEdit``：级别着色必须靠
``#LogLevel`` 的动态属性 ``level``，这是主题契约里定好的做法。滚动容器沿用
``#LogView`` 这个 objectName 表示「日志可视区」。

注意：主题 QSS 只给 ``QPlainTextEdit#LogView`` 写了「透明底」。这里换成 QScrollArea
后，Qt 会用调色板的白色 Base 给滚动区内容铺底（深色主题下是一条白带），又不能用
父级 inline 样式表压（会连 ``#LogLevel`` 的底色一起冲掉），所以由 :class:`LogBody`
自己把「面板底色叠在窗口底色上」的等效不透明色画出来，随主题重绘。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont, QPainter
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import FluentIcon, TransparentToolButton

from app.components.badge import repolish
from app.components.progress_ring import css_color
from app.theme import current_theme, get_palette

#: 级别 -> 面板里显示的短标签（QSS 用 level 属性着色）
LEVEL_TEXT: Final[dict[str, str]] = {
    "info": "INFO",
    "ok": "OK",
    "warn": "WARN",
    "error": "ERROR",
}


@dataclass(frozen=True, slots=True)
class LogEntry:
    """一行日志。"""

    time: str
    level: str
    message: str


def _mono_font(pixel_size: int = 11) -> QFont:
    """等宽字体（``#Muted`` 之类只给颜色的标签需要手动补族名）。"""
    font = QFont("Consolas")
    font.setPixelSize(pixel_size)
    return font


def _label(text: str, object_name: str) -> QLabel:
    label = QLabel(text)
    label.setObjectName(object_name)
    return label


def panel_background() -> QColor:
    """面板等效不透明底色：``log_bg``（半透明）叠在窗口底色 ``bg_b`` 上。"""
    palette = get_palette(current_theme())
    overlay = css_color(palette.log_bg)
    base = css_color(palette.bg_b)
    alpha = overlay.alphaF()
    return QColor(
        round(overlay.red() * alpha + base.red() * (1 - alpha)),
        round(overlay.green() * alpha + base.green() * (1 - alpha)),
        round(overlay.blue() * alpha + base.blue() * (1 - alpha)),
    )


class LogBody(QWidget):
    """日志行容器：自己画面板底色（原因见模块说明）。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.rows = QVBoxLayout(self)
        self.rows.setContentsMargins(16, 12, 16, 12)
        self.rows.setSpacing(5)
        self.rows.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.rows.addStretch(1)

    def paintEvent(self, event) -> None:
        """铺面板底色（主题色在绘制时现取，切主题只需 update）。"""
        painter = QPainter(self)
        painter.fillRect(self.rect(), panel_background())


class LogRow(QWidget):
    """一行日志：``#LogTime`` | ``#LogLevel[level=...]`` | ``#LogMessage``。"""

    def __init__(self, entry: LogEntry, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        time_label = _label(entry.time, "LogTime")
        time_label.setFixedWidth(64)
        layout.addWidget(time_label, 0, Qt.AlignmentFlag.AlignTop)

        level_label = _label(LEVEL_TEXT.get(entry.level, entry.level.upper()), "LogLevel")
        level_label.setProperty("level", entry.level)
        level_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        level_label.setFixedWidth(52)
        repolish(level_label)
        layout.addWidget(level_label, 0, Qt.AlignmentFlag.AlignTop)

        message_label = _label(entry.message, "LogMessage")
        message_label.setWordWrap(True)
        layout.addWidget(message_label, 1)

        self.entry = entry


class LogPanel(QFrame):
    """实时日志面板（运行页只往里追加真实内核事件；测试/预览可用 set_entries 预填）。"""

    def __init__(
        self,
        *,
        title: str = "实时日志",
        hint: str = "",
        footer_left: str = "",
        footer_right: str = "",
        body_height: int = 300,
        max_lines: int = 500,
        collapsible: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("LogPanel")
        self._max_lines = max_lines
        self._rows: list[LogRow] = []
        #: 是否在头部放一个折叠按钮（T30：窄窗口下把纵向空间让给进度卡）
        self._collapsible = collapsible
        self._collapsed = False
        self._body_height = body_height

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        outer.addWidget(self._build_header(title, hint))

        self.view = QScrollArea(self)
        self.view.setObjectName("LogView")
        self.view.setWidgetResizable(True)
        self.view.setFrameShape(QFrame.Shape.NoFrame)
        self.view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.view.setFixedHeight(self._body_height)
        self.content = LogBody()
        self.content.setObjectName("LogContent")
        self.view.setWidget(self.content)
        outer.addWidget(self.view)

        footer = QFrame()
        footer.setObjectName("LogFooter")
        footer_layout = QHBoxLayout(footer)
        footer_layout.setContentsMargins(16, 10, 16, 10)
        footer_layout.setSpacing(8)
        self.footer_left = _label(footer_left, "Muted")
        self.footer_right = _label(footer_right, "Muted")
        self.footer_right.setFont(_mono_font(11))
        footer_layout.addWidget(self.footer_left, 1)
        footer_layout.addWidget(self.footer_right, 0, Qt.AlignmentFlag.AlignRight)
        outer.addWidget(footer)

        # 有新行时自动贴底（原型行为「自动滚动」）
        bar = self.view.verticalScrollBar()
        bar.rangeChanged.connect(lambda _minimum, maximum: bar.setValue(maximum))

    def _build_header(self, title: str, hint: str) -> QFrame:
        header = QFrame()
        header.setObjectName("LogHeader")
        layout = QHBoxLayout(header)
        layout.setContentsMargins(16, 11, 16, 11)
        layout.setSpacing(8)
        layout.addWidget(_label(title, "LogHeaderTitle"), 1)
        self.header_hint = _label(hint, "LogHeaderHint")
        self._header_hint_text = hint
        layout.addWidget(self.header_hint, 0, Qt.AlignmentFlag.AlignRight)
        #: 折叠 / 展开按钮（collapsible=False 时为 None）
        self.collapse_button: TransparentToolButton | None = None
        if self._collapsible:
            self.collapse_button = TransparentToolButton(FluentIcon.UP, header)
            self.collapse_button.setToolTip("折叠日志")
            self.collapse_button.clicked.connect(self.toggle_collapsed)
            layout.addWidget(self.collapse_button, 0, Qt.AlignmentFlag.AlignVCenter)
        return header

    # ---------- 折叠 / 展开（T30） ----------

    def is_collapsed(self) -> bool:
        """日志区是否收起来了（收起时只留页头与页脚）。"""
        return self._collapsed

    def set_collapsed(self, collapsed: bool) -> None:
        """收起 / 展开日志区；收起不会丢日志行，展开后原样还在。"""
        if not self._collapsible or collapsed == self._collapsed:
            return
        self._collapsed = collapsed
        self.view.setVisible(not collapsed)
        if self.collapse_button is not None:
            self.collapse_button.setIcon(
                (FluentIcon.DOWN if collapsed else FluentIcon.UP).icon()
            )
            self.collapse_button.setToolTip("展开日志" if collapsed else "折叠日志")
        if collapsed:
            self.header_hint.setText(f"已折叠 · {len(self._rows)} 行")
        else:
            self.header_hint.setText(self._header_hint_text)

    def toggle_collapsed(self) -> None:
        """折叠 ↔ 展开（头部按钮的槽）。"""
        self.set_collapsed(not self._collapsed)

    def set_body_height(self, height: int) -> None:
        """改日志可视区高度（断点切换时窄屏用矮一点）。"""
        self._body_height = max(int(height), 80)
        self.view.setFixedHeight(self._body_height)

    def append(self, level: str, message: str, time_text: str | None = None) -> None:
        """追加一行日志；``time_text`` 省略时取当前时间。"""
        entry = LogEntry(time_text or datetime.now().strftime("%H:%M:%S"), level, message)
        row = LogRow(entry)
        self._rows.append(row)
        self.content.rows.insertWidget(self.content.rows.count() - 1, row)
        while len(self._rows) > self._max_lines:
            old = self._rows.pop(0)
            self.content.rows.removeWidget(old)
            # 先摘出控件树再 deleteLater：DeferredDelete 要等下一次事件循环，
            # 期间 findChildren 还会看到残影（清屏后旧行会"复活"一轮）
            old.setParent(None)
            old.deleteLater()

    def set_entries(self, entries: Iterable[LogEntry]) -> None:
        """清空后按给定顺序填充（测试/预览用）。"""
        self.clear()
        for entry in entries:
            self.append(entry.level, entry.message, entry.time)

    def clear(self) -> None:
        """清空全部日志行（标题/页脚保留）。"""
        for row in self._rows:
            self.content.rows.removeWidget(row)
            # 同上：立即脱离控件树，清屏后 findChildren/截图都不会再看到旧行
            row.setParent(None)
            row.deleteLater()
        self._rows.clear()

    def entries(self) -> list[LogEntry]:
        """当前显示的全部日志行（只读快照）。"""
        return [row.entry for row in self._rows]

    def refresh_theme(self) -> None:
        """主题切换后重画面板底色。"""
        self.content.update()


__all__ = ["LEVEL_TEXT", "LogBody", "LogEntry", "LogPanel", "LogRow", "panel_background"]
