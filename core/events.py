"""Event 契约：内核 → UI / 日志 的唯一跨线程数据结构（需求 G1）。

设计约束（技术栈-A §2）：
* 内核线程只发事件、不碰 Qt；UI 只消费事件、不做 IO；两者之间只有本模块的 Event。
* 每个事件都能无损序列化成**一行** JSONL，落盘日志与 UI 日志面板共用同一份数据。
* 事件是值对象：``frozen`` + ``extra="forbid"``，只加字段、不改语义。

公共字段：
* ``ts``：产生时刻（UTC，序列化为 ISO 8601）。
* ``run_id``：一次运行的标识，同一次运行的事件共用；``RunFinished.run_id`` 必填。
* ``kind``：判别字段，取值见 :class:`EventKind`。

T5 扩展点：
* 新增事件 = ``EventKind`` 加一项 + 加一个 ``Event`` 子类 + 加进 ``EventUnion``；
  ``EVENT_ADAPTER`` / ``parse_event`` / UI 过滤自动跟上。
* 发送端（Runner / Session）实现 ``EventSink.emit`` 即可；Qt 侧用 ``CallbackSink``
  把 emit 桥到 Signal，JSONL 落盘同样用 ``CallbackSink``。
* ``kind`` 字符串一旦发布就不要再改（诊断包与运行历史按 kind 检索）。

词汇表（``RunMode`` / ``FailureReason`` / ``OverlayKind`` / ``StopReason``）也放在这里：
它们是事件、状态机、适配器共用的词，放一处避免 platform ↔ events 互相依赖。
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

__all__ = [
    "EVENT_ADAPTER",
    "EVENT_KINDS",
    "AccountDetected",
    "AuthProbe",
    "CallbackSink",
    "CatalogDetected",
    "CourseDone",
    "CourseListEvent",
    "CourseSummary",
    "Event",
    "EventKind",
    "EventSink",
    "EventUnion",
    "FailureReason",
    "HumanRequired",
    "LessonDone",
    "LessonFailed",
    "LessonProgress",
    "LessonRetry",
    "LessonStart",
    "MemorySink",
    "OverlayDetected",
    "OverlayKind",
    "RunFinished",
    "RunMode",
    "SessionStarted",
    "StopReason",
    "parse_event",
    "to_jsonl",
]


class RunMode(StrEnum):
    """运行模式（需求 D19：默认学习模式）。"""

    LEARN = "learn"
    REVIEW = "review"


class FailureReason(StrEnum):
    """课时失败分类（需求 B10：每次停止都要能读出一句人话）。"""

    STALLED = "stalled"
    SELECT_FAILED = "select_failed"
    ACTIVATE_TIMEOUT = "activate_timeout"
    PLAYBACK_ERROR = "playback_error"
    PROGRESS_REGRESSED = "progress_regressed"
    HUMAN_TIMEOUT = "human_timeout"
    UNSUPPORTED = "unsupported"
    UNKNOWN = "unknown"


class OverlayKind(StrEnum):
    """课中干扰种类（需求 D 组：弹窗 / 弹题 / AI 练习 / 人机验证 / 须知）。"""

    POPUP = "popup"
    QUIZ = "quiz"
    AI_PRACTICE = "ai_practice"
    CAPTCHA = "captcha"
    NOTICE = "notice"


class StopReason(StrEnum):
    """整轮运行结束原因（UI「最近运行」直接展示）。"""

    COMPLETED = "completed"
    USER_STOPPED = "user_stopped"
    TIME_LIMIT = "time_limit"
    AUTH_LOST = "auth_lost"
    UNSUPPORTED = "unsupported"
    FATAL_ERROR = "fatal_error"


class EventKind(StrEnum):
    """事件种类全集（UI 过滤 / JSONL 检索 / 测试覆盖都以它为准）。"""

    SESSION_STARTED = "session.started"
    AUTH_PROBE = "auth.probe"
    ACCOUNT_DETECTED = "account.detected"
    CATALOG_DETECTED = "catalog.detected"
    COURSE_LIST = "course.list"
    LESSON_START = "lesson.start"
    LESSON_PROGRESS = "lesson.progress"
    LESSON_RETRY = "lesson.retry"
    LESSON_DONE = "lesson.done"
    LESSON_FAILED = "lesson.failed"
    OVERLAY_DETECTED = "overlay.detected"
    HUMAN_REQUIRED = "human.required"
    COURSE_DONE = "course.done"
    RUN_FINISHED = "run.finished"


def _utcnow() -> datetime:
    return datetime.now(UTC)


class Event(BaseModel):
    """事件基类：不要直接实例化，用下面的具体事件。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: str
    ts: datetime = Field(default_factory=_utcnow)
    run_id: str | None = None

    def to_jsonl(self) -> str:
        """序列化成一行 JSONL（不含换行符，写文件时由调用方补 ``\n``）。"""
        return self.model_dump_json()


class SessionStarted(Event):
    """浏览器会话已启动。"""

    kind: Literal["session.started"] = "session.started"
    session_id: str
    browser: str
    headless: bool = False
    profile_dir: str | None = None


class AuthProbe(Event):
    """登录态探针结果（需求 A2：有效凭证不能被误删）。"""

    kind: Literal["auth.probe"] = "auth.probe"
    valid: bool
    url: str | None = None
    account_masked: str | None = None
    note: str | None = None


class AccountDetected(Event):
    """首页读到的当前登录账号（T28：界面至少要能显示「当前是谁」）。

    T28 的**可选加法**事件：读不到某个字段就是 ``None``（不猜、不拿空串冒充）。
    ``logged_in`` 是「这次判定算不算已登录」：读到昵称，或登录探针明确落在业务域，
    都算已登录；判不出来又什么都没读到才发 ``logged_in=False``。
    """

    kind: Literal["account.detected"] = "account.detected"
    display_name: str | None = None
    school: str | None = None
    avatar_url: str | None = None
    logged_in: bool = True


class CatalogDetected(Event):
    """课型识别 + 目录采集完成（需求 B2/B3）。

    ``completed_count`` / ``pending_count`` 是 T27 的**可选加法字段**（默认 0，旧日志/旧
    发送端解析不受影响）：前者是目录里平台口径「已完成」的课时数，后者是本次计划要跑的
    课时数（受起点 / 最大课时数 / 学习或复习模式影响）。UI 用它们先把「课程进度环」和
    「待学课时」填成真实值，再随 lesson.done / lesson.failed 前进。
    """

    kind: Literal["catalog.detected"] = "catalog.detected"
    platform_id: str
    lesson_count: int = Field(ge=0)
    course_id: str | None = None
    course_title: str | None = None
    url: str | None = None
    #: 目录里平台口径「已完成」的课时数（0 = 没提供，UI 按旧口径从 0 起算）。
    completed_count: int = Field(default=0, ge=0)
    #: 本次计划要跑的课时数（0 = 没提供，UI 退回 lesson_count - completed_count）。
    pending_count: int = Field(default=0, ge=0)


class CourseSummary(BaseModel):
    """首页上的一门课（``course.list`` 的列表元素，T28）。

    和 :class:`core.diagnose.course_list.CourseCard` 的区别：那是**解析层**的完整卡片
    （带 ``index`` / ``href`` / ``progress_raw`` 等证据字段），这里是**事件层**的最小可
    序列化子集——只留界面要显示的东西，JSONL 落盘与跨进程重放都靠它。

    Attributes:
        name: 课程名（已压空白、去首尾书名号）。
        partition: 分区名（共享课 / 翻转课 / AI智课 / 兴趣课 / 智慧课程 / 未分区）。
        progress: 平台进度百分比 0~100；读不到是 ``None``（不用 0 冒充）。
        entry_url: 可直接打开的学习页 URL；卡片没带链接时是 ``None``。
        source_url: 这张卡是在哪个页面被采到的（学生端首页，已脱敏）。
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    partition: str
    progress: float | None = Field(default=None, ge=0.0, le=100.0)
    entry_url: str | None = None
    source_url: str | None = None


class CourseListEvent(Event):
    """首页课程列表采集结果（T28：课程页据此渲染真实卡片）。

    空列表是**有效结论**（「首页 5 个分区里没有你的课」），不是「没采到」；
    「没采到」由 ``source`` / 上层提示区分。
    """

    kind: Literal["course.list"] = "course.list"
    courses: list[CourseSummary] = Field(default_factory=list)
    #: 采集来源（页面 URL 或其脱敏形式）；判不出来是 ``None``。
    source: str | None = None


class LessonStart(Event):
    """开始处理某一课时。"""

    kind: Literal["lesson.start"] = "lesson.start"
    lesson_index: int = Field(ge=0)
    lesson_title: str
    course_id: str | None = None
    mode: RunMode | None = None


class LessonProgress(Event):
    """单课时进度心跳（T27）：播放层每 ``progress_interval_s`` 秒发一条，UI 实时更新。

    与 :class:`LessonDone` / :class:`LessonFailed` 的终态事件互补，不是重复：终态只发一次，
    心跳让界面在长课时里也能看到「本节进度 / 平台进度 / 播放位置」在动。

    各字段都可能读不到（读不到就是 ``None``，**不要拿 0 冒充**）：

    * ``platform_progress``：平台侧课时进度百分比 0~100；
    * ``current_time_s`` / ``duration_s``：播放器当前位置与总时长（秒）；
    * ``rate``：**读回**的播放倍速（不是下发的目标值）；
    * ``lag``：视频进度% − 平台进度%（正数 = 视频跑在平台前面）。
    """

    kind: Literal["lesson.progress"] = "lesson.progress"
    lesson_index: int = Field(ge=0)
    lesson_title: str
    platform_progress: float | None = None
    current_time_s: float | None = None
    duration_s: float | None = None
    rate: float | None = None
    lag: float | None = None


class LessonRetry(Event):
    """课时重试（需求 C5：有界上报重试，带剩余预算）。"""

    kind: Literal["lesson.retry"] = "lesson.retry"
    lesson_index: int = Field(ge=0)
    attempt: int = Field(ge=1)
    reason: str
    budget_left: int = Field(default=0, ge=0)
    lesson_title: str | None = None


class LessonDone(Event):
    """课时完成（需求 C8：多路校验通过后才发）。"""

    kind: Literal["lesson.done"] = "lesson.done"
    lesson_index: int = Field(ge=0)
    lesson_title: str | None = None
    platform_progress: float = Field(default=100.0, ge=0.0, le=100.0)
    duration_s: float = Field(default=0.0, ge=0.0)


class LessonFailed(Event):
    """课时失败（需求 B10：带可读原因，不阻塞后续课时）。"""

    kind: Literal["lesson.failed"] = "lesson.failed"
    lesson_index: int = Field(ge=0)
    reason: FailureReason
    lesson_title: str | None = None
    detail: str | None = None
    attempts: int = Field(default=1, ge=1)


class OverlayDetected(Event):
    """识别到课中干扰并已按规则处理（需求 D3/D4）。"""

    kind: Literal["overlay.detected"] = "overlay.detected"
    overlay_kind: OverlayKind
    action: str
    detail: str | None = None
    blocking: bool = False


class HumanRequired(Event):
    """需要人工介入（人机验证 / 登录过期），UI 弹提示 + 可选提示音（需求 D5）。"""

    kind: Literal["human.required"] = "human.required"
    reason: str
    hint: str | None = None
    timeout_s: float | None = Field(default=None, gt=0.0)


class CourseDone(Event):
    """单门课程结束（失败隔离：课时失败也要发这条，需求 E6）。"""

    kind: Literal["course.done"] = "course.done"
    course_id: str
    total: int = Field(ge=0)
    completed: int = Field(ge=0)
    failed: int = Field(default=0, ge=0)
    course_title: str | None = None
    duration_s: float = Field(default=0.0, ge=0.0)
    stopped_reason: StopReason = StopReason.COMPLETED


class RunFinished(Event):
    """整轮运行结束（运行历史 / 学习报告的数据源）。"""

    kind: Literal["run.finished"] = "run.finished"
    run_id: str
    mode: RunMode
    lessons_done: int = Field(default=0, ge=0)
    lessons_failed: int = Field(default=0, ge=0)
    courses_done: int = Field(default=0, ge=0)
    duration_s: float = Field(default=0.0, ge=0.0)
    stopped_reason: StopReason = StopReason.COMPLETED


EventUnion = Annotated[
    SessionStarted
    | AuthProbe
    | AccountDetected
    | CatalogDetected
    | CourseListEvent
    | LessonStart
    | LessonProgress
    | LessonRetry
    | LessonDone
    | LessonFailed
    | OverlayDetected
    | HumanRequired
    | CourseDone
    | RunFinished,
    Field(discriminator="kind"),
]

EVENT_ADAPTER: TypeAdapter[EventUnion] = TypeAdapter(EventUnion)

EVENT_KINDS: frozenset[str] = frozenset(kind.value for kind in EventKind)


def to_jsonl(event: EventUnion) -> str:
    """事件 → 一行 JSONL（与 :meth:`Event.to_jsonl` 等价，便于函数式调用）。"""
    return event.model_dump_json()


def parse_event(raw: str | bytes) -> EventUnion:
    """JSONL 一行 → 具体事件；字段非法或 kind 未知时抛 pydantic ValidationError。"""
    return EVENT_ADAPTER.validate_json(raw)


@runtime_checkable
class EventSink(Protocol):
    """回调式事件出口：内核只认这个协议，不认 Qt / 文件 / 网络。"""

    def emit(self, event: EventUnion) -> None:
        """投递一个事件；实现方负责不阻塞、不抛异常（建议内部吞掉并记日志）。"""
        ...


class CallbackSink:
    """把事件转给回调（Qt Signal / JSONL 写入 / 测试收集）。"""

    __slots__ = ("_callback", "_closed")

    def __init__(self, callback: Callable[[EventUnion], None]) -> None:
        self._callback = callback
        self._closed = False

    def emit(self, event: EventUnion) -> None:
        if not self._closed:
            self._callback(event)

    def close(self) -> None:
        """停止投递（窗口关闭 / 运行结束时调用）。"""
        self._closed = True


class MemorySink:
    """内存收集器：单测断言与「最近运行」缓存用。

    非线程安全：跨线程请由调用方包一层锁/队列（UI 侧计划由 Qt Signal 串行化）。
    """

    __slots__ = ("_events",)

    def __init__(self) -> None:
        self._events: list[EventUnion] = []

    def emit(self, event: EventUnion) -> None:
        self._events.append(event)

    @property
    def events(self) -> tuple[EventUnion, ...]:
        return tuple(self._events)

    def kinds(self) -> tuple[str, ...]:
        return tuple(event.kind for event in self._events)

    def clear(self) -> None:
        self._events.clear()

    def __len__(self) -> int:
        return len(self._events)

    def __iter__(self) -> Iterator[EventUnion]:
        return iter(self._events)
