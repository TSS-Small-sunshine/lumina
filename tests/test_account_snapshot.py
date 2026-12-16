"""T28 内核侧：运行前 / 刷新会话时发 ``account.detected`` + ``course.list``。

这里不碰浏览器、不联网：会话与页面全部换桩，只验「事件的发出时机与内容」——

* 正式运行开始前（采目录**之前**）先发一次账号 + 首页课程列表；
* 「刷新课程列表」走同一条逻辑，结果走 ``refreshed`` 信号而不是 ``finished``；
* 读不到账号时宁可**不发**空事件（别把已有昵称擦掉），但判不出登录会发一条
  ``logged_in=False`` 让界面显示「未登录 / 未检测」。
"""

from __future__ import annotations

from typing import Any

from app.runner_worker import MODE_IDLE, MODE_RUN, RunnerWorker, _RunParams
from core.auth import STUDENT_HOME_URL, LoginProbe, LoginState
from core.events import AccountDetected, CourseListEvent, MemorySink, RunMode
from core.session import SessionConfig

PROFILE = "https://onlineweb.zhihuishu.com/onlinestuh5"


class StubHomePage:
    """学生首页桩：``evaluate`` 按脚本内容分流（账号脚本 / 课程卡脚本）。"""

    def __init__(
        self,
        *,
        url: str = PROFILE,
        landing: str | None = None,
        account: Any = None,
        rows: Any = None,
        html: str = "",
    ) -> None:
        """``landing``: goto 之后落在哪一页（默认就是目标页）。"""
        self.url = url
        self._landing = landing
        self._account = account
        self._rows = rows
        self._html = html
        self.scripts: list[str] = []

    async def goto(self, url: str, **_kwargs: Any) -> None:
        self.url = self._landing if self._landing is not None else url

    async def wait_for_load_state(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    async def evaluate(self, script: str) -> Any:
        self.scripts.append(script)
        if "hoverList" in script:
            return self._rows if self._rows is not None else []
        return self._account if self._account is not None else {}

    async def content(self) -> str:
        return self._html


class StubSession:
    """会话桩：open 返回自身，page 是上面那个假页面，close 记一笔。"""

    def __init__(self, page: StubHomePage) -> None:
        self.page = page
        self.closed = False

    async def open(self) -> StubSession:
        return self

    async def close(self) -> None:
        self.closed = True


def make_worker(sink: MemorySink, page: StubHomePage, sessions: list[StubSession]) -> RunnerWorker:
    """装配一个只走桩的 RunnerWorker（不起 QThread，直接 await 内部协程）。"""

    def factory(_config: SessionConfig) -> StubSession:
        session = StubSession(page)
        sessions.append(session)
        return session

    return RunnerWorker(
        sink=sink,
        session_factory=factory,
        session_config_factory=lambda: SessionConfig(headless=True),
        probe_settle_s=0.0,
        page_settle_s=0.0,
    )


ACCOUNT = {
    "display_name": "陈泽源",
    "school": "福建农业职业技术学院",
    "avatar_url": "//image.zhihuishu.com/zhs/zd/avatar/202611/x_s2.png",
    "source": "js:user-logo_name+header-content_schInfo",
}
ROWS = [
    {"partition": "共享课", "name": "舌尖上的云南", "progress": "100.0%", "href": None},
    {
        "partition": "共享课",
        "name": "人工智能通识基础（大模型篇）",
        "progress": "45%",
        "href": "//stuonline.zhihuishu.com/x?fromUrl=https://studywisdomh5.zhihuishu.com/study/index?id=1",
    },
]


async def test_refresh_emits_account_then_courses() -> None:
    """刷新会话：auth.probe → account.detected → course.list，字段来自首页解析。"""
    sink = MemorySink()
    sessions: list[StubSession] = []
    page = StubHomePage(account=ACCOUNT, rows=ROWS)
    worker = make_worker(sink, page, sessions)

    assert await worker._refresh() is True

    assert sink.kinds() == ("auth.probe", "account.detected", "course.list")
    account = sink.events[1]
    assert isinstance(account, AccountDetected)
    assert account.display_name == "陈泽源"
    assert account.school == "福建农业职业技术学院"
    assert account.avatar_url == "https://image.zhihuishu.com/zhs/zd/avatar/202611/x_s2.png"
    assert account.logged_in is True

    courses = sink.events[2]
    assert isinstance(courses, CourseListEvent)
    assert [item.name for item in courses.courses] == [
        "舌尖上的云南",
        "人工智能通识基础（大模型篇）",
    ]
    assert [item.partition for item in courses.courses] == ["共享课", "共享课"]
    assert [item.progress for item in courses.courses] == [100.0, 45.0]
    assert courses.courses[1].entry_url == "https://studywisdomh5.zhihuishu.com/study/index?id=1"
    assert courses.source == PROFILE
    assert courses.courses[0].source_url == PROFILE
    # 会话用完必须关掉（刷新不该把浏览器留在后台）
    assert sessions and sessions[0].closed is True


async def test_refresh_without_account_does_not_clear_existing_name() -> None:
    """读不到账号但登录探针说已登录：不发出空洞的 account.detected（不擦掉已有昵称）。"""
    sink = MemorySink()
    page = StubHomePage(account={}, rows=ROWS)
    worker = make_worker(sink, page, [])

    assert await worker._refresh() is True

    kinds = sink.kinds()
    assert "account.detected" not in kinds
    assert kinds == ("auth.probe", "course.list")


async def test_refresh_emits_logged_out_account_when_nothing_read() -> None:
    """什么都没读到、登录态也判不出来：发一条 ``logged_in=False``（界面显示未登录）。"""
    sink = MemorySink()
    # goto 之后落在一个判不出登录域的页面 → 登录态 UNKNOWN → 不等人工登录，直接采
    page = StubHomePage(landing="about:blank", account={}, rows=[])
    worker = make_worker(sink, page, [])

    assert await worker._refresh() is True

    accounts = [event for event in sink.events if isinstance(event, AccountDetected)]
    assert len(accounts) == 1
    assert accounts[0].display_name is None
    assert accounts[0].logged_in is False


async def test_refresh_returns_false_when_stopped() -> None:
    """刷新过程中收到停止请求：不报错，返回 False（不发 refreshed(True)）。"""
    sink = MemorySink()
    page = StubHomePage(account=ACCOUNT, rows=ROWS)
    worker = make_worker(sink, page, [])
    worker.request_stop()

    assert await worker._refresh() is False
    assert sink.kinds() == ()


def test_refresh_session_refuses_when_busy() -> None:
    """已受理一轮（``_active``）时不受理刷新，也不改模式。"""
    worker = RunnerWorker(sink=MemorySink())
    assert worker.mode == MODE_IDLE
    worker._active = True  # 模拟正有一轮在跑（线程刚起、还没收尾）
    assert worker.refresh_session() is False
    assert worker.mode == MODE_IDLE


def test_mode_marks_run_vs_refresh() -> None:
    """``mode`` 让页面把 failed 分流：跑一轮是 run，只刷新是 refresh。"""
    def no_browser(_config: SessionConfig) -> Any:
        raise RuntimeError("测试里不起浏览器")

    worker = RunnerWorker(sink=MemorySink(), session_factory=no_browser)
    assert worker.mode == MODE_IDLE
    assert (
        worker.start_run(course_url="https://studywisdomh5.zhihuishu.com/study/index?id=1") is True
    )
    assert worker.mode == MODE_RUN
    worker.request_stop()
    assert worker.wait(5_000) is True  # 线程必须收尾（会话桩立刻抛错）


async def test_snapshot_uses_login_probe_url_as_source() -> None:
    """来源 URL 优先取登录探针落地的那一页（首页被 SPA 再跳一次也不影响）。"""
    sink = MemorySink()
    page = StubHomePage(account=ACCOUNT, rows=ROWS, url="https://onlineweb.zhihuishu.com/other")
    worker = make_worker(sink, page, [])
    probe = LoginProbe(
        state=LoginState.LOGGED_IN,
        url="https://onlineweb.zhihuishu.com/onlinestuh5?from=probe",
        evidence="停留业务域",
    )

    await worker._emit_session_snapshot(page, probe)
    courses = sink.events[-1]
    assert isinstance(courses, CourseListEvent)
    assert courses.source == "https://onlineweb.zhihuishu.com/onlinestuh5?from=probe"
    assert STUDENT_HOME_URL.startswith("https://onlineweb.zhihuishu.com/")


async def test_run_emits_snapshot_before_opening_course_page() -> None:
    """正式运行：账号 + 课程列表在**打开课程页之前**就发出（采目录之前界面就有数据）。"""
    sink = MemorySink()
    page = StubHomePage(account=ACCOUNT, rows=ROWS)
    worker = make_worker(sink, page, [])
    worker._params = _RunParams(
        course_url="https://studywisdomh5.zhihuishu.com/study/index?id=1",
        rate=1.5,
        mute=True,
        max_lessons=0,
        mode=RunMode.LEARN,
    )
    seen: list[str] = []

    async def fake_open_course_page(_page: object, _url: str) -> None:
        # 记下「此刻已经发了哪些事件」：用来证明快照发生在打开课程页之前
        seen.append("open_course_page")
        seen.extend(sink.kinds())

    def fake_detect(_page: object, _url: str) -> object:
        seen.append("detect_adapter")
        return object()

    def fake_build(_page: object, _adapter: object, _params: object) -> object:
        seen.append("build_runner")
        return object()

    async def fake_drive(_runner: object) -> None:
        seen.append("drive")
        return None

    worker._open_course_page = fake_open_course_page  # type: ignore[method-assign]
    worker._detect_adapter = fake_detect  # type: ignore[method-assign]
    worker._build_runner = fake_build  # type: ignore[method-assign]
    worker._drive = fake_drive  # type: ignore[method-assign]

    assert await worker._run() is None

    # 快照事件在打开课程页之前就已经全部发出
    assert seen[:4] == ["open_course_page", "auth.probe", "account.detected", "course.list"]
    assert seen[4:] == ["detect_adapter", "build_runner", "drive"]

