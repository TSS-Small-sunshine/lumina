"""RunnerWorker：在独立 QThread + 独立 asyncio loop 里跑一轮 core.runner.Runner（M3-a）。

为什么不用 qasync（不新增依赖）：主线程跑 Qt 事件循环，内核是纯 asyncio + Playwright，
两者各跑各的 loop 最省事。跨线程只传两种东西：

* 事件：内核侧只认 core.events.EventSink，注入的是 app.bus.QtEventSink，
  内部 bus.event.emit(event) 由 Qt 自动排队回主线程（见 app/bus.py 的线程模型）；
* 三个生命周期信号：started（线程起跑，沿用 QThread 内置信号）、finished(RunState | None)、
  failed(str)。

线程安全约定：UI 线程只调 start_run / request_pause / request_resume / request_stop /
request_skip / shutdown，这些方法只置标志位；标志由 worker 线程里的 _apply_controls 转告
Runner（Runner.pause/resume/stop/skip 本身是同步置标志、课时内由 should_stop 注入即时生效，
见 core/runner.py 的 T15 说明）。这样做的好处是 RunState 始终只有 worker 线程在写，
UI 线程不会和内核抢状态。

一轮的真实流程（与 tools/learn_course.py 的真机跑法一致，但代码不复用 tools/）：

1. BrowserSession.open() 起系统 Edge（持久 profile + storage_state 注入登录态），
   顺手发出 session.started；
2. probe_login 打开学生端首页判登录态（发 auth.probe）：落在登录域就发 human.required
   并有限等待用户在浏览器里手动登录（登录完成立即存登录态）；
   登录态一确定，**采目录之前**先读一次账号 + 首页课程列表
   （``account.detected`` / ``course.list``，T28：界面先知道「当前是谁、有哪些课」）；
3. 打开课程播放页（SPA 首屏慢 / 首页二次跳转时有限重试），等页面稳定；
4. build_default_registry() 按 URL 识别课型（wisdom / fusion / ...）；
5. Runner.start()：采目录（catalog.detected）→ 逐节 lesson.start / lesson.done /
   lesson.failed → course.done → run.finished；
6. 无论成功失败异常，都在 finally 里关浏览器，再关 loop。

T28 还有一个**只刷会话**的入口 :meth:`RunnerWorker.refresh_session`：同一个 QThread 换
模式跑「开首页 → 判登录 → 读账号 + 采课程列表 → 关会话」，结果走 ``refreshed(bool)``
（不是 ``finished``）——课程页的「刷新课程列表」按钮用它，不会把运行页的状态机带跑。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final

from PySide6.QtCore import QObject, QThread, Signal

from app.bus import EventBus, QtEventSink
from app.config import MAX_RATE, MIN_RATE
from app.paths import userdata_dir
from core.auth import (
    DEFAULT_LOGIN_POLL_S,
    DEFAULT_LOGIN_TIMEOUT_S,
    AccountInfo,
    LoginProbe,
    LoginState,
    is_login_url,
    probe_login,
    read_account,
    save_login_state,
)
from core.diagnose.course_list import detect_courses
from core.events import (
    AccountDetected,
    AuthProbe,
    CourseListEvent,
    CourseSummary,
    EventSink,
    EventUnion,
    HumanRequired,
    RunMode,
)
from core.platform.registry import Registry, build_default_registry
from core.playback.lesson_runner import PlaybackConfig
from core.runner import RunConfig, Runner, RunState
from core.session import BrowserSession, SessionConfig

__all__ = [
    "CONTROL_POLL_S",
    "MODE_IDLE",
    "MODE_REFRESH",
    "MODE_RUN",
    "RunnerWorker",
    "RunnerWorkerError",
    "SHUTDOWN_WAIT_MS",
    "read_page_url",
]

LOGGER = logging.getLogger(__name__)

#: 登录探针：打开学生端首页后的稳定等待（秒，与 tools/learn_one.py 的 _PROBE_SETTLE_S 一致）。
PROBE_SETTLE_S: Final = 1.5
#: 课程页打开后的稳定等待（秒）：等 SPA 把目录渲染出来（learn_one 的 _PAGE_SETTLE_S）。
PAGE_SETTLE_S: Final = 2.5
#: 课程页导航超时（ms）：慢网 + SPA 首屏留足余量（需求 D3：所有等待都必须有上限）。
NAV_TIMEOUT_MS: Final = 45_000
#: 课程页导航的最多尝试次数（首页 SPA 二次跳转会把 goto 打断，真机 2026-12-16 复现）。
COURSE_NAV_ATTEMPTS: Final = 3
#: 每次重试的退避基数（秒，第 n 次等 n x 该值）。
COURSE_NAV_RETRY_S: Final = 1.5
#: 等待人工登录时的轮询间隔（秒）。
LOGIN_POLL_S: Final = DEFAULT_LOGIN_POLL_S
#: 把 UI 标志位转告 Runner 的轮询间隔（秒）：50ms 足够「点一下就停」，又不空转吃 CPU。
CONTROL_POLL_S: Final = 0.05
#: 关窗时等线程退出的上限（ms）：等不到只记 warning，不阻塞退出。
SHUTDOWN_WAIT_MS: Final = 8_000

#: 工作线程当前在干什么（T28：同一个 QThread 兼顾「跑一轮」和「只刷新会话」）。
MODE_IDLE: Final = "idle"
#: 跑一轮（浏览器 → 登录 → 课程页 → Runner），结果走 ``finished``。
MODE_RUN: Final = "run"
#: 只刷首页：读账号 + 采课程列表，结果走 ``refreshed``（不产生 RunState）。
MODE_REFRESH: Final = "refresh"


class RunnerWorkerError(RuntimeError):
    """worker 侧可读失败（浏览器起不来 / 课程页打不开 / 等待登录超时 / 课型未识别）。"""


class _Cancelled(Exception):
    """启动阶段（浏览器/登录/课程页）收到停止请求：本轮不产生 RunState，直接收尾。"""


@dataclass(frozen=True, slots=True)
class _RunParams:
    """一次 start_run 的入参快照（在锁里读写，避免与 UI 线程抢）。"""

    course_url: str
    rate: float
    mute: bool
    #: 0 = 不限（RunConfig 里转成 None）。
    max_lessons: int
    mode: RunMode


def read_page_url(page: object) -> str:
    """读页面当前 URL（页面已关闭/对象异常时返回空串，不抛）。"""
    try:
        return str(getattr(page, "url", "") or "").strip()
    except Exception:
        return ""


class RunnerWorker(QThread):
    """一轮运行的工作线程（用法见模块 docstring）。

    Note:
        finished 刻意覆盖了 QThread 内置的无参 finished——需求要带 RunState 回调，
        只能这样声明（PySide6 允许子类同名信号，实测只回调一次、载荷是我们 emit 的
        那个对象）；started 则沿用 QThread 内置信号，不重复声明，否则一次
        QThread.start() 会触发两次。
    """

    #: 一轮结束：载荷是 core.runner.RunState；启动阶段被停止则为 None
    finished = Signal(object)
    #: 异常/可读失败（浏览器起不来、课程页打不开、等待登录超时...），不崩 UI
    failed = Signal(str)
    #: 只刷新会话（T28）：载荷 True = 账号 + 课程列表已发出；False = 被停止/没刷成
    refreshed = Signal(bool)

    def __init__(
        self,
        bus: EventBus | None = None,
        *,
        sink: EventSink | None = None,
        session_factory: Callable[[SessionConfig], Any] | None = None,
        session_config_factory: Callable[[], SessionConfig] | None = None,
        registry_factory: Callable[[], Registry] | None = None,
        learner: Callable[..., Any] | None = None,
        login_timeout_s: float = DEFAULT_LOGIN_TIMEOUT_S,
        probe_settle_s: float = PROBE_SETTLE_S,
        page_settle_s: float = PAGE_SETTLE_S,
        parent: QObject | None = None,
    ) -> None:
        """bus 给了就自动接一个 QtEventSink；单测也可直接注入 sink。"""
        super().__init__(parent)
        self._sink: EventSink | None = (
            sink if sink is not None else (QtEventSink(bus) if bus is not None else None)
        )
        self._session_factory = session_factory or self._default_session_factory
        self._session_config_factory = session_config_factory or (
            # 浏览器持久 profile 落在 userdata/ 下：目录交给 app.paths 解析（打包后是
            # exe 同目录），不传的话 core 会按 __file__ 推到 _internal/，登录态会跟着
            # 安装目录走、重装即丢。
            lambda: SessionConfig(
                headless=False, profile_dir=userdata_dir() / "browser-profile"
            )
        )
        self._registry_factory = registry_factory or build_default_registry
        #: 单课时播放函数（默认 learn_lesson；测试注入桩实现，连播放器都不碰）
        self._learner = learner
        self._login_timeout_s = float(login_timeout_s)
        self._probe_settle_s = max(float(probe_settle_s), 0.0)
        self._page_settle_s = max(float(page_settle_s), 0.0)
        self._lock = threading.Lock()
        self._params: _RunParams | None = None
        self._runner: Runner | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._registry: Registry | None = None
        self._pause_requested = False
        self._stop_requested = False
        self._skip_requested = False
        #: 已受理一轮（含 QThread.start() 还没真正跑起来的极短窗口）
        self._active = False
        #: 工作线程当前模式（idle / run / refresh）；页面用它给信号分流（T28）
        self._mode = MODE_IDLE

    # ---- 线程安全入口（只会被 UI 线程调用）---------------------------------

    def start_run(
        self,
        course_url: str,
        rate: float = 1.5,
        mute: bool = True,
        max_lessons: int = 0,
        mode: str | RunMode = RunMode.LEARN,
    ) -> bool:
        """受理一轮运行并启动线程。

        Args:
            course_url: 课程播放页 URL（必须在设置页「运行」分组里填过）。
            rate: 倍速（夹进 1.0~1.8；真正生效值还会被 PlaybackConfig 二次夹紧）。
            mute: 是否静音播放。
            max_lessons: 本轮最多跑几节，0 = 不限。
            mode: learn / review（也接受 core.events.RunMode）。

        Returns:
            True = 已启动；False = 已有一轮在跑 / 链接非法（后者同时发 failed）。
        """
        url = str(course_url or "").strip()
        if not url.lower().startswith(("http://", "https://")):
            self.failed.emit(
                "课程链接为空或不是 http(s) 链接：请在设置页「运行」分组填写课程播放页 URL。"
            )
            return False
        params = _RunParams(
            course_url=url,
            rate=_clamp_rate(rate),
            mute=bool(mute),
            max_lessons=_as_max_lessons(max_lessons),
            mode=_as_run_mode(mode),
        )
        with self._lock:
            if self._active or self.isRunning():
                return False
            self._params = params
            self._pause_requested = False
            self._stop_requested = False
            self._skip_requested = False
            self._runner = None
            self._registry = None
            self._active = True
            self._mode = MODE_RUN
        self.start()
        return True

    def refresh_session(self) -> bool:
        """只刷一次会话：打开学生首页 → 读账号 → 采课程列表 → 发事件（T28）。

        「刷新课程列表」按钮走这条路：不建 Runner、不碰播放，只把首页上「当前是谁、
        有哪些课」重新读一遍并发 ``account.detected`` / ``course.list``。

        线程安全：与 :meth:`start_run` 共用同一个 QThread，同一时刻只受理一件事；
        已有一轮在跑（或正在刷新）时返回 ``False``。

        Returns:
            True = 已受理（结果看 ``refreshed`` / ``failed``）；False = 正忙，没受理。
        """
        with self._lock:
            if self._active or self.isRunning():
                return False
            self._params = None
            self._pause_requested = False
            self._stop_requested = False
            self._skip_requested = False
            self._runner = None
            self._registry = None
            self._active = True
            self._mode = MODE_REFRESH
        self.start()
        return True

    def request_pause(self) -> None:
        """请求暂停（同步返回；worker 线程会在下一个控制轮询点转告 Runner）。"""
        with self._lock:
            self._pause_requested = True

    def request_resume(self) -> None:
        """请求从暂停恢复。"""
        with self._lock:
            self._pause_requested = False

    def request_stop(self) -> None:
        """请求停止整轮（课时内即时生效：当前课时优雅收尾，不计失败）。"""
        with self._lock:
            self._stop_requested = True

    def request_skip(self) -> None:
        """请求跳过课时（课时边界生效，不算失败）。"""
        with self._lock:
            self._skip_requested = True

    def shutdown(self, timeout_ms: int = SHUTDOWN_WAIT_MS) -> bool:
        """关窗时调用：请求停止并有限等待线程退出（等不到只记 warning）。"""
        self.request_stop()
        if not self.isRunning():
            return True
        if self.wait(timeout_ms):
            return True
        LOGGER.warning("等待运行线程退出超时（%d ms）：浏览器可能还没关完", timeout_ms)
        return False

    @property
    def is_active(self) -> bool:
        """是否已受理一轮（线程起跑到收尾之间都是 True）。"""
        with self._lock:
            return self._active

    @property
    def sink(self) -> EventSink | None:
        """事件出口（调试/测试用）。"""
        return self._sink

    @property
    def mode(self) -> str:
        """最近一次受理的工作模式（``idle`` / ``run`` / ``refresh``）。

        页面用它给信号分流：``failed`` 既可能来自一轮运行，也可能来自「刷新课程列表」，
        运行页不该把刷新的失败显示成「运行失败」。
        """
        return self._mode

    # ---- 线程体 -----------------------------------------------------------

    def run(self) -> None:
        """线程入口：建独立 loop → 按当前模式干活 → 关 loop；异常一律转 failed。"""
        loop = asyncio.new_event_loop()
        with self._lock:
            self._loop = loop
            mode = self._mode
        asyncio.set_event_loop(loop)
        state: RunState | None = None
        refreshed = False
        failure: str | None = None
        try:
            if mode == MODE_REFRESH:
                refreshed = loop.run_until_complete(self._refresh())
            else:
                state = loop.run_until_complete(self._run())
        except Exception as err:
            LOGGER.exception("运行线程出现未分类异常")
            failure = f"{type(err).__name__}: {err}"
        finally:
            self._close_loop(loop)
        if failure is not None:
            self.failed.emit(failure)
            if mode == MODE_REFRESH:
                self.refreshed.emit(False)
            return
        if mode == MODE_REFRESH:
            # 刷新会话不产生 RunState：走 refreshed(True/False)，不碰运行页的状态机
            self.refreshed.emit(bool(refreshed))
        else:
            self.finished.emit(state)

    def _close_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """收尾：取消残留任务、关 asyncgen、关 loop、清状态。"""
        try:
            pending = [task for task in asyncio.all_tasks(loop) if not task.done()]
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        except Exception as err:
            LOGGER.debug("清理残留协程时出错（忽略）：%s", err)
        try:
            loop.run_until_complete(loop.shutdown_asyncgens())
        except Exception as err:
            LOGGER.debug("关闭 asyncgen 时出错（忽略）：%s", err)
        loop.close()
        asyncio.set_event_loop(None)
        with self._lock:
            self._loop = None
            self._runner = None
            self._params = None
            self._registry = None
            self._active = False

    async def _run(self) -> RunState | None:
        """一轮的异步主流程（浏览器 → 登录 → 课程页 → 课型 → Runner）。"""
        params = self._current_params()
        if params is None or self._is_stop_requested():
            return None
        session: Any = None
        try:
            session = self._session_factory(self._session_config_factory())
            await session.open()
            page = session.page
            self._raise_if_stopped()
            probe = await self._prepare_login(page, session)
            # 采目录之前先发一次「当前账号 + 首页课程列表」（T28：界面上要能看到是谁）
            await self._emit_session_snapshot(page, probe)
            await self._open_course_page(page, params.course_url)
            adapter = self._detect_adapter(page, params.course_url)
            runner = self._build_runner(page, adapter, params)
            return await self._drive(runner)
        except _Cancelled:
            LOGGER.info("启动阶段收到停止请求，本轮不进入 Runner")
            return None
        finally:
            if session is not None:
                try:
                    await session.close()
                except Exception as err:
                    LOGGER.warning("关闭浏览器会话失败（忽略）：%s", err)

    async def _refresh(self) -> bool:
        """只刷新会话：开浏览器 → 学生首页 → 登录探针 → 读账号 + 采课程列表 → 关会话。

        Returns:
            True = 账号/课程事件已发出；False = 中途被「停止」打断（不报错）。

        Raises:
            RunnerWorkerError: 浏览器起不来 / 等待登录超时等可读失败（由 run() 转 failed）。
        """
        session: Any = None
        try:
            session = self._session_factory(self._session_config_factory())
            await session.open()
            page = session.page
            self._raise_if_stopped()
            probe = await self._prepare_login(page, session)
            self._raise_if_stopped()
            await self._emit_session_snapshot(page, probe)
            return True
        except _Cancelled:
            LOGGER.info("刷新会话时收到停止请求，提前收尾（不发事件、不报错）")
            return False
        finally:
            if session is not None:
                try:
                    await session.close()
                except Exception as err:
                    LOGGER.warning("关闭浏览器会话失败（忽略）：%s", err)

    async def _emit_session_snapshot(self, page: object, probe: Any) -> None:
        """读当前账号 + 首页课程列表，发 ``account.detected`` / ``course.list``（T28）。

        这是「界面至少知道当前是谁、有哪些课」的数据来源：刷新会话与正式运行开始前
        共用同一份逻辑。任何一步失败都只记日志——读不到账号不该毁掉一整轮运行。

        Args:
            page: 停在学生端首页的 Playwright ``Page``。
            probe: :func:`core.auth.probe_login` 的结果（判登录态 + 当来源 URL）。
        """
        source_url = str(getattr(probe, "url", "") or "").strip() or read_page_url(page)
        try:
            account = await read_account(page)
        except Exception as err:
            LOGGER.warning("读取账号信息失败（忽略）：%s", err)
            account = AccountInfo()
        logged_in = bool(account.display_name) or bool(getattr(probe, "is_logged_in", False))
        # 什么都没读到、也没判定登录时也发一条：界面要能显示「未登录 / 未检测」；
        # 但读到了东西就不发空值，免得一次瞬时失败把已有昵称擦掉。
        if account.has_data or not logged_in:
            self._emit(
                AccountDetected(
                    display_name=account.display_name,
                    school=account.school,
                    avatar_url=account.avatar_url,
                    logged_in=logged_in,
                )
            )
        try:
            cards = await detect_courses(page)
        except Exception as err:
            LOGGER.warning("采集首页课程列表失败（忽略）：%s", err)
            cards = ()
        self._emit(
            CourseListEvent(
                courses=[
                    CourseSummary(
                        name=card.name,
                        partition=card.partition,
                        progress=card.progress,
                        entry_url=card.entry_url,
                        source_url=source_url or None,
                    )
                    for card in cards
                ],
                source=source_url or None,
            )
        )
        LOGGER.info("首页现状：%s · %d 门课", account.describe(), len(cards))


    async def _drive(self, runner: Runner) -> RunState:
        """把标志位转告 Runner 并等它跑完（控制回调与运行同一线程，状态不跨线程写）。"""
        with self._lock:
            self._runner = runner
        controller = asyncio.ensure_future(self._apply_controls(runner))
        try:
            return await runner.start()
        finally:
            controller.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await controller
            with self._lock:
                self._runner = None

    async def _apply_controls(self, runner: Runner) -> None:
        """控制轮询：UI 置的标志位 → Runner.pause/resume/stop/skip。

        每 50ms 看一次；标志没变就不重复调用（Runner 的方法本身幂等，但少调干净）。
        """
        applied_pause = False
        applied_stop = False
        while True:
            with self._lock:
                pause = self._pause_requested
                stop = self._stop_requested
                skip = self._skip_requested
                self._skip_requested = False
            if stop and not applied_stop:
                LOGGER.info("UI 请求停止：转告 Runner.stop()")
                runner.stop()
                applied_stop = True
            if pause != applied_pause:
                if pause:
                    LOGGER.info("UI 请求暂停：转告 Runner.pause()")
                    runner.pause()
                else:
                    LOGGER.info("UI 请求继续：转告 Runner.resume()")
                    runner.resume()
                applied_pause = pause
            if skip:
                LOGGER.info("UI 请求跳过下一节：转告 Runner.skip()")
                runner.skip()
            await asyncio.sleep(CONTROL_POLL_S)

    # ---- 浏览器 / 登录 / 课程页 -------------------------------------------

    async def _prepare_login(self, page: object, session: object) -> LoginProbe:
        """登录探针 + 人工登录有限等待（不填账号密码、不点提交，只等用户自己登）。

        Returns:
            最终判定用的 :class:`core.auth.LoginProbe`（调用方拿它判登录态、当来源 URL）。
        """
        probe = await probe_login(page, settle_s=self._probe_settle_s)
        self._raise_if_stopped()
        self._emit(
            AuthProbe(
                valid=probe.is_logged_in,
                url=probe.url or None,
                note=probe.evidence,
            )
        )
        if probe.is_logged_in:
            return probe
        if probe.state is LoginState.UNKNOWN:
            # 判不出来就先继续：真被跳到登录页时，课程页打开/采集会失败并给出可读提示。
            LOGGER.info("登录态判不出来，先继续：%s", probe.evidence)
            return probe
        timeout_s = float(self._login_timeout_s)
        self._emit(
            HumanRequired(
                reason="login_required",
                hint="请在刚打开的浏览器窗口里完成登录（推荐扫码），登录成功后会自动继续",
                timeout_s=timeout_s if timeout_s > 0 else None,
            )
        )
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            self._raise_if_stopped()
            current = read_page_url(page)
            if not is_login_url(current):
                await save_login_state(session)
                self._emit(
                    AuthProbe(valid=True, url=current or None, note="登录完成，登录态已保存")
                )
                return LoginProbe(
                    state=LoginState.LOGGED_IN,
                    url=current,
                    evidence="登录完成，登录态已保存",
                )
            await asyncio.sleep(LOGIN_POLL_S)
        raise RunnerWorkerError(
            f"等待人工登录超时（{timeout_s:g}s）：页面仍停在登录页，请在浏览器里登录后重试。"
        )

    async def _open_course_page(self, page: Any, url: str) -> None:
        """打开课程播放页并等 SPA 稳定（首页二次跳转打断 goto 时有限重试）。"""
        await self._settle_page(page)
        last_error: BaseException | None = None
        for attempt in range(1, COURSE_NAV_ATTEMPTS + 1):
            self._raise_if_stopped()
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
            except Exception as err:
                last_error = err
                message = str(err)
                if (
                    "interrupted by another navigation" in message
                    and attempt < COURSE_NAV_ATTEMPTS
                ):
                    LOGGER.warning(
                        "第 %d/%d 次打开课程页被页面自身跳转打断，%.1fs 后重试",
                        attempt,
                        COURSE_NAV_ATTEMPTS,
                        COURSE_NAV_RETRY_S * attempt,
                    )
                    await asyncio.sleep(COURSE_NAV_RETRY_S * attempt)
                    await self._settle_page(page)
                    continue
                raise RunnerWorkerError(
                    f"打开课程页失败：{type(err).__name__}: {err}"
                ) from err
            last_error = None
            break
        if last_error is not None:
            raise RunnerWorkerError(
                f"打开课程页失败（已重试 {COURSE_NAV_ATTEMPTS} 次）：{last_error}"
            )
        if self._page_settle_s > 0:
            await asyncio.sleep(self._page_settle_s)
        self._raise_if_stopped()

    @staticmethod
    async def _settle_page(page: Any, timeout_ms: int = 8_000) -> None:
        """尽力等当前页把自身的跳转走完（失败忽略：页面可能已经在目标地址）。"""
        try:
            await page.wait_for_load_state("load", timeout=timeout_ms)
        except Exception:
            return

    def _detect_adapter(self, page: object, course_url: str) -> Any:
        """按「当前页面 URL → 用户给的 URL」识别课型；都没命中抛可读错误。"""
        registry = self._registry or self._registry_factory()
        self._registry = registry
        for candidate in (read_page_url(page), course_url):
            if not candidate:
                continue
            adapter = registry.detect(candidate)
            if adapter is not None:
                LOGGER.info("课型识别：%s · %s", adapter.id, adapter.display_name)
                return adapter
        raise RunnerWorkerError(
            f"课型未识别：URL 没命中任何已知课型（{course_url}）；"
            f"已知课型：{'、'.join(registry.ids())}"
        )

    def _build_runner(self, page: Any, adapter: Any, params: _RunParams) -> Runner:
        """按一轮参数装配 Runner（playback 参数 = 设置页的倍速/静音）。"""
        registry = self._registry or self._registry_factory()
        self._registry = registry
        config = RunConfig(
            courses=(params.course_url,),
            mode=params.mode,
            max_lessons=params.max_lessons or None,
        )
        playback = PlaybackConfig(mute=params.mute, rate=params.rate)
        return Runner(
            config,
            sink=self._sink,
            registry=registry,
            page=page,
            adapter=adapter,
            learner=self._learner,
            playback_config=playback,
        )

    # ---- 小工具 -----------------------------------------------------------

    def _default_session_factory(self, config: SessionConfig) -> BrowserSession:
        """默认会话：持久化 profile + storage_state 注入登录态，事件直接走 sink。"""
        return BrowserSession(config, sink=self._sink)

    def _current_params(self) -> _RunParams | None:
        with self._lock:
            return self._params

    def _is_stop_requested(self) -> bool:
        with self._lock:
            return self._stop_requested

    def _raise_if_stopped(self) -> None:
        """启动阶段（浏览器/登录/课程页）的停止检查：命中就抛 _Cancelled。"""
        if self._is_stop_requested():
            raise _Cancelled

    def _emit(self, event: EventUnion) -> None:
        """投递事件；sink 异常只记 warning（绝不让 UI 投递失败毁掉一轮运行）。"""
        sink = self._sink
        if sink is None:
            return
        try:
            sink.emit(event)
        except Exception as err:
            LOGGER.warning("投递事件 %s 失败（忽略）：%s", getattr(event, "kind", "?"), err)


def _clamp_rate(rate: object) -> float:
    """倍速夹进 1.0~1.8（设置页滑块范围；PlaybackConfig 还会再夹一次 0.5~1.8）。"""
    try:
        value = float(rate)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 1.5
    return min(max(value, MIN_RATE), MAX_RATE)


def _as_max_lessons(max_lessons: object) -> int:
    """单次最多课时数：0 = 不限；非法值回 0。"""
    try:
        value = int(max_lessons)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0
    return max(value, 0)


def _as_run_mode(mode: object) -> RunMode:
    """把 UI 传的字符串归一成 RunMode（非法值按学习模式）。"""
    raw = mode.value if isinstance(mode, RunMode) else str(mode).strip().lower()
    try:
        return RunMode(raw)
    except ValueError:
        return RunMode.LEARN
