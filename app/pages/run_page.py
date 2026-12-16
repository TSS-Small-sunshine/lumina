"""运行页：真实事件流驱动的运行看板（T6 静态版 → T25 接线 → T27 进度 → T30 重排）。

版式照 原型/ui-fluent/截图/run-react-dark.png，数据来源只有一种：**真实事件流**。

T30 重排（真机 1180×760 下右侧被裁、一张卡塞太多信息）：

* **顶部状态条**（`#StatusBar`）只放「当前课程 + 状态胶囊 + 本次运行计时 + 四个按钮」，
  窄窗口下按钮换行成 2×2，宽屏下与课程名同一行；
* **主区**拆成两张卡：进度卡（进度环 + 课程进度 + 本节进度 + 两个关键统计）与实时日志。
  wide（>1500）左右分栏，normal / compact 上下叠——1180 下绝不出现横向滚动条；
  进度环在三档里都跟进度信息左右排（竖排会让卡片高到把日志挤出 760 的屏幕）；
* **统计只留两个真值**：「今日已学」读 :mod:`app.history`（今天跑过的轮次累加），
  「待学课时」读目录；「本次运行」这种与进度环语义重复的第三块去掉了，
  本轮时长改由状态条里的计时显示；
* **最近运行**改成真表格，数据来自 `userdata/history.json`（run.finished 落一条），
  首屏没有历史就是「暂无记录」，不再有静态假数据；
* 未开始时有引导文案（`EMPTY_HINT`），不是一块空白。

事件 → 界面的映射（需求 T25 / T27 验收口径）：

================ ==========================================================
kind             界面动作
================ ==========================================================
catalog.detected 课程名、课型徽章、课时总数；进度环 / 课程进度 = completed_count，
                 「待学课时」= pending_count（旧事件没这两个字段时退回 0 / lesson_count）
lesson.start     当前课时与序号（第 N 节 · 标题）、本节进度归零、清空平台读数
lesson.progress  本节进度条 / 百分比 = platform_progress，附「平台 x% · mm:ss / mm:ss」
lesson.retry     日志 WARN
lesson.done      完成数 +1（课程进度环前进）、本节进度 100%、日志 OK
lesson.failed    失败计数 +1（待学不扣，失败数写 hint）、状态「有课时失败」、日志 ERROR
overlay.detected / human.required  自动处理成功 / resolved → INFO（恢复「运行中」）；
                 只有 await_human / rule_answer_failed 才 WARN +「需要你处理」
course.done      按 stopped_reason 映射状态（有失败课时 → warn「已完成 · 有 N 节失败」）
run.finished     按 stopped_reason 落准确结束态（completed→已完成；user_stopped→已停止；
                 fatal_error / unsupported / auth_lost→「运行失败」error；time_limit→到时），
                 停表、往 history 追加一条并刷新「最近运行」；线程收尾的 stop_detail 就地展示
================ ==========================================================

按钮接线（T30 未改动，契约照旧；UI-03 文案统一为「跳过下一节」）：

* 「开始」→ 读 app.config（设置页「运行」分组落盘的 userdata/config.json）→
  校验课程链接非空 → worker.start_run(course_url, rate, mute, max_lessons, mode)；
  被拒 / 惰性失败时清掉「正在启动浏览器…」占位、停表、按钮回到可点（UI-02）。
* 「暂停 / 继续」→ worker.request_pause() / request_resume()，文案随状态切换；
* 「停止」→ worker.request_stop()，「跳过下一节」→ worker.request_skip()（课时边界生效）。

worker 是一个替身友好的对象（只要带 started / finished / failed 信号和上面几个
方法即可），真正的线程实现见 app.runner_worker.RunnerWorker；静态页面与测试都不会
因此启动浏览器。
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Final

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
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

from app.bus import EventBus
from app.components import LogPanel, ProgressRing, StatBlock, StatusBadge
from app.components.breakpoints import (
    BP_COMPACT,
    BP_WIDE,
    ResponsivePage,
    layout_columns,
    place,
)
from app.components.records import QuizArchivePanel, ReportPanel, resolve_data_path
from app.config import AppConfig, load_config
from app.diagnostics import (
    DiagnosticsResult,
    DiagnosticsSources,
    build_diagnostics_zip,
)
from app.history import (
    RunRecord,
    append_run,
    iso_now,
    parse_time,
    recent,
    resolve_history_path,
    today_stats,
)
from app.history import load as load_history
from app.history import save as save_history
from app.pages.base import (
    Page,
    make_card,
    make_divider,
    make_label,
    make_push_button,
    mono_font,
)
from app.paths import log_dir
from core.events import StopReason

#: 空闲态文案（首屏不显示任何假课程 / 假日志；点「开始」后由真实事件填充）
IDLE_COURSE_TITLE: Final = "未开始"

#: 启动中的占位课程名（不是真课程名，落历史时不要写进去）
STARTING_COURSE_TITLE: Final = "正在启动浏览器…"

#: 未开始时的引导文案（空状态不留白）
EMPTY_HINT: Final = (
    "还没有开始运行：先到「设置 → 运行」粘贴课程链接，再点上方「开始」。"
    "课程目录、课时进度与实时日志会在运行中自动填入。"
)

#: 「最近运行」显示几行（history 里留住 200 条，页面只露最近几次）
RECENT_LIMIT: Final = 5

#: 运行页的分段视图路由键（前三个是运行视图，后两个是 T32 新增的记录视图）
TAB_CURRENT: Final = "current"
TAB_HISTORY: Final = "history"
TAB_PLAN: Final = "plan"
TAB_QUIZ: Final = "quiz"
TAB_REPORT: Final = "report"
#: 全部分段视图（顺序即界面顺序）
TABS: Final[tuple[str, ...]] = (TAB_CURRENT, TAB_HISTORY, TAB_PLAN, TAB_QUIZ, TAB_REPORT)

#: 运行页内部状态机（按钮可用性 / 文案都按它判断）
STATE_IDLE: Final = "idle"
STATE_STARTING: Final = "starting"
STATE_RUNNING: Final = "running"
STATE_PAUSED: Final = "paused"
STATE_STOPPING: Final = "stopping"

#: 正在跑（含启动/停止中）的三种状态：这时不允许再点「开始」
ACTIVE_STATES: Final[frozenset[str]] = frozenset(
    {STATE_STARTING, STATE_RUNNING, STATE_PAUSED, STATE_STOPPING}
)

#: 结束原因（core.RunStopCause 与 core.events.StopReason 的并集）→ (状态胶囊文案, 状态)。
#: run.finished 带的是 StopReason；线程收尾 RunState.stop_cause 更细（能区分连续失败 / 空计划）。
STOP_VIEW_LABELS: Final[dict[str, tuple[str, str]]] = {
    "completed": ("● 已完成", "ok"),
    "user_stopped": ("● 已停止", "info"),
    "browser_closed": ("● 已停止 · 浏览器被关闭", "info"),
    "time_limit": ("● 已停止 · 到达时长上限", "info"),
    "consecutive_failures": ("● 运行失败 · 连续失败", "error"),
    "unsupported": ("● 运行失败 · 课型未支持", "error"),
    "fatal_error": ("● 运行失败", "error"),
    "auth_lost": ("● 运行失败 · 登录态失效", "error"),
    "no_courses": ("● 未运行 · 没有课程链接", "warn"),
    "empty_plan": ("● 未运行 · 没有待学课时", "warn"),
}

#: 历史徽章（最近运行表格）的短文案（状态列宽只有 56px）。
STOP_BADGE_LABELS: Final[dict[str, tuple[str, str]]] = {
    "completed": ("完成", "ok"),
    "user_stopped": ("停止", "info"),
    "browser_closed": ("停止", "info"),
    "time_limit": ("到时", "info"),
    "consecutive_failures": ("失败", "error"),
    "unsupported": ("失败", "error"),
    "fatal_error": ("失败", "error"),
    "auth_lost": ("失败", "error"),
    "no_courses": ("未完成", "warn"),
    "empty_plan": ("未完成", "warn"),
}


def cause_text(cause: object) -> str:
    """StopReason / RunStopCause / 普通字符串 → 小写值（None / 空 → 空串）。"""
    if cause is None:
        return ""
    value = getattr(cause, "value", cause)
    return str(value or "").strip().lower()


def describe_stop(cause: object, *, failed: int = 0) -> tuple[str, str]:
    """结束原因 → (状态胶囊文案, 状态)。

    completed 但本轮有失败课时时不再给绿色 ok（改成 warn「已完成 · 有 N 节失败」）；
    连续失败 / 致命失败 / 未支持 / 空计划都落 error 或 warn，并在页面上附 stop_detail。
    """
    text = cause_text(cause)
    if text == "completed" and failed > 0:
        return f"● 已完成 · 有 {failed} 节失败", "warn"
    return STOP_VIEW_LABELS.get(text, ("● 已结束", "info"))


def history_badge(cause: object, *, failed: int = 0) -> tuple[str, str]:
    """历史记录的 stop_cause → (徽章短文案, 徽章状态)；旧记录（None）也不把失败说成完成。"""
    text = cause_text(cause)
    if text == "completed":
        return ("有失败", "warn") if failed > 0 else ("完成", "ok")
    if text in STOP_BADGE_LABELS:
        return STOP_BADGE_LABELS[text]
    return ("未完成", "warn") if failed > 0 else ("完成", "ok")


def format_span(seconds: float) -> str:
    """秒 → 分钟粒度的人话时长（统计块用：2m / 1h 12m）。"""
    total = int(max(seconds, 0.0))
    minutes = total // 60
    if minutes < 60:
        return f"{minutes}m"
    hours, rest = divmod(minutes, 60)
    return f"{hours}h {rest:02d}m"


def format_clock(seconds: float) -> str:
    """秒 → 播放器式时钟（02:31 / 1:02:03；状态条计时与进度读数里用）。"""
    total = int(max(seconds, 0.0))
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes:02d}:{secs:02d}"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}"


def short_url(url: str, width: int = 56) -> str:
    """课程链接太长时截断（日志一行能放下；完整链接在设置页）。"""
    text = (url or "").strip()
    return text if len(text) <= width else text[: width - 1] + "…"


class RunPage(ResponsivePage, Page):
    """运行页：一眼看懂「现在在干什么」，并且按钮真的能开/停一轮运行。"""

    page_id = "RunPage"
    page_title = "运行"
    page_subtitle = "当前课程、运行记录与定时计划"

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        bus: EventBus | None = None,
        worker_factory: Callable[[], Any] | None = None,
        config_path: Path | str | None = None,
        history_path: Path | str | None = None,
        quiz_archive_path: Path | str | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        """bus 与运行页共用（主窗口装配）；worker_factory 懒创建，第一次点「开始」才调。

        `clock` 是「本次运行」计时用的时间源（默认 `time.monotonic`；测试注入虚拟时钟，
        这样计时递增 / 停表可以确定性地断言，不用真等一秒）。

        `history_path` / `quiz_archive_path` 省略时跟着 `config_path` 走（测试注入临时配置
        → 历史与归档也进临时目录），三个都省略才是用户数据目录里的那份。
        """
        super().__init__(parent)
        #: 配置文件路径（None = userdata/config.json；测试注入临时文件）
        self._config_path = config_path
        #: 运行历史文件路径（与配置文件同目录：测试不会污染真实 userdata）
        self._history_path = resolve_history_path(history_path, config_path=config_path)
        #: 弹题归档路径（同上，跟着配置文件走）
        self._quiz_path = (
            Path(quiz_archive_path)
            if quiz_archive_path is not None
            else resolve_data_path("quiz-archive.jsonl", config_path)
        )
        #: 事件总线（不传就自己建一个，页面也能单独用/单独测）
        self.bus = bus if bus is not None else EventBus(self)
        self._worker_factory = worker_factory
        self._worker: Any = None
        #: 页面状态机（idle / starting / running / paused / stopping）
        self._state = STATE_IDLE
        self._lesson_total = 0
        self._done = 0
        self._failed = 0
        #: 目录基线：已完成数 / 本次计划待学数（catalog.detected 的 completed_count / pending_count）
        self._completed_base = 0
        self._pending_total = 0
        #: 本轮的真实信息（落 history 用）：课型 / 计划节数 / 模式 / 开始时刻
        self._platform_id: str | None = None
        self._planned_lessons = 0
        self._run_mode = "learn"
        self._run_started_wall: datetime | None = None
        self._last_config: AppConfig = AppConfig()
        #: 这一轮的 run.finished 是否已经往 history 追加过一条（worker 收尾时据此更正 stop_cause）
        self._history_recorded_for_run = False
        #: 最近一次 lesson.progress 的平台读数（None = 本轮还没读到，不拿 0 冒充）
        self._platform_progress: float | None = None
        #: 今日汇总缓存（history 读盘只发生在启动 / 收尾，不在每秒 tick 里）
        self._today = today_stats(path=self._history_path)
        #: 「本次运行」计时用的时间源（测试注入虚拟时钟）
        self._clock: Callable[[], float] = clock or time.monotonic
        self._run_started_mono: float | None = None
        self._elapsed_frozen: float | None = None
        self._worker_failed_during_start = False
        #: kind -> 处理函数（kind 是 core.events 冻结词汇，字符串分发不怕类型混用）
        self._handlers: dict[str, Callable[[Any], None]] = {
            "session.started": self._on_session_started,
            "auth.probe": self._on_auth_probe,
            "catalog.detected": self._on_catalog_detected,
            "lesson.start": self._on_lesson_start,
            "lesson.progress": self._on_lesson_progress,
            "lesson.retry": self._on_lesson_retry,
            "lesson.done": self._on_lesson_done,
            "lesson.failed": self._on_lesson_failed,
            "overlay.detected": self._on_overlay_detected,
            "human.required": self._on_human_required,
            "course.done": self._on_course_done,
            "run.finished": self._on_run_finished,
            # 主窗口 / 课程页消费的事件：运行页只登记成 no-op，不把整段 pydantic repr 灌进日志
            "account.detected": self._on_ignored_event,
            "course.list": self._on_ignored_event,
        }

        #: 首屏是空状态（没有真实运行前不显示「运行中」的假状态）
        self.status_pill = StatusBadge("● 未开始", state="info", pill=True)
        self.status_card = self._build_status_card()
        self.body.addWidget(self.status_card)

        self.main_area = QWidget()
        self.main_grid = QGridLayout(self.main_area)
        self.main_grid.setContentsMargins(0, 0, 0, 0)
        self.main_grid.setHorizontalSpacing(16)
        self.main_grid.setVerticalSpacing(16)
        self.progress_card = self._build_progress_card()
        self.log_panel = self._build_log_panel()
        place(self.main_grid, self.progress_card, 0, 0)
        place(self.main_grid, self.log_panel, 1, 0)
        self.body.addWidget(self.main_area)

        self.body.addWidget(self._build_toolbar())

        self.recent_card = self._build_recent_card()
        self.body.addWidget(self.recent_card)

        # T32：弹题归档 / 学习报告放在同一页的两个 tab（不新增导航，也不改运行视图）
        self.quiz_panel = QuizArchivePanel(
            self, config_path=config_path, archive_path=self._quiz_path
        )
        self.report_panel = ReportPanel(
            self,
            config_path=config_path,
            history_path=self._history_path,
            archive_path=self._quiz_path,
        )
        self.quiz_panel.hide()
        self.report_panel.hide()
        self.body.addWidget(self.quiz_panel)
        self.body.addWidget(self.report_panel)

        # 内容比窗口矮时把多余高度留在底部，别让卡片被拉长（页面基类用了 AlignTop，
        # 但 QBoxLayout 在全部 stretch=0 时仍会把多余空间摊给各控件）
        self.body.addStretch(1)

        self._elapsed_timer = QTimer(self)
        self._elapsed_timer.setInterval(1000)
        self._elapsed_timer.timeout.connect(self.tick)
        self._set_run_controls(False)
        self._refresh_history_views()
        self._update_timer()
        # T32：分段视图切换 + 记录面板的回调（放最后接，构造期切 tab 时面板已就绪）
        self.tabs.currentItemChanged.connect(self._on_tab_changed)
        self.quiz_panel.exported.connect(self._on_export_done)
        self.report_panel.exported.connect(self._on_export_done)
        self.report_panel.generated.connect(self._on_report_generated)
        self.export_button.clicked.connect(lambda: self.export_diagnostics())
        self.open_logs_button.clicked.connect(self.open_logs_dir)
        # 订阅放最后：首屏空状态不会被事件处理干扰
        self.bus.subscribe(self._on_event)
        # 三档断点（宽窗口左右分栏，窄窗口上下叠；1180 下不允许横向滚动）
        self.install_breakpoints()

    # ---------- 对外属性 ----------

    @property
    def state(self) -> str:
        """页面运行状态（idle / starting / running / paused / stopping）。"""
        return self._state

    @property
    def worker(self) -> Any:
        """当前 worker（懒创建；测试可注入替身）。"""
        return self._worker

    @property
    def history_path(self) -> Path:
        """运行历史文件路径（测试/诊断用）。"""
        return self._history_path

    # ---------- 顶部状态条 ----------

    def _build_status_card(self) -> QFrame:
        """顶部状态条：当前课程 + 状态胶囊 + 本次运行计时 + 四个按钮（窄宽换行）。"""
        card = make_card("StatusBar")
        self.status_grid = QGridLayout(card)
        self.status_grid.setContentsMargins(24, 18, 24, 18)
        self.status_grid.setHorizontalSpacing(18)
        self.status_grid.setVerticalSpacing(12)
        self.status_grid.setColumnStretch(0, 1)

        # 左：当前课程（kicker + 课程名 + 课型 / 课时 / 平台读数）
        title_box = QWidget(card)
        title_layout = QVBoxLayout(title_box)
        title_layout.setContentsMargins(0, 0, 0, 0)
        title_layout.setSpacing(6)
        title_layout.addWidget(make_label("当前课程", "SectionKicker"))
        # 首屏空状态：没有真实事件前不显示任何假课程名
        self.course_title = SubtitleLabel(IDLE_COURSE_TITLE, title_box)
        self.course_title.setObjectName("HeroTitle")
        title_layout.addWidget(self.course_title)

        meta_row = QHBoxLayout()
        meta_row.setSpacing(10)
        self.course_badge = StatusBadge("空闲", state="info")
        meta_row.addWidget(self.course_badge)
        #: 当前课时与序号（lesson.start 更新成「第 N 节 · 标题」）
        self.lesson_label = make_label("等待开始", "Muted")
        #: 平台读数（lesson.progress 更新成「平台 62% · 06:12 / 10:00」；空闲时为空）
        self.platform_label = make_label("", "Muted")
        # 课时名可能很长：允许换行，别把它顶成横向滚动条
        self.lesson_label.setWordWrap(True)
        self.platform_label.setWordWrap(True)
        meta_row.addWidget(self.lesson_label, 1)
        meta_row.addWidget(self.platform_label, 0)
        title_layout.addLayout(meta_row)
        # 结束原因 / 启动失败原因（stop_detail、worker failed 消息）就地显示，不只藏在日志里
        self.stop_detail_label = make_label("", "Muted", wrap=True)
        self.stop_detail_label.setObjectName("StopDetail")
        self.stop_detail_label.setVisible(False)
        title_layout.addWidget(self.stop_detail_label)
        self.status_title_box = title_box

        # 右：状态胶囊 + 本次运行计时
        meta_box = QWidget(card)
        meta_layout = QHBoxLayout(meta_box)
        meta_layout.setContentsMargins(0, 0, 0, 0)
        meta_layout.setSpacing(14)
        meta_layout.addWidget(self.status_pill, 0, Qt.AlignmentFlag.AlignVCenter)
        timer_box = QWidget(meta_box)
        timer_layout = QVBoxLayout(timer_box)
        timer_layout.setContentsMargins(0, 0, 0, 0)
        timer_layout.setSpacing(2)
        timer_layout.addWidget(make_label("本次运行", "StatusCaption"))
        self.elapsed_label = make_label("00:00", "TimerValue")
        timer_layout.addWidget(self.elapsed_label)
        meta_layout.addWidget(timer_box, 0, Qt.AlignmentFlag.AlignVCenter)
        self.status_meta_box = meta_box

        # 下：四个按钮（compact 时 2×2 换行）
        self.button_box = QWidget(card)
        self.button_grid = QGridLayout(self.button_box)
        self.button_grid.setContentsMargins(0, 0, 0, 0)
        self.button_grid.setHorizontalSpacing(9)
        self.button_grid.setVerticalSpacing(9)
        # 开始：读设置页配置 → worker.start_run（静态首屏也留着，点了才真正起线程）
        self.start_button = make_push_button("开始", "PrimaryButton", FluentIcon.PLAY)
        # FluentIcon.PAUSE 在本机图标字体里缺字（渲染成两个方框），PAUSE_BOLD 才是两条竖杠
        self.pause_button = make_push_button("暂停", "PrimaryButton", FluentIcon.PAUSE_BOLD)
        self.stop_button = make_push_button("停止", "SecondaryButton", FluentIcon.CANCEL)
        # 文案与实际语义统一：core 在课时边界消费 skip，跳过的是「下一节」（不是立刻中止本节）。
        self.skip_button = make_push_button(
            "跳过下一节", "SecondaryButton", FluentIcon.CHEVRON_RIGHT
        )
        self.skip_button.setToolTip(
            "当前课时结束后跳过下一节（课时边界生效，不算失败）；已是最后一节时不生效"
        )
        self.start_button.clicked.connect(self.start_run)
        self.pause_button.clicked.connect(self._on_pause_clicked)
        self.stop_button.clicked.connect(self._on_stop_clicked)
        self.skip_button.clicked.connect(self._on_skip_clicked)
        self.action_buttons: list[QWidget] = [
            self.start_button,
            self.pause_button,
            self.stop_button,
            self.skip_button,
        ]
        layout_columns(self.button_grid, self.action_buttons, 4)

        place(self.status_grid, title_box, 0, 0)
        place(
            self.status_grid,
            meta_box,
            0,
            1,
            alignment=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
        )
        place(
            self.status_grid,
            self.button_box,
            1,
            0,
            column_span=2,
            alignment=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
        )
        return card

    # ---------- 进度卡 ----------

    def _build_progress_card(self) -> QFrame:
        """进度卡：进度环 + 课程进度 + 本节进度 + 两个关键统计（+ 空状态引导）。"""
        card = make_card("HeroCard")
        self.progress_grid = QGridLayout(card)
        self.progress_grid.setContentsMargins(24, 20, 24, 20)
        self.progress_grid.setHorizontalSpacing(24)
        self.progress_grid.setVerticalSpacing(14)
        self.progress_grid.setColumnStretch(1, 1)

        self.ring = ProgressRing(0, caption="总进度")

        info = QWidget(card)
        info_layout = QVBoxLayout(info)
        info_layout.setContentsMargins(0, 0, 0, 0)
        info_layout.setSpacing(12)
        # 首尾各一个弹簧：wide 模式下卡片被日志撑高，进度信息居中而不是贴顶留一大块空
        info_layout.addStretch(1)
        info_layout.addWidget(make_label("运行进度", "SectionKicker"))

        course_row, self.course_bar, self.course_value_label = self._progress_row(
            "课程进度", 0, "0 / 0"
        )
        lesson_row, self.lesson_bar, self.lesson_value_label = self._progress_row(
            "本节进度", 0, "0%"
        )
        info_layout.addLayout(course_row)
        info_layout.addLayout(lesson_row)

        # 两项统计（都是真值）：今日已学读 history，待学课时读目录。
        self.stats: list[StatBlock] = []
        stats_holder = QWidget(info)
        self.stats_grid = QGridLayout(stats_holder)
        self.stats_grid.setContentsMargins(0, 0, 0, 0)
        self.stats_grid.setHorizontalSpacing(20)
        self.stats_grid.setVerticalSpacing(8)
        for value, label, hint in (
            ("0m", "今日已学", "历史记录"),
            ("—", "待学课时", "等待目录"),
        ):
            block = StatBlock(value, label, hint=hint)
            self.stats.append(block)
        layout_columns(self.stats_grid, self.stats, 2)
        info_layout.addWidget(stats_holder)

        # 空状态引导（未开始时显示，跑起来就隐藏）
        self.empty_hint = make_label(EMPTY_HINT, "EmptyHint", wrap=True)
        info_layout.addWidget(self.empty_hint)
        info_layout.addStretch(1)
        self.progress_info = info

        place(
            self.progress_grid,
            self.ring,
            0,
            0,
            alignment=Qt.AlignmentFlag.AlignCenter,
        )
        place(self.progress_grid, info, 0, 1)
        return card

    def _progress_row(
        self, caption: str, value: int, value_text: str
    ) -> tuple[QHBoxLayout, QProgressBar, QLabel]:
        """一行「说明 + 进度条 + 数值」，返回 (行, 进度条, 数值标签)。"""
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
        return row, bar, value_label

    # ---------- 日志与工具条 ----------

    def _build_log_panel(self) -> LogPanel:
        """实时日志面板：首屏为空，只显示真实内核事件（没有假日志）。

        T30：头部的折叠按钮让日志能收起来——窄窗口里先把纵向空间让给进度卡。
        """
        return LogPanel(
            title="实时日志",
            hint="logs/（运行后生成）",
            footer_left="已订阅内核事件流 · JSONL",
            footer_right="0 行 · 自动滚动",
            body_height=300,
            collapsible=True,
        )

    def _build_toolbar(self) -> QWidget:
        """工具条：分段视图 + 「打开日志目录 / 导出诊断包」（窄宽换行，别被裁）。"""
        holder = QWidget()
        self.toolbar_grid = QGridLayout(holder)
        self.toolbar_grid.setContentsMargins(0, 0, 0, 0)
        self.toolbar_grid.setHorizontalSpacing(10)
        self.toolbar_grid.setVerticalSpacing(8)
        self.toolbar_grid.setColumnStretch(0, 1)

        # 包一层：网格给的是「整格宽度」，分段控件要按自己的宽度靠左，不能被拉长
        tabs_holder = QWidget(holder)
        tabs_layout = QHBoxLayout(tabs_holder)
        tabs_layout.setContentsMargins(0, 0, 0, 0)
        tabs_layout.setSpacing(0)
        self.tabs = SegmentedWidget(tabs_holder)
        for route_key, caption in (
            (TAB_CURRENT, "当前运行"),
            (TAB_HISTORY, "运行记录"),
            (TAB_PLAN, "定时计划"),
            (TAB_QUIZ, "弹题归档"),
            (TAB_REPORT, "学习报告"),
        ):
            self.tabs.addItem(route_key, caption, lambda: None)
        self.tabs.setCurrentItem(TAB_CURRENT)
        tabs_layout.addWidget(self.tabs, 0, Qt.AlignmentFlag.AlignLeft)
        tabs_layout.addStretch(1)
        self.toolbar_tabs = tabs_holder

        actions = QWidget(holder)
        actions_layout = QHBoxLayout(actions)
        actions_layout.setContentsMargins(0, 0, 0, 0)
        actions_layout.setSpacing(9)
        self.open_logs_button = TransparentToolButton(FluentIcon.FOLDER, actions)
        self.open_logs_button.setToolTip("打开日志目录")
        self.export_button = make_push_button(
            "导出诊断包", "SecondaryButton", FluentIcon.DOWNLOAD
        )
        actions_layout.addWidget(self.open_logs_button, 0, Qt.AlignmentFlag.AlignVCenter)
        actions_layout.addWidget(self.export_button, 0, Qt.AlignmentFlag.AlignVCenter)
        self.toolbar_actions = actions

        place(self.toolbar_grid, self.toolbar_tabs, 0, 0)
        place(
            self.toolbar_grid,
            actions,
            0,
            1,
            alignment=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
        )
        return holder

    # ---------- 最近运行（真表格，数据来自 history） ----------

    def _build_recent_card(self) -> QFrame:
        """最近运行：首屏「暂无记录」，run.finished 往 history 追加后刷新。"""
        card = make_card("Card")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(20, 14, 20, 16)
        layout.setSpacing(6)

        head = QHBoxLayout()
        head.addWidget(make_label("最近运行", "CardTitle"), 1)
        self.recent_count_label = make_label("近 7 天 · 0 次", "Muted")
        self.recent_count_label.setFont(mono_font(11))
        head.addWidget(self.recent_count_label, 0, Qt.AlignmentFlag.AlignRight)
        layout.addLayout(head)
        layout.addWidget(make_divider())
        layout.addWidget(self._build_recent_header())
        layout.addWidget(make_divider())

        #: 真实运行记录行（history 里一条一个；recent_rows 供测试断言）
        self.recent_rows: list[QWidget] = []
        self.recent_body = QVBoxLayout()
        self.recent_body.setSpacing(6)
        layout.addLayout(self.recent_body)
        self.recent_empty_label = make_label("暂无记录", "Muted")
        self.recent_body.addWidget(self.recent_empty_label)
        return card

    @staticmethod
    def _recent_columns() -> tuple[int, int, int]:
        """最近运行表格的列宽（时间 / 用时 / 状态），课程列吃剩余宽度。"""
        return (86, 68, 56)

    def _build_recent_header(self) -> QWidget:
        """表格表头（时间 / 课程 / 结果 / 用时 / 状态）。"""
        header = QWidget()
        row = QHBoxLayout(header)
        row.setContentsMargins(0, 2, 0, 2)
        row.setSpacing(12)
        time_width, duration_width, state_width = self._recent_columns()
        time_label = make_label("时间", "TableHeader")
        time_label.setFixedWidth(time_width)
        row.addWidget(time_label)
        row.addWidget(make_label("课程", "TableHeader"), 1)
        row.addWidget(make_label("结果", "TableHeader"))
        duration_label = make_label("用时", "TableHeader")
        duration_label.setFixedWidth(duration_width)
        duration_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        row.addWidget(duration_label)
        state_label = make_label("状态", "TableHeader")
        state_label.setFixedWidth(state_width)
        state_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        row.addWidget(state_label)
        return header

    def _recent_row(self, record: RunRecord) -> QWidget:
        """一条历史记录 → 一行表格（时间 / 课程 / 结果 / 用时 / 状态胶囊）。"""
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        time_width, duration_width, state_width = self._recent_columns()

        time_label = make_label(self._time_text(record.started_at), "Muted")
        time_label.setFont(mono_font(11))
        time_label.setFixedWidth(time_width)
        layout.addWidget(time_label, 0, Qt.AlignmentFlag.AlignVCenter)

        course = record.course_title or "未命名课程"
        layout.addWidget(make_label(course, "CardTitle"), 1)

        result = f"{record.completed} 节完成"
        if record.failed:
            result += f" · {record.failed} 节失败"
        layout.addWidget(make_label(result, "Muted"), 0, Qt.AlignmentFlag.AlignVCenter)

        duration_label = make_label(format_span(record.duration_s), "Value")
        duration_label.setFixedWidth(duration_width)
        duration_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        layout.addWidget(duration_label, 0)

        badge_text, badge_state = history_badge(record.stop_cause, failed=record.failed)
        badge = StatusBadge(badge_text, state=badge_state)
        badge.setFixedWidth(state_width)
        layout.addWidget(badge, 0, Qt.AlignmentFlag.AlignRight)
        return row

    def _refresh_history_views(self) -> None:
        """按 history 重刷「最近运行」与「今日已学」（启动、开跑、收尾各一次）。"""
        self._today = today_stats(path=self._history_path)
        for row in self.recent_rows:
            self.recent_body.removeWidget(row)
            row.setParent(None)
            row.deleteLater()
        self.recent_rows.clear()

        records = recent(RECENT_LIMIT, self._history_path)
        for record in records:
            row = self._recent_row(record)
            self.recent_body.addWidget(row)
            self.recent_rows.append(row)
        self.recent_empty_label.setVisible(not records)
        self.recent_count_label.setText(f"近 7 天 · {self._recent_week_count()} 次")
        self._update_stats()

    def _recent_week_count(self) -> int:
        """最近 7 天（按 started_at 本地时区）的轮次；不再拿「最近 5 条」冒充 7 天。"""
        now = datetime.now().astimezone()
        cutoff = now - timedelta(days=7)
        count = 0
        for record in load_history(self._history_path):
            started = parse_time(record.started_at)
            if started is not None and cutoff <= started <= now + timedelta(minutes=1):
                count += 1
        return count

    def _record_history(self, event: Any) -> None:
        """run.finished → 往 history 追加一条（历史是「真跑过」的唯一证据）。"""
        lessons_done = int(getattr(event, "lessons_done", 0) or 0)
        lessons_failed = int(getattr(event, "lessons_failed", 0) or 0)
        duration = float(getattr(event, "duration_s", 0.0) or 0.0)
        stopped_reason = cause_text(getattr(event, "stopped_reason", ""))
        course = self.course_title.text().strip()
        if course in (IDLE_COURSE_TITLE, STARTING_COURSE_TITLE, ""):
            course = ""
        started = self._run_started_wall or datetime.now().astimezone()
        finished = getattr(event, "ts", None)
        if not isinstance(finished, datetime):
            finished = datetime.now().astimezone()
        record = RunRecord(
            started_at=iso_now(started),
            mode=self._run_mode,
            course_title=course or None,
            platform_id=self._platform_id,
            finished_at=iso_now(finished),
            planned=self._planned_lessons,
            completed=lessons_done,
            failed=lessons_failed,
            stop_cause=stopped_reason or None,
            duration_s=duration or self._elapsed_s(),
        )
        self._history_recorded_for_run = append_run(record, self._history_path) is not None
        self._refresh_history_views()

    def _sync_history_stop_cause(self, new_cause: str) -> None:
        """worker 收尾的 state.stop_cause 比 run.finished 的 StopReason 更细，把刚写的那条同步。

        core 把 EMPTY_PLAN / NO_COURSES 折成 StopReason.COMPLETED、把 CONSECUTIVE_FAILURES
        折成 FATAL_ERROR；拿到细粒度 stop_cause 后更正刚追加的历史记录，徽章才不会说「完成」。
        """
        if not new_cause or not self._history_recorded_for_run:
            return
        records = load_history(self._history_path)
        if not records:
            return
        last = records[-1]
        if last.stop_cause == new_cause:
            self._history_recorded_for_run = False
            return
        updated = RunRecord(
            started_at=last.started_at,
            mode=last.mode,
            course_title=last.course_title,
            platform_id=last.platform_id,
            finished_at=last.finished_at,
            planned=last.planned,
            completed=last.completed,
            failed=last.failed,
            stop_cause=new_cause,
            duration_s=last.duration_s,
        )
        if save_history([*records[:-1], updated], self._history_path):
            self._history_recorded_for_run = False
            self._refresh_history_views()

    @staticmethod
    def _time_text(started_at: str) -> str:
        """ISO 时间 → 「今天 HH:MM」/「MM-DD HH:MM」（本机时区）。"""
        local: datetime | None = None
        try:
            local = datetime.fromisoformat(started_at).astimezone()
        except (TypeError, ValueError):
            local = None
        if local is None:
            return "—"
        if local.date() == datetime.now().astimezone().date():
            return f"今天 {local:%H:%M}"
        return f"{local:%m-%d %H:%M}"

    # ---------- 按钮：开始 / 暂停 / 继续 / 停止 / 跳过 ----------

    def start_run(self) -> bool:
        """点「开始」：先校验课程链接 → 让 worker 受理 → 成功后才切到「启动中」。

        UI-02：被拒（worker 忙）或启动即失败时不清空上一轮显示、不留下「正在启动浏览器…」
        和仍在走的计时器，按钮要立刻回到可再点。
        """
        if self._state in ACTIVE_STATES:
            return False
        config = load_config(self._config_path)
        if not config.course_url:
            self._set_status("● 未开始 · 缺少课程链接", "warn")
            self._set_stop_detail(
                "请到「设置 → 运行」填写以 http:// 或 https:// 开头的课程播放页 URL。"
            )
            self._log(
                "error",
                "无法开始：课程链接为空或不是 http(s) 链接。请到「设置 → 运行」填写课程播放页 URL。",
            )
            return False
        worker = self._ensure_worker()
        self._worker_failed_during_start = False
        started = worker.start_run(
            course_url=config.course_url,
            rate=config.rate,
            mute=config.mute,
            max_lessons=config.max_lessons,
            mode=config.mode,
        )
        if not started:
            if not self._worker_failed_during_start:
                # 被拒（worker 正忙）：回滚到可重试的空闲态（之前没改过页面显示，只需清占位 / 停表）。
                self._recover_after_start_refused()
                self._set_status("● 没有开始", "warn")
                self._log(
                    "warn",
                    "没能启动：worker 正忙（例如正在刷新课程列表），请稍后再点「开始」。",
                )
            return False
        # 成功受理后才清掉上一轮显示并进入「启动中」；被拒不抹掉上一轮的真实课程与日志。
        self._reset_for_run(config)
        return True

    def _on_pause_clicked(self) -> None:
        """暂停 / 继续（同一个按钮，文案切换）。"""
        if self._state == STATE_RUNNING:
            self._request_worker("request_pause")
            self._state = STATE_PAUSED
            self.pause_button.setText("继续")
            self._set_status("● 已暂停", "warn")
            self._log("info", "已请求暂停：当前课时会在几秒内收尾，继续后重入这一节")
        elif self._state == STATE_PAUSED:
            self._request_worker("request_resume")
            self._state = STATE_RUNNING
            self.pause_button.setText("暂停")
            self._set_status("● 运行中", "running")
            self._log("info", "已请求继续：重新进入当前课时（平台进度保留）")

    def _on_stop_clicked(self) -> None:
        """停止：课时内即时生效（当前课时优雅收尾），整轮以「已停止」结束。"""
        if self._state not in ACTIVE_STATES:
            return
        self._request_worker("request_stop")
        self._state = STATE_STOPPING
        self.pause_button.setEnabled(False)
        self._set_status("● 正在停止…", "warn")
        self._log("warn", "已请求停止：当前课时收尾后结束本轮（不计失败）")

    def _on_skip_clicked(self) -> None:
        """跳过下一节（课时边界生效，不算失败）。"""
        if self._state not in ACTIVE_STATES:
            return
        self._request_worker("request_skip")
        self._log("info", "已请求跳过下一节")

    def _request_worker(self, method_name: str) -> None:
        """调 worker 的线程安全方法（worker 还没建成时静默忽略）。"""
        worker = self._worker
        method = getattr(worker, method_name, None)
        if callable(method):
            method()

    def _recover_after_start_refused(self) -> None:
        """worker 拒收：停在可重试的空闲态（停表、按钮恢复、清掉启动占位）。"""
        self._elapsed_timer.stop()
        self._state = STATE_IDLE
        self._set_run_controls(False)
        self._clear_starting_placeholder()
        self._update_timer()
        self._update_stats()

    def _clear_starting_placeholder(self) -> None:
        """把「正在启动浏览器… / 准备中」这组占位清回空闲态（不覆盖已有的真实课程）。"""
        if (
            self.course_title.text().strip() == STARTING_COURSE_TITLE
            or self.course_badge.text().strip() == "准备中"
        ):
            self.course_title.setText(IDLE_COURSE_TITLE)
            self.course_badge.setText("空闲")
            self.course_badge.setState("info")
            self.lesson_label.setText("等待开始")
            self.platform_label.setText("")
            self._platform_progress = None
            self._set_bar(self.lesson_bar, self.lesson_value_label, 0, "0%")
            self._set_bar(self.course_bar, self.course_value_label, 0, "0 / 0")
            self.ring.setValue(0)

    # ---------- worker 装配与生命周期信号 ----------

    def _ensure_worker(self) -> Any:
        """懒创建 worker：第一次点「开始」才建线程（静态页面完全碰不到 Playwright）。"""
        if self._worker is None:
            factory = self._worker_factory
            worker = factory() if factory is not None else self._default_worker()
            worker.started.connect(self._on_worker_started)
            worker.finished.connect(self._on_worker_finished)
            worker.failed.connect(self._on_worker_failed)
            self._worker = worker
        return self._worker

    def _default_worker(self) -> Any:
        """默认 worker：真线程实现（延迟导入，避免静态 UI 拉起 Playwright 依赖）。"""
        from app.runner_worker import RunnerWorker

        return RunnerWorker(self.bus, parent=self)

    def _on_worker_started(self) -> None:
        """线程起跑（QThread 内置 started）：确认进入运行态。"""
        # 课程页的「刷新课程列表」用的是同一个 worker（T28）：那不是一轮运行，别切状态
        if str(getattr(self._worker, "mode", "run") or "run") != "run":
            return
        if self._state in (STATE_IDLE, STATE_STARTING):
            self._mark_running()

    def _on_worker_finished(self, state: object) -> None:
        """一轮真正收尾（线程结束）：放开按钮，按 stop_cause / stop_detail 落最终文案。"""
        self._elapsed_timer.stop()
        self._elapsed_frozen = self._elapsed_s()
        self._state = STATE_IDLE
        self._set_run_controls(False)
        self._update_timer()
        self._update_stats()
        if state is None:
            self._set_status("● 已停止", "info")
            self._log("info", "本轮在启动阶段被停止：没有进入课时播放")
            return
        cause = getattr(state, "stop_cause", None)
        failed = int(getattr(state, "lessons_failed", 0) or 0)
        text, state_name = describe_stop(cause, failed=failed)
        self._set_status(text, state_name)
        self._sync_history_stop_cause(cause_text(cause))
        detail = str(getattr(state, "stop_detail", "") or "").strip()
        if detail:
            self._set_stop_detail(detail)
            level = "error" if state_name == "error" else ("warn" if state_name == "warn" else "info")
            self._log(level, f"结束原因：{detail}")

    def _on_worker_failed(self, message: str) -> None:
        """异常/可读失败：落 ERROR 日志 + 「运行失败」胶囊，按钮回到可重试状态。"""
        # 「刷新课程列表」失败归课程页（同一个 worker，见 RunnerWorker.mode）：
        # 这里只留一行 WARN，不把运行态改成「运行失败」。
        if str(getattr(self._worker, "mode", "run") or "run") != "run":
            self._log("warn", f"刷新会话失败：{message}")
            return
        self._worker_failed_during_start = True
        self._elapsed_timer.stop()
        self._elapsed_frozen = self._elapsed_s()
        self._state = STATE_IDLE
        self._set_run_controls(False)
        # 启动阶段失败时把「正在启动浏览器… / 准备中」清回空闲，别让页面继续假装在启动。
        self._clear_starting_placeholder()
        self._update_timer()
        self._update_stats()
        self._set_status("● 运行失败", "error")
        self._set_stop_detail(message)
        self._log("error", f"运行失败：{message}")

    # ---------- 事件流 ----------

    def _on_ignored_event(self, event: object) -> None:
        """运行页不展示的事件（主窗口 / 课程页消费）：不往日志面板倒 pydantic repr。"""
        return None

    def _on_event(self, event: object) -> None:
        """事件入口（主线程）：按 kind 分发；未知 kind 只记一行 INFO，绝不抛。"""
        kind = str(getattr(event, "kind", "") or "")
        handler = self._handlers.get(kind)
        if handler is None:
            self._log("info", f"事件 {kind}：{event}")
            return
        try:
            handler(event)
        except Exception as err:  # 事件处理再离谱也不允许把 UI 拖垮
            self._log("warn", f"处理事件 {kind} 出错（已忽略）：{type(err).__name__}: {err}")

    def _on_session_started(self, event: Any) -> None:
        browser = str(getattr(event, "browser", "") or "系统浏览器")
        headless = bool(getattr(event, "headless", False))
        self._mark_running()
        self._log("info", f"浏览器已启动：{browser}（headless={headless}）")

    def _on_auth_probe(self, event: Any) -> None:
        valid = bool(getattr(event, "valid", False))
        note = str(getattr(event, "note", "") or "")
        text = "登录态有效" if valid else "登录态需要处理"
        if note:
            text += f"：{note}"
        self._log("info", text)

    def _on_catalog_detected(self, event: Any) -> None:
        total = max(int(getattr(event, "lesson_count", 0) or 0), 0)
        completed = max(int(getattr(event, "completed_count", 0) or 0), 0)
        pending = max(int(getattr(event, "pending_count", 0) or 0), 0)
        # 旧事件（T27 之前没有这两个字段）：退回「全部课时都是待学」的旧口径。
        if completed == 0 and pending == 0 and total > 0:
            pending = total
        self._lesson_total = total
        self._completed_base = min(completed, total) if total > 0 else completed
        self._pending_total = min(pending, total) if total > 0 else pending
        title = str(getattr(event, "course_title", "") or "").strip() or "未知课程"
        platform = str(getattr(event, "platform_id", "") or "").strip() or "未知课型"
        self._platform_id = platform
        self.course_title.setText(title)
        self.course_badge.setText(platform)
        self.course_badge.setState("running")
        self._mark_running()
        self._update_course_progress()
        self._update_stats()
        self._log(
            "info",
            f"课程目录：{title} · 课型 {platform} · 共 {self._lesson_total} 节 · "
            f"已完成 {self._completed_base} / 待学 {self._pending_total}",
        )

    def _on_lesson_start(self, event: Any) -> None:
        index = int(getattr(event, "lesson_index", 0) or 0)
        title = str(getattr(event, "lesson_title", "") or "")
        self.lesson_label.setText(f"第 {index + 1} 节 · {title}")
        self._platform_progress = None
        self.platform_label.setText("")
        self._set_bar(self.lesson_bar, self.lesson_value_label, 0, "0%")
        self._mark_running()
        self._update_stats()
        self._log("info", f"开始学习：第 {index + 1} 节 {title}")

    def _on_lesson_progress(self, event: Any) -> None:
        """lesson.progress：本节进度 = 平台进度；附带播放位置 / 倍速（可选展示）。"""
        percent = getattr(event, "platform_progress", None)
        if percent is not None:
            value = float(percent)
            self._platform_progress = value
            self._set_bar(
                self.lesson_bar, self.lesson_value_label, round(value), f"{value:.0f}%"
            )
        current = getattr(event, "current_time_s", None)
        duration = getattr(event, "duration_s", None)
        rate = getattr(event, "rate", None)
        parts: list[str] = []
        if self._platform_progress is not None:
            parts.append(f"平台 {self._platform_progress:.0f}%")
        if current is not None and duration:
            parts.append(
                f"{format_clock(float(current))} / {format_clock(float(duration))}"
            )
        if rate is not None:
            parts.append(f"{float(rate):.1f}x")
        self.platform_label.setText(" · ".join(parts))

    def _on_lesson_retry(self, event: Any) -> None:
        attempt = int(getattr(event, "attempt", 1) or 1)
        reason = str(getattr(event, "reason", "") or "")
        budget = int(getattr(event, "budget_left", 0) or 0)
        self._log("warn", f"课时重试：第 {attempt} 次（剩余预算 {budget}）—— {reason}")

    def _on_lesson_done(self, event: Any) -> None:
        title = str(getattr(event, "lesson_title", "") or "")
        raw_progress = getattr(event, "platform_progress", None)
        # 0.0 是合法读数，不能被 or 吞成 100；只有 None 才按「未给」按 100 处理。
        progress = 100.0 if raw_progress is None else float(raw_progress)
        duration = float(getattr(event, "duration_s", 0.0) or 0.0)
        self._done += 1
        self._platform_progress = progress
        self.platform_label.setText(f"平台 {progress:.0f}% · 已完成")
        self._set_bar(
            self.lesson_bar, self.lesson_value_label, round(progress), f"{progress:.0f}%"
        )
        self._update_course_progress()
        self._update_stats()
        self._log("ok", f"课时完成：{title} 平台进度 {progress:.0f}% 用时 {duration:.0f}s")

    def _on_lesson_failed(self, event: Any) -> None:
        title = str(getattr(event, "lesson_title", "") or "")
        reason = str(getattr(event, "reason", "") or "")
        detail = str(getattr(event, "detail", "") or "")
        self._failed += 1
        self._update_stats()
        self._set_status("● 有课时失败", "warn")
        text = f"课时失败：{title} —— {reason}"
        if detail:
            text += f"（{detail}）"
        self._log("error", text)

    def _on_overlay_detected(self, event: Any) -> None:
        overlay = str(getattr(event, "overlay_kind", "") or "")
        action = str(getattr(event, "action", "") or "")
        detail = str(getattr(event, "detail", "") or "")
        text = f"课中干扰：{overlay} → {action}"
        if detail:
            text += f"（{detail}）"
        # 自动处理成功 / 已恢复是 info，不该把状态胶囊挂成黄色「需要你处理」到本节结束。
        if action in ("rule_answer", "quiz_reload_resume"):
            self._log("info", text)
            return
        if action == "resolved":
            self._log("info", text)
            self._restore_status_after_overlay()
            return
        self._log("warn", text)
        self._set_status("● 需要你处理", "warn")

    def _restore_status_after_overlay(self) -> None:
        """干扰消失后，把状态胶囊恢复成当前状态对应的文案（不再挂着「需要你处理」）。"""
        if self._state == STATE_RUNNING:
            self._set_status("● 运行中", "running")
        elif self._state == STATE_PAUSED:
            self._set_status("● 已暂停", "warn")
        elif self._state == STATE_STOPPING:
            self._set_status("● 正在停止…", "warn")

    def _on_human_required(self, event: Any) -> None:
        reason = str(getattr(event, "reason", "") or "")
        hint = str(getattr(event, "hint", "") or "")
        text = f"需要你处理：{reason}"
        if hint:
            text += f"（{hint}）"
        self._log("warn", text)
        # 只有真有一轮在跑的时候才亮「需要你处理」胶囊；
        # 「刷新课程列表」触发的 login_required 不算（由课程页负责提示），
        # 否则刷新登录成功后胶囊还挂着，还会把状态机带歪。
        if self._state in ACTIVE_STATES:
            self._set_status("● 需要你处理", "warn")

    def _on_course_done(self, event: Any) -> None:
        total = int(getattr(event, "total", 0) or 0)
        completed = int(getattr(event, "completed", 0) or 0)
        failed = int(getattr(event, "failed", 0) or 0)
        duration = float(getattr(event, "duration_s", 0.0) or 0.0)
        reason = getattr(event, "stopped_reason", StopReason.COMPLETED)
        # course.done.total 是「本次计划」的节数；课程总课时仍以 catalog.detected 为准，
        # 否则课程进度环会在按 max_lessons 截断时被换成计划数（分母变小、进度虚高）。
        if self._lesson_total <= 0:
            self._lesson_total = max(total, 0)
        self._done = max(self._done, completed)
        self._failed = max(self._failed, failed)
        self._update_course_progress()
        self._update_stats()
        self._log(
            "info",
            f"课程结束：完成 {completed}/{total}，失败 {failed}，用时 {format_span(duration)}",
        )
        text, state_name = describe_stop(reason, failed=failed)
        self._set_status(text, state_name)
        self.pause_button.setEnabled(False)

    def _on_run_finished(self, event: Any) -> None:
        """run.finished 是整轮的唯一收尾事件：按 stopped_reason 落准确结束态 + 原因。"""
        stopped_reason = getattr(event, "stopped_reason", "") or ""
        lessons_done = int(getattr(event, "lessons_done", 0) or 0)
        lessons_failed = int(getattr(event, "lessons_failed", 0) or 0)
        duration = float(getattr(event, "duration_s", 0.0) or 0.0)
        text, state_name = describe_stop(stopped_reason, failed=lessons_failed)
        self._elapsed_timer.stop()
        self._elapsed_frozen = self._elapsed_s()
        self._update_timer()
        self._set_status(text, state_name)
        self.pause_button.setEnabled(False)
        self.stop_button.setEnabled(False)
        tail = text.removeprefix("● ")
        level = "error" if state_name == "error" else ("warn" if state_name == "warn" else "info")
        self._log(
            level,
            f"运行结束：{tail} · 完成 {lessons_done} 节 · 失败 {lessons_failed} 节 · "
            f"用时 {format_span(duration or self._elapsed_s())}",
        )
        # 真跑过一轮才落一行历史，并据此刷新「最近运行」与「今日已学」。
        self._record_history(event)

    # ---------- 小工具 ----------

    def _reset_for_run(self, config: AppConfig) -> None:
        """点「开始」后把整页切到「本轮运行」的干净状态（清掉上一次的显示）。"""
        self._state = STATE_STARTING
        self._last_config = config
        self._run_mode = config.mode
        self._set_stop_detail("")
        self._history_recorded_for_run = False
        # 复习模式的口径是「本轮计划」而不是「待学」：标签跟着模式走，避免两个词混用。
        self.stats[1].label_label.setText("本轮计划" if config.is_review else "待学课时")
        self._run_started_wall = datetime.now().astimezone()
        self._lesson_total = 0
        self._completed_base = 0
        self._pending_total = 0
        self._planned_lessons = 0
        self._platform_id = None
        self._platform_progress = None
        self._done = 0
        self._failed = 0
        self._run_started_mono = self._clock()
        self._elapsed_frozen = None
        self.log_panel.clear()
        self.course_title.setText(STARTING_COURSE_TITLE)
        self.course_badge.setText("准备中")
        self.course_badge.setState("running")
        self.lesson_label.setText("等待课程目录")
        self.platform_label.setText("")
        self.ring.setValue(0)
        self._set_bar(self.lesson_bar, self.lesson_value_label, 0, "0%")
        self._set_bar(self.course_bar, self.course_value_label, 0, "0 / 0")
        # 新一轮开跑：把上次的「今日已学」重新读一遍（同一天里可能已经跑过几轮）
        self._today = today_stats(path=self._history_path)
        self._update_stats()
        self._update_timer()
        self._set_status("● 启动中…", "running")
        self._set_run_controls(True)
        self._elapsed_timer.start()
        mode_text = "复习模式" if config.is_review else "学习模式"
        limit_text = "不限" if config.max_lessons == 0 else f"{config.max_lessons} 节"
        self._log(
            "info",
            f"开始运行：{mode_text} · 倍速 {config.rate:.1f}x · 最多 {limit_text} · "
            f"{short_url(config.course_url)}",
        )

    def _mark_running(self) -> None:
        """把状态拉回运行中（catalog / lesson.start / session.started 都会调）。

        只允许从「启动中」升级：课程页的「刷新课程列表」与运行共用同一个事件总线，
        刷新会话也会发 session.started / catalog 等事件 —— 若 IDLE 也能升级，
        刷新一轮之后 _state 就卡在 RUNNING，再点「开始」会被 ACTIVE_STATES 拦住
        （按钮点了没反应）。刷新时状态保持 IDLE，只写日志。
        """
        if self._state == STATE_STARTING:
            self._state = STATE_RUNNING
        if self._state == STATE_RUNNING and "运行中" not in self.status_pill.text():
            self._set_status("● 运行中", "running")

    def _set_run_controls(self, running: bool) -> None:
        """按钮可用性 + 空状态引导：跑起来只留暂停/停止/跳过，停下来只留开始。"""
        self.start_button.setEnabled(not running)
        self.pause_button.setEnabled(running)
        self.stop_button.setEnabled(running)
        self.skip_button.setEnabled(running)
        if not running:
            self.pause_button.setText("暂停")
        self.empty_hint.setVisible(not running)

    def _set_status(self, text: str, state: str) -> None:
        """更新页头状态胶囊（文案 + 主题状态，自动 repolish）。"""
        self.status_pill.setText(text)
        self.status_pill.setState(state)

    def _set_stop_detail(self, detail: str) -> None:
        """结束原因 / 失败原因就地显示（空串 = 隐藏）。"""
        text = (detail or "").strip()
        self.stop_detail_label.setText(f"原因：{text}" if text else "")
        self.stop_detail_label.setVisible(bool(text))

    @staticmethod
    def _set_bar(bar: QProgressBar, label: QLabel, value: int, text: str) -> None:
        """更新一条进度（值夹到 0~100，右侧数值文本一起换）。"""
        bar.setValue(max(0, min(100, int(value))))
        label.setText(text)

    def _update_course_progress(self) -> None:
        """课程进度：学习模式=目录已完成 + 本轮完成 / 总课时；复习模式=本轮完成 / 本轮计划。

        UI-12：复习模式的 pending_count 本来就是「全部重跑的计划数」，再加 completed_base
        会立刻超过总课时、一开跑就 100%；所以复习模式只用本轮语义。
        """
        total = self._lesson_total
        if self._run_mode == "review" and self._pending_total > 0:
            done = min(self._done, self._pending_total)
            percent = round(done * 100 / self._pending_total)
            text = f"{done} / {self._pending_total}"
        else:
            completed = self._completed_base + self._done
            if total > 0:
                percent = round(min(completed, total) * 100 / total)
                text = f"{min(completed, total)} / {total}"
            else:
                percent = 0
                text = "0 / 0"
        self.ring.setValue(percent)
        self._set_bar(self.course_bar, self.course_value_label, percent, text)
        # 计划节数：优先用目录给的待学数，受「单次最多课时数」截断；都没有就退回总课时。
        if total > 0:
            planned = self._pending_total or total
            limit = self._last_config.max_lessons
            self._planned_lessons = min(planned, limit) if limit > 0 else planned

    def _update_stats(self) -> None:
        """两个关键统计：今日已学（history 汇总）/ 待学课时（只扣本轮完成，不扣失败）。

        UI-13：失败课时下次仍是待学，不能从「待学课时」里扣掉；失败数写进 hint 单独展示。
        """
        today = self._today
        self.stats[0].setValue(format_span(today.today_seconds))
        if today.today_runs:
            self.stats[0].setHint(f"今天 {today.today_runs} 次 · 历史记录")
        else:
            self.stats[0].setHint("历史记录")
        total = self._lesson_total
        if total > 0:
            pending = max(self._pending_total - self._done, 0)
            self.stats[1].setValue(str(pending))
            hint = f"共 {total} 节"
            if self._failed:
                hint += f" · 失败 {self._failed} 节"
            self.stats[1].setHint(hint)
        else:
            self.stats[1].setValue("—")
            self.stats[1].setHint("等待目录")

    def _update_timer(self) -> None:
        """状态条里的「本次运行」计时（每秒刷新；结束后冻结）。"""
        self.elapsed_label.setText(format_clock(self._elapsed_s()))

    def tick(self) -> None:
        """每秒钟刷新「本次运行」计时（QTimer 槽；测试可手动调用，不必真等一秒）。"""
        self._update_timer()

    def _elapsed_s(self) -> float:
        """本轮已运行秒数（结束后冻结在收尾时刻）。"""
        if self._elapsed_frozen is not None:
            return self._elapsed_frozen
        if self._run_started_mono is None:
            return 0.0
        return max(self._clock() - self._run_started_mono, 0.0)

    def _log(self, level: str, message: str) -> None:
        """日志面板追加一行（级别决定 #LogLevel 着色）并同步页脚行数。"""
        self.log_panel.append(level, message)
        self.log_panel.footer_right.setText(f"{len(self.log_panel.entries())} 行 · 自动滚动")

    # ---------- 记录视图（T32：弹题归档 / 学习报告） ----------

    @property
    def tab(self) -> str:
        """当前分段视图的路由键（current / history / plan / quiz / report）。"""
        return str(self.tabs.currentRouteKey() or TAB_CURRENT)

    def set_tab(self, route_key: str) -> str:
        """切到某个分段视图（程序化切页用；非法键回落到「当前运行」）。"""
        key = route_key if route_key in TABS else TAB_CURRENT
        self.tabs.setCurrentItem(key)
        self._apply_tab(key)
        return key

    def _on_tab_changed(self, route_key: str) -> None:
        """分段视图切换（用户点击）：把运行视图与记录视图互斥显示。"""
        self._apply_tab(str(route_key))

    def _apply_tab(self, route_key: str) -> None:
        """运行视图只在前三个 tab 里显示；归档 / 报告 tab 各自独占整页。"""
        record_view = route_key in (TAB_QUIZ, TAB_REPORT)
        for widget in (self.status_card, self.main_area, self.recent_card):
            widget.setVisible(not record_view)
        self.quiz_panel.setVisible(route_key == TAB_QUIZ)
        self.report_panel.setVisible(route_key == TAB_REPORT)
        if route_key == TAB_QUIZ:
            # 每次打开归档都重读：跑完一轮后归档文件刚被追加过
            self.quiz_panel.reload()

    def _on_export_done(self, result: object) -> None:
        """归档 / 报告的导出回调：往日志面板记一行（用户能看见写到哪里了）。"""
        path = getattr(result, "path", "") or ""
        rows = int(getattr(result, "rows", 0) or 0)
        self._log("ok", f"已导出 {rows} 行：{path}")

    def _on_report_generated(self, report: object) -> None:
        """报告生成回调：日志里留一行（课程数与题数来自内核聚合）。"""
        totals = getattr(report, "totals", None)
        courses = int(getattr(totals, "course_count", 0) or 0)
        quizzes = int(getattr(totals, "quiz_total", 0) or 0)
        self._log("info", f"学习报告已生成：{courses} 门课 · 弹题 {quizzes} 题")

    # ---------- 打开日志目录（UI-06） ----------

    def logs_dir(self) -> Path:
        """日志目录：默认 :func:`app.paths.log_dir`；测试注入配置时落在配置目录旁的 logs/。"""
        if self._config_path is None:
            return log_dir()
        return Path(self._config_path).parent / "logs"

    def open_logs_dir(self) -> bool:
        """「打开日志目录」：没有就创建，再用系统文件管理器打开（失败写 error 日志）。"""
        target = self.logs_dir()
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError as err:
            self._log("error", f"打开日志目录失败：{err}")
            return False
        opened = bool(QDesktopServices.openUrl(QUrl.fromLocalFile(str(target.resolve()))))
        if opened:
            self._log("info", f"已打开日志目录：{target}")
        else:
            self._log("warn", f"无法打开日志目录：{target}（可手动到该路径查看）")
        return opened

    # ---------- 导出诊断包（T32） ----------

    def _diagnostics_sources(self) -> DiagnosticsSources:
        """诊断包的数据源：跟着本页的配置 / 历史 / 归档路径走（测试不碰真实 userdata）。"""
        if self._config_path is None:
            return DiagnosticsSources.from_config_path()
        base = Path(self._config_path).parent
        return DiagnosticsSources(
            config_path=base / "config.json",
            ai_config_path=base / "ai.json",
            history_path=self._history_path,
            quiz_archive_path=self._quiz_path,
            log_dir=None,
        )

    def export_diagnostics(self, dest: Path | str | None = None) -> DiagnosticsResult | None:
        """把日志 + 脱敏配置 + 历史 + 归档 + 环境信息打成一个 zip。

        Args:
            dest: 目标 zip 路径；``None`` 弹系统保存对话框（用户取消返回 ``None``）。

        Returns:
            导出结果（路径 + 条目名）；取消或写不进去时返回 ``None``。
        """
        if dest is None:
            default_name = f"lumina-diagnostics-{datetime.now():%Y%m%d-%H%M%S}.zip"
            selected, _ = QFileDialog.getSaveFileName(
                self,
                "导出诊断包",
                str(Path.home() / default_name),
                "ZIP 压缩包 (*.zip)",
            )
            if not selected:
                self._log("info", "已取消导出诊断包")
                return None
            dest = selected
        try:
            result = build_diagnostics_zip(dest, self._diagnostics_sources())
        except OSError as err:
            self._log("error", f"导出诊断包失败：{err}")
            return None
        self._log("ok", f"诊断包已导出：{result.path}（{len(result.entries)} 个条目）")
        return result

    # ---------- 自适应 ----------

    def apply_breakpoint(self, mode: str) -> None:
        """三档重排：compact 全叠 + 按钮 2×2；normal 状态条两行；wide 主区左右分栏。"""
        compact = mode == BP_COMPACT
        wide = mode == BP_WIDE

        # 状态条：compact 三行叠放，normal 按钮落到第二行，wide 三者同一行
        self.status_grid.setColumnStretch(2, 1 if wide else 0)
        place(self.status_grid, self.status_title_box, 0, 0)
        if compact:
            place(
                self.status_grid,
                self.status_meta_box,
                1,
                0,
                alignment=Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            )
            place(
                self.status_grid,
                self.button_box,
                2,
                0,
                alignment=Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            )
        elif wide:
            place(
                self.status_grid,
                self.status_meta_box,
                0,
                1,
                alignment=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            )
            place(
                self.status_grid,
                self.button_box,
                0,
                2,
                alignment=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            )
        else:
            place(
                self.status_grid,
                self.status_meta_box,
                0,
                1,
                alignment=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            )
            place(
                self.status_grid,
                self.button_box,
                1,
                0,
                column_span=2,
                alignment=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            )
        # 按钮：compact 两列换行，其余一行四个
        layout_columns(self.button_grid, self.action_buttons, 2 if compact else 4)

        # 主区：wide 左右分栏（进度卡 | 日志），其余上下叠
        self.main_grid.setColumnStretch(0, 3 if wide else 1)
        self.main_grid.setColumnStretch(1, 2 if wide else 0)
        place(self.main_grid, self.progress_card, 0, 0)
        if wide:
            place(self.main_grid, self.log_panel, 0, 1)
        else:
            place(self.main_grid, self.log_panel, 1, 0)

        # 进度卡：进度环始终在左、进度信息在右。compact 竖排会把卡片撑到 380px 高，
        # 真机 1180×760 下实时日志就被挤出屏幕了；窄窗口的差异留给状态条与主区。
        place(
            self.progress_grid,
            self.ring,
            0,
            0,
            alignment=Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
        )
        place(self.progress_grid, self.progress_info, 0, 1)
        self.progress_grid.setColumnStretch(1, 1)

        # 工具条：compact 按钮落到第二行
        place(self.toolbar_grid, self.toolbar_tabs, 0, 0, column_span=2 if compact else 1)
        if compact:
            place(
                self.toolbar_grid,
                self.toolbar_actions,
                1,
                0,
                column_span=2,
                alignment=Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            )
        else:
            place(
                self.toolbar_grid,
                self.toolbar_actions,
                0,
                1,
                alignment=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            )

        # 日志高度跟着档位走：窄窗口先让出纵向空间（可折叠，见 LogPanel）
        self.log_panel.set_body_height(360 if wide else (280 if compact else 320))


__all__ = [
    "ACTIVE_STATES",
    "EMPTY_HINT",
    "IDLE_COURSE_TITLE",
    "RECENT_LIMIT",
    "RunPage",
    "format_clock",
    "format_span",
    "short_url",
]
