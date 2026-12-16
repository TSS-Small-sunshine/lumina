"""事件契约单测：kind 覆盖、JSONL 序列化/反序列化、字段校验、sink 投递。"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from core.events import (
    EVENT_ADAPTER,
    EVENT_KINDS,
    AccountDetected,
    AuthProbe,
    CallbackSink,
    CatalogDetected,
    CourseDone,
    CourseListEvent,
    CourseSummary,
    Event,
    EventKind,
    EventSink,
    FailureReason,
    HumanRequired,
    LessonDone,
    LessonFailed,
    LessonProgress,
    LessonRetry,
    LessonStart,
    MemorySink,
    OverlayDetected,
    OverlayKind,
    RunFinished,
    RunMode,
    SessionStarted,
    StopReason,
    parse_event,
    to_jsonl,
)

TS = datetime(2026, 12, 15, 7, 30, tzinfo=UTC)
RUN_ID = "run-20261215-01"


def make_events() -> list[Event]:
    """每个事件一条样例；新增事件必须补一条，否则 kind 覆盖测试会失败。"""
    return [
        SessionStarted(ts=TS, run_id=RUN_ID, session_id="s1", browser="msedge", headless=False),
        AuthProbe(
            ts=TS,
            run_id=RUN_ID,
            valid=True,
            url="https://www.zhihuishu.com/",
            account_masked="13****89",
        ),
        AccountDetected(
            ts=TS,
            run_id=RUN_ID,
            display_name="陈泽源",
            school="福建农业职业技术学院",
            avatar_url="https://image.zhihuishu.com/zhs/zd/avatar/202611/x_s2.png",
            logged_in=True,
        ),
        CatalogDetected(
            ts=TS,
            run_id=RUN_ID,
            platform_id="legacy",
            lesson_count=42,
            course_title="高等数学",
            completed_count=8,
            pending_count=34,
        ),
        CourseListEvent(
            ts=TS,
            run_id=RUN_ID,
            courses=[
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
                    progress=100.0,
                    entry_url="https://studywisdomh5.zhihuishu.com/study/index?x=1",
                    source_url="https://onlineweb.zhihuishu.com/onlinestuh5",
                ),
            ],
            source="https://onlineweb.zhihuishu.com/onlinestuh5",
        ),
        LessonStart(
            ts=TS, run_id=RUN_ID, lesson_index=3, lesson_title="1.3 极限", mode=RunMode.LEARN
        ),
        LessonProgress(
            ts=TS,
            run_id=RUN_ID,
            lesson_index=3,
            lesson_title="1.3 极限",
            platform_progress=45.0,
            current_time_s=123.4,
            duration_s=380.0,
            rate=1.8,
            lag=18.3,
        ),
        LessonRetry(
            ts=TS, run_id=RUN_ID, lesson_index=3, attempt=2, reason="回退 5%", budget_left=1
        ),
        LessonDone(ts=TS, run_id=RUN_ID, lesson_index=3, lesson_title="1.3 极限", duration_s=612.5),
        LessonFailed(
            ts=TS, run_id=RUN_ID, lesson_index=4, reason=FailureReason.STALLED, detail="90s 无进展"
        ),
        OverlayDetected(
            ts=TS, run_id=RUN_ID, overlay_kind=OverlayKind.QUIZ, action="rule_answer", blocking=True
        ),
        HumanRequired(ts=TS, run_id=RUN_ID, reason="captcha", hint="请完成滑块", timeout_s=120.0),
        CourseDone(ts=TS, run_id=RUN_ID, course_id="c1", total=42, completed=40, failed=1),
        RunFinished(
            ts=TS,
            run_id=RUN_ID,
            mode=RunMode.LEARN,
            lessons_done=40,
            lessons_failed=1,
            duration_s=7200.0,
        ),
    ]


def test_every_event_kind_is_covered() -> None:
    """EventKind 的 14 个值都要有具体事件类，且事件里的 kind 与枚举字面量一致。"""
    events = make_events()
    assert {event.kind for event in events} == EVENT_KINDS
    assert len(events) == len(EVENT_KINDS) == 14


@pytest.mark.parametrize("event", make_events())
def test_to_jsonl_is_single_line_json(event: Event) -> None:
    """to_jsonl 输出一行合法 JSON（不含换行），模块函数与实例方法等价。"""
    line = event.to_jsonl()
    assert "\n" not in line
    assert to_jsonl(event) == line
    payload = json.loads(line)
    assert payload["kind"] == event.kind
    assert "ts" in payload


def test_account_detected_roundtrip_and_optional_fields() -> None:
    """account.detected：字段都能缺省；旧 JSONL（没有 logged_in）也能解析。"""
    event = AccountDetected(display_name="陈泽源", school="福建农业职业技术学院")
    payload = json.loads(event.to_jsonl())
    assert payload["kind"] == EventKind.ACCOUNT_DETECTED.value == "account.detected"
    assert payload["display_name"] == "陈泽源"
    assert payload["avatar_url"] is None
    assert payload["logged_in"] is True  # 默认值：发了账号事件就当已登录
    assert parse_event(event.to_jsonl()) == event

    # 什么都没读到也允许发（界面据此显示「未登录 / 未检测」）
    empty = AccountDetected(logged_in=False)
    assert empty.display_name is None and empty.school is None
    assert parse_event(empty.to_jsonl()) == empty

    # 旧日志兼容：一行只有 kind
    legacy = parse_event('{"kind": "account.detected"}')
    assert isinstance(legacy, AccountDetected)
    assert (legacy.display_name, legacy.school, legacy.avatar_url, legacy.logged_in) == (
        None,
        None,
        None,
        True,
    )


def test_course_list_event_roundtrip_and_backward_compatible() -> None:
    """course.list：CourseSummary 子模型的 None 字段原样往返；旧 JSONL 也能解析。"""
    summary = CourseSummary(
        name="舌尖上的云南",
        partition="共享课",
        progress=100.0,
        entry_url=None,
        source_url="https://onlineweb.zhihuishu.com/onlinestuh5",
    )
    event = CourseListEvent(courses=[summary], source="https://onlineweb.zhihuishu.com/onlinestuh5")
    payload = json.loads(event.to_jsonl())
    assert payload["kind"] == EventKind.COURSE_LIST.value == "course.list"
    assert payload["courses"][0]["name"] == "舌尖上的云南"
    assert payload["courses"][0]["entry_url"] is None
    parsed = parse_event(event.to_jsonl())
    assert parsed == event
    assert isinstance(parsed, CourseListEvent)
    assert parsed.courses[0] == summary

    # 空列表是有效结论（首页上没有课），不是「没采到」
    empty = CourseListEvent()
    assert empty.courses == []
    assert parse_event(empty.to_jsonl()).courses == []

    # 旧日志兼容：只有 kind 和一门课的最少字段
    legacy = parse_event(
        '{"kind": "course.list", "courses": [{"name": "某课", "partition": "未分区"}]}'
    )
    assert isinstance(legacy, CourseListEvent)
    assert legacy.courses[0].progress is None
    assert legacy.courses[0].entry_url is None
    assert legacy.source is None


@pytest.mark.parametrize(
    ("factory",),
    [
        (lambda: CourseSummary(name="某课", partition="共享课", progress=120.0),),
        (lambda: CourseSummary(name="某课", partition="共享课", progress=-1.0),),
        (lambda: CourseSummary(name="某课"),),  # partition 必填
    ],
)
def test_course_summary_constraints(factory) -> None:
    """CourseSummary 的进度必须在 0~100；分区名必填（事件契约不放水）。"""
    with pytest.raises(ValidationError):
        factory()


@pytest.mark.parametrize("event", make_events())
def test_roundtrip_through_parse_event(event: Event) -> None:
    """JSONL 一行再解析回来，类型与字段值完全一致（UI/重放靠这条）。"""
    parsed = parse_event(event.to_jsonl())
    assert type(parsed) is type(event)
    assert parsed == event


def test_event_adapter_accepts_bytes_and_str() -> None:
    event = SessionStarted(session_id="s1", browser="msedge")
    raw = event.to_jsonl()
    assert EVENT_ADAPTER.validate_json(raw) == event
    assert EVENT_ADAPTER.validate_json(raw.encode("utf-8")) == event


def test_ts_defaults_to_utc_now() -> None:
    before = datetime.now(UTC)
    event = SessionStarted(session_id="s1", browser="msedge")
    after = datetime.now(UTC)
    assert event.ts.utcoffset() == timedelta(0)
    assert before <= event.ts <= after


def test_ts_override_is_preserved_in_jsonl() -> None:
    event = AuthProbe(valid=False, ts=TS)
    assert json.loads(event.to_jsonl())["ts"].startswith("2026-12-15T07:30:00")
    assert parse_event(event.to_jsonl()).ts == TS


def test_run_id_is_optional_but_required_on_run_finished() -> None:
    """除 run.finished 外 run_id 可缺省；run.finished 必须带 run_id（运行历史按它索引）。"""
    assert SessionStarted(session_id="s1", browser="msedge").run_id is None
    with pytest.raises(ValidationError):
        RunFinished(mode=RunMode.LEARN)
    with pytest.raises(ValidationError):
        RunFinished(run_id=None, mode=RunMode.LEARN)


def test_unknown_kind_is_rejected() -> None:
    with pytest.raises(ValidationError):
        parse_event('{"kind": "lesson.pause"}')


def test_extra_field_is_forbidden() -> None:
    with pytest.raises(ValidationError):
        SessionStarted(session_id="s1", browser="msedge", unknown_field=1)


def test_missing_required_field_is_rejected() -> None:
    with pytest.raises(ValidationError):
        AuthProbe()


def test_frozen_event_cannot_be_mutated() -> None:
    event = SessionStarted(session_id="s1", browser="msedge")
    with pytest.raises(ValidationError):
        event.kind = "session.started.other"


@pytest.mark.parametrize(
    ("factory",),
    [
        (lambda: LessonStart(lesson_index=-1, lesson_title="x"),),
        (lambda: LessonDone(lesson_index=0, platform_progress=101.0),),
        (lambda: LessonRetry(lesson_index=0, attempt=0, reason="r"),),
        (lambda: HumanRequired(reason="captcha", timeout_s=0.0),),
        (lambda: CatalogDetected(platform_id="legacy", lesson_count=-1),),
        (lambda: LessonFailed(lesson_index=0, reason="not-a-reason"),),
    ],
)
def test_constraints_are_enforced(factory) -> None:
    """数值范围、枚举取值、必填字段都在模型层拦掉（B10：原因必须是已知分类）。"""
    with pytest.raises(ValidationError):
        factory()


def test_stop_reason_and_failure_reason_serialize_as_strings() -> None:
    event = LessonFailed(lesson_index=1, reason=FailureReason.STALLED)
    payload = json.loads(event.to_jsonl())
    assert payload["reason"] == FailureReason.STALLED.value
    done = CourseDone(course_id="c1", total=2, completed=2, stopped_reason=StopReason.COMPLETED)
    assert json.loads(done.to_jsonl())["stopped_reason"] == "completed"


def test_callback_sink_forwards_and_can_close() -> None:
    received: list[Event] = []
    sink = CallbackSink(received.append)
    assert isinstance(sink, EventSink)
    first = SessionStarted(session_id="s1", browser="msedge")
    sink.emit(first)
    sink.close()
    sink.emit(AuthProbe(valid=True))
    assert received == [first]


def test_memory_sink_collects_events(event_sink: MemorySink) -> None:
    assert isinstance(event_sink, EventSink)
    events = make_events()
    for event in events:
        event_sink.emit(event)
    assert len(event_sink) == len(events)
    assert event_sink.events == tuple(events)
    assert event_sink.kinds()[0] == EventKind.SESSION_STARTED.value
    event_sink.clear()
    assert len(event_sink) == 0


def test_kind_constants_match_class_literals() -> None:
    """防止有人在类里改 kind 字面量却没改 EventKind（一处事件两处消费）。"""
    mapping = {
        EventKind.SESSION_STARTED: SessionStarted,
        EventKind.AUTH_PROBE: AuthProbe,
        EventKind.ACCOUNT_DETECTED: AccountDetected,
        EventKind.CATALOG_DETECTED: CatalogDetected,
        EventKind.COURSE_LIST: CourseListEvent,
        EventKind.LESSON_START: LessonStart,
        EventKind.LESSON_PROGRESS: LessonProgress,
        EventKind.LESSON_RETRY: LessonRetry,
        EventKind.LESSON_DONE: LessonDone,
        EventKind.LESSON_FAILED: LessonFailed,
        EventKind.OVERLAY_DETECTED: OverlayDetected,
        EventKind.HUMAN_REQUIRED: HumanRequired,
        EventKind.COURSE_DONE: CourseDone,
        EventKind.RUN_FINISHED: RunFinished,
    }
    for kind, event_cls in mapping.items():
        assert event_cls.model_fields["kind"].default == kind.value


def test_lesson_progress_roundtrip_with_unknown_readings() -> None:
    """lesson.progress 的读数都可能读不到：None 原样序列化/反序列化，不拿 0 冒充。"""
    event = LessonProgress(lesson_index=11, lesson_title="第 11 节 AIGC核心概念")
    assert event.platform_progress is None
    parsed = parse_event(event.to_jsonl())
    assert isinstance(parsed, LessonProgress)
    assert parsed == event
    payload = json.loads(event.to_jsonl())
    assert payload["kind"] == EventKind.LESSON_PROGRESS.value
    assert payload["platform_progress"] is None


def test_catalog_counts_are_optional_and_backward_compatible() -> None:
    """旧日志没有 completed_count / pending_count：仍能解析，两个字段默认 0。"""
    legacy = (
        '{"kind": "catalog.detected", "platform_id": "wisdom",'
        ' "lesson_count": 52, "course_title": "人工智能通识基础"}'
    )
    parsed = parse_event(legacy)
    assert isinstance(parsed, CatalogDetected)
    assert parsed.completed_count == 0
    assert parsed.pending_count == 0

    fresh = CatalogDetected(
        platform_id="wisdom",
        lesson_count=52,
        course_title="人工智能通识基础",
        completed_count=8,
        pending_count=44,
    )
    again = parse_event(fresh.to_jsonl())
    assert again == fresh
    assert again.completed_count == 8
    assert again.pending_count == 44


@pytest.mark.parametrize(
    ("factory",),
    [
        (lambda: LessonProgress(lesson_index=-1, lesson_title="x"),),
        (lambda: CatalogDetected(platform_id="w", lesson_count=1, completed_count=-1),),
        (lambda: CatalogDetected(platform_id="w", lesson_count=1, pending_count=-2),),
    ],
)
def test_new_progress_fields_enforce_non_negative(factory) -> None:
    """新增字段同样在模型层拦住负数（事件契约不因为「可选」就放水）。"""
    with pytest.raises(ValidationError):
        factory()
