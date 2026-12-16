"""M3-a 离屏 UI 集成：真实事件流 → 运行页，按钮 → RunnerWorker（假 worker 替身）。

约定：

* 全部在 QT_QPA_PLATFORM=offscreen 下跑，不弹真窗口；
* **不启动浏览器、不联网**：RunnerWorker 换成 FakeWorker（只记录调用 + 按需发信号），
  事件直接走 EventBus（与内核子线程用的是同一条路：QtEventSink.emit → bus.event）；
* 设置页改了「运行」分组 → 落盘配置 → 运行页点「开始」读的就是这份配置，
  所以 start_run 的参数断言能证明「界面配置真的传到了内核入口」；
* 顺手把跑完一轮的样子按成 _诊断/ui-run-live.png、把「真实进度在动」的运行中样子按成
  _诊断/ui-run-live2.png（交付物，供人看效果）；
* T27 的三条重点：lesson.progress 心跳 → 本节进度、catalog.detected 的 completed/pending →
  环与待学、空闲态没有假数据、本次运行计时（注入虚拟时钟）递增并在 run.finished 停表。
"""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QFont, QFontDatabase
from PySide6.QtWidgets import QApplication, QLabel

from app.bus import EventBus, QtEventSink
from app.config import DEFAULT_COURSE_URL, AppConfig, load_config, save_config
from app.history import load as load_history
from app.main_window import MainWindow
from app.pages import RunPage
from core.events import (
    CatalogDetected,
    CourseDone,
    EventSink,
    FailureReason,
    HumanRequired,
    LessonDone,
    LessonFailed,
    LessonProgress,
    LessonRetry,
    LessonStart,
    OverlayDetected,
    OverlayKind,
    RunFinished,
    RunMode,
    StopReason,
)
from core.runner import RunState, RunStopCause

REPO_ROOT = Path(__file__).resolve().parents[1]
SCREENSHOT = REPO_ROOT / "_诊断" / "ui-run-live.png"
SCREENSHOT_PROGRESS = REPO_ROOT / "_诊断" / "ui-run-live2.png"

#: 测试用课程链接：格式与真机一致，courseId 是假的（本文件绝不联网）。
TEST_COURSE_URL = "https://studywisdomh5.zhihuishu.com/study/index?recruitAndCourseId=test-m3a"

#: 离屏平台没有字体目录（Qt 6 不再自带字体）：不注册系统字体截图全是方块。
UI_FONTS = (
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/msyhbd.ttc",
    "C:/Windows/Fonts/segoeui.ttf",
    "C:/Windows/Fonts/consola.ttf",
    "C:/Windows/Fonts/CascadiaCode.ttf",
    "C:/Windows/Fonts/SegoeIcons.ttf",
)

_fonts_ready = False


def _prepare_fonts() -> None:
    """离屏渲染前注册系统字体（幂等，与 test_pages.py 同一份清单）。"""
    global _fonts_ready
    if _fonts_ready:
        return
    for path in UI_FONTS:
        if Path(path).exists():
            QFontDatabase.addApplicationFont(path)
    app = QApplication.instance()
    if app is not None:
        app.setFont(QFont("Microsoft YaHei UI", 9))
    _fonts_ready = True


class FakeWorker(QObject):
    """RunnerWorker 的替身：只记录调用、按需发信号（不建线程、不启浏览器）。"""

    started = Signal()
    finished = Signal(object)
    failed = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[str, dict[str, Any]]] = []

    # ---- 运行页会调用的线程安全方法 ----

    def start_run(
        self,
        course_url: str,
        rate: float = 1.5,
        mute: bool = True,
        max_lessons: int = 0,
        mode: str = "learn",
    ) -> bool:
        """记录一轮启动参数（真实实现会起 QThread；这里只记账）。"""
        self.calls.append(
            (
                "start_run",
                {
                    "course_url": course_url,
                    "rate": rate,
                    "mute": mute,
                    "max_lessons": max_lessons,
                    "mode": mode,
                },
            )
        )
        return True

    def request_pause(self) -> None:
        self.calls.append(("request_pause", {}))

    def request_resume(self) -> None:
        self.calls.append(("request_resume", {}))

    def request_stop(self) -> None:
        self.calls.append(("request_stop", {}))

    def request_skip(self) -> None:
        self.calls.append(("request_skip", {}))

    def shutdown(self) -> None:
        self.calls.append(("shutdown", {}))

    # ---- 断言辅助 ----

    def called(self, name: str) -> list[dict[str, Any]]:
        """某方法被调用的参数列表（按调用顺序）。"""
        return [payload for called_name, payload in self.calls if called_name == name]

    def names(self) -> list[str]:
        """全部被调用的方法名（按调用顺序）。"""
        return [name for name, _payload in self.calls]


@pytest.fixture(scope="module")
def live(qapp: QApplication, tmp_path_factory: pytest.TempPathFactory) -> Any:
    """整个模块共用一个主窗口（一个窗口只付一次主题装配成本，保证总时长 < 2s）。"""
    _prepare_fonts()
    config_path = tmp_path_factory.mktemp("lumina-ui-live") / "config.json"
    # 默认配置的课程链接已改为空串（UI-05）：测试显式给一条假链接，才能点「开始」。
    save_config(AppConfig(course_url=TEST_COURSE_URL), config_path)
    fake = FakeWorker()
    bus = EventBus()
    window = MainWindow(
        dark=True,
        mica=False,  # offscreen 没有 DWM，Mica 会退化成白块（截图用）
        bus=bus,
        worker_factory=lambda: fake,
        config_path=config_path,
    )
    # 不 show()：控件与事件处理不需要真显示，只有截图那条用例会临时显示一下（省一次全窗绘制）
    window.resize(1180, 900)
    qapp.processEvents()
    yield SimpleNamespace(window=window, fake=fake, bus=bus, config_path=config_path)
    window.close()
    window.deleteLater()
    qapp.processEvents()


class FakeClock:
    """可手动推进的虚拟时钟（「本次运行」计时用，不真等一秒）。"""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def fresh_page(qapp: QApplication, tmp_path: Path) -> Any:
    """独立运行页：虚拟时钟 + 假 worker + 临时配置（不依赖 module 窗口的残留状态）。"""
    _prepare_fonts()
    config_path = tmp_path / "config.json"
    save_config(AppConfig(course_url=TEST_COURSE_URL), config_path)
    clock = FakeClock()
    fake = FakeWorker()
    bus = EventBus()
    page = RunPage(
        bus=bus,
        worker_factory=lambda: fake,
        config_path=config_path,
        clock=clock,
    )
    page.resize(1180, 900)
    qapp.processEvents()
    yield SimpleNamespace(page=page, fake=fake, bus=bus, clock=clock)
    page.close()
    page.deleteLater()
    qapp.processEvents()


# ---------- 空闲态：启动时没有任何假课程 / 假日志 ----------


def test_idle_run_page_has_no_fake_data(fresh_page: Any, qapp: QApplication) -> None:
    """T27：首屏是空状态——课程「未开始」、进度 0、日志空、「最近运行」暂无记录。"""
    page = fresh_page.page
    assert page.state == "idle"
    assert page.course_title.text() == "未开始"
    assert page.course_badge.text() == "空闲"
    assert page.lesson_label.text() == "等待开始"
    assert page.platform_label.text() == ""
    assert page.ring.value() == 0
    assert (page.lesson_bar.value(), page.lesson_value_label.text()) == (0, "0%")
    assert (page.course_bar.value(), page.course_value_label.text()) == (0, "0 / 0")
    assert page.log_panel.entries() == []
    assert page.recent_rows == []
    assert page.recent_empty_label.text() == "暂无记录"
    # T30：只留两个真值统计（今日已学 / 待学课时），本轮时长改由状态条计时显示
    assert len(page.stats) == 2
    assert page.stats[0].value_label.text() == "0m"
    assert page.stats[1].value_label.text() == "—"
    assert page.elapsed_label.text() == "00:00"
    assert not page.empty_hint.isHidden()  # 空状态有引导文案，不是一块空白
    assert page.start_button.isEnabled()
    assert not page.pause_button.isEnabled()
    assert not page.stop_button.isEnabled()
    assert page.status_pill.property("state") == "info"
    assert "未开始" in page.status_pill.text()


# ---------- 配置 / 事件总线（这两条不依赖窗口状态）----------


def test_config_roundtrip_and_defaults(tmp_path: Path) -> None:
    """配置读写：缺失/坏 JSON/非法字段都回默认值，合法值原样回读。"""
    path = tmp_path / "config.json"
    assert load_config(path) == AppConfig()  # 文件不存在 → 默认值

    saved = AppConfig(
        course_url=TEST_COURSE_URL, rate=1.4, mode="review", max_lessons=3, mute=False
    )
    assert save_config(saved, path) is True
    assert load_config(path) == saved
    assert TEST_COURSE_URL in path.read_text(encoding="utf-8")

    path.write_text("{ 这不是 JSON", encoding="utf-8")  # 坏文件 → 默认值
    assert load_config(path) == AppConfig()

    path.write_text(
        '{"course_url": 5, "rate": 99, "mode": "nope", "max_lessons": -3}', encoding="utf-8"
    )
    config = load_config(path)
    assert config.course_url == DEFAULT_COURSE_URL
    assert config.rate == 1.8  # 越界夹到上限
    assert config.mode == "learn"
    assert config.max_lessons == 0


def test_event_bus_sink_delivers_events(qapp: QApplication) -> None:
    """QtEventSink 满足 EventSink 协议，且 emit 能送达 subscribe 的回调。"""
    bus = EventBus()
    received: list[object] = []

    def collect(event: object) -> None:
        received.append(event)

    bus.subscribe(collect)
    assert bus.subscriber_count == 1
    sink = QtEventSink(bus)
    assert isinstance(sink, EventSink)  # runtime_checkable 的结构化协议

    event = LessonStart(lesson_index=0, lesson_title="1.1 绪论")
    sink.emit(event)
    assert received == [event]

    bus.unsubscribe(collect)
    assert bus.subscriber_count == 0
    sink.emit(event)
    assert received == [event]  # 退订后不再收到


# ---------- 点「开始」：按设置页配置调 worker ----------


def test_start_uses_settings_config(live: Any, qapp: QApplication) -> None:
    """点「开始」→ 按设置页「运行」分组（落盘的 URL/倍速/模式/上限）调 start_run。"""
    window: MainWindow = live.window
    page = window.run_page
    settings = window.settings_page

    settings.course_url_input.setText(TEST_COURSE_URL)
    settings.rate_slider.setValue(140)  # 1.4x
    settings.max_lessons_spin.setValue(3)
    settings.mode_combo.setCurrentIndex(1)  # 复习
    qapp.processEvents()

    # 设置页改动已经落盘（运行页读的就是这份）
    stored = load_config(live.config_path)
    assert stored.course_url == TEST_COURSE_URL
    assert stored.rate == pytest.approx(1.4)
    assert stored.mode == "review"
    assert stored.max_lessons == 3

    assert page.start_button.isEnabled()
    assert not page.pause_button.isEnabled()
    page.start_button.click()
    qapp.processEvents()

    calls = live.fake.called("start_run")
    assert len(calls) == 1
    kwargs = calls[0]
    assert kwargs["course_url"] == TEST_COURSE_URL
    assert kwargs["rate"] == pytest.approx(1.4)
    assert kwargs["mute"] is True
    assert kwargs["max_lessons"] == 3
    assert kwargs["mode"] == "review"

    # 运行态：开始禁用，暂停/停止可用，日志清掉静态演示行、以「开始运行」开头
    assert page.state == "starting"
    assert not page.start_button.isEnabled()
    assert page.pause_button.isEnabled()
    assert page.stop_button.isEnabled()
    entries = page.log_panel.entries()
    assert len(entries) == 1
    assert entries[0].level == "info"
    assert "开始运行" in entries[0].message
    assert page.course_title.text() == "正在启动浏览器…"


# ---------- 事件流 → 界面 ----------


def test_events_update_run_page(live: Any, qapp: QApplication) -> None:
    """catalog.detected / lesson.start / lesson.retry / lesson.done 逐个落到界面上。"""
    page = live.window.run_page
    bus: EventBus = live.bus

    bus.publish(
        CatalogDetected(
            platform_id="wisdom",
            lesson_count=31,
            course_id="c1",
            course_title="中国饮食文化",
        )
    )
    qapp.processEvents()
    assert page.course_title.text() == "中国饮食文化"
    assert page.course_badge.text() == "wisdom"
    assert page.ring.value() == 0
    assert page.course_value_label.text() == "0 / 31"
    assert page.state == "running"

    bus.publish(LessonStart(lesson_index=3, lesson_title="2.4 二十四节气的智慧"))
    qapp.processEvents()
    assert page.lesson_label.text() == "第 4 节 · 2.4 二十四节气的智慧"
    assert page.lesson_bar.value() == 0

    bus.publish(
        LessonRetry(
            lesson_index=3,
            attempt=2,
            reason="平台进度回退",
            budget_left=1,
            lesson_title="2.4 二十四节气的智慧",
        )
    )
    bus.publish(
        LessonDone(
            lesson_index=3,
            lesson_title="2.4 二十四节气的智慧",
            platform_progress=100.0,
            duration_s=137.0,
        )
    )
    qapp.processEvents()

    # 进度环 / 课程进度 = 1/31 → 3%；本节进度 100%
    assert page.ring.value() == 3
    assert page.course_bar.value() == 3
    assert page.course_value_label.text() == "1 / 31"
    assert page.lesson_bar.value() == 100
    assert page.lesson_value_label.text() == "100%"

    # 两项统计：今日已学读 history（本轮还没收尾 → 仍是 0m），待学 = 31 - 1
    assert page.stats[0].value_label.text() == "0m"
    assert page.stats[1].value_label.text() == "30"
    assert "共 31 节" in page.stats[1].hint_label.text()

    # 日志：开始运行(INFO) / 目录(INFO) / 开始学习(INFO) / 重试(WARN) / 完成(OK)
    entries = page.log_panel.entries()
    assert [entry.level for entry in entries] == ["info", "info", "info", "warn", "ok"]
    assert entries[0].message.startswith("开始运行")
    assert "共 31 节" in entries[1].message
    assert entries[2].message.startswith("开始学习：第 4 节")
    assert "第 2 次" in entries[3].message
    assert entries[4].message.startswith("课时完成")

    # 日志面板逐行着色：#LogLevel 的 level 属性就是级别
    level_labels = page.findChildren(QLabel, "LogLevel")
    assert len(level_labels) == 5
    assert [label.property("level") for label in level_labels] == [
        "info",
        "info",
        "info",
        "warn",
        "ok",
    ]
    assert {label.text() for label in level_labels} == {"INFO", "WARN", "OK"}

    # 失败课时：ERROR 一行 + 失败计数（待学数不再重复扣）
    bus.publish(
        LessonFailed(
            lesson_index=5,
            reason=FailureReason.STALLED,
            lesson_title="2.6 茶文化",
            detail="平台进度 120s 未推进",
        )
    )
    qapp.processEvents()
    assert page.log_panel.entries()[-1].level == "error"
    assert "课时失败" in page.log_panel.entries()[-1].message
    # UI-13：失败课时下次仍是待学，不能从「待学课时」里扣掉（30 不动，失败数进 hint）
    assert page.stats[1].value_label.text() == "30"
    assert "失败 1 节" in page.stats[1].hint_label.text()


# ---------- T27：进度类数据真的接到界面上了 ----------


def test_catalog_and_lesson_progress_drive_metrics(
    fresh_page: Any, qapp: QApplication
) -> None:
    """catalog.detected(completed=8, pending=44, 52 节) + lesson.progress 的界面映射。"""
    page = fresh_page.page
    bus: EventBus = fresh_page.bus
    assert page.start_run() is True
    qapp.processEvents()

    bus.publish(
        CatalogDetected(
            platform_id="wisdom",
            lesson_count=52,
            course_id="c1",
            course_title="人工智能通识基础",
            completed_count=8,
            pending_count=44,
        )
    )
    qapp.processEvents()
    assert page.course_title.text() == "人工智能通识基础"
    assert page.course_badge.text() == "wisdom"
    # 课程进度 = 目录已完成 8 / 52 → 15%；待学课时 = 目录给的 44
    assert page.ring.value() == round(8 * 100 / 52)
    assert page.course_bar.value() == round(8 * 100 / 52)
    assert page.course_value_label.text() == "8 / 52"
    assert page.stats[1].value_label.text() == "44"
    assert "共 52 节" in page.stats[1].hint_label.text()

    bus.publish(LessonStart(lesson_index=10, lesson_title="第 11 节 AIGC核心概念"))
    qapp.processEvents()
    assert page.lesson_label.text() == "第 11 节 · 第 11 节 AIGC核心概念"
    assert page.lesson_bar.value() == 0

    # lesson.progress：本节进度 = 平台进度，附带播放位置 / 时长 / 读回倍速
    bus.publish(
        LessonProgress(
            lesson_index=10,
            lesson_title="第 11 节 AIGC核心概念",
            platform_progress=62.0,
            current_time_s=372.0,
            duration_s=600.0,
            rate=1.8,
            lag=4.0,
        )
    )
    qapp.processEvents()
    assert page.lesson_bar.value() == 62
    assert page.lesson_value_label.text() == "62%"
    assert page._platform_progress == pytest.approx(62.0)
    assert "平台 62%" in page.platform_label.text()
    assert "06:12 / 10:00" in page.platform_label.text()
    assert "1.8x" in page.platform_label.text()
    # 心跳本身不刷日志（界面组件更新，不往「实时日志」灌行）
    assert page.log_panel.entries()[-1].message.startswith("开始学习")

    # 读不到平台进度的心跳：不清零已显示的进度（不拿 0 冒充）
    bus.publish(
        LessonProgress(
            lesson_index=10,
            lesson_title="第 11 节 AIGC核心概念",
            platform_progress=None,
            current_time_s=378.0,
            duration_s=600.0,
        )
    )
    qapp.processEvents()
    assert page.lesson_bar.value() == 62

    # lesson.done：完成数 +1 → 环 9/52 = 17%，待学 -1，本节进度 100%
    bus.publish(
        LessonDone(
            lesson_index=10,
            lesson_title="第 11 节 AIGC核心概念",
            platform_progress=100.0,
            duration_s=450.0,
        )
    )
    qapp.processEvents()
    assert page.ring.value() == round(9 * 100 / 52)
    assert page.course_value_label.text() == "9 / 52"
    assert page.lesson_bar.value() == 100
    assert page.stats[1].value_label.text() == "43"
    # 今日已学只认 history（run.finished 落一条），运行中的课时完成数不往里累加
    assert page.stats[0].value_label.text() == "0m"

    # lesson.failed：失败计数（待学不扣，失败数写 hint）+ 状态胶囊提示
    bus.publish(
        LessonFailed(
            lesson_index=11,
            reason=FailureReason.STALLED,
            lesson_title="第 12 节 大模型微调",
            detail="平台进度 120s 未推进",
        )
    )
    qapp.processEvents()
    assert page.stats[1].value_label.text() == "43"
    assert "失败 1 节" in page.stats[1].hint_label.text()
    assert page.status_pill.property("state") == "warn"
    assert "有课时失败" in page.status_pill.text()
    assert page.log_panel.entries()[-1].level == "error"


def test_run_timer_increments_while_running_and_stops_after_finish(
    fresh_page: Any, qapp: QApplication
) -> None:
    """「本次运行」本地计时：运行中每秒递增，run.finished 停表并冻结。"""
    page = fresh_page.page
    clock: FakeClock = fresh_page.clock
    bus: EventBus = fresh_page.bus
    assert page.elapsed_label.text() == "00:00"

    assert page.start_run() is True
    qapp.processEvents()
    assert page._elapsed_timer.isActive()

    clock.advance(65.0)
    page.tick()  # 等价于 QTimer.timeout 触发一次
    assert page.elapsed_label.text() == "01:05"

    clock.advance(61.0)
    page.tick()
    assert page.elapsed_label.text() == "02:06"

    bus.publish(
        RunFinished(
            run_id="run-t27-timer",
            mode=RunMode.LEARN,
            lessons_done=2,
            lessons_failed=0,
            courses_done=1,
            duration_s=126.0,
            stopped_reason=StopReason.COMPLETED,
        )
    )
    qapp.processEvents()
    assert not page._elapsed_timer.isActive()
    # 停表后时间继续走，界面不再变（冻结在收尾时刻）
    clock.advance(600.0)
    page.tick()
    assert page.elapsed_label.text() == "02:06"
    # 真实 run.finished 才产生「最近运行」记录
    assert len(page.recent_rows) == 1
    assert not page.recent_empty_label.isVisible()
    assert "1 次" in page.recent_count_label.text()
    # 收尾时落一行 history：今日已学 = 126s → 2m
    assert page.stats[0].value_label.text() == "2m"


def test_run_finished_appends_history_record(fresh_page: Any, qapp: QApplication) -> None:
    """T30：run.finished → history.json 落一条完整记录，「最近运行」跟着多一行。"""
    page = fresh_page.page
    bus: EventBus = fresh_page.bus
    assert page.start_run() is True
    qapp.processEvents()
    bus.publish(
        CatalogDetected(
            platform_id="wisdom",
            lesson_count=10,
            course_id="c1",
            course_title="中国饮食文化",
            completed_count=2,
            pending_count=8,
        )
    )
    bus.publish(
        LessonDone(
            lesson_index=0,
            lesson_title="1.1 绪论",
            platform_progress=100.0,
            duration_s=200.0,
        )
    )
    bus.publish(
        RunFinished(
            run_id="run-t30-history",
            mode=RunMode.LEARN,
            lessons_done=1,
            lessons_failed=0,
            courses_done=1,
            duration_s=321.0,
            stopped_reason=StopReason.COMPLETED,
        )
    )
    qapp.processEvents()

    records = load_history(page.history_path)
    assert len(records) == 1
    record = records[0]
    assert record.course_title == "中国饮食文化"
    assert record.platform_id == "wisdom"
    assert record.mode == "learn"
    assert record.planned == 8  # 目录给的待学节数
    assert (record.completed, record.failed) == (1, 0)
    assert record.stop_cause == "completed"
    assert record.duration_s == pytest.approx(321.0)
    assert record.finished_at is not None
    assert record.started_at

    # 「最近运行」表格多一行，课程名来自本轮事件
    assert len(page.recent_rows) == 1
    texts = [label.text() for label in page.recent_rows[0].findChildren(QLabel)]
    assert "中国饮食文化" in texts
    assert "1 节完成" in texts
    assert page.recent_count_label.text().endswith("1 次")


def test_pause_resume_stop_calls_worker(live: Any, qapp: QApplication) -> None:
    """暂停/继续/停止真的调 request_*，按钮文案与状态胶囊跟着变。"""
    page = live.window.run_page
    fake: FakeWorker = live.fake

    page.pause_button.click()
    qapp.processEvents()
    assert fake.calls[-1][0] == "request_pause"
    assert page.pause_button.text() == "继续"
    assert page.state == "paused"
    assert "已暂停" in page.status_pill.text()
    assert page.status_pill.property("state") == "warn"

    page.pause_button.click()
    qapp.processEvents()
    assert fake.calls[-1][0] == "request_resume"
    assert page.pause_button.text() == "暂停"
    assert page.state == "running"
    assert "运行中" in page.status_pill.text()

    page.stop_button.click()
    qapp.processEvents()
    assert fake.calls[-1][0] == "request_stop"
    assert page.state == "stopping"
    assert "正在停止" in page.status_pill.text()
    assert not page.pause_button.isEnabled()


def test_overlay_and_human_required_set_attention_state(live: Any, qapp: QApplication) -> None:
    """overlay.detected / human.required：日志 WARN + 状态胶囊「需要你处理」。"""
    page = live.window.run_page
    bus: EventBus = live.bus

    # 真正要人处理的 overlay（await_human）才亮「需要你处理」；自动答对不算（UI-11）。
    bus.publish(
        OverlayDetected(
            overlay_kind=OverlayKind.QUIZ,
            action="await_human",
            detail="规则作答失败，等待人工",
            blocking=True,
        )
    )
    qapp.processEvents()
    assert page.log_panel.entries()[-1].level == "warn"
    assert "课中干扰" in page.log_panel.entries()[-1].message
    assert "需要你处理" in page.status_pill.text()

    bus.publish(
        HumanRequired(
            reason="captcha",
            hint="请在浏览器里完成滑块验证",
            timeout_s=60.0,
        )
    )
    qapp.processEvents()
    assert page.log_panel.entries()[-1].level == "warn"
    assert "需要你处理" in page.status_pill.text()
    assert page.status_pill.property("state") == "warn"


def test_course_and_run_finished_set_final_status(live: Any, qapp: QApplication) -> None:
    """course.done / run.finished：状态改「已完成」，暂停禁用。"""
    page = live.window.run_page
    bus: EventBus = live.bus

    bus.publish(
        CourseDone(
            course_id="c1",
            total=31,
            completed=1,
            failed=1,
            course_title="中国饮食文化",
            duration_s=400.0,
            stopped_reason=StopReason.COMPLETED,
        )
    )
    qapp.processEvents()
    # UI-01：有失败课时的「完成」不能是绿色 ok——降级 warn 并写明失败数。
    assert "已完成" in page.status_pill.text()
    assert "1 节失败" in page.status_pill.text()
    assert page.status_pill.property("state") == "warn"
    assert not page.pause_button.isEnabled()

    bus.publish(
        RunFinished(
            run_id="run-test-1",
            mode=RunMode.LEARN,
            lessons_done=1,
            lessons_failed=1,
            courses_done=1,
            duration_s=400.0,
            stopped_reason=StopReason.COMPLETED,
        )
    )
    qapp.processEvents()
    assert "已完成" in page.status_pill.text()
    assert page.status_pill.property("state") == "warn"
    assert page.log_panel.entries()[-1].level == "warn"
    assert "运行结束" in page.log_panel.entries()[-1].message
    assert not page.pause_button.isEnabled()
    assert not page.stop_button.isEnabled()

    # 线程真正收尾（QThread.finished → 页面 finished 信号）后又能点「开始」
    live.fake.finished.emit(RunState(stop_cause=RunStopCause.COMPLETED, lessons_done=1))
    qapp.processEvents()
    assert page.state == "idle"
    assert page.start_button.isEnabled()
    assert page.status_pill.property("state") == "ok"


# ---------- 截图 + 「已停止」收尾 ----------


def test_offscreen_screenshot(live: Any, qapp: QApplication) -> None:
    """再开一轮造几个假事件，把运行中的样子存成 _诊断/ui-run-live.png。"""
    page = live.window.run_page
    bus: EventBus = live.bus

    page.start_button.click()
    qapp.processEvents()
    bus.publish(
        CatalogDetected(
            platform_id="wisdom",
            lesson_count=31,
            course_id="c1",
            course_title="中国饮食文化",
        )
    )
    bus.publish(
        LessonStart(lesson_index=7, lesson_title="2.8 中国茶文化的流派")
    )
    bus.publish(
        LessonDone(
            lesson_index=6,
            lesson_title="2.7 八大菜系",
            platform_progress=100.0,
            duration_s=612.0,
        )
    )
    bus.publish(
        LessonRetry(
            lesson_index=7,
            attempt=1,
            reason="检测到课中弹题，重载后继续",
            budget_left=2,
            lesson_title="2.8 中国茶文化的流派",
        )
    )
    bus.publish(
        HumanRequired(reason="quiz", hint="规则作答失败，等待人工处理", timeout_s=120.0)
    )
    qapp.processEvents()

    assert page.state == "running"
    assert page.ring.value() == 3
    # 默认窗口 1180 宽时右侧（状态胶囊 / 导出诊断包）会被裁掉；截图放大到 1440 展示完整版式
    live.window.resize(1440, 940)
    live.window.show()
    qapp.processEvents()
    image = live.window.grab()
    assert not image.isNull()
    SCREENSHOT.parent.mkdir(parents=True, exist_ok=True)
    assert image.save(str(SCREENSHOT)), f"截图保存失败：{SCREENSHOT}"
    assert SCREENSHOT.stat().st_size > 10_000


def test_offscreen_screenshot_live_progress(
    qapp: QApplication, tmp_path: Path
) -> None:
    """T27 交付截图：真实进度在动的运行中界面（非零进度环 / 本节进度 / 实时日志）。"""
    _prepare_fonts()
    config_path = tmp_path / "config.json"
    save_config(AppConfig(course_url=TEST_COURSE_URL), config_path)
    fake = FakeWorker()
    bus = EventBus()
    window = MainWindow(
        dark=True,
        mica=False,
        bus=bus,
        worker_factory=lambda: fake,
        config_path=config_path,
    )
    window.resize(1440, 940)
    window.show()
    qapp.processEvents()
    try:
        page = window.run_page
        assert page.start_run() is True
        qapp.processEvents()
        # 截图演示用：假定已经跑了 12 分钟（计时本身的递增/停表由专门用例断言）
        page._run_started_mono -= 754.0
        page.tick()
        bus.publish(
            CatalogDetected(
                platform_id="wisdom",
                lesson_count=52,
                course_id="c1",
                course_title="人工智能通识基础",
                completed_count=8,
                pending_count=44,
            )
        )
        # 上一节先完成（环前进），再进当前节并喂一次进度心跳 → 本节 62%
        bus.publish(
            LessonDone(
                lesson_index=9,
                lesson_title="第 10 节 大模型提示词",
                platform_progress=100.0,
                duration_s=418.0,
            )
        )
        bus.publish(
            LessonStart(lesson_index=10, lesson_title="AIGC核心概念")
        )
        bus.publish(
            LessonProgress(
                lesson_index=10,
                lesson_title="AIGC核心概念",
                platform_progress=62.0,
                current_time_s=372.0,
                duration_s=600.0,
                rate=1.8,
                lag=4.0,
            )
        )
        bus.publish(
            LessonRetry(
                lesson_index=10,
                attempt=1,
                reason="检测到课中弹题，重载后继续",
                budget_left=2,
                lesson_title="AIGC核心概念",
            )
        )
        qapp.processEvents()

        assert page.state == "running"
        assert page.ring.value() == round(9 * 100 / 52)  # 非零进度环
        assert page.lesson_bar.value() == 62  # 非零本节进度
        assert page.course_value_label.text() == "9 / 52"
        assert page.stats[1].value_label.text() == "43"
        image = window.grab()
        assert not image.isNull()
        SCREENSHOT_PROGRESS.parent.mkdir(parents=True, exist_ok=True)
        assert image.save(str(SCREENSHOT_PROGRESS)), f"截图保存失败：{SCREENSHOT_PROGRESS}"
        assert SCREENSHOT_PROGRESS.stat().st_size > 10_000
    finally:
        window.close()
        window.deleteLater()
        qapp.processEvents()


def test_run_finished_user_stopped(live: Any, qapp: QApplication) -> None:
    """用户停止：run.finished(user_stopped) + 线程 finished(None/state) → 「已停止」可重开。"""
    page = live.window.run_page
    bus: EventBus = live.bus

    bus.publish(
        RunFinished(
            run_id="run-test-2",
            mode=RunMode.LEARN,
            lessons_done=1,
            lessons_failed=0,
            courses_done=1,
            duration_s=120.0,
            stopped_reason=StopReason.USER_STOPPED,
        )
    )
    live.fake.finished.emit(RunState(stop_cause=RunStopCause.USER_STOPPED, lessons_done=1))
    qapp.processEvents()

    assert "已停止" in page.status_pill.text()
    assert page.status_pill.property("state") == "info"
    assert not page.pause_button.isEnabled()
    assert not page.stop_button.isEnabled()
    assert page.start_button.isEnabled()  # 停止后可以再来一轮
    assert page.state == "idle"


# ---------- 真 RunnerWorker：线程 + loop 链路（桩会话，不启浏览器）----------


def test_runner_worker_stub_session_runs_in_thread(qtbot: Any) -> None:
    """真 RunnerWorker 跑通一轮：独立 QThread + 独立 asyncio loop + Runner + EventBus。

    浏览器会话、课型适配器、单课时播放函数全部换桩，所以**不启浏览器、不联网**；
    这条用例验证的是「界面以外那一半」的接线：start_run 起线程、事件经 QtEventSink
    回到主线程、结束发 finished(RunState)、浏览器会话被关闭。
    """
    from app.runner_worker import RunnerWorker
    from core.platform.base import Catalog, Lesson, PlatformProgress, ProgressSource
    from core.platform.registry import Registry
    from core.playback.lesson_runner import LessonOutcome, LessonStatus
    from core.session import SessionConfig

    class _FakePage:
        """只实现 worker 会用到的最小面（goto / wait_for_load_state / url）。"""

        url = TEST_COURSE_URL

        async def goto(self, url: str, **_kwargs: Any) -> None:
            self.url = url

        async def wait_for_load_state(self, _state: str, timeout: int = 8_000) -> None:
            return None

    class _FakeSession:
        """假会话：open 返回自身，page 是假页面，记一笔 close 方便断言。"""

        def __init__(self) -> None:
            self.page = _FakePage()
            self.closed = False

        async def open(self) -> _FakeSession:
            return self

        async def close(self) -> None:
            self.closed = True

    class _StubAdapter:
        """假课型：目录固定 1 节，进度 100%，没有任何干扰层。"""

        id = "stub"
        display_name = "脚手架课型"
        url_hints = ("studywisdomh5.zhihuishu.com",)
        probe_markers: tuple[str, ...] = ()
        exclusive = False

        def matches(self, url: str, _probe: Any = None) -> bool:
            return "studywisdomh5" in url

        async def catalog(self, _page: Any) -> Catalog:
            return Catalog(
                platform_id="stub",
                course_id="c1",
                course_title="脚手架课程",
                lessons=(Lesson(index=0, title="1.1 绪论"),),
            )

        async def activate(self, _page: Any, _lesson: Lesson) -> None:
            return None

        async def is_active(self, _page: Any, _lesson: Lesson) -> bool:
            return True

        async def progress(self, _page: Any, _lesson: Any = None) -> PlatformProgress:
            return PlatformProgress(lesson_percent=100.0, source=ProgressSource.DOM)

        async def overlays(self, _page: Any) -> tuple[()]:
            return ()

    async def fake_learner(
        _page: Any, _adapter: Any, _lesson: Any, _config: Any, _sink: Any
    ) -> LessonOutcome:
        """假播放函数：立刻成功（真实现要几十秒，测试不能等）。"""
        return LessonOutcome(
            status=LessonStatus.COMPLETED,
            reason="桩",
            platform_progress=100.0,
            duration_s=12.0,
        )

    class _Receiver(QObject):
        """主线程接收器（QObject 槽 → 跨线程排队，等价于运行页的订阅方式）。"""

        def __init__(self) -> None:
            super().__init__()
            self.events: list[object] = []
            self.states: list[object] = []
            self.failures: list[str] = []

        def on_event(self, event: object) -> None:
            self.events.append(event)

        def on_finished(self, state: object) -> None:
            self.states.append(state)

        def on_failed(self, message: str) -> None:
            self.failures.append(message)

    registry = Registry()
    registry.register(_StubAdapter())
    sessions: list[_FakeSession] = []

    def make_session(_config: Any) -> _FakeSession:
        session = _FakeSession()
        sessions.append(session)
        return session

    receiver = _Receiver()
    bus = EventBus()
    bus.subscribe(receiver.on_event)
    worker = RunnerWorker(
        bus,
        session_factory=make_session,
        session_config_factory=lambda: SessionConfig(headless=True),
        registry_factory=lambda: registry,
        learner=fake_learner,
        probe_settle_s=0.0,
        page_settle_s=0.0,
    )
    worker.finished.connect(receiver.on_finished)
    worker.failed.connect(receiver.on_failed)
    try:
        assert worker.start_run(
            course_url=TEST_COURSE_URL, rate=1.4, mute=True, max_lessons=2, mode="learn"
        ) is True
        qtbot.waitUntil(lambda: bool(receiver.states) or bool(receiver.failures), timeout=10_000)
    finally:
        worker.wait(5_000)

    assert receiver.failures == []
    state = receiver.states[0]
    assert isinstance(state, RunState)
    assert state.lessons_done == 1
    assert state.stop_cause is RunStopCause.COMPLETED

    kinds = [getattr(event, "kind", "") for event in receiver.events]
    assert "auth.probe" in kinds
    assert "catalog.detected" in kinds
    assert "lesson.start" in kinds and "lesson.done" in kinds
    assert "run.finished" in kinds
    assert sessions and sessions[0].closed is True  # 线程收尾时浏览器会话被关掉
