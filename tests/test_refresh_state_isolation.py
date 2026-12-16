"""回归：课程页「刷新课程列表」的事件不得污染运行页状态机。

真机现场（2026-12-17 00:12~00:15）：刷新会话期间发了 session.started / human.required，
运行页 _state 被抬成 RUNNING、胶囊挂上「需要你处理」；登录成功后胶囊不消失，
再点「开始」被 ACTIVE_STATES 拦住 → 点了没反应。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication

from app.bus import EventBus
from app.config import AppConfig, save_config
from app.main_window import MainWindow
from app.pages.run_page import STATE_IDLE, STATE_RUNNING, STATE_STARTING
from core.events import AccountDetected, AuthProbe, HumanRequired, SessionStarted

COURSE_URL = "https://example.test/course"


class _FakeWorker(QObject):
    """只记账的 worker 替身。"""

    finished = Signal(object)
    failed = Signal(str)
    refreshed = Signal(bool)
    started = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.mode = "refresh"
        self.started_calls: list[dict] = []

    def start_run(self, **kwargs: object) -> bool:
        self.started_calls.append(kwargs)
        self.mode = "run"
        return True

    def request_pause(self) -> None: ...

    def request_resume(self) -> None: ...

    def request_stop(self) -> None: ...

    def request_skip(self) -> None: ...


def _make_window(tmp_path, qapp: QApplication):
    cfg = tmp_path / "config.json"
    save_config(AppConfig(course_url=COURSE_URL), cfg)
    bus = EventBus()
    fake = _FakeWorker()
    window = MainWindow(
        dark=True, mica=False, bus=bus, worker_factory=lambda: fake, config_path=cfg
    )
    qapp.processEvents()
    return window, bus, fake, cfg


def test_refresh_events_do_not_dirty_run_state(tmp_path, qapp: QApplication) -> None:
    window, bus, fake, _cfg = _make_window(tmp_path, qapp)
    rp = window.run_page
    assert rp._state == STATE_IDLE

    bus.publish(SessionStarted(session_id="s1", browser="msedge", headless=False))
    assert rp._state == STATE_IDLE, "刷新会话的 session.started 不应把运行页抬成 RUNNING"

    bus.publish(AuthProbe(valid=False, note="被重定向到登录域 passport.zhihuishu.com"))
    bus.publish(HumanRequired(reason="login_required", hint="请登录", timeout_s=300.0))
    assert "需要你处理" not in rp.status_pill.text(), "刷新触发的 login_required 不该亮运行页胶囊"
    assert rp._state == STATE_IDLE

    bus.publish(AuthProbe(valid=True, note="登录完成，登录态已保存"))
    bus.publish(AccountDetected(display_name="陈嘉明", school=None, avatar_url=None, logged_in=True))
    qapp.processEvents()

    # 这时点「开始」必须真的能启动（被 ACTIVE_STATES 拦住就修回到这里）
    assert rp.start_run() is True
    assert rp._state == STATE_STARTING
    assert fake.started_calls, "start_run 应把参数交给 worker"
    window.close()
    window.deleteLater()
    qapp.processEvents()


def test_normal_run_still_upgrades_to_running_on_session_started(tmp_path, qapp: QApplication) -> None:
    window, bus, _fake, _cfg = _make_window(tmp_path, qapp)
    rp = window.run_page
    assert rp.start_run() is True
    assert rp._state == STATE_STARTING
    bus.publish(SessionStarted(session_id="s2", browser="msedge", headless=False))
    assert rp._state == STATE_RUNNING
    window.close()
    window.deleteLater()
    qapp.processEvents()
