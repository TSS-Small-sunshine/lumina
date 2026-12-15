"""课程页（静态版）：汇总条 + 课程卡 + 添加课程卡。

版式照 ``_原型/ui-fluent/_截图/courses-react-light.png``：
顶部四个汇总 chip，下面三列课程卡（课型 / 进度 / 待学节数 / 记录·开始），
最后一张虚线「添加课程链接」卡（``#AddCard``）。全部假数据。
"""

from __future__ import annotations

from typing import Final

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QProgressBar,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import FluentIcon

from app.components import StatusBadge
from app.pages.base import (
    Page,
    make_card,
    make_icon,
    make_label,
    make_push_button,
    mono_font,
)

#: 假课程数据：名称 / 课型 / 已完成 / 总课时 / 状态文案 / 徽章状态 / 平台域名
COURSES: Final[tuple[dict[str, object], ...]] = (
    {
        "name": "中国饮食文化",
        "type": "融合共享课",
        "done": 19,
        "total": 31,
        "state": "学习中",
        "badge": "running",
        "host": "wisdom-mooc.zhihuishu.com",
    },
    {
        "name": "人工智能与信息社会",
        "type": "智慧共享课",
        "done": 44,
        "total": 44,
        "state": "已完成",
        "badge": "ok",
        "host": "wisdom-mooc.zhihuishu.com",
    },
    {
        "name": "大学生心理健康",
        "type": "翻转课",
        "done": 3,
        "total": 18,
        "state": "待开始",
        "badge": "info",
        "host": "wisdom-mooc.zhihuishu.com",
    },
)

#: 汇总 chip：数值 / 说明
SUMMARY: Final[tuple[tuple[str, str], ...]] = (
    ("3", "门课程"),
    ("66", "已完成课时"),
    ("27", "待学课时"),
    ("约 3h 40m", "预计剩余"),
)


class CoursesPage(Page):
    """课程页：课程链接、课型识别与学习进度。"""

    page_id = "CoursesPage"
    page_title = "课程"
    page_subtitle = "课程链接、课型识别与学习进度"

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        self.start_all_button = make_push_button("全部开始", "PrimaryButton", FluentIcon.PLAY)
        self.header_actions.addWidget(self.start_all_button)

        self.body.addLayout(self._build_summary())
        self.body.addLayout(self._build_grid())
        self.body.addStretch(1)

    def _build_summary(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(12)
        self.summary_chips: list[QFrame] = []
        for value, label in SUMMARY:
            chip = make_card("Card")
            chip_layout = QHBoxLayout(chip)
            chip_layout.setContentsMargins(16, 10, 16, 10)
            chip_layout.setSpacing(9)
            chip_layout.addWidget(make_label(value, "StatValue"))
            chip_layout.addWidget(make_label(label, "StatLabel"))
            self.summary_chips.append(chip)
            row.addWidget(chip, 0)
        row.addStretch(1)
        return row

    def _build_grid(self) -> QGridLayout:
        # 两列布局：原型在 1440 宽下是四列，但侧栏常驻展开后内容区只有 ~750px，
        # 四列会把卡片压到不可读，这里改成 2×2（3 张课程卡 + 1 张添加卡）
        columns = 2
        grid = QGridLayout()
        grid.setSpacing(16)
        self.course_cards: list[QFrame] = []
        for index, course in enumerate(COURSES):
            card = self._build_course_card(course)
            self.course_cards.append(card)
            row, column = divmod(index, columns)
            grid.addWidget(card, row, column)
        self.add_card = self._build_add_card()
        add_row, add_column = divmod(len(COURSES), columns)
        grid.addWidget(self.add_card, add_row, add_column)
        for column in range(columns):
            grid.setColumnStretch(column, 1)
        return grid

    def _build_course_card(self, course: dict[str, object]) -> QFrame:
        card = make_card("Card")
        card.setMinimumHeight(176)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)

        top = QHBoxLayout()
        top.setSpacing(10)
        top.addWidget(make_label(str(course["name"]), "CardTitle"), 1)
        badge = StatusBadge(str(course["state"]), state=str(course["badge"]))
        top.addWidget(badge, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop)
        layout.addLayout(top)

        layout.addWidget(make_label(f'{course["type"]} · {course["host"]}', "CardSubtitle"))

        done = int(course["done"])
        total = int(course["total"])
        bar = QProgressBar()
        bar.setObjectName("Progress")
        bar.setRange(0, 100)
        bar.setValue(round(done / total * 100) if total else 0)
        bar.setTextVisible(False)
        bar.setFixedHeight(8)
        bar.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        layout.addWidget(bar)
        layout.addStretch(1)

        foot = QHBoxLayout()
        foot.setSpacing(8)
        count_label = make_label(f"{done} / {total} 节 · 待学 {total - done}", "Muted")
        count_label.setFont(mono_font(11))
        foot.addWidget(count_label, 1)
        record_button = make_push_button("记录", "SecondaryButton", FluentIcon.HISTORY)
        start_button = make_push_button("开始", "PrimaryButton", FluentIcon.PLAY)
        foot.addWidget(record_button, 0)
        foot.addWidget(start_button, 0)
        layout.addLayout(foot)
        return card

    def _build_add_card(self) -> QFrame:
        card = make_card("AddCard")
        card.setMinimumHeight(176)
        card.setCursor(Qt.CursorShape.PointingHandCursor)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(8)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(make_icon(FluentIcon.ADD, 22), 0, Qt.AlignmentFlag.AlignHCenter)
        title = make_label("添加课程链接", "CardTitle")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(title)
        hint = make_label("支持 5 类智慧树课型", "CardSubtitle")
        hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(hint)
        return card


__all__ = ["COURSES", "SUMMARY", "CoursesPage"]
