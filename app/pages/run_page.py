"""运行页（静态版）：当前运行卡 + 分段控件 + 实时日志 + 最近运行。

版式照 ``_原型/ui-fluent/_截图/run-react-dark.png``：

* 页头：标题 + 副标题 + 右侧「运行中」胶囊；
* 当前运行卡（``#HeroCard``）：课程名 / 课型徽章 / 两条进度 / 进度环 / 三项统计 / 暂停·停止·跳过；
* 分段控件（当前运行 / 运行记录 / 定时计划）+ 打开日志目录 / 导出诊断包；
* 实时日志（``#LogPanel``，假日志、级别着色）；
* 最近运行表。

本页全部是假数据（需求 T6 要求先静态），没有任何内核/IO 调用。
"""

from __future__ import annotations

from typing import Final

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QProgressBar,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    FluentIcon,
    SegmentedWidget,
    SubtitleLabel,
    TransparentToolButton,
)

from app.components import LogPanel, ProgressRing, StatBlock, StatusBadge
from app.pages.base import (
    Page,
    make_card,
    make_divider,
    make_label,
    make_push_button,
    mono_font,
)

#: 假日志（与原型截图一致，级别覆盖 info/ok/warn）
FAKE_LOGS: Final[tuple[tuple[str, str, str], ...]] = (
    ("19:53:32", "info", "正在校验登录状态"),
    ("19:53:34", "ok", "登录状态 结果=复用凭证 剩余有效期=6 天"),
    ("19:53:41", "info", "正在加载播放页"),
    ("19:53:42", "ok", "课程目录 课型=融合共享课 课时=31 待学=12"),
    ("19:53:44", "info", "正在学习 2.3 传统节日的由来"),
    ("19:53:46", "info", "播放器 倍速=1.8 静音=开 音量=0"),
    ("19:54:10", "warn", "检测到课中弹题，已自动作答"),
    ("19:54:26", "info", "平台进度 12% 18% 25% 33% …"),
    ("19:56:02", "ok", "课时完成 平台进度=100% 用时=137s"),
    ("19:56:03", "info", "正在学习 2.4 二十四节气的智慧"),
    ("19:56:05", "warn", "进度落后于播放器，已回到 41% 继续"),
)

#: 最近运行（时间, 课程, 结果, 时长, 状态文案, 状态）
RECENT_RUNS: Final[tuple[tuple[str, str, str, str, str, str], ...]] = (
    ("今天 19:53", "中国饮食文化", "已完成 7 节", "42m", "进行中", "running"),
    ("昨天 22:10", "人工智能与信息社会", "44 / 44 全部完成", "1h 12m", "完成", "ok"),
    ("12-13 19:53", "中国饮食文化", "复习 31 节", "6m", "手动停止", "info"),
)

#: 当前运行卡里的三项统计（数值, 标签, 提示）
HERO_STATS: Final[tuple[tuple[str, str, str], ...]] = (
    ("2h 24m", "今日已学", "+38 分钟"),
    ("12", "待学课时", "预计 96 分钟"),
    ("42m", "本次运行", "已完成 7 节"),
)



class RunPage(Page):
    """运行页：一眼看懂「现在在干什么」。"""

    page_id = "RunPage"
    page_title = "运行"
    page_subtitle = "当前课程、运行记录与定时计划"

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        self.status_pill = StatusBadge("● 运行中 · 00:42:18", state="running", pill=True)
        self.header_actions.addWidget(self.status_pill, 0, Qt.AlignmentFlag.AlignVCenter)

        self.hero_card = self._build_hero()
        self.body.addWidget(self.hero_card)
        self.body.addLayout(self._build_toolbar())

        self.log_panel = self._build_log_panel()
        self.body.addWidget(self.log_panel)

        self.recent_card = self._build_recent_card()
        self.body.addWidget(self.recent_card)

        # 内容比窗口矮时把多余高度留在底部，别让卡片被拉长（页面基类用了 AlignTop，
        # 但 QBoxLayout 在全部 stretch=0 时仍会把多余空间摊给各控件）
        self.body.addStretch(1)

    # ---------- 当前运行卡 ----------

    def _build_hero(self) -> QFrame:
        card = make_card("HeroCard")
        layout = QHBoxLayout(card)
        layout.setContentsMargins(26, 22, 26, 22)
        layout.setSpacing(30)

        left = QVBoxLayout()
        left.setSpacing(8)
        left.addWidget(make_label("正在运行", "SectionKicker"))
        self.course_title = SubtitleLabel("中国饮食文化")
        self.course_title.setObjectName("HeroTitle")
        left.addWidget(self.course_title)

        meta = QHBoxLayout()
        meta.setSpacing(10)
        self.course_badge = StatusBadge("融合共享课", state="running")
        meta.addWidget(self.course_badge)
        meta.addWidget(make_label("2.4 二十四节气的智慧", "Muted"))
        meta.addStretch(1)
        left.addLayout(meta)
        left.addSpacing(12)

        lesson_row, self.lesson_bar = self._progress_row("本节进度", 68, "68%")
        course_row, self.course_bar = self._progress_row("课程进度", 61, "19 / 31")
        left.addLayout(lesson_row)
        left.addLayout(course_row)
        layout.addLayout(left, 3)

        ring_column = QVBoxLayout()
        ring_column.addStretch(1)
        self.ring = ProgressRing(61, caption="总进度")
        ring_column.addWidget(self.ring, 0, Qt.AlignmentFlag.AlignCenter)
        ring_column.addStretch(1)
        layout.addLayout(ring_column, 0)

        right = QVBoxLayout()
        right.setSpacing(16)
        stats_row = QHBoxLayout()
        stats_row.setSpacing(20)
        self.stats: list[StatBlock] = []
        for value, label, hint in HERO_STATS:
            block = StatBlock(value, label, hint=hint)
            self.stats.append(block)
            stats_row.addWidget(block, 1)
        right.addLayout(stats_row)
        right.addStretch(1)

        buttons_row = QHBoxLayout()
        buttons_row.setSpacing(9)
        # FluentIcon.PAUSE 在本机图标字体里缺字（渲染成两个方框），PAUSE_BOLD 才是两条竖杠
        self.pause_button = make_push_button("暂停", "PrimaryButton", FluentIcon.PAUSE_BOLD)
        self.stop_button = make_push_button("停止", "SecondaryButton", FluentIcon.CANCEL)
        self.skip_button = make_push_button("跳过本节", "SecondaryButton", FluentIcon.CHEVRON_RIGHT)
        buttons_row.addWidget(self.pause_button)
        buttons_row.addWidget(self.stop_button)
        buttons_row.addWidget(self.skip_button)
        buttons_row.addStretch(1)
        right.addLayout(buttons_row)
        layout.addLayout(right, 3)
        return card

    def _progress_row(
        self, caption: str, value: int, value_text: str
    ) -> tuple[QHBoxLayout, QProgressBar]:
        """一行「说明 + 进度条 + 数值」。"""
        row = QHBoxLayout()
        row.setSpacing(10)
        caption_label = make_label(caption, "Muted")
        caption_label.setFixedWidth(64)
        bar = QProgressBar()
        bar.setObjectName("Progress")
        bar.setRange(0, 100)
        bar.setValue(value)
        bar.setTextVisible(False)
        bar.setFixedHeight(8)
        bar.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        value_label = make_label(value_text, "Value")
        value_label.setFixedWidth(62)
        value_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(caption_label, 0, Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(bar, 1)
        row.addWidget(value_label, 0, Qt.AlignmentFlag.AlignVCenter)
        return row, bar

    # ---------- 分段控件 ----------

    def _build_toolbar(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(6)
        self.tabs = SegmentedWidget()
        self.tabs.addItem("current", "当前运行", lambda: None)
        self.tabs.addItem("history", "运行记录", lambda: None)
        self.tabs.addItem("plan", "定时计划", lambda: None)
        self.tabs.setCurrentItem("current")
        row.addWidget(self.tabs)
        row.addStretch(1)
        self.open_logs_button = TransparentToolButton(FluentIcon.FOLDER)
        self.open_logs_button.setToolTip("打开日志目录")
        row.addWidget(self.open_logs_button)
        self.export_button = make_push_button("导出诊断包", "SecondaryButton", FluentIcon.DOWNLOAD)
        row.addWidget(self.export_button)
        return row

    # ---------- 日志与最近运行 ----------

    def _build_log_panel(self) -> LogPanel:
        panel = LogPanel(
            title="实时日志",
            hint="logs/run-20261215-1953.log",
            footer_left="已订阅内核事件流 · JSONL",
            footer_right="1,284 行 · 自动滚动",
            body_height=290,
        )
        for time_text, level, message in FAKE_LOGS:
            panel.append(level, message, time_text)
        return panel

    def _build_recent_card(self) -> QFrame:
        card = make_card("Card")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(20, 14, 20, 16)
        layout.setSpacing(6)

        head = QHBoxLayout()
        head.addWidget(make_label("最近运行", "CardTitle"), 1)
        count_label = make_label("近 7 天 · 3 次", "Muted")
        count_label.setFont(mono_font(11))
        head.addWidget(count_label, 0, Qt.AlignmentFlag.AlignRight)
        layout.addLayout(head)
        layout.addWidget(make_divider())

        for time_text, course, result, duration, state_text, state in RECENT_RUNS:
            row = QHBoxLayout()
            row.setSpacing(12)
            time_label = make_label(time_text, "Muted")
            time_label.setFont(mono_font(11))
            time_label.setFixedWidth(110)
            row.addWidget(time_label, 0, Qt.AlignmentFlag.AlignVCenter)
            row.addWidget(make_label(course, "CardTitle"), 1)
            row.addWidget(make_label(result, "Muted"), 0, Qt.AlignmentFlag.AlignVCenter)
            duration_label = make_label(duration, "Value")
            duration_label.setFixedWidth(70)
            duration_label.setAlignment(
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
            )
            row.addWidget(duration_label, 0)
            row.addWidget(StatusBadge(state_text, state=state), 0, Qt.AlignmentFlag.AlignRight)
            layout.addLayout(row)
        return card


__all__ = ["FAKE_LOGS", "HERO_STATS", "RECENT_RUNS", "RunPage"]
