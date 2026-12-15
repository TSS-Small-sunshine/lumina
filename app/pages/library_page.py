"""资料页（静态空状态）：上传入口 + 按课程分组占位 + RAG 问答占位。

本页**不实现任何功能**（需求 T6：先静态）：上传/解析/检索都要等 v1.0 的
K5/K6/K7。这里只把信息架构摆出来：

* 空状态卡：还没有资料 + 支持格式 + 单文件上限 + 主按钮「上传资料」；
* 左卡「按课程分组」：资料按课程自动归档的占位；
* 右卡「资料问答（RAG）」：问答必须带引用的占位输入。
"""

from __future__ import annotations

from typing import Final

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QGridLayout, QHBoxLayout, QVBoxLayout, QWidget
from qfluentwidgets import FluentIcon, LineEdit

from app.components import StatusBadge
from app.pages.base import (
    Page,
    make_card,
    make_divider,
    make_icon,
    make_label,
    make_push_button,
)

#: 按课程分组占位：课程名 / 资料数
COURSE_GROUPS: Final[tuple[tuple[str, str], ...]] = (
    ("中国饮食文化", "0 份"),
    ("人工智能与信息社会", "0 份"),
    ("大学生心理健康", "0 份"),
)


class LibraryPage(Page):
    """资料页：解析状态与带引用的问答（v1.0 才接功能）。"""

    page_id = "LibraryPage"
    page_title = "资料"
    page_subtitle = "课程资料、解析状态与带引用的问答"

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        self.header_actions.addWidget(
            StatusBadge("v1.0 提供", state="info"), 0, Qt.AlignmentFlag.AlignVCenter
        )

        self.empty_card = self._build_empty_state()
        self.body.addWidget(self.empty_card)

        grid = QGridLayout()
        grid.setSpacing(16)
        self.group_card = self._build_group_placeholder()
        self.qa_card = self._build_qa_placeholder()
        grid.addWidget(self.group_card, 0, 0)
        grid.addWidget(self.qa_card, 0, 1)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        self.body.addLayout(grid)

        note = make_label(
            "资料只在本地解析与索引；AI 默认关闭，启用后才调用你配置的接口。", "Muted"
        )
        self.body.addWidget(note)
        self.body.addStretch(1)

    def _build_empty_state(self) -> QFrame:
        card = make_card("Card")
        card.setMinimumHeight(220)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(32, 26, 32, 26)
        layout.setSpacing(10)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        layout.addWidget(make_icon(FluentIcon.FOLDER, 34), 0, Qt.AlignmentFlag.AlignHCenter)
        title = make_label("还没有资料", "CardTitle")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(title)
        hint = make_label(
            "支持 PDF / PPT / Word / MD / 图片，单文件 ≤ 50 MB", "CardSubtitle", wrap=True
        )
        hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(hint)
        layout.addSpacing(6)
        self.upload_button = make_push_button("上传资料", "PrimaryButton", FluentIcon.FOLDER_ADD)
        layout.addWidget(self.upload_button, 0, Qt.AlignmentFlag.AlignHCenter)
        return card

    def _build_group_placeholder(self) -> QFrame:
        card = make_card("Card")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(20, 14, 20, 16)
        layout.setSpacing(6)
        layout.addWidget(make_label("按课程分组", "CardTitle"))
        layout.addWidget(make_label("上传后按课程自动归档（v1.0）", "CardSubtitle"))
        layout.addWidget(make_divider())
        for index, (name, count) in enumerate(COURSE_GROUPS):
            if index:
                layout.addWidget(make_divider())
            row = QHBoxLayout()
            row.setSpacing(12)
            row.setContentsMargins(0, 8, 0, 8)
            row.addWidget(make_label(name, "Muted"), 1)
            row.addWidget(make_label(count, "CardSubtitle"), 0, Qt.AlignmentFlag.AlignRight)
            layout.addLayout(row)
        layout.addStretch(1)
        return card

    def _build_qa_placeholder(self) -> QFrame:
        card = make_card("Card")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(20, 14, 20, 16)
        layout.setSpacing(8)
        layout.addWidget(make_label("资料问答（RAG）", "CardTitle"))
        layout.addWidget(make_label("问答必须带引用；找不到出处时明说", "CardSubtitle"))
        layout.addWidget(make_divider())

        self.question_input = LineEdit()
        self.question_input.setObjectName("FormInput")
        self.question_input.setPlaceholderText("提问（v1.0 可用）")
        self.question_input.setClearButtonEnabled(True)
        self.question_input.setEnabled(False)
        layout.addWidget(self.question_input)

        ask_row = QHBoxLayout()
        ask_row.setSpacing(8)
        ask_row.addStretch(1)
        self.ask_button = make_push_button("提问", "SecondaryButton")
        self.ask_button.setEnabled(False)
        ask_row.addWidget(self.ask_button, 0)
        layout.addLayout(ask_row)
        layout.addStretch(1)
        return card


__all__ = ["COURSE_GROUPS", "LibraryPage"]
