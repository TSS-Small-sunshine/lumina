"""页面基类与版式工具：``#PageRoot`` 内容区 + 页头 + 卡片 / 设置行 / 分隔线。

主题契约（``resources/qss``）要求：

* 页面内有一个 ``#PageRoot`` 根容器吃渐变底；
* 页头两行分别是 ``#PageTitle`` / ``#PageSubtitle``；
* 卡片 ``QFrame#Card`` / ``#HeroCard`` / ``#AddCard``，分组小标题 ``#SectionKicker``。

而 ``FluentWindow.addSubInterface`` 拿 ``objectName`` 当路由键，所以**页面本身**用
``RunPage`` / ``CoursesPage`` … 命名，``#PageRoot`` 落在页面内部的滚动内容上。
"""

from __future__ import annotations

from collections.abc import Iterable

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import FluentIcon, IconWidget


def mono_font(pixel_size: int = 11) -> QFont:
    """等宽字体（只给颜色的 ``#Muted`` 标签需要手动补族名）。"""
    font = QFont("Consolas")
    font.setPixelSize(pixel_size)
    return font


def make_card(object_name: str = "Card") -> QFrame:
    """建一张卡片；``object_name`` 取 ``Card`` / ``HeroCard`` / ``AddCard``。"""
    card = QFrame()
    card.setObjectName(object_name)
    return card


def make_label(
    text: str,
    object_name: str | None = None,
    *,
    font: QFont | None = None,
    alignment: Qt.AlignmentFlag | None = None,
    wrap: bool = False,
) -> QLabel:
    """建一个标签；``object_name`` 填主题 QSS 里的选择器名。"""
    label = QLabel(text)
    if object_name:
        label.setObjectName(object_name)
    if font is not None:
        label.setFont(font)
    if alignment is not None:
        label.setAlignment(alignment)
    label.setWordWrap(wrap)
    return label


def make_divider() -> QFrame:
    """1px 分隔线（``QFrame#Divider``）。"""
    divider = QFrame()
    divider.setObjectName("Divider")
    divider.setFixedHeight(1)
    return divider


def make_icon(icon: FluentIcon, size: int = 18) -> IconWidget:
    """固定尺寸的图标（颜色跟随主题）。"""
    widget = IconWidget(icon)
    widget.setFixedSize(size, size)
    return widget


def make_push_button(
    text: str, object_name: str, icon: FluentIcon | None = None
) -> QPushButton:
    """按主题契约建按钮：``#PrimaryButton`` / ``#SecondaryButton`` / ``#DangerButton``。"""
    button = QPushButton(text)
    button.setObjectName(object_name)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    if icon is not None:
        button.setIcon(icon.icon())
    return button


def make_section_card(title: str = "") -> tuple[QFrame, QVBoxLayout]:
    """建一张「分组卡片」：卡片 + 已排版好的纵向布局（行之间自己插分隔线）。"""
    card = make_card("Card")
    layout = QVBoxLayout(card)
    layout.setContentsMargins(20, 10, 20, 14)
    layout.setSpacing(0)
    if title:
        layout.addSpacing(6)
        layout.addWidget(make_label(title, "SectionKicker"))
        layout.addSpacing(4)
    return card, layout


def make_setting_row(label: str, desc: str, control: QWidget) -> QWidget:
    """一行设置：左「标题 + 说明」，右控件。"""
    row = QWidget()
    layout = QHBoxLayout(row)
    layout.setContentsMargins(0, 11, 0, 11)
    layout.setSpacing(24)

    text_column = QVBoxLayout()
    text_column.setSpacing(3)
    text_column.addWidget(make_label(label, "CardTitle"))
    text_column.addWidget(make_label(desc, "CardSubtitle"))
    layout.addLayout(text_column, 1)
    layout.addWidget(control, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
    return row


def add_rows(layout: QVBoxLayout, rows: Iterable[QWidget]) -> None:
    """按顺序塞设置行，行与行之间补 1px 分隔线。"""
    first = True
    for row in rows:
        if not first:
            layout.addWidget(make_divider())
        layout.addWidget(row)
        first = False


class Page(QScrollArea):
    """页面基类：可滚动 + ``#PageRoot`` 渐变底 + 标准页头。"""

    #: 页面唯一 objectName（FluentWindow 的导航路由键，不能重复）
    page_id: str = "Page"
    #: 页头标题（测试也拿它做断言）
    page_title: str = ""
    #: 页头副标题
    page_subtitle: str = ""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName(self.page_id)
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        self.root = QFrame()
        self.root.setObjectName("PageRoot")
        self.body = QVBoxLayout(self.root)
        self.body.setContentsMargins(30, 22, 36, 36)
        self.body.setSpacing(16)
        self.body.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.setWidget(self.root)

        self.header = QWidget()
        header_layout = QHBoxLayout(self.header)
        header_layout.setContentsMargins(2, 2, 2, 4)
        header_layout.setSpacing(16)
        text_column = QVBoxLayout()
        text_column.setSpacing(4)
        self.title_label = make_label(self.page_title, "PageTitle")
        self.subtitle_label = make_label(self.page_subtitle, "PageSubtitle")
        text_column.addWidget(self.title_label)
        text_column.addWidget(self.subtitle_label)
        header_layout.addLayout(text_column, 1)
        self.header_actions = QHBoxLayout()
        self.header_actions.setSpacing(8)
        header_layout.addLayout(self.header_actions, 0)
        self.body.addWidget(self.header)

    def refresh_theme(self) -> None:
        """主题切换钩子：页面底色走 QSS 自动生效，自绘控件各自重写。"""


__all__ = [
    "Page",
    "add_rows",
    "make_card",
    "make_divider",
    "make_icon",
    "make_label",
    "make_push_button",
    "make_section_card",
    "make_setting_row",
    "mono_font",
]
