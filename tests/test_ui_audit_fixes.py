"""F2 界面修复回归（审计 04）：UI-01/02/03/04/05/06/08 + UI-11/12/13/14/15/16/18 与 S-05。

全部离屏 + 假 worker + 临时配置：不启动浏览器、不联网、不写真实 userdata。
"""

from __future__ import annotations

import json
import os
import platform
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QObject, QUrl, Signal
from PySide6.QtWidgets import QApplication, QLabel, QMessageBox

import app.pages.run_page as run_page_module
import app.pages.settings_page as settings_page_module
from app.bus import EventBus
from app.config import (
    DEFAULT_COURSE_URL,
    AppConfig,
    load_config,
    normalize_course_url,
    save_config,
)
from app.history import RunRecord, append_run, iso_now
from app.history import load as load_history
from app.main_window import MainWindow
from app.pages import RunPage, SettingsPage
from app.pages.run_page import (
    IDLE_COURSE_TITLE,
    describe_stop,
    history_badge,
)
from core.ai import AiConfig, save_ai_config
from core.events import (
    AccountDetected,
    CatalogDetected,
    CourseListEvent,
    LessonDone,
    OverlayDetected,
    OverlayKind,
    RunFinished,
    RunMode,
    StopReason,
)
from core.runner import RunState, RunStopCause

COURSE_URL = "https://example.test/course"


class FakeWorker(QObject):
    """只记账 / 按需发信号的 RunnerWorker 替身（不建线程、不启浏览器）。"""

    started = Signal()
    finished = Signal(object)
    failed = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.start_result = True
        # RunnerWorker 有 mode 属性；运行页靠它区分「一轮运行」与「刷新课程列表」
        self.mode = "run"

    def start_run(
        self,
        course_url: str,
        rate: float = 1.5,
        mute: bool = True,
        max_lessons: int = 0,
        mode: str = "learn",
    ) -> bool:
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
        return self.start_result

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


@pytest.fixture
def environment(qapp: QApplication, tmp_path: Path) -> Any:
    """独立运行页：临时配置（带一条假课程链接）+ 假 worker + 独立事件总线。"""
    config_path = tmp_path / "config.json"
    save_config(AppConfig(course_url=COURSE_URL), config_path)
    bus = EventBus()
    fake = FakeWorker()
    page = RunPage(bus=bus, worker_factory=lambda: fake, config_path=config_path)
    page.resize(1180, 900)
    qapp.processEvents()
    yield SimpleNamespace(page=page, fake=fake, bus=bus, config_path=config_path)
    page.close()
    page.deleteLater()
    qapp.processEvents()


# ---------- UI-05：默认课程链接为空，不再静默回填真实课程 ----------


def test_default_course_url_is_empty_and_invalid_never_backfills(tmp_path: Path) -> None:
    assert DEFAULT_COURSE_URL == ""
    assert AppConfig().course_url == ""
    path = tmp_path / "config.json"
    for raw in ("  ", "not a url", 42, None):
        path.write_text(json.dumps({"course_url": raw}), encoding="utf-8")
        assert load_config(path).course_url == ""
    # 旧配置缺 course_url 也不回填任何真实课程
    path.write_text(json.dumps({"rate": 1.4}), encoding="utf-8")
    assert load_config(path).course_url == ""
    assert normalize_course_url(" https://example.test/x ") == "https://example.test/x"
    assert normalize_course_url("ftp://example.test/x") == ""


def test_settings_clears_invalid_url_without_backfill_and_blocks_start(
    qapp: QApplication, tmp_path: Path
) -> None:
    config_path = tmp_path / "config.json"
    save_config(AppConfig(course_url=COURSE_URL), config_path)
    settings = SettingsPage(config_path=config_path, ai_config_path=tmp_path / "ai.json")
    try:
        assert settings.course_url_input.text() == COURSE_URL
        settings.course_url_input.setText("")
        assert load_config(config_path).course_url == ""
        assert settings.course_url_hint.text() != ""
        settings.course_url_input.setText("not a url")
        assert load_config(config_path).course_url == ""
        assert "http" in settings.course_url_hint.text()
    finally:
        settings.close()
    # 没填有效链接：开始按钮拒绝，不调 worker、不停留在启动占位、可马上再点
    fake = FakeWorker()
    run = RunPage(bus=EventBus(), worker_factory=lambda: fake, config_path=config_path)
    try:
        assert run.start_run() is False
        assert fake.calls == []
        assert "缺少课程链接" in run.status_pill.text()
        assert "无法开始" in run.log_panel.entries()[-1].message
        assert run.state == "idle"
        assert not run._elapsed_timer.isActive()
        assert run.start_button.isEnabled()
    finally:
        run.close()
    # 全新配置（没有 config.json）时输入框为空，不是某条真实课程
    fresh = SettingsPage(
        config_path=tmp_path / "new" / "config.json", ai_config_path=tmp_path / "new" / "ai.json"
    )
    try:
        assert fresh.course_url_input.text() == ""
        assert fresh.course_url_hint.text() != ""
    finally:
        fresh.close()


# ---------- UI-01：结束态映射 + stop_detail 展示 + 历史徽章 ----------


def test_stop_mapping_covers_all_terminal_causes() -> None:
    assert describe_stop(StopReason.COMPLETED) == ("● 已完成", "ok")
    assert describe_stop(StopReason.USER_STOPPED) == ("● 已停止", "info")
    for cause in (
        StopReason.FATAL_ERROR,
        StopReason.UNSUPPORTED,
        StopReason.AUTH_LOST,
        RunStopCause.CONSECUTIVE_FAILURES,
        RunStopCause.FATAL_ERROR,
    ):
        text, state = describe_stop(cause)
        assert state == "error" and "运行失败" in text
    text, state = describe_stop("empty_plan")
    assert state == "warn" and "未运行" in text
    assert describe_stop("time_limit")[1] == "info"
    assert "时长上限" in describe_stop("time_limit")[0]
    text, state = describe_stop("completed", failed=2)
    assert state == "warn" and "2 节失败" in text
    # 历史徽章同步：失败绝不能显示成完成;旧记录 (None) 有失败也不说完成
    assert history_badge("fatal_error") == ("失败", "error")
    assert history_badge("unsupported") == ("失败", "error")
    assert history_badge("completed", failed=1) == ("有失败", "warn")
    assert history_badge("user_stopped") == ("停止", "info")
    assert history_badge(None, failed=2) == ("未完成", "warn")
    assert history_badge(None) == ("完成", "ok")


def test_fatal_run_finished_shows_error_and_failed_history_badge(
    environment: Any, qapp: QApplication
) -> None:
    page = environment.page
    assert page.start_run() is True
    qapp.processEvents()
    environment.bus.publish(
        RunFinished(
            run_id="run-fatal",
            mode=RunMode.LEARN,
            lessons_done=0,
            lessons_failed=2,
            courses_done=1,
            duration_s=12.0,
            stopped_reason=StopReason.FATAL_ERROR,
        )
    )
    qapp.processEvents()
    assert "运行失败" in page.status_pill.text()
    assert page.status_pill.property("state") == "error"
    assert len(page.recent_rows) == 1
    badges = page.recent_rows[0].findChildren(QLabel, "Badge")
    assert [badge.text() for badge in badges] == ["失败"]
    assert badges[0].property("state") == "error"


def test_worker_finished_shows_stop_detail_and_failed_status(
    environment: Any, qapp: QApplication
) -> None:
    page = environment.page
    assert page.start_run() is True
    qapp.processEvents()
    environment.fake.finished.emit(
        RunState(
            stop_cause=RunStopCause.CONSECUTIVE_FAILURES,
            lessons_failed=2,
            stop_detail="连续 2 节课失败（上限 2），停止整轮运行",
        )
    )
    qapp.processEvents()
    assert page.state == "idle"
    assert "连续失败" in page.status_pill.text()
    assert page.status_pill.property("state") == "error"
    assert not page.stop_detail_label.isHidden()
    assert "连续 2 节课失败" in page.stop_detail_label.text()
    assert any("连续 2 节课失败" in entry.message for entry in page.log_panel.entries())
    assert page.start_button.isEnabled()


def test_worker_stop_cause_refines_history_badge(environment: Any, qapp: QApplication) -> None:
    """core 把 EMPTY_PLAN 折成 completed；worker 的 state.stop_cause 更细，要更正历史徽章。"""
    page = environment.page
    assert page.start_run() is True
    qapp.processEvents()
    environment.bus.publish(
        RunFinished(
            run_id="run-empty",
            mode=RunMode.LEARN,
            lessons_done=0,
            lessons_failed=0,
            courses_done=1,
            duration_s=1.0,
            stopped_reason=StopReason.COMPLETED,
        )
    )
    qapp.processEvents()
    assert load_history(page.history_path)[-1].stop_cause == "completed"
    environment.fake.finished.emit(
        RunState(stop_cause=RunStopCause.EMPTY_PLAN, stop_detail="学习模式下没有待学课时")
    )
    qapp.processEvents()
    assert load_history(page.history_path)[-1].stop_cause == "empty_plan"
    badges = page.recent_rows[0].findChildren(QLabel, "Badge")
    assert [badge.text() for badge in badges] == ["未完成"]
    assert "没有待学课时" in page.status_pill.text()
    assert "学习模式下没有待学课时" in page.stop_detail_label.text()


# ---------- UI-02：开始被拒 / 惰性失败后清占位、停表、按钮恢复 ----------


def test_start_refused_by_busy_worker_rolls_back_idle_state(
    environment: Any, qapp: QApplication
) -> None:
    page = environment.page
    environment.fake.start_result = False
    assert page.start_run() is False
    qapp.processEvents()
    assert page.state == "idle"
    assert page.course_title.text() == IDLE_COURSE_TITLE
    assert page.course_badge.text() == "空闲"
    assert page._run_started_mono is None
    assert not page._elapsed_timer.isActive()
    assert page.elapsed_label.text() == "00:00"
    assert page.start_button.isEnabled()
    assert not page.pause_button.isEnabled()
    assert "没有开始" in page.status_pill.text()
    assert any("worker 正忙" in entry.message for entry in page.log_panel.entries())


def test_start_refused_keeps_previous_course_display(
    environment: Any, qapp: QApplication
) -> None:
    page = environment.page
    assert page.start_run() is True
    qapp.processEvents()
    environment.bus.publish(
        CatalogDetected(
            platform_id="wisdom",
            lesson_count=5,
            course_id="c1",
            course_title="旧课程",
            completed_count=0,
            pending_count=5,
        )
    )
    qapp.processEvents()
    environment.fake.finished.emit(RunState(stop_cause=RunStopCause.COMPLETED))
    qapp.processEvents()
    assert page.state == "idle"
    before = len(page.log_panel.entries())
    environment.fake.start_result = False
    assert page.start_run() is False
    qapp.processEvents()
    # 被拒不能抹掉上一轮的真实课程名 / 日志，只多一行「worker 正忙」
    assert page.course_title.text() == "旧课程"
    assert page.course_badge.text() == "wisdom"
    assert len(page.log_panel.entries()) == before + 1


def test_lazy_start_failure_clears_starting_placeholder_and_timer(
    environment: Any, qapp: QApplication
) -> None:
    page = environment.page
    assert page.start_run() is True
    qapp.processEvents()
    assert page.course_title.text() == "正在启动浏览器…"
    assert page._elapsed_timer.isActive()
    environment.fake.failed.emit("浏览器启动失败：boom")
    qapp.processEvents()
    assert page.state == "idle"
    assert page.course_title.text() == IDLE_COURSE_TITLE
    assert page.course_badge.text() == "空闲"
    assert not page._elapsed_timer.isActive()
    assert page.start_button.isEnabled()
    assert not page.pause_button.isEnabled()
    assert not page.stop_button.isEnabled()
    assert "运行失败" in page.status_pill.text()
    assert "boom" in page.stop_detail_label.text()


# ---------- UI-03：按钮文案与日志统一为「跳过下一节」 ----------


def test_skip_button_label_matches_log(environment: Any, qapp: QApplication) -> None:
    page = environment.page
    assert page.skip_button.text() == "跳过下一节"
    assert "下一节" in page.skip_button.toolTip()
    assert page.start_run() is True
    qapp.processEvents()
    page.skip_button.click()
    qapp.processEvents()
    assert environment.fake.calls[-1][0] == "request_skip"
    assert page.log_panel.entries()[-1].message == "已请求跳过下一节"


# ---------- UI-04：静音开关读 config.mute，不把 mute 静默写回 True ----------


def test_mute_initial_value_and_no_silent_rewrite(
    qapp: QApplication, tmp_path: Path
) -> None:
    config_path = tmp_path / "config.json"
    save_config(AppConfig(course_url=COURSE_URL, mute=False), config_path)
    page = SettingsPage(config_path=config_path, ai_config_path=tmp_path / "ai.json")
    try:
        assert page.mute_switch.isChecked() is False
        page.course_url_input.setText("https://example.test/other")
        assert load_config(config_path).mute is False
        page.rate_slider.setValue(160)
        assert load_config(config_path).mute is False
        page.mute_switch.setChecked(True)
        assert load_config(config_path).mute is True
    finally:
        page.close()
    # 重建页面：开关读回 True；改 False 后再改链接也不能写回 True
    again = SettingsPage(config_path=config_path, ai_config_path=tmp_path / "ai.json")
    try:
        assert again.mute_switch.isChecked() is True
        again.mute_switch.setChecked(False)
        again.course_url_input.setText("https://example.test/third")
        assert load_config(config_path).mute is False
    finally:
        again.close()


# ---------- UI-06：三个死按钮接线 ----------


def test_open_logs_dir_creates_directory_and_opens(
    environment: Any, qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = environment.page
    opened: list[Any] = []

    class FakeDesktopServices:
        @staticmethod
        def openUrl(url: Any) -> bool:
            opened.append(url)
            return True

    monkeypatch.setattr(run_page_module, "QDesktopServices", FakeDesktopServices)
    page.open_logs_button.click()
    qapp.processEvents()
    target = environment.config_path.parent / "logs"
    assert page.logs_dir() == target
    assert target.is_dir()
    assert len(opened) == 1
    assert isinstance(opened[0], QUrl)
    assert Path(opened[0].toLocalFile()) == target.resolve()
    assert any("已打开日志目录" in entry.message for entry in page.log_panel.entries())


def test_purge_local_ai_data_confirms_then_deletes_and_resets(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ai_path = tmp_path / "ai.json"
    save_ai_config(
        AiConfig(enabled=True, api_key="sk-abcdefghijklmnop", chat_model="custom-model"),
        ai_path,
    )
    page = SettingsPage(config_path=tmp_path / "config.json", ai_config_path=ai_path)
    try:
        assert page.ai_switch.isChecked() is True
        emitted: list[int] = []
        page.ai_config_saved.connect(lambda: emitted.append(1))
        fake_box = SimpleNamespace(
            StandardButton=QMessageBox.StandardButton,
            question=staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes),
        )
        monkeypatch.setattr(settings_page_module, "QMessageBox", fake_box)
        page.purge_button.click()
        qapp.processEvents()
        assert not ai_path.exists()
        assert page.ai_switch.isChecked() is False
        assert page.ai_key_state.text() == "未配置"
        assert page.chat_key_input.text() == ""
        assert page.chat_model_input.text() == AiConfig().chat_model
        assert not page.chat_base_input.isEnabled()
        assert "已清空本地 AI 数据" in page.ai_test_result.text()
        assert emitted == [1]
        # 取消：不动文件
        save_ai_config(AiConfig(enabled=True, api_key="sk-abcdefghijklmnop"), ai_path)
        fake_box.question = staticmethod(lambda *a, **k: QMessageBox.StandardButton.No)
        assert page.purge_local_ai_data() is False
        assert ai_path.exists()
        assert "已取消" in page.ai_test_result.text()
    finally:
        page.close()


def test_about_view_history_switches_to_run_history_tab_and_real_env(
    qapp: QApplication, tmp_path: Path
) -> None:
    config_path = tmp_path / "config.json"
    save_config(AppConfig(course_url=COURSE_URL), config_path)
    window = MainWindow(dark=True, mica=False, config_path=config_path)
    try:
        window.switch_to(window.about_page)
        qapp.processEvents()
        window.about_page.view_history_button.click()
        qapp.processEvents()
        assert window.stackedWidget.currentWidget() is window.run_page
        assert window.run_page.tab == "history"
        about = window.about_page
        joined = "\n".join(label.text() for label in about.findChildren(QLabel))
        assert platform.python_version() in joined
        assert "剩余有效期 6 天" not in joined
        assert "Edge 131.0" not in joined
        window.update_account("张三", "测试大学", True)
        assert "张三" in about.login_row.desc_label.text()
        assert about.login_badge.text() == "已登录"
        assert about.login_badge.property("state") == "ok"
        window.update_account(None, None, False)
        assert about.login_badge.text() == "未登录"
    finally:
        window.close()
        window.deleteLater()
        qapp.processEvents()


# ---------- UI-08 + S-05：未实现控件禁用并标注；文案如实 ----------


def test_unimplemented_settings_are_disabled_and_labelled(
    qapp: QApplication, tmp_path: Path
) -> None:
    page = SettingsPage(
        config_path=tmp_path / "config.json", ai_config_path=tmp_path / "ai.json"
    )
    try:
        disabled = (
            page.autoplay_overlay_switch,
            page.captcha_switch,
            page.autologin_switch,
            page.daily_switch,
            page.notify_switch,
            page.limit_spin,
            page.log_level_combo,
            page.log_keep_spin,
            page.browser_combo,
            page.credential_combo,
            page.memory_combo,
        )
        assert all(not control.isEnabled() for control in disabled)
        assert not page.daily_switch.isChecked()
        assert not page.notify_switch.isChecked()
        assert not page.autologin_switch.isChecked()
        assert page.limit_spin.value() == 0
        titles = [row.title_label.text() for row in page._rows]
        for expected in (
            "每日自动运行",
            "自动登录",
            "单次时长上限",
            "日志级别",
            "日志保留",
            "运行方式",
            "登录凭证",
            "记忆策略",
            "自动处理弹题",
            "人机验证提醒",
        ):
            assert any(expected in title and "未实现" in title for title in titles), expected
        assert "未实现" in SettingsPage.page_subtitle
        assert "即时生效" not in SettingsPage.page_subtitle
        assert not hasattr(page, "speed_slider")
        # 唯一一套倍速：默认 1.5x，范围 1.0~1.8
        assert page.rate_slider.value() == 150
        assert (page.rate_slider.minimum(), page.rate_slider.maximum()) == (100, 180)
        assert page.rate_value.text() == "1.5x"
        joined = "\n".join(label.text() for label in page.findChildren(QLabel))
    finally:
        page.close()
    # S-05：不再出现 DPAPI / 加密保存 / 一律脱敏等失实承诺
    assert "DPAPI" not in joined
    assert "加密保存" not in joined
    assert "一律脱敏" not in joined
    assert "非加密" in joined
    assert "明文" in joined
    assert "导出前" in joined and "确认" in joined


# ---------- UI-18：保存失败可见 ----------


def test_save_failure_is_visible_and_clears_after_success(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = SettingsPage(
        config_path=tmp_path / "config.json", ai_config_path=tmp_path / "ai.json"
    )
    original = settings_page_module.save_config
    try:
        monkeypatch.setattr(settings_page_module, "save_config", lambda *a, **k: False)
        page.course_url_input.setText("https://example.test/x")
        assert "保存失败" in page.run_save_status.text()
        monkeypatch.setattr(settings_page_module, "save_config", original)
        page.rate_slider.setValue(160)
        assert page.run_save_status.text() == ""
        assert load_config(tmp_path / "config.json").rate == pytest.approx(1.6)
    finally:
        page.close()


# ---------- UI-11：自动处理 / resolved 不再挂着「需要你处理」 ----------


def test_auto_handled_overlay_does_not_stick_attention_and_resolved_restores(
    environment: Any, qapp: QApplication
) -> None:
    page = environment.page
    assert page.start_run() is True
    qapp.processEvents()
    environment.bus.publish(
        CatalogDetected(
            platform_id="wisdom",
            lesson_count=3,
            course_id="c1",
            course_title="课",
            completed_count=0,
            pending_count=3,
        )
    )
    qapp.processEvents()
    assert page.state == "running"
    environment.bus.publish(
        OverlayDetected(
            overlay_kind=OverlayKind.QUIZ,
            action="rule_answer",
            detail="第 1 题",
            blocking=True,
        )
    )
    qapp.processEvents()
    assert page.log_panel.entries()[-1].level == "info"
    assert "需要你处理" not in page.status_pill.text()
    assert page.status_pill.property("state") == "running"
    environment.bus.publish(
        OverlayDetected(
            overlay_kind=OverlayKind.QUIZ,
            action="await_human",
            detail="自动作答失败",
            blocking=True,
        )
    )
    qapp.processEvents()
    assert "需要你处理" in page.status_pill.text()
    environment.bus.publish(
        OverlayDetected(
            overlay_kind=OverlayKind.QUIZ,
            action="resolved",
            detail="",
            blocking=False,
        )
    )
    qapp.processEvents()
    assert page.status_pill.property("state") == "running"
    assert "运行中" in page.status_pill.text()


# ---------- UI-12：复习模式进度不双计 ----------


def test_review_mode_progress_uses_current_round(
    qapp: QApplication, tmp_path: Path
) -> None:
    config_path = tmp_path / "config.json"
    save_config(AppConfig(course_url=COURSE_URL, mode="review"), config_path)
    bus = EventBus()
    fake = FakeWorker()
    page = RunPage(bus=bus, worker_factory=lambda: fake, config_path=config_path)
    try:
        assert page.start_run() is True
        qapp.processEvents()
        bus.publish(
            CatalogDetected(
                platform_id="wisdom",
                lesson_count=10,
                course_id="c1",
                course_title="复习课",
                completed_count=10,
                pending_count=10,
            )
        )
        qapp.processEvents()
        assert page.ring.value() == 0
        assert page.course_value_label.text() == "0 / 10"
        assert page.stats[1].label_label.text() == "本轮计划"
        assert page.stats[1].value_label.text() == "10"
        bus.publish(
            LessonDone(
                lesson_index=0, lesson_title="1.1", platform_progress=100.0, duration_s=60.0
            )
        )
        qapp.processEvents()
        assert page.ring.value() == 10
        assert page.course_value_label.text() == "1 / 10"
        assert page.stats[1].value_label.text() == "9"
    finally:
        page.close()


# ---------- UI-14：account.detected / course.list 不倒 pydantic repr 进日志 ----------


def test_account_and_course_list_do_not_dump_repr_into_run_log(
    environment: Any, qapp: QApplication
) -> None:
    page = environment.page
    assert page.start_run() is True
    qapp.processEvents()
    before = len(page.log_panel.entries())
    environment.bus.publish(AccountDetected(display_name="张三", school="某大学"))
    environment.bus.publish(CourseListEvent(courses=[], source="https://example.test/home"))
    qapp.processEvents()
    assert len(page.log_panel.entries()) == before


# ---------- UI-15：「近 7 天」按时间窗计数，不再是最近 5 条的长度 ----------


def test_recent_count_is_last_seven_days_not_last_five(
    environment: Any, qapp: QApplication
) -> None:
    page = environment.page
    now = datetime.now().astimezone()
    for index in range(7):
        append_run(
            RunRecord(
                started_at=iso_now(now - timedelta(days=1, minutes=index)),
                completed=1,
                duration_s=60.0,
            ),
            page.history_path,
        )
    append_run(
        RunRecord(
            started_at=iso_now(now - timedelta(days=40)),
            completed=1,
            duration_s=60.0,
        ),
        page.history_path,
    )
    page._refresh_history_views()
    qapp.processEvents()
    assert page.recent_count_label.text() == "近 7 天 · 7 次"
    assert len(page.recent_rows) == 5
