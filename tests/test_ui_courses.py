"""T28 离屏 UI 测试：课程页真实课程卡 + 侧栏当前账号（不启浏览器、不联网）。

约定与 ``tests/test_ui_live.py`` 一致：

* 全部在 ``QT_QPA_PLATFORM=offscreen`` 下跑；
* **不启动浏览器**：``RunnerWorker`` 一律换成 ``FakeWorker``（只记录调用 + 按需发信号），
  事件直接走 ``EventBus``（与内核子线程同一条路：``QtEventSink.emit`` → ``bus.event``）；
* 课程数据来自真机首页快照（``tests/fixtures/homepage_20261215.html``）解析出来的
  ``CourseSummary``，不是编的；
* 顺手把「课程页真实卡片 + 侧栏账号」按成 ``_诊断/ui-courses-account.png``。

为什么单独一个文件而不是塞进 ``test_ui_live.py``：T30 正在同一批文件里改运行页与日志面板，
把 T28 的用例放独立文件可以互不打架（两边都在改 ``tests/``），也更容易定位回归。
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
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QProgressBar

from app.bus import EventBus
from app.config import AppConfig, load_config, save_config
from app.main_window import MainWindow
from app.pages import CoursesPage
from core.events import AccountDetected, CourseListEvent, CourseSummary

REPO_ROOT = Path(__file__).resolve().parents[1]
SCREENSHOT = REPO_ROOT / "_诊断" / "ui-courses-account.png"
FIXTURE = Path(__file__).parent / "fixtures" / "homepage_20261215.html"

#: 真机首页快照里那两门共享课的入口 URL（第二门卡片的 fromUrl）。
AI_ENTRY_URL = (
    "https://studywisdomh5.zhihuishu.com/study/index?recruitAndCourseId=4e5a515941514859454a58585c4159465f"
)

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
    """离屏渲染前注册系统字体（幂等，与 test_ui_live.py 同一份清单）。"""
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


def _real_courses() -> list[CourseSummary]:
    """真机快照（2026-12-15 学生首页）那 2 门共享课，做成事件层课程摘要。"""
    return [
        CourseSummary(
            name="舌尖上的云南",
            partition="共享课",
            progress=100.0,
            entry_url=None,
            source_url="https://onlineweb.zhihuishu.com/onlinestuh5",
        ),
        CourseSummary(
            name="人工智能通识基础（大模型篇）",
            partition="共享课",
            progress=45.0,
            entry_url=AI_ENTRY_URL,
            source_url="https://onlineweb.zhihuishu.com/onlinestuh5",
        ),
    ]


class FakeWorker(QObject):
    """RunnerWorker 的替身：只记录调用、按需发信号（不建线程、不启浏览器）。"""

    started = Signal()
    finished = Signal(object)
    failed = Signal(str)
    refreshed = Signal(bool)

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[str, dict[str, Any]]] = []
        #: 与真 worker 同语义：页面用它给 failed / started 分流
        self.mode = "idle"
        #: ``refresh_session()`` 的返回值（测「正忙」分支时置 False）
        self.refresh_result = True

    def start_run(self, course_url: str, **_kwargs: Any) -> bool:
        self.mode = "run"
        self.calls.append(("start_run", {"course_url": course_url}))
        return True

    def refresh_session(self) -> bool:
        self.calls.append(("refresh_session", {}))
        if self.refresh_result:
            self.mode = "refresh"
        return self.refresh_result

    def shutdown(self) -> None:
        self.calls.append(("shutdown", {}))

    def called(self, name: str) -> list[dict[str, Any]]:
        """某方法被调用的参数列表（按调用顺序）。"""
        return [payload for called, payload in self.calls if called == name]

    def names(self) -> list[str]:
        """全部被调用的方法名（按调用顺序）。"""
        return [name for name, _payload in self.calls]


@pytest.fixture
def courses_page(qapp: QApplication, tmp_path: Path) -> Any:
    """独立的课程页：假 worker + 临时配置（不依赖主窗口，也不碰浏览器）。"""
    _prepare_fonts()
    config_path = tmp_path / "config.json"
    save_config(AppConfig(), config_path)
    fake = FakeWorker()
    bus = EventBus()
    page = CoursesPage(bus=bus, worker_factory=lambda: fake, config_path=config_path)
    page.resize(1180, 900)
    qapp.processEvents()
    yield SimpleNamespace(page=page, fake=fake, bus=bus, config_path=config_path)
    page.close()
    page.deleteLater()
    qapp.processEvents()


@pytest.fixture
def window(qapp: QApplication, tmp_path: Path) -> Any:
    """一扇主窗口（含五页 + 侧栏账号卡），worker 全部换成替身。"""
    _prepare_fonts()
    config_path = tmp_path / "config.json"
    save_config(AppConfig(), config_path)
    fake = FakeWorker()
    bus = EventBus()
    win = MainWindow(
        dark=True,
        mica=False,  # offscreen 没有 DWM，Mica 会退化成白块（截图用）
        bus=bus,
        worker_factory=lambda: fake,
        config_path=config_path,
    )
    win.resize(1180, 900)
    qapp.processEvents()
    yield SimpleNamespace(window=win, fake=fake, bus=bus, config_path=config_path)
    win.close()
    win.deleteLater()
    qapp.processEvents()


# ---------- 空状态 + 刷新课程列表 ----------


def test_courses_page_empty_state(courses_page: Any) -> None:
    """首屏：没有卡片、没有假数据，只有「还没有课程数据」+「刷新课程列表」。"""
    page = courses_page.page
    assert page.course_cards == []
    assert page.course_names == []
    assert not page.empty_card.isHidden()
    assert [label.text() for label in page.summary_values] == ["—", "—", "—", "—"]
    assert page.findChildren(QProgressBar, "Progress") == []
    texts = {label.text() for label in page.findChildren(QLabel)}
    assert "还没有课程数据" in texts
    assert page.status_badge.text() == "未刷新课程列表"


def test_refresh_button_calls_worker(courses_page: Any, qapp: QApplication) -> None:
    """点「刷新课程列表」→ worker.refresh_session()；刷新期间按钮禁用，回信号后恢复。"""
    page = courses_page.page
    fake: FakeWorker = courses_page.fake
    page.empty_refresh_button.click()
    qapp.processEvents()
    assert fake.names() == ["refresh_session"]
    assert not page.empty_refresh_button.isEnabled()
    assert not page.refresh_button.isEnabled()
    assert page.status_badge.text() == "正在打开学生端首页…"

    fake.refreshed.emit(True)
    qapp.processEvents()
    assert page.empty_refresh_button.isEnabled()
    assert page.refresh_button.isEnabled()


def test_refresh_is_rejected_while_worker_is_busy(courses_page: Any, qapp: QApplication) -> None:
    """worker 正在跑一轮（refresh_session 返回 False）→ 提示稍后再试，按钮立即恢复。"""
    page = courses_page.page
    courses_page.fake.refresh_result = False
    assert page.refresh_courses() is False
    qapp.processEvents()
    assert "稍后再刷新" in page.status_badge.text()
    assert page.empty_refresh_button.isEnabled()


def test_refresh_failure_shows_readable_status(courses_page: Any, qapp: QApplication) -> None:
    """刷新失败（比如等待登录超时）→ 状态胶囊给人话，按钮恢复可再试。"""
    page = courses_page.page
    page.refresh_courses()
    qapp.processEvents()
    courses_page.fake.failed.emit("RunnerWorkerError: 等待人工登录超时（300s）")
    qapp.processEvents()
    assert "刷新失败" in page.status_badge.text()
    assert "300s" in page.status_badge.text()
    assert page.status_badge.property("state") == "error"
    assert page.empty_refresh_button.isEnabled()

    # 失败后 worker 紧接着发 refreshed(False)：不能把上面那条错误文案盖掉
    courses_page.fake.refreshed.emit(False)
    qapp.processEvents()
    assert "刷新失败" in page.status_badge.text()
    assert page.empty_refresh_button.isEnabled()


# ---------- course.list → 真实课程卡 ----------


def test_course_list_renders_real_cards(courses_page: Any, qapp: QApplication) -> None:
    """喂一条 course.list → 两张真卡片（课名 / 分区徽章 / 进度 / 入口按钮）。"""
    page = courses_page.page
    courses_page.bus.publish(
        CourseListEvent(
            courses=_real_courses(),
            source="https://onlineweb.zhihuishu.com/onlinestuh5",
        )
    )
    qapp.processEvents()

    assert page.course_names == ["舌尖上的云南", "人工智能通识基础（大模型篇）"]
    assert len(page.course_cards) == 2
    assert page.empty_card.isHidden()

    # 进度条：100% / 45%
    bars = page.findChildren(QProgressBar, "Progress")
    assert len(bars) == 2
    assert [bar.value() for bar in bars] == [100, 45]

    # 分区徽章 + 进度文案（读不到进度要写「进度未知」，不拿 0 冒充）
    texts = {label.text() for label in page.findChildren(QLabel)}
    assert "共享课" in texts
    assert "进度 100%" in texts
    assert "进度 45%" in texts

    # 只有带 entry_url 的卡片能点「用这门课开始」
    assert [button.isEnabled() for button in page.use_buttons] == [False, True]
    assert {button.text() for button in page.use_buttons} == {"用这门课开始"}

    # 汇总 chip：2 门 / 已完成 1 / 进行中 1 / 平均 73%（100 与 45）
    assert [label.text() for label in page.summary_values] == [
        "2",
        "1",
        "1",
        f"{round((100 + 45) / 2)}%",
    ]
    assert page.status_badge.text() == "共 2 门课"


def test_course_list_empty_renders_empty_state(courses_page: Any, qapp: QApplication) -> None:
    """空 course.list = 「首页上没有正在读的课程」：清掉旧卡片、回到空状态。"""
    page = courses_page.page
    courses_page.bus.publish(CourseListEvent(courses=_real_courses()))
    qapp.processEvents()
    assert len(page.course_cards) == 2

    courses_page.bus.publish(
        CourseListEvent(courses=[], source="https://onlineweb.zhihuishu.com/onlinestuh5")
    )
    qapp.processEvents()
    assert page.course_cards == []
    assert not page.empty_card.isHidden()
    assert [label.text() for label in page.summary_values] == ["0", "0", "0", "—"]


def test_use_course_writes_config_and_requests_page_switch(
    courses_page: Any, qapp: QApplication
) -> None:
    """点「用这门课开始」→ entry_url 写进配置 + 请求切页；**不**自动开跑。"""
    page = courses_page.page
    courses_page.bus.publish(CourseListEvent(courses=_real_courses()))
    qapp.processEvents()

    requested: list[str] = []
    page.start_course_requested.connect(requested.append)
    page.use_buttons[1].click()
    qapp.processEvents()

    assert requested == [AI_ENTRY_URL]
    assert page.last_course_url == AI_ENTRY_URL
    config = load_config(courses_page.config_path)
    assert config.course_url == AI_ENTRY_URL
    # 其它配置项原样保留（只换课程链接）
    assert config.rate == AppConfig().rate
    assert config.mode == AppConfig().mode
    assert "start_run" not in courses_page.fake.names()


def test_use_course_skips_empty_entry_url(courses_page: Any, qapp: QApplication) -> None:
    """没有 entry_url 的卡片：按钮禁用，点了也不写配置、不发信号。"""
    page = courses_page.page
    courses_page.bus.publish(CourseListEvent(courses=_real_courses()))
    qapp.processEvents()
    requested: list[str] = []
    page.start_course_requested.connect(requested.append)
    page.use_buttons[0].click()  # 禁用的按钮点击不会触发
    qapp.processEvents()
    assert requested == []
    assert load_config(courses_page.config_path).course_url == AppConfig().course_url


# ---------- account.detected → 侧栏账号 ----------


def test_account_detected_updates_sidebar(window: Any, qapp: QApplication) -> None:
    """喂一条 account.detected → 侧栏底部账号卡显示昵称 + 学校（头像取首字母）。"""
    win: MainWindow = window.window
    card = win.account_card
    assert card.title() == "未登录"
    assert card.subtitle() == "未检测到账号"

    window.bus.publish(
        AccountDetected(
            display_name="陈泽源",
            school="福建农业职业技术学院",
            avatar_url="https://image.zhihuishu.com/zhs/zd/avatar/202611/x_s2.png",
        )
    )
    qapp.processEvents()
    assert card.title() == "陈泽源"
    assert card.subtitle() == "福建农业职业技术学院"
    assert win.account_name == "陈泽源"
    assert win.account_school == "福建农业职业技术学院"
    # 头像占位（qfluentwidgets 的 AvatarWidget 把首字母画在圆形底上）
    assert card.avatar.text() == "陈泽源"


def test_account_detected_logged_out_falls_back(window: Any, qapp: QApplication) -> None:
    """没读到昵称且判定未登录 → 「未登录 / 未检测」，不编一个假名字。"""
    win: MainWindow = window.window
    window.bus.publish(AccountDetected(logged_in=False))
    qapp.processEvents()
    assert win.account_card.title() == "未登录"
    assert win.account_card.subtitle() == "未检测到账号"
    assert win.account_name is None


# ---------- 课程页 → 运行页（整链）----------


def test_use_course_switches_to_run_page(window: Any, qapp: QApplication) -> None:
    """整链：课程页点「用这门课开始」→ 配置落盘 + 切到运行页 + 运行页有提示，但不自动开跑。"""
    win: MainWindow = window.window
    window.bus.publish(CourseListEvent(courses=_real_courses()))
    win.switch_to(win.courses_page)
    qapp.processEvents()
    assert win.stackedWidget.currentWidget() is win.courses_page

    win.courses_page.use_buttons[1].click()
    qapp.processEvents()

    assert win.stackedWidget.currentWidget() is win.run_page
    assert load_config(window.config_path).course_url == AI_ENTRY_URL
    assert win.settings_page.course_url_input.text() == AI_ENTRY_URL
    assert "start_run" not in window.fake.names()  # 不自动开跑
    messages = [entry.message for entry in win.run_page.log_panel.entries()]
    assert any("已选课程链接" in message for message in messages)


# ---------- 离屏截图 ----------


def test_offscreen_screenshot_courses_and_account(qapp: QApplication, tmp_path: Path) -> None:
    """交付截图：课程页真实卡片（2 门共享课）+ 侧栏当前账号。"""
    _prepare_fonts()
    config_path = tmp_path / "config.json"
    save_config(AppConfig(), config_path)
    fake = FakeWorker()
    bus = EventBus()
    win = MainWindow(dark=True, mica=False, bus=bus, worker_factory=lambda: fake, config_path=config_path)
    win.resize(1440, 940)
    win.show()
    qapp.processEvents()
    try:
        bus.publish(
            AccountDetected(
                display_name="陈泽源",
                school="福建农业职业技术学院",
                avatar_url="https://image.zhihuishu.com/zhs/zd/avatar/202611/x_s2.png",
            )
        )
        bus.publish(
            CourseListEvent(
                courses=_real_courses(),
                source="https://onlineweb.zhihuishu.com/onlinestuh5",
            )
        )
        win.switch_to(win.courses_page)
        qapp.processEvents()
        # 侧栏账号卡的标题/副标题是 250ms 淡入动画（textOpacity 0→1）：等它跑完再截图，
        # 否则截出来文字是半透明的（真机上用户 0.25s 后看到的就是全亮）。
        QTest.qWait(400)
        qapp.processEvents()

        page = win.courses_page
        assert len(page.course_cards) == 2
        assert win.account_card.title() == "陈泽源"
        image = win.grab()
        assert not image.isNull()
        SCREENSHOT.parent.mkdir(parents=True, exist_ok=True)
        assert image.save(str(SCREENSHOT)), f"截图保存失败：{SCREENSHOT}"
        assert SCREENSHOT.stat().st_size > 10_000
    finally:
        win.close()
        win.deleteLater()
        qapp.processEvents()


# ---------- 真 worker 的刷新链路（QThread + Signal，不启浏览器）----------


def test_real_worker_refresh_thread_emits_refreshed(qtbot: Any, qapp: QApplication) -> None:
    """真 ``RunnerWorker.refresh_session()``：QThread 跑完发 ``refreshed(True)``，事件经 bus 到主线程。

    这条用例守住三个接线点：``refresh_session`` 起线程 → ``_refresh`` 走桩会话 →
    ``refreshed`` 信号回到界面线程（课程页据此恢复按钮）；顺便确认它**不**发 ``finished``
    （刷会话不是一轮运行，不能把运行页状态机带跑）。
    """
    from app.bus import QtEventSink
    from app.runner_worker import RunnerWorker
    from core.session import SessionConfig
    from tests.test_account_snapshot import ACCOUNT, ROWS, StubHomePage, StubSession

    bus = EventBus()
    received: list[object] = []
    bus.subscribe(received.append)
    results: list[bool] = []
    finished: list[object] = []
    page = StubHomePage(account=ACCOUNT, rows=ROWS)
    worker = RunnerWorker(
        sink=QtEventSink(bus),
        session_factory=lambda _config: StubSession(page),
        session_config_factory=lambda: SessionConfig(headless=True),
        probe_settle_s=0.0,
    )
    worker.refreshed.connect(results.append)
    worker.finished.connect(finished.append)
    try:
        assert worker.refresh_session() is True
        assert worker.mode == "refresh"
        qtbot.waitUntil(lambda: bool(results), timeout=15_000)
    finally:
        worker.wait(5_000)

    assert results == [True]
    assert finished == []  # 刷新不发 finished（不是一轮运行）
    kinds = [getattr(event, "kind", "") for event in received]
    assert kinds == ["auth.probe", "account.detected", "course.list"]

