"""资料页（布局壳，不接业务）：空状态 + 三行统计 + 检索框。

功能（上传 / 解析 / 索引 / 带引用的问答）由内核侧另做，本页只摆版式：
上传按钮、检索框、问答按钮都是**占位**（禁用或空回调），点了不会读盘、不会联网。

T30 版式（真机 1180×760 下只有空状态 + 三行统计 + 检索框，别把将来要用的版位先占死）：

* 空状态卡：还没有资料 + 支持格式 + 单文件上限 + 主按钮「上传资料」；
* 统计卡：三项真值占位（资料数 / 已解析 / 占用空间），compact 时 3 列变 2 列；
* 检索卡：检索框 + 「检索」按钮（v1.0 可用），旁边说明「答案必须带引用（RAG）」；
* 三档断点：compact 三块竖着堆，normal / wide 统计与检索左右排。
"""

from __future__ import annotations

from typing import Final

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QGridLayout, QHBoxLayout, QVBoxLayout, QWidget
from qfluentwidgets import FluentIcon, LineEdit

from app.components import StatBlock, StatusBadge
from app.components.breakpoints import (
    BP_COMPACT,
    ResponsivePage,
    layout_columns,
    place,
)
from app.pages.base import (
    Page,
    make_card,
    make_divider,
    make_icon,
    make_label,
    make_push_button,
)

#: 统计占位（数值, 标签, 提示）：真值等内核侧的解析/索引接进来再替换
STATS: Final[tuple[tuple[str, str, str], ...]] = (
    ("0", "资料数", "还没有上传"),
    ("0", "已解析", "等待解析"),
    ("0 MB", "占用空间", "只存本地"),
)


class LibraryPage(ResponsivePage, Page):
    """资料页：空状态 + 三项统计 + 检索框（v1.0 才接功能）。"""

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

        self.library_grid = QGridLayout()
        self.library_grid.setSpacing(16)
        self.stats_card = self._build_stats_card()
        self.search_card = self._build_search_card()
        place(self.library_grid, self.stats_card, 0, 0)
        place(self.library_grid, self.search_card, 0, 1)
        self.library_grid.setColumnStretch(0, 1)
        self.library_grid.setColumnStretch(1, 1)
        self.body.addLayout(self.library_grid)

        note = make_label(
            "资料只在本地解析与索引；AI 默认关闭，启用后才调用你配置的接口。",
            "Muted",
            wrap=True,
        )
        self.body.addWidget(note)
        self.body.addStretch(1)
        self.install_breakpoints()

    # ---------- 空状态 ----------

    def _build_empty_state(self) -> QFrame:
        card = make_card("Card")
        card.setMinimumHeight(210)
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
        self.upload_button = make_push_button(
            "上传资料", "PrimaryButton", FluentIcon.FOLDER_ADD
        )
        layout.addWidget(self.upload_button, 0, Qt.AlignmentFlag.AlignHCenter)
        return card

    # ---------- 三行统计 ----------

    def _build_stats_card(self) -> QFrame:
        """三项统计：compact 时 2 列（第三项落到第二行），其余 3 列。"""
        card = make_card("Card")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(20, 14, 20, 16)
        layout.setSpacing(6)
        layout.addWidget(make_label("资料统计", "CardTitle"))
        layout.addWidget(make_label("解析完成后自动更新（v1.0）", "CardSubtitle"))
        layout.addWidget(make_divider())
        layout.addSpacing(6)

        holder = QWidget(card)
        self.stats_grid = QGridLayout(holder)
        self.stats_grid.setContentsMargins(0, 0, 0, 0)
        self.stats_grid.setHorizontalSpacing(20)
        self.stats_grid.setVerticalSpacing(12)
        self.stats: list[StatBlock] = []
        for value, label, hint in STATS:
            block = StatBlock(value, label, hint=hint)
            self.stats.append(block)
        layout_columns(self.stats_grid, self.stats, 3)
        layout.addWidget(holder)
        layout.addStretch(1)
        return card

    # ---------- 检索框 ----------

    def _build_search_card(self) -> QFrame:
        card = make_card("Card")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(20, 14, 20, 16)
        layout.setSpacing(8)
        layout.addWidget(make_label("检索资料", "CardTitle"))
        layout.addWidget(
            make_label(
                "问答必须带引用（RAG）；找不到出处时明说，不编答案",
                "CardSubtitle",
                wrap=True,
            )
        )
        layout.addWidget(make_divider())

        self.search_input = LineEdit(card)
        self.search_input.setObjectName("FormInput")
        self.search_input.setPlaceholderText("检索资料 / 提问（v1.0 可用）")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.setEnabled(False)
        layout.addWidget(self.search_input)

        ask_row = QHBoxLayout()
        ask_row.setSpacing(8)
        ask_row.addStretch(1)
        self.search_button = make_push_button("检索", "SecondaryButton")
        self.search_button.setEnabled(False)
        ask_row.addWidget(self.search_button, 0)
        layout.addLayout(ask_row)
        layout.addStretch(1)
        return card

    # ---------- 自适应 ----------

    def apply_breakpoint(self, mode: str) -> None:
        """compact：统计 2 列 + 三块竖着堆；其余：统计 3 列 + 统计/检索左右排。"""
        compact = mode == BP_COMPACT
        layout_columns(self.stats_grid, self.stats, 2 if compact else 3)
        if compact:
            place(self.library_grid, self.stats_card, 0, 0)
            place(self.library_grid, self.search_card, 1, 0)
            self.library_grid.setColumnStretch(1, 0)
        else:
            place(self.library_grid, self.stats_card, 0, 0)
            place(self.library_grid, self.search_card, 0, 1)
            self.library_grid.setColumnStretch(1, 1)


__all__ = ["STATS", "LibraryPage"]
