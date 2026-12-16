"""课程页（T28）：真实课程卡 + 当前账号的入口页。

数据来源只有一种：**真实事件流**（``core.events.CourseListEvent``，kind = ``course.list``）。

* 首屏是**空状态**：不再摆任何假课程（旧版那三张演示卡已删除），只有「还没有课程数据」
  和「刷新课程列表」；
* 点「刷新课程列表」→ ``worker.refresh_session()``：开学生端首页 → 读账号 → 采课程列表 →
  发 ``account.detected`` / ``course.list`` → 关浏览器；刷新期间按钮禁用、状态胶囊转圈；
* 每张卡显示课程名 / 分区徽章 / 进度条 + 百分比 / 「用这门课开始」：点了把该课的
  ``entry_url`` 写进 ``userdata/config.json`` 的 ``course_url`` 并请求切到运行页
  （**不自动开跑**，是否开跑由用户在运行页决定）；
* 顶部四个汇总 chip 跟着真实数据变（门课程 / 已完成 / 进行中 / 平均进度）。

为什么「刷新」要真的开浏览器：课程列表只在学生端首页（登录后）里渲染，没有公开接口；
这里复用内核的持久 profile 会话，所以刷新的就是「当前登录账号」看到的那份课表。
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any, Final

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import FluentIcon

from app.bus import EventBus
from app.components import StatusBadge
from app.config import AppConfig, load_config, save_config
from app.pages.base import (
    Page,
    make_card,
    make_icon,
    make_label,
    make_push_button,
    mono_font,
)

__all__ = [
    "COURSE_COLUMNS",
    "EMPTY_HINT",
    "EMPTY_TITLE",
    "IDLE_STATUS",
    "CoursesPage",
]

#: 空状态文案（没有真实 ``course.list`` 之前只显示这段，不显示任何假课程）。
EMPTY_TITLE: Final = "还没有课程数据"
EMPTY_HINT: Final = "点「刷新课程列表」：会打开学生端首页，读当前账号与正在读的课程"
#: 页头状态胶囊的初始文案。
IDLE_STATUS: Final = "未刷新课程列表"
#: 还没采到数据时 chip 的占位值（不拿 0 冒充「确实是 0 门课」）。
EMPTY_VALUE: Final = "—"
#: 课程卡列数：侧栏常驻展开后内容区只有 ~750px，两列是可读性上限。
COURSE_COLUMNS: Final = 2


class _ClickableFrame(QFrame):
    """可点的卡片（``#AddCard`` 那种「整块都能点」的交互）。"""

    clicked = Signal()

    def mouseReleaseEvent(self, event: Any) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mouseReleaseEvent(event)


class CoursesPage(Page):
    """课程页：订阅 ``course.list`` 渲染真实课程卡，并可一键刷新。"""

    page_id = "CoursesPage"
    page_title = "课程"
    page_subtitle = "课程链接、课型识别与学习进度"

    #: 用户点了某张卡的「用这门课开始」（载荷 = 学习页 URL）
    start_course_requested = Signal(str)
    #: 用户点了「添加课程链接」卡（由主窗口切到设置页）
    add_course_requested = Signal()

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        bus: EventBus | None = None,
        worker_factory: Any = None,
        config_path: Path | str | None = None,
    ) -> None:
        """``bus`` 与运行页共用一条事件总线；``worker_factory`` 懒创建（点刷新才建线程）。"""
        super().__init__(parent)
        self._config_path = config_path
        self.bus = bus if bus is not None else EventBus(self)
        self._worker_factory = worker_factory
        self._worker: Any = None
        #: 当前渲染的课程（``core.events.CourseSummary`` 或任何有同名属性的对象）
        self._courses: list[Any] = []
        #: 最近一次「用这门课开始」写进配置的 URL（测试/调试用）
        self.last_course_url: str | None = None

        self.status_badge = StatusBadge(IDLE_STATUS, state="info", pill=True)
        self.header_actions.addWidget(self.status_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        self.refresh_button = make_push_button(
            "刷新课程列表", "SecondaryButton", FluentIcon.SYNC
        )
        self.refresh_button.clicked.connect(self.refresh_courses)
        self.header_actions.addWidget(self.refresh_button)

        self.body.addLayout(self._build_summary())
        self.empty_card = self._build_empty_card()
        self.body.addWidget(self.empty_card)

        self._grid_host = QWidget()
        self._grid = QGridLayout(self._grid_host)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setSpacing(16)
        for column in range(COURSE_COLUMNS):
            self._grid.setColumnStretch(column, 1)
        self.body.addWidget(self._grid_host)
        self.body.addStretch(1)

        #: 课程卡（``course.list`` 一台一张；测试断言用它）
        self.course_cards: list[QFrame] = []
        #: 每张卡的「用这门课开始」按钮（顺序与 ``course_cards`` 一致）
        self.use_buttons: list[QPushButton] = []
        self._render_empty_state()
        self.bus.subscribe(self._on_event)

    # ---------- 版式 ----------

    def _build_summary(self) -> QHBoxLayout:
        """四个汇总 chip：门课程 / 已完成 / 进行中 / 平均进度（没数据时全是「—」）。"""
        row = QHBoxLayout()
        row.setSpacing(12)
        self.summary_chips: list[QFrame] = []
        self.summary_values: list[Any] = []
        for _value, label in (
            ("—", "门课程"),
            ("—", "已完成"),
            ("—", "进行中"),
            ("—", "平均进度"),
        ):
            chip = make_card("Card")
            chip_layout = QHBoxLayout(chip)
            chip_layout.setContentsMargins(16, 10, 16, 10)
            chip_layout.setSpacing(9)
            value_label = make_label("—", "StatValue")
            chip_layout.addWidget(value_label)
            chip_layout.addWidget(make_label(label, "StatLabel"))
            self.summary_chips.append(chip)
            self.summary_values.append(value_label)
            row.addWidget(chip, 0)
        row.addStretch(1)
        return row

    def _build_empty_card(self) -> QFrame:
        """空状态卡：一句人话 + 一个「刷新课程列表」按钮（不摆假课程）。"""
        card = make_card("Card")
        card.setMinimumHeight(200)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(20, 22, 20, 22)
        layout.setSpacing(8)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(make_icon(FluentIcon.EDUCATION, 24), 0, Qt.AlignmentFlag.AlignHCenter)
        title = make_label(EMPTY_TITLE, "CardTitle")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(title)
        hint = make_label(EMPTY_HINT, "CardSubtitle")
        hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(hint)
        self.empty_refresh_button = make_push_button(
            "刷新课程列表", "PrimaryButton", FluentIcon.SYNC
        )
        self.empty_refresh_button.clicked.connect(self.refresh_courses)
        holder = QHBoxLayout()
        holder.addStretch(1)
        holder.addWidget(self.empty_refresh_button)
        holder.addStretch(1)
        layout.addSpacing(6)
        layout.addLayout(holder)
        return card

    def _build_add_card(self) -> QFrame:
        """虚线「添加课程链接」卡：点了去设置页填 URL（这类课不一定在首页列表里）。"""
        card = _ClickableFrame()
        card.setObjectName("AddCard")
        card.setMinimumHeight(176)
        card.setCursor(Qt.CursorShape.PointingHandCursor)
        card.clicked.connect(self.add_course_requested.emit)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(8)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(make_icon(FluentIcon.ADD, 22), 0, Qt.AlignmentFlag.AlignHCenter)
        title = make_label("添加课程链接", "CardTitle")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(title)
        hint = make_label("列表里没有的课，可以直接粘播放页 URL", "CardSubtitle")
        hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(hint)
        return card

    # ---------- 真实数据 ----------

    def _on_event(self, event: object) -> None:
        """事件入口（主线程）：只认 ``course.list``，其余一律忽略（运行页负责别的）。"""
        kind = str(getattr(event, "kind", "") or "")
        if kind != "course.list":
            return
        try:
            self.set_courses(
                list(getattr(event, "courses", ()) or ()),
                source=getattr(event, "source", None),
            )
        except Exception as err:  # 渲染再离谱也不把界面拖垮
            self._set_status(f"课程列表渲染失败：{type(err).__name__}", "error")

    def set_courses(self, courses: Sequence[Any], *, source: str | None = None) -> None:
        """把课程列表渲染成卡片（空列表 = 渲染空状态，不保留旧卡片）。"""
        self._courses = [course for course in courses if self._course_name(course)]
        self._rebuild_grid()
        self._update_summary()
        if self._courses:
            self._set_status(f"共 {len(self._courses)} 门课", "ok")
        elif source:
            self._set_status("首页上没有正在读的课程", "info")
        else:
            self._set_status(IDLE_STATUS, "info")

    @property
    def course_names(self) -> list[str]:
        """当前卡片上的课程名（顺序即渲染顺序）。"""
        return [self._course_name(course) for course in self._courses]

    @staticmethod
    def _course_name(course: Any) -> str:
        """课程名（没有 / 空串的卡片会被丢掉，不渲染「未命名」）。"""
        return str(getattr(course, "name", "") or "").strip()

    def _rebuild_grid(self) -> None:
        """清空并重建卡片网格（最后一格永远留给「添加课程链接」）。"""
        while self._grid.count():
            item = self._grid.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        self.course_cards = []
        self.use_buttons = []
        if not self._courses:
            self._grid_host.hide()
            self.empty_card.show()
            return
        self.empty_card.hide()
        self._grid_host.show()
        for index, course in enumerate(self._courses):
            card = self._build_course_card(course)
            self.course_cards.append(card)
            row, column = divmod(index, COURSE_COLUMNS)
            self._grid.addWidget(card, row, column)
        self.add_card = self._build_add_card()
        row, column = divmod(len(self._courses), COURSE_COLUMNS)
        self._grid.addWidget(self.add_card, row, column)

    def _build_course_card(self, course: Any) -> QFrame:
        """一张真实课程卡：课程名 / 分区徽章 / 进度 / 「用这门课开始」。"""
        name = self._course_name(course)
        partition = str(getattr(course, "partition", "") or "未分区").strip()
        progress = getattr(course, "progress", None)
        entry_url = str(getattr(course, "entry_url", None) or "").strip()

        card = make_card("Card")
        card.setMinimumHeight(176)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)

        top = QHBoxLayout()
        top.setSpacing(10)
        title = make_label(name, "CardTitle")
        title.setWordWrap(True)
        top.addWidget(title, 1)
        top.addWidget(
            StatusBadge(partition, state="info"),
            0,
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop,
        )
        layout.addLayout(top)

        bar = QProgressBar()
        bar.setObjectName("Progress")
        bar.setRange(0, 100)
        bar.setValue(round(progress) if progress is not None else 0)
        bar.setTextVisible(False)
        bar.setFixedHeight(8)
        bar.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        layout.addWidget(bar)
        layout.addStretch(1)

        foot = QHBoxLayout()
        foot.setSpacing(8)
        progress_text = f"进度 {progress:.0f}%" if progress is not None else "进度未知"
        progress_label = make_label(progress_text, "Muted")
        progress_label.setFont(mono_font(11))
        foot.addWidget(progress_label, 1)
        use_button = make_push_button("用这门课开始", "PrimaryButton", FluentIcon.PLAY)
        use_button.setEnabled(bool(entry_url))
        if entry_url:
            use_button.setToolTip("把这门课的学习页链接写进配置并切到运行页（不自动开始）")
            use_button.clicked.connect(
                lambda _checked=False, url=entry_url: self._on_use_course(url)
            )
        else:
            use_button.setToolTip("这张卡没有可直接打开的学习页链接（需要在首页点卡片进入）")
        foot.addWidget(use_button, 0)
        self.use_buttons.append(use_button)
        layout.addLayout(foot)
        return card

    def _update_summary(self) -> None:
        """汇总 chip：门课程 / 已完成（100%）/ 进行中（<100%）/ 平均进度（只算读到的）。"""
        total = len(self._courses)
        known = [
            float(progress)
            for progress in (getattr(course, "progress", None) for course in self._courses)
            if progress is not None
        ]
        done = sum(1 for value in known if value >= 100.0)
        running = sum(1 for value in known if value < 100.0)
        average = f"{round(sum(known) / len(known))}%" if known else "—"
        values = (str(total), str(done), str(running), average)
        for label, value in zip(self.summary_values, values, strict=True):
            label.setText(value)

    def _render_empty_state(self) -> None:
        """首屏：只显示空状态卡 + 四个「—」chip。"""
        self._courses = []
        self._rebuild_grid()
        # 首屏是「还没采过」，所以 chip 用「—」而不是 0；采到空列表才是真的 0 门课。
        for label in self.summary_values:
            label.setText(EMPTY_VALUE)

    # ---------- 「用这门课开始」 ----------

    def _on_use_course(self, entry_url: str) -> None:
        """把学习页 URL 写进配置（``course_url``）并请求切到运行页；**不自动开跑**。"""
        url = (entry_url or "").strip()
        if not url:
            return
        current = load_config(self._config_path)
        saved = save_config(
            AppConfig(
                course_url=url,
                rate=current.rate,
                mode=current.mode,
                max_lessons=current.max_lessons,
                mute=current.mute,
            ),
            self._config_path,
        )
        self.last_course_url = url
        if saved:
            self._set_status("已选好课程，去「运行」页点开始", "ok")
        else:
            self._set_status("课程链接写入配置失败（见日志）", "error")
        self.start_course_requested.emit(url)

    # ---------- 刷新课程列表 ----------

    def refresh_courses(self) -> bool:
        """点「刷新课程列表」：请 worker 开一次会话读账号 + 课程列表。"""
        if self._busy:
            return False
        worker = self._ensure_worker()
        refresh = getattr(worker, "refresh_session", None)
        if not callable(refresh):
            self._set_status("当前内核不支持刷新课程列表", "warn")
            return False
        self._set_busy(True)
        self._set_status("正在打开学生端首页…", "running")
        started = bool(refresh())
        if not started:
            self._set_busy(False)
            self._set_status("正有一轮运行在跑，稍后再刷新", "warn")
        return started

    @property
    def _busy(self) -> bool:
        """是否正在刷新（刷新期间按钮禁用，避免连点开两个浏览器）。"""
        return not self.refresh_button.isEnabled()

    def _set_busy(self, busy: bool) -> None:
        self.refresh_button.setEnabled(not busy)
        self.empty_refresh_button.setEnabled(not busy)
        self.refresh_button.setText("正在刷新…" if busy else "刷新课程列表")

    def _set_status(self, text: str, state: str) -> None:
        """更新页头状态胶囊（文案 + 主题状态，自动 repolish）。"""
        self.status_badge.setText(text)
        self.status_badge.setState(state)

    def _ensure_worker(self) -> Any:
        """懒创建 worker（第一次点刷新才建；测试注入替身，绝不因此启动浏览器）。"""
        if self._worker is None:
            factory = self._worker_factory
            worker = factory() if factory is not None else self._default_worker()
            self._connect(worker, "refreshed", self._on_refreshed)
            self._connect(worker, "failed", self._on_worker_failed)
            self._worker = worker
        return self._worker

    @staticmethod
    def _connect(worker: Any, name: str, slot: Any) -> None:
        """尽力接一个信号（替身 worker 可以没有它；Qt 信号没有 connect 就直接跳过）。"""
        signal = getattr(worker, name, None)
        connect = getattr(signal, "connect", None)
        if callable(connect):
            connect(slot)

    def _default_worker(self) -> Any:
        """默认 worker：真线程实现（延迟导入，静态 UI 不拉起 Playwright）。"""
        from app.runner_worker import RunnerWorker

        return RunnerWorker(self.bus, parent=self)

    def _on_refreshed(self, ok: bool) -> None:
        """刷新结束：按钮恢复；成功时卡片由随后的 ``course.list`` 事件渲染。"""
        self._set_busy(False)
        # 失败时 worker 会先发 failed（人话错误），紧接着才是 refreshed(False)：
        # 这里别把那条错误文案盖成「没有完成」。
        if not ok and self.status_badge.property("state") != "error":
            self._set_status("刷新没有完成（被停止）", "warn")

    def _on_worker_failed(self, message: str) -> None:
        """worker 可读失败：只处理「刷新会话」那条，一轮运行的失败归运行页。"""
        worker = self._worker
        mode = str(getattr(worker, "mode", "") or "") if worker is not None else ""
        if mode not in ("", "refresh"):
            return
        self._set_busy(False)
        self._set_status(f"刷新失败：{message}", "error")
