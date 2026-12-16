"""F4 可观测回归：GUI 一轮运行 / 刷新会话会落 run-*.log 与 events-*.jsonl。

守住的点（审计 P0-3 / UI-07 / R-11）：

* 真 RunnerWorker（桩会话、不启浏览器）跑完一轮，``logs/`` 下出现配对的
  ``run-<ts>.log`` + ``events-<ts>.jsonl``，两者非空；JSONL 逐行可 ``parse_event``；
* 日志带时间戳与级别；事件文件与 Qt 总线收到的是同一份事件；
* 每类日志只留最近 N 份（注入 ``log_keep=2`` 验证轮转删最旧）；
* 结束后 handler / 文件句柄确实关闭（Windows 上可改名，证明没锁文件）；
* ``setup_logging(force=True)`` 必须 close 旧 FileHandler（R-11）。
"""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QObject

from app import main as app_main
from app.bus import EventBus, QtEventSink
from app.event_log import CompositeSink, EventLogSink, new_run_stamp
from app.runner_worker import RunnerWorker
from core.events import (
    AuthProbe,
    EventUnion,
    MemorySink,
    SessionStarted,
    parse_event,
)
from core.platform.base import Catalog, Lesson, PlatformProgress, ProgressSource
from core.platform.registry import Registry
from core.playback.lesson_runner import LessonOutcome, LessonStatus
from core.run_logging import (
    close_logging,
    prune_log_files,
    setup_logging,
)
from core.runner import RunState
from core.session import SessionConfig
from tests.test_account_snapshot import ACCOUNT, ROWS, StubHomePage, StubSession

#: 测试用课程链接：格式与真机一致，courseId 是假的（本文件绝不联网）。
TEST_COURSE_URL = "https://studywisdomh5.zhihuishu.com/study/index?recruitAndCourseId=f4-obsv"


# ---------- EventLogSink / CompositeSink 的纯单测（不碰 Qt 线程）----------


def test_event_log_sink_writes_parseable_jsonl_and_flushes_immediately(
    tmp_path: Path,
) -> None:
    """每 emit 一行 JSONL 并立即 flush：不 close 就能从磁盘读回、逐行 parse_event。"""
    path = tmp_path / "events-20261216-120000.jsonl"
    sink = EventLogSink(path)
    first = SessionStarted(session_id="s1", browser="msedge")
    second = AuthProbe(valid=True, url="https://onlineweb.zhihuishu.com/x")
    try:
        sink.emit(first)
        # flush 已发生：文件还开着也能读到这一行
        lines = path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1
        assert "\n" not in lines[0]  # 一条事件必须是一行

        sink.emit(second)
        lines = path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 2
        parsed = [parse_event(line) for line in lines]
        assert parsed == [first, second]
        assert sink.count == 2
        assert sink.path == path
        assert sink.closed is False
    finally:
        sink.close()

    assert sink.closed is True
    sink.close()  # 幂等：重复 close 不抛
    sink.emit(first)  # 关闭后丢弃事件、不抛、也不再写
    assert len(path.read_text(encoding="utf-8").splitlines()) == 2


def test_composite_sink_forwards_to_all_and_isolates_a_broken_sink(tmp_path: Path) -> None:
    """CompositeSink 依次投递给每个 sink；某个 sink 抛错不能连累其他 sink。"""

    class _BrokenSink:
        """模拟坏掉的 sink：每次 emit 都抛异常。"""

        def emit(self, _event: EventUnion) -> None:
            raise RuntimeError("sink 坏了")

    memory = MemorySink()
    log_path = tmp_path / "events-x.jsonl"
    log_sink = EventLogSink(log_path)
    composite = CompositeSink(memory, _BrokenSink(), log_sink)
    event = AuthProbe(valid=False, note="未登录")

    composite.emit(event)

    assert memory.events == (event,)
    assert [parse_event(line) for line in log_path.read_text(encoding="utf-8").splitlines()] == [
        event
    ]
    assert composite.sinks[0] is memory
    # 也接受单个 sink 序列的写法
    assert CompositeSink([memory, log_sink]).sinks == (memory, log_sink)

    composite.close()
    assert composite.closed is True
    assert log_sink.closed is True
    composite.close()  # 幂等
    composite.emit(event)  # 已关闭：丢弃，不再写
    assert log_sink.count == 1


def test_new_run_stamp_avoids_same_second_collisions(tmp_path: Path) -> None:
    """同一秒内连跑两轮时，run-<ts>.log / events-<ts>.jsonl 不能互相覆盖。"""
    now = datetime(2026, 12, 16, 12, 0, 0)
    first = new_run_stamp(tmp_path, now=now)
    assert first == "20261216-120000"
    (tmp_path / f"run-{first}.log").write_text("x", encoding="utf-8")
    second = new_run_stamp(tmp_path, now=now)
    assert second == "20261216-120000-2"
    (tmp_path / f"events-{second}.jsonl").write_text("", encoding="utf-8")
    assert new_run_stamp(tmp_path, now=now) == "20261216-120000-3"


def _touch(path: Path, mtime: float) -> None:
    """造一个带指定修改时间的文件（轮转按 mtime 判新旧）。"""
    path.write_text("old", encoding="utf-8")
    os.utime(path, (mtime, mtime))


def test_prune_log_files_keeps_newest_and_never_deletes_protected(tmp_path: Path) -> None:
    """轮转只删最旧：留最近 keep 份；本轮文件即使 mtime 最旧也被 protect 住。"""
    for index in range(1, 6):
        _touch(tmp_path / f"run-{index:02d}.log", 1_700_000_000 + index)
    other = tmp_path / "smoke.log"
    other.write_text("别动我", encoding="utf-8")

    removed = prune_log_files(tmp_path, "run-*.log", keep=2)

    assert sorted(p.name for p in removed) == [
        "run-01.log",
        "run-02.log",
        "run-03.log",
    ]
    assert sorted(p.name for p in tmp_path.glob("run-*.log")) == ["run-04.log", "run-05.log"]
    assert other.exists()  # 不匹配 glob 的文件（smoke.log）绝不碰

    events = []
    for index in range(1, 4):
        path = tmp_path / f"events-{index}.jsonl"
        path.write_text("{}", encoding="utf-8")
        os.utime(path, (1_700_000_000 + index, 1_700_000_000 + index))
        events.append(path)
    removed = prune_log_files(tmp_path, "events-*.jsonl", keep=1, protect=[events[0]])
    # events-1 最旧但被 protect；从次旧的 events-2 开始删，只留 1 份（events-1）
    assert removed == [events[1], events[2]]
    assert [p.name for p in tmp_path.glob("events-*.jsonl")] == [events[0].name]
    assert prune_log_files(tmp_path, "run-*.log", keep=0) == []  # 非正数不删除，防误删


def test_setup_logging_force_closes_old_file_handler(tmp_path: Path) -> None:
    """R-11：force=True 换 handler 时旧 FileHandler 的流必须被 close（Windows 不再锁旧日志）。"""
    root = logging.getLogger()
    original_handlers = list(root.handlers)
    original_level = root.level
    original_asyncio_level = logging.getLogger("asyncio").level
    try:
        for handler in list(root.handlers):
            root.removeHandler(handler)
        first = tmp_path / "run-1.log"
        second = tmp_path / "run-2.log"
        setup_logging(first, console=False, force=True)
        old = next(h for h in root.handlers if isinstance(h, logging.FileHandler))
        old_stream = old.stream
        setup_logging(second, console=False, force=True)

        assert old not in root.handlers
        assert old_stream is not None and old_stream.closed is True
        new_handlers = [h for h in root.handlers if isinstance(h, logging.FileHandler)]
        assert len(new_handlers) == 1
        assert Path(new_handlers[0].baseFilename).resolve() == second.resolve()
        logging.getLogger("f4.test").info("force 之后的日志应当写进新文件")
        assert "force 之后的日志应当写进新文件" in second.read_text(encoding="utf-8")
        first.unlink()  # 旧文件已不锁；没 close 的话 Windows 上这里会 PermissionError
    finally:
        close_logging()
        for handler in list(root.handlers):
            root.removeHandler(handler)
        for handler in original_handlers:
            root.addHandler(handler)
        root.setLevel(original_level)
        logging.getLogger("asyncio").setLevel(original_asyncio_level)


# ---------- 真 RunnerWorker（QThread + 桩会话，不启浏览器）的整轮落盘 ----------


class _FakePage:
    """只实现 worker 会用到的最小面（goto / wait_for_load_state / url）。"""

    def __init__(self) -> None:
        self.url = TEST_COURSE_URL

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


async def _fake_learner(
    _page: Any, _adapter: Any, _lesson: Any, _config: Any, _sink: Any
) -> LessonOutcome:
    """假播放函数：立刻成功（真实现要几十秒，测试不能等）。"""
    return LessonOutcome(
        status=LessonStatus.COMPLETED,
        reason="桩",
        platform_progress=100.0,
        duration_s=12.0,
    )


def _stub_registry() -> Registry:
    registry = Registry()
    registry.register(_StubAdapter())
    return registry


class _Receiver(QObject):
    """主线程接收器（QObject 槽 → 跨线程排队，等价于运行页的订阅方式）。"""

    def __init__(self) -> None:
        super().__init__()
        self.events: list[object] = []
        self.states: list[object] = []
        self.failures: list[str] = []
        self.refreshed: list[bool] = []

    def on_event(self, event: object) -> None:
        self.events.append(event)

    def on_finished(self, state: object) -> None:
        self.states.append(state)

    def on_failed(self, message: str) -> None:
        self.failures.append(message)

    def on_refreshed(self, value: bool) -> None:
        self.refreshed.append(value)


def _run_stub_worker(
    qtbot: Any,
    tmp_path: Path,
    *,
    log_keep: int = 20,
) -> tuple[RunnerWorker, _Receiver]:
    """起真 RunnerWorker 跑一轮桩会话（不启浏览器），等 finished 后返回。"""
    receiver = _Receiver()
    bus = EventBus()
    bus.subscribe(receiver.on_event)
    registry = _stub_registry()
    worker = RunnerWorker(
        bus,
        session_factory=lambda _config: _FakeSession(),
        session_config_factory=lambda: SessionConfig(headless=True),
        registry_factory=lambda: registry,
        learner=_fake_learner,
        probe_settle_s=0.0,
        page_settle_s=0.0,
        log_dir=tmp_path,
        log_keep=log_keep,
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
    return worker, receiver


def test_runner_worker_stub_run_writes_run_log_and_parseable_event_jsonl(
    qtbot: Any, tmp_path: Path
) -> None:
    """跑一轮桩会话后：logs 下有 run-*.log 与 events-*.jsonl，内容非空、可 parse、与 UI 同源。"""
    worker, receiver = _run_stub_worker(qtbot, tmp_path)

    assert receiver.failures == []
    state = receiver.states[0]
    assert isinstance(state, RunState)
    assert state.lessons_done == 1

    run_logs = sorted(tmp_path.glob("run-*.log"))
    event_logs = sorted(tmp_path.glob("events-*.jsonl"))
    assert len(run_logs) == 1
    assert len(event_logs) == 1
    # 同一轮的日志与事件文件共用同一个 <ts>
    assert run_logs[0].stem.removeprefix("run-") == event_logs[0].stem.removeprefix("events-")

    log_text = run_logs[0].read_text(encoding="utf-8")
    assert log_text.strip()
    assert re.search(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", log_text, re.M)
    assert "INFO" in log_text
    assert "本轮运行已开启文件日志" in log_text
    assert "本轮结束：flush 并关闭文件日志" in log_text

    raw_lines = event_logs[0].read_text(encoding="utf-8").splitlines()
    assert raw_lines
    events = [parse_event(line) for line in raw_lines]
    kinds = [event.kind for event in events]
    assert kinds[0] == "auth.probe"  # 桩会话不发 session.started，首个事件是登录探针
    assert "catalog.detected" in kinds
    assert "lesson.start" in kinds and "lesson.done" in kinds
    assert kinds[-1] == "run.finished"
    # 文件里的与 Qt 事件总线（运行页）收到的是同一份事件、同一顺序
    assert kinds == [getattr(event, "kind", "") for event in receiver.events]

    # 收尾必须 flush + close：否则 Windows 上文件还被锁着，改不了名
    os.replace(event_logs[0], event_logs[0].with_suffix(".jsonl.moved"))
    os.replace(run_logs[0], run_logs[0].with_suffix(".log.moved"))
    for handler in logging.getLogger().handlers:
        if isinstance(handler, logging.FileHandler):
            assert Path(handler.baseFilename).resolve() != run_logs[0].resolve()
    assert worker.is_active is False
    _ = worker


def test_runner_worker_run_rotates_old_logs_with_injected_small_keep(
    qtbot: Any, tmp_path: Path
) -> None:
    """注入 log_keep=2：预置 3 份旧日志，跑一轮后每类只剩 2 份（删最旧、留新文件）。"""
    for index in range(1, 4):
        _touch(tmp_path / f"run-old{index}.log", 1_700_000_000 + index)
        _touch(tmp_path / f"events-old{index}.jsonl", 1_700_000_000 + index)

    _worker, receiver = _run_stub_worker(qtbot, tmp_path, log_keep=2)
    assert receiver.failures == []

    run_names = sorted(p.name for p in tmp_path.glob("run-*.log"))
    event_names = sorted(p.name for p in tmp_path.glob("events-*.jsonl"))
    assert len(run_names) == 2 and len(event_names) == 2
    # 旧文件里只留最新的 old3；old1 / old2 被轮转删掉
    assert "run-old3.log" in run_names
    assert "run-old1.log" not in run_names and "run-old2.log" not in run_names
    assert "events-old3.jsonl" in event_names
    assert "events-old1.jsonl" not in event_names and "events-old2.jsonl" not in event_names
    # 本轮新文件（不是 old*）也在，且事件可 parse
    new_event = next(p for p in tmp_path.glob("events-*.jsonl") if "old" not in p.name)
    new_events = [parse_event(line) for line in new_event.read_text(encoding="utf-8").splitlines()]
    assert new_events and new_events[-1].kind == "run.finished"
    new_run = next(p for p in tmp_path.glob("run-*.log") if "old" not in p.name)
    assert "本轮结束" in new_run.read_text(encoding="utf-8")


def test_runner_worker_refresh_session_also_writes_logs_and_events(
    qtbot: Any, tmp_path: Path
) -> None:
    """refresh_session（刷新课程列表）同样落 run-*.log + events-*.jsonl。"""
    bus = EventBus()
    received: list[object] = []
    bus.subscribe(received.append)
    receiver = _Receiver()
    page = StubHomePage(account=ACCOUNT, rows=ROWS)
    worker = RunnerWorker(
        sink=QtEventSink(bus),
        session_factory=lambda _config: StubSession(page),
        session_config_factory=lambda: SessionConfig(headless=True),
        probe_settle_s=0.0,
        log_dir=tmp_path,
    )
    worker.refreshed.connect(receiver.on_refreshed)
    try:
        assert worker.refresh_session() is True
        qtbot.waitUntil(lambda: bool(receiver.refreshed), timeout=15_000)
    finally:
        worker.wait(5_000)

    assert receiver.refreshed == [True]
    assert receiver.failures == []
    run_logs = sorted(tmp_path.glob("run-*.log"))
    event_logs = sorted(tmp_path.glob("events-*.jsonl"))
    assert len(run_logs) == 1 and len(event_logs) == 1
    assert "本轮刷新会话已开启文件日志" in run_logs[0].read_text(encoding="utf-8")
    kinds = [
        parse_event(line).kind
        for line in event_logs[0].read_text(encoding="utf-8").splitlines()
    ]
    assert kinds == ["auth.probe", "account.detected", "course.list"]
    assert kinds == [getattr(event, "kind", "") for event in received]
    # 收尾已关文件：能改名（Windows 上未关句柄会 PermissionError）
    os.replace(event_logs[0], event_logs[0].with_suffix(".jsonl.moved"))


def test_runner_worker_failure_still_flushes_closes_and_logs_the_error(
    qtbot: Any, tmp_path: Path
) -> None:
    """会话起不来（failed 路径）也要 flush/close，并把异常写进 run-*.log。"""
    failures: list[str] = []

    def no_browser(_config: SessionConfig) -> Any:
        raise RuntimeError("浏览器起不来（测试桩）")

    worker = RunnerWorker(
        session_factory=no_browser,
        session_config_factory=lambda: SessionConfig(headless=True),
        probe_settle_s=0.0,
        page_settle_s=0.0,
        log_dir=tmp_path,
    )
    worker.failed.connect(failures.append)
    try:
        assert worker.start_run(course_url=TEST_COURSE_URL) is True
        qtbot.waitUntil(lambda: bool(failures), timeout=10_000)
    finally:
        worker.wait(5_000)

    assert failures and "RuntimeError" in failures[0]
    run_logs = sorted(tmp_path.glob("run-*.log"))
    event_logs = sorted(tmp_path.glob("events-*.jsonl"))
    assert len(run_logs) == 1 and len(event_logs) == 1
    log_text = run_logs[0].read_text(encoding="utf-8")
    assert "运行线程出现未分类异常" in log_text
    assert "浏览器起不来（测试桩）" in log_text
    assert "本轮结束：flush 并关闭文件日志" in log_text
    # 失败路径同样关掉句柄（文件可改名）
    os.replace(run_logs[0], run_logs[0].with_suffix(".log.moved"))
    os.replace(event_logs[0], event_logs[0].with_suffix(".jsonl.moved"))


def test_main_closes_logging_handlers_on_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    """app.main.main 的 finally 会调 close_logging（smoke 分支也覆盖），退出不漏 flush。"""
    calls: list[bool] = []
    monkeypatch.setattr(app_main, "run_smoke", lambda shot=None: 0)
    monkeypatch.setattr(app_main, "close_logging", lambda: calls.append(True))
    assert app_main.main(["--smoke"]) == 0
    assert calls == [True]
