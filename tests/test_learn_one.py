"""tools/learn_one.py 的单测（假 page / 假 adapter / 假会话，不碰真浏览器、不联网）。

覆盖任务要求的六条：

1. ``--dry-run`` 只 activate 成功 → 退出码 0，且**不调用** learn_lesson；
2. learn_lesson 返回 COMPLETED → 退出码 0，``events.jsonl`` 里有 ``lesson.done``；
3. learn_lesson 返回 FAILED_PROGRESS → 退出码 5 且打印 reason；
4. 课型未识别 → 3；5. 课时找不到 → 4（并打印可用 sort_no）；6. 登录超时 → 2。

另补：dry-run 激活失败 → 5；headless 下需要登录 → 2（不干等）；``_select_lesson``
纯函数规则（序号 / sort_no / 默认待学）。
"""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from core.events import (
    FailureReason,
    LessonDone,
    LessonFailed,
    LessonStart,
    parse_event,
)
from core.platform.adapters.wisdom import ActivateOutcome
from core.platform.base import Catalog, Lesson
from core.playback.lesson_runner import LessonOutcome, LessonStatus, PlaybackConfig

_REPO_ROOT = Path(__file__).resolve().parent.parent
_TOOLS_DIR = _REPO_ROOT / "tools"
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

import learn_one  # noqa: E402

STUDENT_HOME = "https://onlineweb.zhihuishu.com/onlinestuh5"
LOGIN_URL = "https://passport.zhihuishu.com/login?service=x"
WISDOM_COURSE = "https://studywisdomh5.zhihuishu.com/study/index?recruitAndCourseId=4e5a"


def _lessons(count: int = 3) -> tuple[Lesson, ...]:
    """假目录里的课时（第 2 条已完成 → 默认会选中第 1 条待学课时）。"""
    return tuple(
        Lesson(
            index=index,
            title=f"课时 {index + 1}",
            level=3,
            sort_no=f"1.1.{index + 1}",
            duration_s=600.0,
            is_complete=index == 1,
            lesson_id=f"part100{index}",
        )
        for index in range(count)
    )


class FakePage:
    """假页面：只实现 CLI 用到的 ``url`` / ``goto``（登录探针与打开课程页）。"""

    def __init__(self, *, home_url: str = STUDENT_HOME) -> None:
        self.home_url = home_url
        self.url = "about:blank"
        self.gotos: list[str] = []

    async def goto(
        self, url: str, wait_until: str | None = None, timeout: int | None = None
    ) -> None:
        self.gotos.append(url)
        self.url = self.home_url if url == STUDENT_HOME else url


class FakeSession:
    """BrowserSession 的最小桩（open/page/close/save_state/版本/注入条数）。"""

    def __init__(self, page: FakePage, *, injected: int = 3) -> None:
        self._page = page
        self.state_cookies_loaded = injected
        self.browser_version = "159.0.4402.55"
        self.closed = False
        self.saved = 0

    @property
    def page(self) -> FakePage:
        return self._page

    async def open(self) -> FakeSession:
        return self

    async def close(self) -> None:
        self.closed = True

    async def save_state(self) -> int:
        self.saved += 1
        return 7


class FakeAdapter:
    """wisdom 适配器的最小桩：给目录、能激活、能回答 is_active。"""

    id = "wisdom"
    display_name = "假智慧共享课（新版目录）"
    exclusive = False

    def __init__(
        self,
        lessons: tuple[Lesson, ...] | None = None,
        *,
        activate_ok: bool = True,
        outcome: object | None = None,
    ) -> None:
        self.lessons = _lessons() if lessons is None else lessons
        self.activate_ok = activate_ok
        self.outcome = outcome
        self.activations: list[int] = []
        self._active: int | None = None

    async def catalog(self, page: object) -> Catalog:
        return Catalog(
            platform_id=self.id,
            lessons=self.lessons,
            course_title="人工智能通识基础（大模型篇）",
            course_id="4e5a",
        )

    async def activate(self, page: object, lesson: Lesson) -> object | None:
        self.activations.append(lesson.index)
        if not self.activate_ok:
            raise RuntimeError("点击课时后没有出现 current 标记")
        if self.outcome is not None:
            return self.outcome
        self._active = lesson.index
        return None

    async def is_active(self, page: object, lesson: Lesson) -> bool:
        return self._active == lesson.index


class FlakyAdapter(FakeAdapter):
    """前 ``failures`` 次 catalog 抛异常、之后成功（模拟 SPA 首屏慢）。"""

    def __init__(self, failures: int = 2) -> None:
        super().__init__()
        self.failures = failures
        self.catalog_calls = 0

    async def catalog(self, page: object) -> Catalog:
        self.catalog_calls += 1
        if self.catalog_calls <= self.failures:
            raise RuntimeError("目录还没渲染出来")
        return await super().catalog(page)


class FakeRegistry:
    """课型注册表的最小桩：detect 永远返回同一个适配器（``None`` = 识别不到）。"""

    def __init__(self, adapter: FakeAdapter | None) -> None:
        self.adapter = adapter
        self.detected_urls: list[str] = []

    def detect(self, url: str, probe: object | None = None) -> FakeAdapter | None:
        self.detected_urls.append(url)
        return self.adapter


class LearnRecorder:
    """假 learn_lesson：记录调用，并按内核约定把起止事件发给 sink。"""

    def __init__(
        self, status: LessonStatus = LessonStatus.COMPLETED, reason: str = ""
    ) -> None:
        self.status = status
        if reason:
            self.reason = reason
        elif status is LessonStatus.COMPLETED:
            self.reason = "平台进度 100.0%，已确认完成"
        else:
            self.reason = "假失败原因"
        self.calls: list[tuple[int, PlaybackConfig]] = []

    async def __call__(
        self,
        page: object,
        adapter: object,
        lesson: Lesson,
        config: PlaybackConfig,
        sink: Any,
    ) -> LessonOutcome:
        self.calls.append((lesson.index, config))
        sink.emit(LessonStart(lesson_index=lesson.index, lesson_title=lesson.title))
        if self.status is LessonStatus.COMPLETED:
            sink.emit(
                LessonDone(
                    lesson_index=lesson.index,
                    lesson_title=lesson.title,
                    platform_progress=100.0,
                    duration_s=600.0,
                )
            )
            return LessonOutcome(
                status=self.status,
                reason=self.reason,
                platform_progress=100.0,
                elapsed_s=1.5,
                retries=0,
                duration_s=600.0,
            )
        sink.emit(
            LessonFailed(
                lesson_index=lesson.index,
                lesson_title=lesson.title,
                reason=FailureReason.PROGRESS_REGRESSED,
                detail=self.reason,
                attempts=4,
            )
        )
        return LessonOutcome(
            status=self.status,
            reason=self.reason,
            platform_progress=68.0,
            elapsed_s=9.5,
            retries=3,
            duration_s=600.0,
        )


@pytest.fixture(autouse=True)
def _no_real_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """真实等待统一归零：登录探针 settle、打开课程页后的 settle。"""
    monkeypatch.setattr(learn_one, "_PROBE_SETTLE_S", 0.0)
    monkeypatch.setattr(learn_one, "_PAGE_SETTLE_S", 0.0)
    monkeypatch.setattr(learn_one, "CATALOG_RETRY_S", 0.0)


def _args(tmp_path: Path, *extra: str) -> Any:
    """拼一份 CLI 参数（``--out`` 指到 tmp_path，别写到仓库 ``_诊断/``）。"""
    argv = ["--url", WISDOM_COURSE, "--out", str(tmp_path / "out"), *extra]
    return learn_one.build_parser().parse_args(argv)


def _read_events(path: Path) -> list[dict[str, Any]]:
    """读 events.jsonl，每行都用 core.events.parse_event 校验契约。"""
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        parse_event(line)  # 契约不合规会在这里抛 ValidationError
        rows.append(json.loads(line))
    return rows


async def test_dry_run_activates_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """--dry-run：activate 成功 → 退出码 0，且 learn_lesson 一次都没被调用。"""
    page = FakePage()
    session = FakeSession(page)
    adapter = FakeAdapter()
    learner = LearnRecorder()
    args = _args(tmp_path, "--dry-run", "--lesson", "1.1.2")

    code = await learn_one.run_learn(
        args,
        session_factory=lambda config: session,
        registry=FakeRegistry(adapter),
        learner=learner,
    )

    assert code == learn_one.EXIT_OK
    assert adapter.activations == [1]  # sort_no 1.1.2 = 第 2 条（index 1）
    assert learner.calls == []  # dry-run 绝不进播放
    assert session.closed
    assert not (tmp_path / "out" / "events.jsonl").exists()  # 不播放就不写事件
    out = capsys.readouterr().out
    assert "登录态注入 3 条" in out
    assert "课型：wisdom" in out
    assert "课时总数：3" in out
    assert "已激活" in out


async def test_dry_run_already_active_is_not_reported_as_activated(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """点击前目标就是 current → 明确报 already-active，且**一次都不点**（假阳性修复）。"""
    page = FakePage()
    session = FakeSession(page)
    adapter = FakeAdapter()
    adapter._active = 0  # 默认目标（第 1 条待学课时）本来就是当前课时
    learner = LearnRecorder()

    code = await learn_one.run_learn(
        _args(tmp_path, "--dry-run"),
        session_factory=lambda config: session,
        registry=FakeRegistry(adapter),
        learner=learner,
    )

    assert code == learn_one.EXIT_OK
    assert adapter.activations == []  # 没有点击
    assert learner.calls == []
    out = capsys.readouterr().out
    assert "already-active" in out
    assert "点击后 current 移到目标课时" not in out


async def test_dry_run_activated_reports_click_moved_current(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """适配器回报 ACTIVATED → 输出 must 说清「点击后 current 移到目标」，不冒充 already-active。"""
    page = FakePage()
    session = FakeSession(page)
    adapter = FakeAdapter(outcome=ActivateOutcome.ACTIVATED)
    learner = LearnRecorder()

    code = await learn_one.run_learn(
        _args(tmp_path, "--dry-run"),
        session_factory=lambda config: session,
        registry=FakeRegistry(adapter),
        learner=learner,
    )

    assert code == learn_one.EXIT_OK
    assert adapter.activations == [0]
    assert learner.calls == []
    out = capsys.readouterr().out
    assert "点击后 current 移到目标课时" in out
    assert "already-active" not in out


async def test_completed_returns_0_and_writes_lesson_done(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """learn_lesson 返回 COMPLETED → 退出码 0，events.jsonl 里有 lesson.done。"""
    page = FakePage()
    session = FakeSession(page)
    adapter = FakeAdapter()
    learner = LearnRecorder()

    code = await learn_one.run_learn(
        _args(tmp_path),
        session_factory=lambda config: session,
        registry=FakeRegistry(adapter),
        learner=learner,
    )

    assert code == learn_one.EXIT_OK
    assert [index for index, _config in learner.calls] == [0]
    config = learner.calls[0][1]
    assert config.mute is True  # 默认静音
    assert config.rate == learn_one.DEFAULT_RATE  # 默认倍速（2026-12-16 起 1.5）

    events = _read_events(tmp_path / "out" / "events.jsonl")
    assert [event["kind"] for event in events] == ["lesson.start", "lesson.done"]
    assert events[-1]["platform_progress"] == 100.0

    out = capsys.readouterr().out
    assert "结论：completed" in out
    assert "成败：成功" in out
    assert "平台进度：100.0%" in out
    assert "lesson.done" in out  # 控制台同时打一份「简洁一行」


async def test_failed_progress_returns_5_and_prints_reason(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """learn_lesson 返回 FAILED_PROGRESS → 退出码 5，且把 reason 打出来。"""
    reason = "平台进度回退后只从 60.0% 涨到 68.0%，判定上报无效，停止回退以免死循环"
    page = FakePage()
    session = FakeSession(page)
    adapter = FakeAdapter()
    learner = LearnRecorder(status=LessonStatus.FAILED_PROGRESS, reason=reason)

    code = await learn_one.run_learn(
        _args(tmp_path),
        session_factory=lambda config: session,
        registry=FakeRegistry(adapter),
        learner=learner,
    )

    assert code == learn_one.EXIT_LEARN_FAILED == 5
    events = _read_events(tmp_path / "out" / "events.jsonl")
    assert events[-1]["kind"] == "lesson.failed"
    assert events[-1]["reason"] == "progress_regressed"
    out = capsys.readouterr().out
    assert "结论：failed_progress" in out
    assert "成败：失败" in out
    assert reason in out  # 人话原因必须打出来


async def test_unrecognized_platform_returns_3(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """registry.detect 一个都没命中 → 退出码 3，且不采目录、不播放。"""
    page = FakePage()
    session = FakeSession(page)
    adapter = FakeAdapter()
    learner = LearnRecorder()

    code = await learn_one.run_learn(
        _args(tmp_path),
        session_factory=lambda config: session,
        registry=FakeRegistry(None),
        learner=learner,
    )

    assert code == learn_one.EXIT_UNRECOGNIZED == 3
    assert adapter.activations == []
    assert learner.calls == []
    out = capsys.readouterr().out
    assert "课型未识别" in out
    assert "已知课型" in out


async def test_lesson_not_found_returns_4_with_sort_no_preview(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """--lesson 选不中 → 退出码 4，并打印可用 sort_no 前 10 个。"""
    page = FakePage()
    session = FakeSession(page)
    adapter = FakeAdapter()

    code = await learn_one.run_learn(
        _args(tmp_path, "--lesson", "9.9.9"),
        session_factory=lambda config: session,
        registry=FakeRegistry(adapter),
        learner=LearnRecorder(),
    )

    assert code == learn_one.EXIT_LESSON_NOT_FOUND == 4
    assert adapter.activations == []
    out = capsys.readouterr().out
    assert "找不到课时 9.9.9" in out
    assert "1.1.1" in out  # 可用 sort_no 预览
    assert "1.1.3" in out


async def test_login_timeout_returns_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """需要登录且非 headless：有限等待后超时 → 退出码 2，且没继续进课。"""
    page = FakePage(home_url=LOGIN_URL)
    session = FakeSession(page)
    adapter = FakeAdapter()

    code = await learn_one.run_learn(
        _args(tmp_path, "--login-timeout", "0.15"),
        session_factory=lambda config: session,
        registry=FakeRegistry(adapter),
        learner=LearnRecorder(),
    )

    assert code == learn_one.EXIT_LOGIN_TIMEOUT == 2
    assert adapter.activations == []
    assert session.saved == 0  # 没登录成功不落盘登录态
    assert session.closed
    out = capsys.readouterr().out
    assert "需要人工登录" in out
    assert "等待人工登录超时" in out


async def test_headless_login_required_returns_2_without_waiting(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """--headless 下需要登录 → 立刻退出码 2（不干等 300s）。"""
    page = FakePage(home_url=LOGIN_URL)
    session = FakeSession(page)

    code = await learn_one.run_learn(
        _args(tmp_path, "--headless"),
        session_factory=lambda config: session,
        registry=FakeRegistry(FakeAdapter()),
        learner=LearnRecorder(),
    )

    assert code == learn_one.EXIT_LOGIN_TIMEOUT
    out = capsys.readouterr().out
    assert "--headless 模式没法人工登录" in out


async def test_dry_run_activation_failure_returns_5(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """dry-run 里 activate 抛异常 → 退出码 5，并说明是哪一步失败。"""
    page = FakePage()
    session = FakeSession(page)
    adapter = FakeAdapter(activate_ok=False)

    code = await learn_one.run_learn(
        _args(tmp_path, "--dry-run"),
        session_factory=lambda config: session,
        registry=FakeRegistry(adapter),
        learner=LearnRecorder(),
    )

    assert code == learn_one.EXIT_LEARN_FAILED == 5
    assert adapter.activations == [0]  # 试过了，只是没激活成功
    out = capsys.readouterr().out
    assert "dry-run 失败" in out
    assert "activate 抛异常" in out


def test_select_lesson_rules() -> None:
    """--lesson 语义：纯数字=扁平序号；含点号=sort_no；不给=第一节待学课时。"""
    lessons = _lessons()
    assert learn_one._select_lesson(lessons, None).index == 0
    assert learn_one._select_lesson(lessons, "2").index == 2
    assert learn_one._select_lesson(lessons, "1.1.3").index == 2
    assert learn_one._select_lesson(lessons, "9") is None
    assert learn_one._select_lesson(lessons, "8.8.8") is None
    assert learn_one._select_lesson((), None) is None
    all_done = tuple(replace(lesson, is_complete=True) for lesson in lessons)
    assert learn_one._select_lesson(all_done, None).index == 0  # 都完成了取第 0 节


async def test_catalog_retries_then_succeeds(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """目录采集前两次失败、第三次成功 → 有限重试后照常跑（退出码 0）。"""
    adapter = FlakyAdapter(failures=2)
    session = FakeSession(FakePage())

    code = await learn_one.run_learn(
        _args(tmp_path, "--dry-run"),
        session_factory=lambda config: session,
        registry=FakeRegistry(adapter),
        learner=LearnRecorder(),
    )

    assert code == learn_one.EXIT_OK
    assert adapter.catalog_calls == 3
    out = capsys.readouterr().out
    assert "目录采集第 1/3 次失败" in out


async def test_catalog_failure_returns_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """目录一直采不到 → 重试耗尽后退出码 1（不是 3/4/5）。"""
    adapter = FlakyAdapter(failures=99)
    session = FakeSession(FakePage())

    code = await learn_one.run_learn(
        _args(tmp_path),
        session_factory=lambda config: session,
        registry=FakeRegistry(adapter),
        learner=LearnRecorder(),
    )

    assert code == learn_one.EXIT_ERROR == 1
    assert adapter.catalog_calls == learn_one.CATALOG_ATTEMPTS
    out = capsys.readouterr().out
    assert "目录采集失败" in out
    assert session.closed


async def test_bad_url_returns_1_without_creating_session(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """--url 缺失 / 不是 http(s) → 参数校验就返回退出码 1，不创建会话。"""

    def _no_session(config: object) -> object:
        pytest.fail("参数非法时不该创建浏览器会话")

    missing = learn_one.build_parser().parse_args(["--out", str(tmp_path / "out")])
    assert await learn_one.run_learn(missing, session_factory=_no_session) == 1

    bad = learn_one.build_parser().parse_args(["--url", "foo", "--out", str(tmp_path / "out")])
    assert await learn_one.run_learn(bad, session_factory=_no_session) == 1

    out = capsys.readouterr().out
    assert "必须给 --url" in out
    assert "不是合法 http(s) 链接：foo" in out
