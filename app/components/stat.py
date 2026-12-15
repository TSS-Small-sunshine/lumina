"""统计块：三行结构「大号数值 / 说明 / 强调提示」，用于运行页三项统计。

对应的主题契约是 ``cards.qss`` 的 ``QLabel#StatValue`` / ``QLabel#StatLabel``，
提示行走 ``main_window.qss`` 的 ``QLabel#AccentValue``（强调色 + 等宽）。
"""

from __future__ import annotations

from PySide6.QtGui import QFont
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget


class StatBlock(QWidget):
    """一项统计：``2h 24m`` / 今日已学 / ``+38 分钟``。"""

    def __init__(
        self,
        value: str = "—",
        label: str = "",
        *,
        hint: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(3)

        self.value_label = QLabel(value)
        self.value_label.setObjectName("StatValue")
        self.label_label = QLabel(label)
        self.label_label.setObjectName("StatLabel")
        layout.addWidget(self.value_label)
        layout.addWidget(self.label_label)

        self.hint_label: QLabel | None = None
        if hint:
            self.hint_label = QLabel(hint)
            self.hint_label.setObjectName("AccentValue")
            hint_font = QFont("Consolas")
            hint_font.setPixelSize(11)
            self.hint_label.setFont(hint_font)
            layout.addWidget(self.hint_label)

    def setValue(self, value: str) -> None:
        """更新数值文本。"""
        self.value_label.setText(value)

    def setHint(self, hint: str) -> None:
        """更新提示行；没有提示行时忽略。"""
        if self.hint_label is not None:
            self.hint_label.setText(hint)


__all__ = ["StatBlock"]
