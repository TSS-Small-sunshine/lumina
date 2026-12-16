"""wisdom 课时激活（T13 修复）单测：假页面覆盖 already-active / 点击迁移 / 遮挡 / 超时 / 退避。

真机结论（2026-12-15 第二轮，见 _诊断/recon-activate9 与 tools/diagnose_activate.py）：

* element.click()（DOM 合成点击，isTrusted=false）会触发平台反爬：current 不动、页面被跳到门户；
* 真实鼠标事件（playwright locator.click / mouse.click）点击后 current 0.3s 内移到目标；
* 学前必读/课程提醒的整屏遮罩会挡住真实鼠标点击，要先关掉。

这些用例**不启动浏览器**：用 FakePage 模拟「目录 + current 标记 + 鼠标事件 + 遮罩」，
断言适配器走的是真实鼠标路径、按身份判 is_active、按退避顺序重试、并给出明确 blocked。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import pytest

from core.platform.adapters import wisdom as wisdom_module
from core.platform.adapters.wisdom import (
    CATALOG_EXPAND_JS,
    CATALOG_JS,
    CATALOG_ROOT,
    CURRENT_IDS_JS,
    HIT_TEST_JS,
    POPUP_CLOSE_SELECTOR,
    TITLE_SELECTOR,
    ActivateOutcome,
    WisdomActivateBlockedError,
    WisdomActivateTimeoutError,
    WisdomAdapter,
    WisdomLessonNotFoundError,
)
from core.platform.base import Lesson

COURSE_URL = "https://studywisdomh5.zhihuishu.com/study/index?recruitAndCourseId=abc"
TARGET_BOX = (100.0, 100.0, 200.0, 30.0)
TITLE_BOX = (110.0, 105.0, 60.0, 20.0)
SORT_BOX = (172.0, 105.0, 20.0, 20.0)
CLOSE_BOX = (900.0, 40.0, 24.0, 24.0)


@dataclass
class FakeLesson:
    """目录里的一个课时节点（只保留激活链路用到的字段）。"""

    lesson_id: str
    sort_no: str
    title: str
    box: tuple[float, float, float, float] = TARGET_BOX
    current: bool = False


def _contains(box: tuple[float, float, float, float], x: float, y: float) -> bool:
    left, top, width, height = box
    return left <= x <= left + width and top <= y <= top + height


@dataclass
class FakePopup:
    """整屏提醒弹窗：打开时遮住整页，关闭按钮在 CLOSE_BOX。"""

    closed: bool = False


@dataclass
class _Mouse:
    page: FakePage

    async def click(self, x: float, y: float) -> None:
        self.page.click_at(x, y, double=False)

    async def dblclick(self, x: float, y: float) -> None:
        self.page.click_at(x, y, double=True)


class FakeLocator:
    """够用的 Playwright Locator 投影（count/nth/first/click/bounding_box/...）。"""

    def __init__(self, page: FakePage, selector: str, *, node: FakeLesson | None = None,
                 kind: str = "node", index: int = 0) -> None:
        self.page = page
        self.selector = selector
        self.node = node
        self.kind = kind
        self.index = index

    # ---- 结构 ----------------------------------------------------------
    def locator(self, selector: str) -> FakeLocator:
        node = self.node
        assert node is not None, "只有课时节点才能继续下钻"
        if selector == TITLE_SELECTOR:
            return FakeLocator(self.page, selector, node=node, kind="title")
        if selector == ".child-sort":
            return FakeLocator(self.page, selector, node=node, kind="sort")
        return FakeLocator(self.page, selector, node=node, kind="node")

    @property
    def first(self) -> FakeLocator:
        return self

    def nth(self, index: int) -> FakeLocator:
        return FakeLocator(self.page, self.selector, node=self.node, kind=self.kind, index=index)

    async def count(self) -> int:
        return len(self._matches())

    def _matches(self) -> list[object]:
        page = self.page
        selector = self.selector
        if self.node is not None:
            return [self.node]
        if selector == CATALOG_ROOT:
            return [page.catalog_root] if page.catalog_root is not None else []
        if selector.startswith("[data-lumina-catalog-toggle"):
            return [page] * page.expand_toggles
        if page.hidden_until_catalog:
            # T23：重载/重绘后目录还没落定 —— 节点「暂时不在 DOM 上」
            return []
        if selector.startswith("#"):
            lesson = page.lessons.get(selector[1:])
            return [lesson] if lesson is not None else []
        if selector.startswith(wisdom_module.LESSON_SELECTOR + ":has("):
            # T23 第二级回退：按 sort_no 定位（.child-info.hasvideo:has(> .child-sort > span:text-is('4.1'))）
            matched = re.search(r"text-is\('([^']+)'\)", selector)
            if matched is None:
                return []
            return [
                lesson
                for lesson in page.lessons.values()
                if lesson.sort_no == matched.group(1)
            ]
        if selector == POPUP_CLOSE_SELECTOR:
            return [popup for popup in page.popups if not popup.closed]
        if selector == ".topic-title":
            return [page.quiz] if page.quiz else []
        if selector == ".ss2077-custom-modal .ss2077-custom-dialog":
            return [popup for popup in page.popups if not popup.closed]
        if selector in (
            ".yidun_popup .yidun_modal",
            "[id^='tcaptcha_transform']",
        ):
            return [page.captcha] if page.captcha else []
        if selector == wisdom_module.LESSON_SELECTOR:
            return list(page.lessons.values())
        return []

    # ---- 几何 / 可见性 -------------------------------------------------
    async def is_visible(self) -> bool:
        if self.selector == POPUP_CLOSE_SELECTOR:
            open_popups = [popup for popup in self.page.popups if not popup.closed]
            return self.index < len(open_popups)
        if self.node is not None:
            return True
        matches = self._matches()
        return self.index < len(matches)

    async def bounding_box(self) -> dict[str, float] | None:
        if self.selector == POPUP_CLOSE_SELECTOR:
            return {"x": CLOSE_BOX[0], "y": CLOSE_BOX[1], "width": CLOSE_BOX[2], "height": CLOSE_BOX[3]}
        if self.node is not None:
            box = TITLE_BOX if self.kind == "title" else SORT_BOX if self.kind == "sort" else self.node.box
            return {"x": box[0], "y": box[1], "width": box[2], "height": box[3]}
        if not self._matches():
            return None
        return {"x": 0.0, "y": 0.0, "width": 10.0, "height": 10.0}

    async def scroll_into_view_if_needed(self, timeout: float | None = None) -> None:
        self.page.scrolled.append(self.selector)

    # ---- 动作 ----------------------------------------------------------
    async def click(self, timeout: float | None = None) -> None:
        box = await self.bounding_box()
        if box is None:
            raise RuntimeError("element is not visible")
        x = box["x"] + box["width"] / 2
        y = box["y"] + box["height"] / 2
        if self.selector == POPUP_CLOSE_SELECTOR:
            self.page.click_at(x, y, double=False)
            return
        self.page.click_at(x, y, double=False, kind=self.kind if self.node is not None else "node")

    async def dblclick(self, timeout: float | None = None) -> None:
        box = await self.bounding_box()
        if box is None:
            raise RuntimeError("element is not visible")
        await self.page.click_at(
            box["x"] + box["width"] / 2,
            box["y"] + box["height"] / 2,
            double=True,
            kind=self.kind,
        )

    async def evaluate(self, expression: str, arg: object = None) -> None:
        # 旧实现 element.click()：记下来（生产路径绝不能走这里）
        self.page.dom_clicks.append(self.node.lesson_id if self.node is not None else self.selector)
        if self.node is not None and not self.page.activate_on_click:
            return
        if self.node is not None:
            self.page.set_current(self.node.lesson_id)

    async def get_attribute(self, name: str) -> str | None:
        if self.node is None:
            return None
        if name == "id":
            return self.node.lesson_id
        if name == "class":
            tokens = "child-info cur hasvideo"
            return f"{tokens} current" if self.node.current else tokens
        return None


class FakePage:
    """假页面：目录 + current 状态 + 鼠标事件语义 + 遮挡/弹窗。"""

    def __init__(
        self,
        lessons: list[FakeLesson],
        *,
        current: tuple[str, ...] = (),
        url: str = COURSE_URL,
        hidden_until_catalog: bool = False,
        expand_toggles: int = 0,
        catalog_error: Exception | None = None,
        catalog_rows: list[dict[str, object]] | None = None,
    ) -> None:
        self.url = url
        self.viewport_size = {"width": 1440, "height": 900}
        self.lessons = {lesson.lesson_id: lesson for lesson in lessons}
        #: T23：True = 目录节点「暂时不在 DOM 上」（模拟 reload / 重绘后还没落定）；
        #: 重新采一次目录（CATALOG_JS）后置 False，节点重新可定位。
        self.hidden_until_catalog = hidden_until_catalog
        #: 折叠目录里的折叠头数量（CATALOG_EXPAND_JS 返回 {toggles}）。
        self.expand_toggles = expand_toggles
        self.catalog_error = catalog_error
        self.catalog_rows = catalog_rows
        self.catalog_root: object | None = object()
        self.current = set(current)
        self.mouse = _Mouse(self)
        self.clicks: list[tuple[str, str, bool]] = []
        self.dom_clicks: list[str] = []
        self.scrolled: list[str] = []
        self.popups: list[FakePopup] = []
        self.quiz = False
        self.captcha = False
        self.activate_on_click = True
        self.block_all = False
        self.click_error: Exception | None = None
        self._sync_current()

    # ---- 状态 ----------------------------------------------------------
    def set_current(self, lesson_id: str) -> None:
        self.current = {lesson_id}
        self._sync_current()

    def _sync_current(self) -> None:
        for lesson in self.lessons.values():
            lesson.current = lesson.lesson_id in self.current

    def click_at(
        self,
        x: float,
        y: float,
        *,
        double: bool = False,
        kind: str = "node",
    ) -> None:
        if self.click_error is not None:
            raise self.click_error
        # 关闭弹窗按钮
        if _contains(CLOSE_BOX, x, y):
            for popup in self.popups:
                popup.closed = True
            self._refresh_popup_block()
            return
        # 弹窗遮罩挡住真实点击
        if self._masked(x, y):
            self.clicks.append(("", "blocked", double))
            return
        for lesson in self.lessons.values():
            if not _contains(lesson.box, x, y):
                continue
            if _contains(TITLE_BOX, x, y):
                kind = "title"
            elif _contains(SORT_BOX, x, y):
                kind = "sort"
            self.clicks.append((lesson.lesson_id, "node" if kind == "node" else kind, double))
            if self.activate_on_click:
                self.set_current(lesson.lesson_id)
            return
        self.clicks.append(("", "miss", double))

    def _refresh_popup_block(self) -> None:
        self.popups = [popup for popup in self.popups if not popup.closed]

    def _masked(self, x: float, y: float) -> bool:
        if self.block_all:
            return True
        return bool(self.popups) and not self.popups[0].closed

    # ---- Playwright Page 投影 ------------------------------------------
    def locator(self, selector: str) -> FakeLocator:
        if selector == CATALOG_ROOT:
            return FakeLocator(self, selector)
        if self.hidden_until_catalog and not selector.startswith(
            "[data-lumina-catalog-toggle"
        ):
            # T23：目录还没落定 → 课时节点「暂时不在 DOM 上」（连 #id / sort_no 都查不到）
            return FakeLocator(self, selector)
        if selector.startswith("#"):
            lesson = self.lessons.get(selector[1:])
            if lesson is not None:
                return FakeLocator(self, selector, node=lesson)
        if selector.startswith(wisdom_module.LESSON_SELECTOR + ":has("):
            matched = re.search(r"text-is\('([^']+)'\)", selector)
            if matched is not None:
                for lesson in self.lessons.values():
                    if lesson.sort_no == matched.group(1):
                        return FakeLocator(self, selector, node=lesson)
        return FakeLocator(self, selector)

    async def evaluate(self, expression: str, arg: object = None) -> object:
        if expression == CURRENT_IDS_JS:
            return [
                {"id": lesson_id, "sort_no": self.lessons[lesson_id].sort_no}
                for lesson_id in sorted(self.current)
            ]
        if expression == HIT_TEST_JS:
            assert isinstance(arg, list) and len(arg) == 3
            x, y, lesson_id = arg
            if self._masked(float(x), float(y)):
                return {
                    "self": False,
                    "tag": "DIV",
                    "cls": "el-overlay-dialog",
                    "node_id": None,
                }
            return {"self": True, "tag": "SPAN", "cls": "child-name", "node_id": lesson_id}
        if expression == CATALOG_EXPAND_JS:
            return {"toggles": self.expand_toggles}
        if expression == CATALOG_JS:
            if self.catalog_error is not None:
                raise self.catalog_error
            # 重新采目录 = 「页面落定」：节点重新出现在 DOM 里（T23 回退链第三级）
            self.hidden_until_catalog = False
            if self.catalog_rows is not None:
                return {"course_title": None, "rows": self.catalog_rows}
            return {"course_title": None, "rows": self._catalog_rows()}
        raise AssertionError(f"FakePage 不认识这个 evaluate：{expression[:40]}")

    def _catalog_rows(self) -> list[dict[str, object]]:
        """假目录行（与 CATALOG_JS 同 schema；只造课时层，够 build_catalog 用）。"""
        return [
            {
                "level": 3,
                "nested": True,
                "title": lesson.title,
                "sort_no": lesson.sort_no,
                "duration_raw": "00:10:00",
                "progress_raw": None,
                "complete": False,
                "current": lesson.current,
                "lesson_id": lesson.lesson_id,
                "has_video": True,
            }
            for lesson in self.lessons.values()
        ]

    # ---- 断言辅助 ------------------------------------------------------
    @property
    def mouse_clicks(self) -> list[tuple[str, str, bool]]:
        return [item for item in self.clicks if item[1] != "blocked"]


def _target_lesson(**overrides: object) -> Lesson:
    fields = {
        "index": 2,
        "title": "从数据到知识",
        "level": 3,
        "lesson_id": "part1002167790",
        "sort_no": "1.2",
        "duration_s": 1188.0,
    }
    fields.update(overrides)
    return Lesson(**fields)  # type: ignore[arg-type]


def _other_lesson() -> Lesson:
    return Lesson(
        index=0,
        title="判别式/生成式AI",
        level=3,
        lesson_id="part1001764449",
        sort_no="1.1.1",
        duration_s=617.0,
    )


def _make_page(current: str = "part1001764449") -> tuple[FakePage, Lesson]:
    target = _target_lesson()
    page = FakePage(
        [
            FakeLesson("part1001764449", "1.1.1", "判别式/生成式AI", box=(100.0, 50.0, 200.0, 30.0)),
            FakeLesson("part1002167790", "1.2", "从数据到知识", box=TARGET_BOX),
        ],
        current=(current,),
    )
    return page, target


@pytest.fixture(autouse=True)
def _fast_polling(monkeypatch: pytest.MonkeyPatch) -> None:
    """把观察/轮询压到毫秒级，保证单测秒级跑完（超时预算仍由 timeout_ms 控制）。"""
    monkeypatch.setattr(wisdom_module, "STRATEGY_OBSERVE_MS", 60)
    monkeypatch.setattr(wisdom_module, "ACTIVATE_POLL_MS", 10)
    monkeypatch.setattr(wisdom_module, "CLICK_TIMEOUT_MS", 500)
    # T23：重采目录后的等待也压到毫秒级（生产 2s / 100ms 是有上限的真值）
    monkeypatch.setattr(wisdom_module, "LOCATE_REFRESH_WAIT_MS", 120)
    monkeypatch.setattr(wisdom_module, "LOCATE_REFRESH_POLL_MS", 10)


def test_is_active_uses_target_identity_not_any_current() -> None:
    """别的课时是 current 时必须返回 False（不能只看「某处有 current」）。"""
    page, target = _make_page(current="part1001764449")
    adapter = WisdomAdapter()

    assert _run(adapter.is_active(page, target)) is False
    assert _run(adapter.is_active(page, _other_lesson())) is True

    # 目标按 sort_no 也能认出来（平台给的 id 变了/没读到 id 时）
    by_sort = _target_lesson(lesson_id=None)
    page.set_current("part1002167790")
    assert _run(adapter.is_active(page, by_sort)) is True
    assert _run(adapter.is_active(page, target)) is True


def test_activate_reports_already_active_without_clicking() -> None:
    """进函数时目标就是 current → 返回 ALREADY_ACTIVE，一次点击都不发（假阳性修复）。"""
    page, target = _make_page(current="part1002167790")
    adapter = WisdomAdapter()

    outcome = _run(adapter.activate(page, target))

    assert outcome is ActivateOutcome.ALREADY_ACTIVE
    assert page.clicks == []
    assert page.dom_clicks == []


def test_activate_uses_real_mouse_click_and_moves_current() -> None:
    """真实鼠标点节点中心后 current 移到目标 → ACTIVATED，且绝不用 element.click()。"""
    page, target = _make_page(current="part1001764449")
    adapter = WisdomAdapter()

    outcome = _run(adapter.activate(page, target))

    assert outcome is ActivateOutcome.ACTIVATED
    assert page.current == {"part1002167790"}
    assert page.mouse_clicks == [("part1002167790", "node", False)]
    assert page.dom_clicks == []  # 生产路径不允许 DOM 合成点击


def test_activate_dismisses_blocking_popup_before_clicking() -> None:
    """整屏提醒弹窗挡住点击点时，先点 × 关掉再点课时。"""
    page, target = _make_page(current="part1001764449")
    page.popups = [FakePopup()]
    adapter = WisdomAdapter()

    outcome = _run(adapter.activate(page, target))

    assert outcome is ActivateOutcome.ACTIVATED
    assert page.popups == []  # 弹窗被关掉
    assert page.mouse_clicks == [("part1002167790", "node", False)]


def test_activate_reports_blocked_instead_of_waiting_when_covered() -> None:
    """点击点被盖住且关不掉 → 立刻抛 WisdomActivateBlockedError（不干等满预算）。"""
    page, target = _make_page(current="part1001764449")
    page.block_all = True
    adapter = WisdomAdapter()

    with pytest.raises(WisdomActivateBlockedError, match="遮挡"):
        _run(adapter.activate(page, target, timeout_ms=5000))

    assert page.mouse_clicks == []  # 明知被挡就不要乱点


def test_activate_backs_off_through_strategies_then_times_out() -> None:
    """点不动时按「节点 → 标题 → 双击 → 编号」顺序退避，预算耗尽抛超时。"""
    page, target = _make_page(current="part1001764449")
    page.activate_on_click = False
    adapter = WisdomAdapter()

    with pytest.raises(WisdomActivateTimeoutError, match="没有把 current"):
        _run(adapter.activate(page, target, timeout_ms=600))

    kinds = [kind for _, kind, _ in page.mouse_clicks]
    assert kinds == ["node", "title", "node", "sort"]
    assert page.mouse_clicks[2][2] is True  # 第 3 个策略是双击
    assert page.dom_clicks == []


def test_activate_reports_blocking_quiz_immediately() -> None:
    """页面上有课中弹题（.topic-title 可见）→ 直接 blocked，不点也不等。"""
    page, target = _make_page(current="part1001764449")
    page.quiz = True
    adapter = WisdomAdapter()

    with pytest.raises(WisdomActivateBlockedError, match="quiz"):
        _run(adapter.activate(page, target, timeout_ms=5000))

    assert page.clicks == []


def test_activate_without_lesson_raises_not_found() -> None:
    """目录里没有目标课时（重采目录也没有）→ WisdomLessonNotFoundError（不是超时）。"""
    page = FakePage([FakeLesson("part1", "9.9", "不存在")], current=("part1",))
    adapter = WisdomAdapter()

    with pytest.raises(WisdomLessonNotFoundError, match="找不到课时") as excinfo:
        _run(adapter.activate(page, _target_lesson(), timeout_ms=500))
    # T23：失败原因里要能看出「已经重采过目录」——否则真机又得猜一遍
    assert "重采目录" in str(excinfo.value)
    assert "sort_no=1.2" in str(excinfo.value)


def test_activate_falls_back_to_sort_no_when_lesson_id_is_stale() -> None:
    """一级回退：``#lesson_id`` 命中 0（reload 后 id 变了）→ 按 sort_no 定位成功。"""
    page, _ = _make_page(current="part1001764449")
    adapter = WisdomAdapter()
    # 平台给的 id 与页面上的 id 不一致（真机 reload 后就会这样），sort_no 仍稳定
    stale = _target_lesson(lesson_id="part9999999999", sort_no="1.2")

    outcome = _run(adapter.activate(page, stale))

    assert outcome is ActivateOutcome.ACTIVATED
    assert page.current == {"part1002167790"}
    assert page.mouse_clicks == [("part1002167790", "node", False)]
    assert page.dom_clicks == []


def test_activate_recollects_catalog_then_locates() -> None:
    """三级回退：id/sort_no/序号全不命中（目录还没落定）→ 重采目录后再定位成功。"""
    page, target = _make_page(current="part1001764449")
    page.hidden_until_catalog = True  # 模拟 reload 后 DOM 还没渲染出课时节点
    adapter = WisdomAdapter()

    outcome = _run(adapter.activate(page, target))

    assert outcome is ActivateOutcome.ACTIVATED
    assert page.current == {"part1002167790"}
    # 重采过目录（last_catalog 有内容 = 第三级回退真的跑了）
    assert adapter.last_catalog is not None
    assert [lesson.lesson_id for lesson in adapter.last_catalog.lessons] == [
        "part1001764449",
        "part1002167790",
    ]
    assert page.dom_clicks == []


def test_activate_expands_collapsed_catalog_before_relocating() -> None:
    """重采目录前先展开折叠/滚动到列表（T23）：折叠头用真实鼠标点开，不是 DOM 合成点击。"""
    page, target = _make_page(current="part1001764449")
    page.hidden_until_catalog = True
    page.expand_toggles = 2
    adapter = WisdomAdapter()

    outcome = _run(adapter.activate(page, target))

    assert outcome is ActivateOutcome.ACTIVATED
    assert CATALOG_ROOT in page.scrolled  # 先把目录滚到视口
    assert len(page.clicks) >= 2  # 两个折叠头各点了一次（真实鼠标坐标）
    assert page.dom_clicks == []


def test_activate_recollect_catalog_failure_raises_clear_error() -> None:
    """重采目录也失败（页面抛错）→ 仍然抛 WisdomLessonNotFoundError，并写明重采失败。"""
    page, target = _make_page(current="part1001764449")
    page.hidden_until_catalog = True
    page.catalog_error = RuntimeError("目录容器还没渲染")
    adapter = WisdomAdapter()

    with pytest.raises(WisdomLessonNotFoundError, match="找不到课时") as excinfo:
        _run(adapter.activate(page, target, timeout_ms=500))

    message = str(excinfo.value)
    assert "重采目录" in message
    assert "refresh-catalog" in message


def test_activate_rejects_non_positive_timeout() -> None:
    page, target = _make_page()
    adapter = WisdomAdapter()
    with pytest.raises(ValueError, match="timeout_ms"):
        _run(adapter.activate(page, target, timeout_ms=0))


def _run(awaitable: object) -> object:
    """在同步测试里跑一个协程（这些用例不需要 pytest-asyncio 的事件循环）。"""
    import asyncio

    return asyncio.run(awaitable)  # type: ignore[arg-type]
