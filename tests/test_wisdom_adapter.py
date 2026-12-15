"""wisdom 适配器（T10 · M1 目录采集）单测：纯函数 + 真实 fixture 离线回放。

分两层（需求「可测试：适配器单测覆盖 + DOM fixture 离线跑」）：

1. **纯函数层**（不碰浏览器）：时长 / 百分比 / 编号 / 进度规则 / 目录组装；
2. **真机 fixture 回放层**：用系统 Edge（``channel=msedge``，headless）``set_content`` 打开
   ``_诊断/probe-20261215-220657/course.html``，并把所有 http(s) 请求 ``abort`` 掉——
   所以这组用例**无网络也能跑**，也不 ``playwright install``。

fixture 实测基线（2026-12-15 真机，下面每条断言都对得上）：
14 章 / 8 节 / **52 课时** / 2 个 ``img.finish-icon`` / 1 个 ``current`` /
1 个 ``aria-valuenow=68``（挂在 1.2「从数据到知识」，**不是**当前课时 1.1.1）。
"""

from __future__ import annotations

from pathlib import Path

import pytest
import pytest_asyncio

from core.events import OverlayKind
from core.platform.adapters.wisdom import (
    CURRENT_CLASS_TOKEN,
    LEVEL_CHAPTER,
    LEVEL_LESSON,
    LEVEL_SECTION,
    WisdomActivateTimeoutError,
    WisdomAdapter,
    WisdomCatalogError,
    WisdomLessonNotFoundError,
    build_catalog,
    course_title_from_text,
    parse_course_id,
    parse_duration,
    parse_percent,
    parse_sort_no,
    resolve_platform_progress,
    split_class_tokens,
)
from core.platform.base import Lesson, ProgressSource

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE = REPO_ROOT / "_诊断" / "probe-20261215-220657" / "course.html"
COURSE_URL = (
    "https://studywisdomh5.zhihuishu.com/study/index"
    "?recruitAndCourseId=4e5a515941514859454a58585c4159465f"
)
COURSE_ID = "4e5a515941514859454a58585c4159465f"


# =============================================================================
# 1. 纯函数层（无浏览器）
# =============================================================================


def test_parse_duration_handles_hms_and_ms() -> None:
    """``00:10:17`` → 617s；``10:17`` 也接受；坏格式一律 None（不归 0）。"""
    assert parse_duration("00:10:17") == 617.0
    assert parse_duration("00:02:02") == 122.0
    assert parse_duration(" 00:19:48 ") == 1188.0
    assert parse_duration("10:17") == 617.0
    assert parse_duration("00:00:00") == 0.0
    assert parse_duration("1:75:00") is None  # 分钟越界
    assert parse_duration("00:00:75") is None  # 秒越界
    assert parse_duration("abc") is None
    assert parse_duration("") is None
    assert parse_duration(None) is None


def test_parse_sort_no_rejects_non_numeric() -> None:
    assert parse_sort_no("1.1.1") == "1.1.1"
    assert parse_sort_no("1.2") == "1.2"
    assert parse_sort_no("14.3") == "14.3"
    assert parse_sort_no("1.a") is None
    assert parse_sort_no("") is None
    assert parse_sort_no(None) is None


def test_parse_percent_never_defaults_to_zero() -> None:
    """上游把格式错误静默归 0（65% 误判根因），这里必须返回 None。"""
    assert parse_percent("68") == 68.0
    assert parse_percent("68%") == 68.0
    assert parse_percent("100.0%") == 100.0
    assert parse_percent("120") == 100.0  # 夹紧
    assert parse_percent("-5") == 0.0  # 夹紧
    assert parse_percent("nan") is None
    assert parse_percent("正在加载") is None
    assert parse_percent(None) is None


def test_split_class_tokens_matches_whole_tokens_only() -> None:
    """``current-next`` 不能被当成 ``current``（上游 active_class 的坑）。"""
    tokens = split_class_tokens("child-info current cur hasvideo")
    assert CURRENT_CLASS_TOKEN in tokens
    assert "child-info" in tokens
    assert CURRENT_CLASS_TOKEN not in split_class_tokens("child-info current-next hasvideo")
    assert split_class_tokens(None) == frozenset()


def test_resolve_platform_progress_rules() -> None:
    """规则顺序：aria-valuenow → finish-icon(100) → None。"""
    assert resolve_platform_progress("68", is_complete=False) == 68.0
    assert resolve_platform_progress(None, is_complete=True) == 100.0
    assert resolve_platform_progress(None, is_complete=False) is None
    assert resolve_platform_progress("坏值", is_complete=False) is None
    # 有真实进度时以 aria 为准（即便同时有 finish-icon）
    assert resolve_platform_progress("68", is_complete=True) == 68.0


def test_course_title_and_course_id() -> None:
    assert course_title_from_text("课程名称:人工智能通识基础（大模型篇）") == (
        "人工智能通识基础（大模型篇）"
    )
    assert course_title_from_text("  人工智能通识基础（大模型篇） ") == ("人工智能通识基础（大模型篇）")
    assert course_title_from_text("") is None
    assert parse_course_id(COURSE_URL) == COURSE_ID
    assert parse_course_id("https://x/index?courseId=42") == "42"
    assert parse_course_id("https://x/index") is None


SYNTHETIC_ROWS = {
    "course_title": "课程名称:测试课",
    "rows": [
        {"level": 1, "title": "第一章 测试", "lesson_id": "part1"},
        {"level": 2, "title": "1.1 节", "sort_no": "1.1", "lesson_id": "part2"},
        {
            "level": 3,
            "title": "1.1.1 已完成",
            "sort_no": "1.1.1",
            "duration_raw": "00:10:17",
            "complete": True,
            "lesson_id": "part3",
            "nested": True,
        },
        {
            "level": 3,
            "title": "1.1.2 半途",
            "sort_no": "1.1.2",
            "duration_raw": "00:02:02",
            "progress_raw": "68",
            "lesson_id": "part4",
            "nested": True,
        },
        {
            "level": 3,
            "title": None,
            "sort_no": "1.2",
            "duration_raw": "05:00",
            "lesson_id": "part5",
            "current": True,
            "nested": False,
        },
        {"level": 99, "title": "结构不认识的行"},
    ],
}


def test_build_catalog_from_rows_is_pure() -> None:
    """目录组装纯函数：层级/父节点/进度规则/占位标题都要对。"""
    detail = build_catalog(SYNTHETIC_ROWS, course_id="42")
    assert detail.course_title == "测试课"
    assert detail.course_id == "42"
    assert [node.level for node in detail.nodes] == [
        LEVEL_CHAPTER,
        LEVEL_SECTION,
        LEVEL_LESSON,
        LEVEL_LESSON,
        LEVEL_LESSON,
    ]
    assert len(detail.chapters) == 1 and len(detail.sections) == 1
    assert len(detail.lessons) == 3
    assert [lesson.index for lesson in detail.lessons] == [0, 1, 2]
    done, half, direct = detail.lessons
    assert (done.sort_no, done.duration_s, done.is_complete) == ("1.1.1", 617.0, True)
    assert done.platform_progress == 100.0
    assert half.platform_progress == 68.0 and half.is_complete is False
    assert direct.title == "课时 3"  # 空标题用占位，不留空串
    assert direct.platform_progress is None  # 没读到就是 None，不是 0
    # 父节点归属：嵌套课时挂节，章下直挂课时挂章
    assert detail.nodes[1].parent_index == 0
    assert detail.nodes[2].parent_index == 1
    assert detail.nodes[4].parent_index == 0
    assert detail.current_lesson is direct
    assert detail.completed_lessons == (done,)


def test_build_catalog_accepts_bare_row_list_and_empty() -> None:
    assert build_catalog([]).lessons == ()
    assert build_catalog(None).lessons == ()
    assert build_catalog("坏数据").lessons == ()
    bare = [{"level": 3, "title": "只有一行", "lesson_id": "part1"}]
    assert len(build_catalog(bare).lessons) == 1


def test_empty_catalog_raises_instead_of_returning_nothing() -> None:
    """结构不识别时不能静默返回空目录（base.CourseAdapter「不吞异常」约定）。"""

    class EmptyPage:
        url = COURSE_URL

        async def evaluate(self, expression: str, arg: object = None) -> object:
            return {"course_title": None, "rows": []}

    async def scenario() -> None:
        adapter = WisdomAdapter()
        with pytest.raises(WisdomCatalogError, match="hasvideo"):
            await adapter.catalog(EmptyPage())

    import asyncio

    asyncio.run(scenario())


# =============================================================================
# 2. 真机 fixture 回放层（系统 Edge headless + 离线 abort）
# =============================================================================


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def wisdom_page():
    """真实 Edge 打开本地 fixture 的页面；所有 http(s) 请求 abort（离线可跑）。"""
    if not FIXTURE.is_file():
        pytest.skip(f"缺少真机 fixture：{FIXTURE}")

    from playwright.async_api import async_playwright

    async with async_playwright() as playwright:
        try:
            browser = await playwright.chromium.launch(channel="msedge", headless=True)
        except Exception as exc:  # noqa: BLE001 - 没有 Edge 时跳过，不让整套变红
            pytest.skip(f"系统 Edge 不可用（channel=msedge）：{exc}")
        html = FIXTURE.read_text(encoding="utf-8", errors="replace")

        async def _offline(route) -> None:
            """文档请求回放本地 fixture（URL 保持真实课程页），其余请求一律 abort。"""
            if route.request.resource_type == "document":
                await route.fulfill(
                    status=200,
                    content_type="text/html; charset=utf-8",
                    body=html,
                )
            else:
                await route.abort()

        try:
            context = await browser.new_context()
            await context.route("**/*", _offline)
            page = await context.new_page()
            # 用真实课程 URL 打开（页面 URL 决定 course_id 解析），内容全部来自本地 fixture。
            await page.goto(COURSE_URL, wait_until="domcontentloaded", timeout=60_000)
            yield page
        finally:
            await browser.close()


async def _hide_static_popups(page) -> None:
    """fixture 是静态 DOM：真实页面里靠 Vue 点 × 关掉的整屏遮罩，这里直接隐藏。

    真机证据（2026-12-15 第二轮）：不关掉「学前必读 / 课程提醒」遮罩，真实鼠标点击会落在
    遮罩上（``elementFromPoint`` 返回 ``el-overlay-dialog``），点不到课时。
    """
    await page.evaluate(
        "() => document.querySelectorAll('.el-overlay, .el-overlay-dialog')"
        ".forEach((el) => { el.style.display = 'none'; })"
    )


@pytest.mark.integration
@pytest.mark.asyncio(loop_scope="module")
async def test_catalog_matches_real_fixture(wisdom_page) -> None:
    """52 课时 / 14 章 / 8 节 / 2 完成 / 1 当前，前 3 条逐字段核对。"""
    adapter = WisdomAdapter()
    catalog = await adapter.catalog(wisdom_page)
    detail = adapter.last_catalog
    assert detail is not None

    # 目录总体
    assert catalog.platform_id == "wisdom"
    assert len(catalog) == 52
    assert catalog.course_title == "人工智能通识基础（大模型篇）"
    assert catalog.course_id == COURSE_ID
    assert len(detail.nodes) == 74  # 14 章 + 8 节 + 52 课时
    assert (len(detail.chapters), len(detail.sections)) == (14, 8)
    assert detail.chapters[0].title == "第一章：导论与基础"
    assert detail.chapters[0].lesson_id == "part1001299058"
    assert (detail.sections[0].sort_no, detail.sections[0].title) == ("1.1", "AI浪潮")

    # 前 3 条课时（真机顺序）
    first, second, third = catalog.lessons[:3]
    assert (first.index, first.sort_no, first.title) == (0, "1.1.1", "判别式/生成式AI")
    assert first.duration_s == 617.0  # 00:10:17
    assert first.lesson_id == "part1001764449"
    assert first.level == LEVEL_LESSON
    assert first.is_complete is True
    assert first.platform_progress == 100.0
    assert (second.sort_no, second.title, second.duration_s) == ("1.1.2", "LLM与大模型", 122.0)
    assert second.lesson_id == "part1001764450"
    assert (third.sort_no, third.title, third.duration_s) == ("1.2", "从数据到知识", 1188.0)
    assert third.lesson_id == "part1002167790"
    assert third.is_complete is False
    assert third.platform_progress == 68.0

    # 完成 / 当前
    assert len(detail.completed_lessons) == 2
    assert [lesson.sort_no for lesson in detail.completed_lessons] == ["1.1.1", "1.1.2"]
    assert detail.current_node is not None
    assert detail.current_node.lesson_id == "part1001764449"
    assert detail.current_lesson is not None and detail.current_lesson.index == 0

    # 父节点归属：1.1.1 归节(索引1)，1.2 直挂章(索引0)
    assert detail.nodes[2].parent_index == 1
    assert detail.nodes[4].parent_index == 0

    # 52 个课时都带 id 与时长（断点续刷 / 时长上限的基线）
    assert all(lesson.lesson_id for lesson in catalog.lessons)
    assert all(lesson.duration_s is not None for lesson in catalog.lessons)
    assert all(lesson.level == LEVEL_LESSON for lesson in catalog.lessons)
    assert (catalog.lessons[-1].sort_no, catalog.lessons[-1].title) == (
        "14.3",
        "负责任AI使用的核心原则",
    )

    # B5 待学筛选：已完成 2 节 → 下一个待学是 1.2
    assert catalog.next_pending() is not None
    assert catalog.next_pending().sort_no == "1.2"


@pytest.mark.integration
@pytest.mark.asyncio(loop_scope="module")
async def test_progress_rules_from_real_fixture(wisdom_page) -> None:
    """有 aria-valuenow → 68；只有 finish-icon → 100；都没有 → None（不是 0）。"""
    adapter = WisdomAdapter()
    catalog = await adapter.catalog(wisdom_page)
    ring = catalog.lessons[2]  # 1.2：本页唯一带进度环的课时（aria-valuenow=68）
    half = ring
    done_only = catalog.lessons[1]  # 1.1.2：只有 finish-icon
    nothing = catalog.lessons[3]  # 1.3：既无环也无完成图标

    progress = await adapter.progress(wisdom_page, half)
    assert progress.lesson_percent == 68.0
    assert progress.source is ProgressSource.DOM
    assert progress.video_duration_s == 1188.0
    assert progress.ratio == pytest.approx(0.68)

    progress = await adapter.progress(wisdom_page, done_only)
    assert progress.lesson_percent == 100.0
    assert progress.is_complete is True

    progress = await adapter.progress(wisdom_page, nothing)
    assert progress.lesson_percent is None
    assert progress.source is ProgressSource.UNAVAILABLE
    assert progress.ratio is None  # 不能用 0 冒充

    # lesson=None 时读当前课时（1.1.1，有 finish-icon → 100）
    progress = await adapter.progress(wisdom_page)
    assert progress.lesson_percent == 100.0


@pytest.mark.integration
@pytest.mark.asyncio(loop_scope="module")
async def test_activate_and_is_active(wisdom_page) -> None:
    """点击走 DOM click；激活判定只认 ``current`` token（``cur`` 全量，不能用）。"""
    adapter = WisdomAdapter()
    catalog = await adapter.catalog(wisdom_page)
    await _hide_static_popups(wisdom_page)
    target = catalog.lessons[1]  # 1.1.2，初始不是当前课时
    assert target.lesson_id is not None
    assert await adapter.is_active(wisdom_page, target) is False
    assert await adapter.is_active(wisdom_page, catalog.lessons[0]) is True

    # 模拟平台 SPA 的激活行为：目标节点被点击后自己加上 current
    await wisdom_page.evaluate(
        "(lessonId) => { const el = document.getElementById(lessonId);"
        " el.addEventListener('click', () => el.classList.add('current')); }",
        target.lesson_id,
    )
    await adapter.activate(wisdom_page, target)
    assert await adapter.is_active(wisdom_page, target) is True


@pytest.mark.integration
@pytest.mark.asyncio(loop_scope="module")
async def test_activate_reports_missing_and_timeout(wisdom_page) -> None:
    """定位不到 → 明确异常；点了但没变 → 限时超时（都有上限，不无限等）。"""
    adapter = WisdomAdapter()
    catalog = await adapter.catalog(wisdom_page)
    await _hide_static_popups(wisdom_page)

    ghost = Lesson(index=999, title="不存在的课时", lesson_id="part999999999", sort_no="99.99")
    with pytest.raises(WisdomLessonNotFoundError, match="找不到课时"):
        await adapter.activate(wisdom_page, ghost)

    plain = catalog.lessons[3]  # 1.3：没挂点击监听，点完不会变 current
    with pytest.raises(WisdomActivateTimeoutError):
        await adapter.activate(wisdom_page, plain, timeout_ms=200)


@pytest.mark.integration
@pytest.mark.asyncio(loop_scope="module")
async def test_overlays_only_counts_visible_nodes(wisdom_page) -> None:
    """干扰层按可见性判定：隐藏的 ss2077 modal 不能误报成弹窗。"""
    adapter = WisdomAdapter()
    other = await wisdom_page.context.new_page()
    try:
        await other.set_content(
            "<html><body>"
            "<div class='ss2077-custom-modal'>"
            "<div class='ss2077-custom-dialog' style='display:none'>隐藏弹窗</div></div>"
            "<div class='topic-title'>课中弹题：请选择</div>"
            "</body></html>"
        )
        overlays = await adapter.overlays(other)
    finally:
        await other.close()

    kinds = {overlay.kind for overlay in overlays}
    assert OverlayKind.QUIZ in kinds
    assert OverlayKind.POPUP not in kinds  # display:none 的不报
    quiz = next(overlay for overlay in overlays if overlay.kind is OverlayKind.QUIZ)
    assert quiz.blocking is True
    assert quiz.handle == ".topic-title"


def test_matches_keeps_url_and_probe_hints() -> None:
    """URL 弱特征 + 探测标记要能命中；旧版播放域不能被 wisdom 抢走。"""
    adapter = WisdomAdapter()
    assert adapter.matches(COURSE_URL)
    assert adapter.matches("https://wisdom-mooc.zhihuishu.com/study/index?recruitAndCourseId=1")
    # studyvideoh5 是旧版播放域，归 legacy；wisdom 若靠 URL 命中会把 legacy 页面误判
    assert not adapter.matches("https://studyvideoh5.zhihuishu.com/stuStudy?x=1")
    assert not adapter.matches("https://example.com/course/1")