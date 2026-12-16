"""运行页：真实事件流驱动的运行看板（T6 静态版 → T25 M3-a 接线）。

版式照 原型/ui-fluent/截图/run-react-dark.png，数据来源分两种：

* 首屏（还没点过「开始」）保留 T6 的静态演示数据：一眼能看出运行页长什么样，
  静态 UI 冒烟用例也依赖这组初始值；
* 点「开始」之后整页切到**真实事件流**：订阅 app.bus.EventBus，按 core.events
  的 kind 更新课程名 / 课时与序号 / 进度环 / 本节进度 / 三项统计 / 日志。

事件 → 界面的映射（需求 T25 验收口径）：

============== ==========================================================
kind           界面动作
============== ==========================================================
catalog.detected 课程名、课型徽章、课时总数、进度环归零
lesson.start   当前课时与序号（第 N 节 · 标题）、本节进度归零
lesson.retry   日志 WARN
lesson.done    完成数 +1（课程进度环前进）、本节进度 100%、日志 OK
lesson.failed  失败计数 +1、日志 ERROR
overlay.detected / human.required  日志 WARN + 状态胶囊「需要你处理」
course.done    状态「已完成」、暂停禁用
run.finished   状态「已完成」/「已停止」、暂停禁用
============== ==========================================================

按钮接线：

* 「开始」→ 读 app.config（设置页「运行」分组落盘的 userdata/config.json）→
  worker.start_run(course_url, rate, mute, max_lessons, mode)；
* 「暂停 / 继续」→ worker.request_pause() / request_resume()，文案随状态切换；
* 「停止」→ worker.request_stop()，「跳过本节」→ worker.request_skip()。

worker 是一个替身友好的对象（只要带 started / finished / failed 信号和上面几个
方法即可），真正的线程实现见 app.runner_worker.RunnerWorker；静态页面与测试都不会
因此启动浏览器。
"""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QFrame,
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
from app.config import AppConfig, load_config
from app.pages.base import (
    Page,
    make_card,
    make_divider,
    make_label,
    make_push_button,
    mono_font,
)
from core.events import StopReason
from core.runner import RunStopCause

#: 假日志（与原型截图一致，级别覆盖 info/ok/warn；首屏静态展示用）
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


def format_span(seconds: float) -> str:
    """秒 → 分钟粒度的人话时长（统计块用：2m / 1h 12m）。"""
    total = int(max(seconds, 0.0))
    minutes = total // 60
    if minutes < 60:
        return f"{minutes}m"
    hours, rest = divmod(minutes, 60)
    return f"{hours}h {rest:02d}m"


def short_url(url: str, width: int = 56) -> str:
    """课程链接太长时截断（日志一行能放下；完整链接在设置页）。"""
    text = (url or "").strip()
    return text if len(text) <= width else text[: width - 1] + "…"


class RunPage(Page):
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
    ) -> None:
        """bus 与运行页共用（主窗口装配）；worker_factory 懒创建，第一次点「开始」才调。"""
        super().__init__(parent)
        #: 配置文件路径（None = userdata/config.json；测试注入临时文件）
        self._config_path = config_path
        #: 事件总线（不传就自己建一个，页面也能单独用/单独测）
        self.bus = bus if bus is not None else EventBus(self)
        self._worker_factory = worker_factory
        self._worker: Any = None
        #: 页面状态机（idle / starting / running / paused / stopping）
        self._state = STATE_IDLE
        self._lesson_total = 0
        self._done = 0
        self._failed = 0
        self._learned_s = 0.0
        self._run_started_mono: float | None = None
        self._elapsed_frozen: float | None = None
        self._worker_failed_during_start = False
        #: kind -> 处理函数（kind 是 core.events 冻结词汇，字符串分发不怕类型混用）
        self._handlers: dict[str, Callable[[Any], None]] = {
            "session.started": self._on_session_started,
            "auth.probe": self._on_auth_probe,
            "catalog.detected": self._on_catalog_detected,
            "lesson.start": self._on_lesson_start,
            "lesson.retry": self._on_lesson_retry,
            "lesson.done": self._on_lesson_done,
            "lesson.failed": self._on_lesson_failed,
            "overlay.detected": self._on_overlay_detected,
            "human.required": self._on_human_required,
            "course.done": self._on_course_done,
            "run.finished": self._on_run_finished,
        }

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

        self._elapsed_timer = QTimer(self)
        self._elapsed_timer.setInterval(1000)
        self._elapsed_timer.timeout.connect(self._update_stats)
        self._set_run_controls(False)
        # 订阅放最后：首屏静态填充不会被事件处理干扰
        self.bus.subscribe(self._on_event)

    # ---------- 对外属性 ----------

    @property
    def state(self) -> str:
        """页面运行状态（idle / starting / running / paused / stopping）。"""
        return self._state

    @property
    def worker(self) -> Any:
        """当前 worker（懒创建；测试可注入替身）。"""
        return self._worker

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
        #: 当前课时与序号（lesson.start 更新成「第 N 节 · 标题」）
        self.lesson_label = make_label("2.4 二十四节气的智慧", "Muted")
        meta.addWidget(self.lesson_label)
        meta.addStretch(1)
        left.addLayout(meta)
        left.addSpacing(12)

        lesson_row, self.lesson_bar, self.lesson_value_label = self._progress_row(
            "本节进度", 68, "68%"
        )
        course_row, self.course_bar, self.course_value_label = self._progress_row(
            "课程进度", 61, "19 / 31"
        )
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
        # 开始：读设置页配置 → worker.start_run（静态首屏也留着，点了才真正起线程）
        self.start_button = make_push_button("开始", "PrimaryButton", FluentIcon.PLAY)
        # FluentIcon.PAUSE 在本机图标字体里缺字（渲染成两个方框），PAUSE_BOLD 才是两条竖杠
        self.pause_button = make_push_button("暂停", "PrimaryButton", FluentIcon.PAUSE_BOLD)
        self.stop_button = make_push_button("停止", "SecondaryButton", FluentIcon.CANCEL)
        self.skip_button = make_push_button(
            "跳过本节", "SecondaryButton", FluentIcon.CHEVRON_RIGHT
        )
        self.start_button.clicked.connect(self.start_run)
        self.pause_button.clicked.connect(self._on_pause_clicked)
        self.stop_button.clicked.connect(self._on_stop_clicked)
        self.skip_button.clicked.connect(self._on_skip_clicked)
        buttons_row.addWidget(self.start_button)
        buttons_row.addWidget(self.pause_button)
        buttons_row.addWidget(self.stop_button)
        buttons_row.addWidget(self.skip_button)
        buttons_row.addStretch(1)
        right.addLayout(buttons_row)
        layout.addLayout(right, 3)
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

    # ---------- 按钮：开始 / 暂停 / 继续 / 停止 / 跳过 ----------

    def start_run(self) -> bool:
        """点「开始」：读设置页落盘的配置 → 唤醒 worker → 进入运行态。"""
        if self._state in ACTIVE_STATES:
            return False
        config = load_config(self._config_path)
        self._reset_for_run(config)
        worker = self._ensure_worker()
        self._worker_failed_during_start = False
        started = worker.start_run(
            course_url=config.course_url,
            rate=config.rate,
            mute=config.mute,
            max_lessons=config.max_lessons,
            mode=config.mode,
        )
        if not started and not self._worker_failed_during_start:
            self._state = STATE_IDLE
            self._set_run_controls(False)
            self._set_status("● 没有开始", "warn")
            self._log("warn", "没能启动：已有一轮在跑，或课程链接不合法（见设置页「运行」分组）")
        return bool(started)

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
        if self._state in (STATE_IDLE, STATE_STARTING):
            self._mark_running()

    def _on_worker_finished(self, state: object) -> None:
        """一轮真正收尾（线程结束）：放开按钮，按结束原因落最终文案。"""
        self._elapsed_timer.stop()
        self._elapsed_frozen = self._elapsed_s()
        self._state = STATE_IDLE
        self._set_run_controls(False)
        self._update_stats()
        if state is None:
            self._set_status("● 已停止", "info")
            self._log("info", "本轮在启动阶段被停止：没有进入课时播放")
            return
        cause = getattr(state, "stop_cause", None)
        if cause in (RunStopCause.USER_STOPPED, RunStopCause.BROWSER_CLOSED):
            self._set_status("● 已停止", "info")
        else:
            self._set_status("● 已完成", "ok")

    def _on_worker_failed(self, message: str) -> None:
        """异常/可读失败：落 ERROR 日志 + 「运行失败」胶囊，按钮回到可重试状态。"""
        self._worker_failed_during_start = True
        self._elapsed_timer.stop()
        self._elapsed_frozen = self._elapsed_s()
        self._state = STATE_IDLE
        self._set_run_controls(False)
        self._update_stats()
        self._set_status("● 运行失败", "error")
        self._log("error", f"运行失败：{message}")

    # ---------- 事件流 ----------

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
        total = int(getattr(event, "lesson_count", 0) or 0)
        self._lesson_total = max(total, 0)
        title = str(getattr(event, "course_title", "") or "").strip() or "未知课程"
        platform = str(getattr(event, "platform_id", "") or "").strip() or "未知课型"
        self.course_title.setText(title)
        self.course_badge.setText(platform)
        self.course_badge.setState("running")
        self._mark_running()
        self._update_course_progress()
        self._update_stats()
        self._log("info", f"课程目录：{title} · 课型 {platform} · 共 {self._lesson_total} 节")

    def _on_lesson_start(self, event: Any) -> None:
        index = int(getattr(event, "lesson_index", 0) or 0)
        title = str(getattr(event, "lesson_title", "") or "")
        self.lesson_label.setText(f"第 {index + 1} 节 · {title}")
        self._set_bar(self.lesson_bar, self.lesson_value_label, 0, "0%")
        self._mark_running()
        self._update_stats()
        self._log("info", f"开始学习：第 {index + 1} 节 {title}")

    def _on_lesson_retry(self, event: Any) -> None:
        attempt = int(getattr(event, "attempt", 1) or 1)
        reason = str(getattr(event, "reason", "") or "")
        budget = int(getattr(event, "budget_left", 0) or 0)
        self._log("warn", f"课时重试：第 {attempt} 次（剩余预算 {budget}）—— {reason}")

    def _on_lesson_done(self, event: Any) -> None:
        title = str(getattr(event, "lesson_title", "") or "")
        progress = float(getattr(event, "platform_progress", 100.0) or 100.0)
        duration = float(getattr(event, "duration_s", 0.0) or 0.0)
        self._done += 1
        self._learned_s += max(duration, 0.0)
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
        self._log("warn", text)
        self._set_status("● 需要你处理", "warn")

    def _on_human_required(self, event: Any) -> None:
        reason = str(getattr(event, "reason", "") or "")
        hint = str(getattr(event, "hint", "") or "")
        text = f"需要你处理：{reason}"
        if hint:
            text += f"（{hint}）"
        self._log("warn", text)
        self._set_status("● 需要你处理", "warn")

    def _on_course_done(self, event: Any) -> None:
        total = int(getattr(event, "total", 0) or 0)
        completed = int(getattr(event, "completed", 0) or 0)
        failed = int(getattr(event, "failed", 0) or 0)
        duration = float(getattr(event, "duration_s", 0.0) or 0.0)
        self._lesson_total = total or self._lesson_total
        self._done = max(self._done, completed)
        self._failed = max(self._failed, failed)
        self._update_course_progress()
        self._update_stats()
        self._log(
            "info",
            f"课程结束：完成 {completed}/{total}，失败 {failed}，用时 {format_span(duration)}",
        )
        self._set_status("● 已完成", "ok")
        self.pause_button.setEnabled(False)

    def _on_run_finished(self, event: Any) -> None:
        """run.finished 是整轮的唯一收尾事件：状态落「已完成」或「已停止」。"""
        stopped_reason = str(getattr(event, "stopped_reason", "") or "")
        lessons_done = int(getattr(event, "lessons_done", 0) or 0)
        lessons_failed = int(getattr(event, "lessons_failed", 0) or 0)
        duration = float(getattr(event, "duration_s", 0.0) or 0.0)
        stopped = stopped_reason == StopReason.USER_STOPPED.value
        self._elapsed_timer.stop()
        self._elapsed_frozen = self._elapsed_s()
        self._update_stats()
        self._set_status("● 已停止" if stopped else "● 已完成", "info" if stopped else "ok")
        self.pause_button.setEnabled(False)
        self.stop_button.setEnabled(False)
        tail = "已停止" if stopped else "已完成"
        self._log(
            "info",
            f"运行结束：{tail} · 完成 {lessons_done} 节 · 失败 {lessons_failed} 节 · "
            f"用时 {format_span(duration or self._elapsed_s())}",
        )

    # ---------- 小工具 ----------

    def _reset_for_run(self, config: AppConfig) -> None:
        """点「开始」后把整页切到「本轮运行」的干净状态（清掉静态演示数据）。"""
        self._state = STATE_STARTING
        self._lesson_total = 0
        self._done = 0
        self._failed = 0
        self._learned_s = 0.0
        self._run_started_mono = time.monotonic()
        self._elapsed_frozen = None
        self.log_panel.clear()
        self.course_title.setText("正在启动浏览器…")
        self.course_badge.setText("准备中")
        self.course_badge.setState("running")
        self.lesson_label.setText("等待课程目录")
        self.ring.setValue(0)
        self._set_bar(self.lesson_bar, self.lesson_value_label, 0, "0%")
        self._set_bar(self.course_bar, self.course_value_label, 0, "0 / 0")
        self._update_stats()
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
        """把状态拉回运行中（catalog / lesson.start / session.started 都会调）。"""
        if self._state in (STATE_IDLE, STATE_STARTING):
            self._state = STATE_RUNNING
        if self._state == STATE_RUNNING and "运行中" not in self.status_pill.text():
            self._set_status("● 运行中", "running")

    def _set_run_controls(self, running: bool) -> None:
        """按钮可用性：跑起来只留暂停/停止/跳过，停下来只留开始。"""
        self.start_button.setEnabled(not running)
        self.pause_button.setEnabled(running)
        self.stop_button.setEnabled(running)
        self.skip_button.setEnabled(running)
        if not running:
            self.pause_button.setText("暂停")

    def _set_status(self, text: str, state: str) -> None:
        """更新页头状态胶囊（文案 + 主题状态，自动 repolish）。"""
        self.status_pill.setText(text)
        self.status_pill.setState(state)

    @staticmethod
    def _set_bar(bar: QProgressBar, label: QLabel, value: int, text: str) -> None:
        """更新一条进度（值夹到 0~100，右侧数值文本一起换）。"""
        bar.setValue(max(0, min(100, int(value))))
        label.setText(text)

    def _update_course_progress(self) -> None:
        """课程进度 = 已完成 / 课时总数（进度环与课程进度条同源）。"""
        total = self._lesson_total
        if total > 0:
            percent = round(self._done * 100 / total)
            text = f"{self._done} / {total}"
        else:
            percent = 0
            text = "0 / 0"
        self.ring.setValue(percent)
        self._set_bar(self.course_bar, self.course_value_label, percent, text)

    def _update_stats(self) -> None:
        """三项统计：今日已学（本次累计）/ 待学课时 / 本次运行。"""
        total = self._lesson_total
        self.stats[0].setValue(format_span(self._learned_s))
        self.stats[0].setHint("本次运行累计")
        if total > 0:
            pending = max(total - self._done - self._failed, 0)
            self.stats[1].setValue(str(pending))
            self.stats[1].setHint(f"共 {total} 节")
        else:
            self.stats[1].setValue("—")
            self.stats[1].setHint("等待目录")
        self.stats[2].setValue(format_span(self._elapsed_s()))
        self.stats[2].setHint(f"已完成 {self._done} 节")

    def _elapsed_s(self) -> float:
        """本轮已运行秒数（结束后冻结在收尾时刻）。"""
        if self._elapsed_frozen is not None:
            return self._elapsed_frozen
        if self._run_started_mono is None:
            return 0.0
        return max(time.monotonic() - self._run_started_mono, 0.0)

    def _log(self, level: str, message: str) -> None:
        """日志面板追加一行（级别决定 #LogLevel 着色）并同步页脚行数。"""
        self.log_panel.append(level, message)
        self.log_panel.footer_right.setText(f"{len(self.log_panel.entries())} 行 · 自动滚动")


__all__ = [
    "ACTIVE_STATES",
    "FAKE_LOGS",
    "HERO_STATS",
    "RECENT_RUNS",
    "RunPage",
    "format_span",
    "short_url",
]
