"""T18 · 课中弹题（quiz）单测：真机 DOM fixture + 假页，不启动浏览器、不联网。

覆盖（需求 D3/D4/D5 + 本任务验收清单）：

1. 真机 fixture（``tests/fixtures/quiz_20261216_ai_practice.html``，来自
   ``_诊断/quiz-20261216-090147/quiz.html``，已去掉 T17 探针标记）：用实测选择器解析出
   **1 题 2 选项**（``.ques .item`` / ``.options .option``）、题型「判断题」（``.type`` 前缀）、
   提交按钮「提交作答」（``.submit-footer .submit-btn``）、关闭按钮（``.close-box svg.icon-close``）、
   AI 随堂练习识别为 True；
2. 快照解析容错：found=false / 坏候选 / 坏节点只丢自己，不误报有题；
3. 策略（T23）：**两种弹题都默认直接作答**（AI 拔掉关闭路径；真机 8 次关闭点击全无效且
   触发平台重绘）；``prefer_close_non_ai=True`` 时普通弹题才先走 T21 四级关闭；
   点选/提交前都重新探测（平台重绘后旧句柄失效）：STALE / REDRAWN 是细分失败原因；
4. 点击：**一律真实鼠标事件**（``page.mouse.click(坐标)``，假页记录坐标并改状态），
   合成点击（``locator.click`` / ``element.click``）在假页上直接抛 AssertionError 并计数，
   断言整个测试里一次都没发生；点前命中测试被遮挡 → CLICK_BLOCKED；鼠标异常 → CLICK_FAILED；
   点完读不到 selected 态**不算失败**（T24：只写日志 info，成功判据是提交 + 弹层消失）；
5. 失败路径全部有明确原因（不静默）：无选项 / 没提交入口 / 提交后弹层不消失 / 非 rule 策略；
   T26 提交后三段式：答对自动关 → ANSWERED（关闭点击 0 次）；答错留在反馈页（按钮「已提交」/禁用）
   → 真实鼠标点 × → ANSWERED_WITH_CLOSE；点关闭两次都失败才 NOT_DISMISSED；平台判题反馈
   （回答错误 / 正确答案 X）解析进日志与 dump meta；
6. DOM 采集：quiz.html + quiz.png + meta.json + visible-text.txt，脚本被剥离、URL 脱敏、
   本模块标记被剥掉、候选选择器命中数落盘；截图失败只记 warning；
7. wisdom 接线：实测容器命中时走已知规则（不跑探针），没命中时用候选快照兜底（不重复报）；
8. lesson_runner 接线：答得掉就继续播到 100%；答不掉 → human.required；quiz_auto_answer=False 回归；
9. 全部等待有上限：整组场景真实耗时 < 2s。

假页口径：``FakeQuizPage`` 用 html.parser 建一棵最小 DOM，``evaluate`` 按 JS 常量分发，
返回**与真机探针同 schema** 的快照；``mouse.click`` 会真的改 DOM 模型状态（选项 checked /
提交后弹层消失 / 关闭弹层），所以断言的是「探针 → 命中测试 → 真实鼠标点击 → 复核 → 提交/关闭」
这条真实链路，而不是 mock 调用次数。
"""

from __future__ import annotations

import html as html_lib
import json
import logging
import time
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from core.events import MemorySink, OverlayDetected, OverlayKind
from core.platform.adapters.wisdom import WisdomAdapter
from core.platform.base import Lesson, Overlay, PlatformProgress, ProgressSource
from core.playback import quiz as quiz_module
from core.playback.lesson_runner import (
    JS_PAUSE_VIDEO,
    LessonStatus,
    PlaybackConfig,
    learn_lesson,
)
from core.playback.quiz import (
    QUIZ_AI_CONTAINER_SELECTORS,
    QUIZ_BODY_TEXT_JS,
    QUIZ_CANDIDATE_SELECTORS,
    QUIZ_CLOSE_ROUNDS,
    QUIZ_CLOSE_STEP_TIMEOUT_S,
    QUIZ_CLOSE_STRATEGIES,
    QUIZ_CONTAINER_SELECTOR,
    QUIZ_HIT_TEST_JS,
    QUIZ_MEASURED_CONTAINER_SELECTOR,
    QUIZ_POST_SUBMIT_AUTO_DISMISS_S,
    QUIZ_POST_SUBMIT_CLOSE_ATTEMPTS,
    QUIZ_PROBE_JS,
    QUIZ_PROBE_SPEC,
    QUIZ_READY_SELECTORS,
    QUIZ_READY_WAIT_S,
    QUIZ_REPROBE_ATTEMPTS,
    QUIZ_SUBMIT_ATTEMPTS,
    QUIZ_SUBMIT_DONE_TEXTS,
    QUIZ_TOPIC_TITLE_SELECTOR,
    QuizInfo,
    QuizKind,
    QuizStatus,
    SnapshotCandidate,
    SnapshotNode,
    answer_quiz,
    capture_quiz,
    container_content_counts,
    detect_quiz,
    new_quiz_dump_dir,
    node_selector,
    parse_quiz_feedback,
    parse_quiz_snapshot,
    parse_snapshot,
    query_snapshot,
    select_rule_targets,
)
from core.playback.video_control import JS_APPLY_SETTINGS, JS_PLAY, JS_READ_STATE, JS_SEEK

COURSE_URL = "https://studywisdomh5.zhihuishu.com/study/index?recruitAndCourseId=abc"
FIXTURE_DIR = Path(__file__).parent / "fixtures"
#: 真机 fixture（AI 随堂练习；来源 _诊断/quiz-20261216-090147/quiz.html，去掉 T17 探针标记）。
FIXTURE_PATH = FIXTURE_DIR / "quiz_20261216_ai_practice.html"
AI_PRACTICE_HTML = FIXTURE_PATH.read_text(encoding="utf-8").strip()

#: T21 真机 fixture：2026-12-16 10:09 的弹层（``.ques`` 是空的，内容还在异步加载）。
#: 来源 ``_诊断/quiz-20261216-100935/quiz.html``（原样，未改一个字符）。
EMPTY_CONTENT_PATH = FIXTURE_DIR / "quiz_20261216_ai_practice_empty.html"
AI_EMPTY_CONTENT_HTML = EMPTY_CONTENT_PATH.read_text(encoding="utf-8").strip()

#: T21 真机「整页」片段：空内容的 AI 练习容器 + **容器外** 4 个 ``.options .option``
#: （对应 meta.json 里 ``selector_hits['.options .option'] = 4`` 但容器内 0 个）。
#: 容器部分与 10:09 dump 一致；容器外那 4 个选项是按 selector_hits 事实补的（dump 只抓了容器片段）。
PAGE_WITH_OUTSIDE_OPTIONS_PATH = FIXTURE_DIR / "quiz_20261216_ai_practice_page.html"
AI_PAGE_WITH_OUTSIDE_OPTIONS = PAGE_WITH_OUTSIDE_OPTIONS_PATH.read_text(encoding="utf-8").strip()

#: 普通单选题（非 AI 练习；容器 .quiz-panel 只能靠放宽关键字命中，正好覆盖老结构路径）。
SINGLE_CHOICE_HTML = (
    '<div class="quiz-panel"><div class="ques"><div class="item">'
    '<div class="row"><span class="type">1、[单选题] </span>'
    '<span class="question">下列哪项属于判别式模型？</span></div>'
    '<div class="options">'
    '<div class="option"><span class="class-question-select">A</span>'
    '<span class="answer">逻辑回归</span></div>'
    '<div class="option"><span class="class-question-select">B</span>'
    '<span class="answer">生成对抗网络</span></div>'
    "</div></div></div>"
    '<div class="submit-footer"><div class="submit-btn">'
    '<span class="submits">提交</span></div></div></div>'
)

#: 多选题（带原生 checkbox，考 input 判题型与全选策略）。
MULTIPLE_CHOICE_HTML = (
    '<div class="quiz-panel"><div class="ques"><div class="item">'
    '<div class="row"><span class="type">2、[多选题] </span>'
    '<span class="question">以下属于监督学习的有？</span></div>'
    '<div class="options">'
    '<label class="option"><input type="checkbox">A. 线性回归</label>'
    '<label class="option"><input type="checkbox">B. 决策树</label>'
    "</div></div></div>"
    '<div class="submit-footer"><div class="submit-btn">'
    '<span class="submits">交卷</span></div></div></div>'
)

#: 判断题（无 input，靠 .type 前缀 + 对/错文案）。
JUDGE_HTML = (
    '<div class="quiz-panel"><div class="ques"><div class="item">'
    '<div class="row"><span class="type">2、[判断题] </span>'
    '<span class="question">判别式模型需要生成新样本。（ ）</span></div>'
    '<div class="options">'
    '<div class="option"><span class="class-question-select">A</span>'
    '<span class="answer">错误</span></div>'
    '<div class="option"><span class="class-question-select">B</span>'
    '<span class="answer">正确</span></div>'
    "</div></div></div>"
    '<div class="submit-footer"><div class="submit-btn">'
    '<span class="submits">提交作答</span></div></div></div>'
)

#: 普通弹题（非 AI 练习）但带关闭按钮：T23 的「四级关闭策略」只在显式开启时才会用到它。
ORDINARY_QUIZ_WITH_CLOSE_HTML = (
    '<div class="quiz-panel">'
    '<div class="header-box"><div class="close-box">'
    '<svg class="icon-close"><use xlink:href="#icon-close"></use></svg>'
    '</div></div>'
    '<div class="ques"><div class="item">'
    '<div class="row"><span class="type">1、[单选题] </span>'
    '<span class="question">带关闭按钮的普通弹题</span></div>'
    '<div class="options">'
    '<div class="option"><span class="class-question-select">A</span>'
    '<span class="answer">甲</span></div>'
    '<div class="option"><span class="class-question-select">B</span>'
    '<span class="answer">乙</span></div>'
    '</div></div></div>'
    '<div class="submit-footer"><div class="submit-btn">'
    '<span class="submits">提交作答</span></div></div></div>'
)

#: T26 真机答错后的反馈块（用户截图：「回答错误 正确答案: C」）：提交后插进容器，回读用。
WRONG_ANSWER_FEEDBACK_HTML = (
    '<div class="answer-result"><span class="result">回答错误</span>'
    '<span class="right-answer">正确答案: C</span></div>'
)

#: T26 带平台判题反馈的弹题（反馈块提交前就在容器里；测解析与 dump meta 用）。
QUIZ_WITH_FEEDBACK_HTML = SINGLE_CHOICE_HTML.replace(
    '<div class="submit-footer">',
    '<div class="answer-result"><span class="result">回答错误</span>'
    '<span class="right-answer">正确答案: C</span></div><div class="submit-footer">',
)

#: 两道单选题（考「每题各点一个，最后只提交一次」）。
MULTI_QUESTION_HTML = (
    '<div class="quiz-panel"><div class="ques">'
    '<div class="item"><div class="row"><span class="type">1、[单选题] </span>'
    '<span class="question">题一</span></div>'
    '<div class="options"><div class="option">A. 甲</div>'
    '<div class="option">B. 乙</div></div></div>'
    '<div class="item"><div class="row"><span class="type">2、[单选题] </span>'
    '<span class="question">题二</span></div>'
    '<div class="options"><div class="option">C. 丙</div>'
    '<div class="option">D. 丁</div></div></div>'
    "</div>"
    '<div class="submit-footer"><div class="submit-btn">'
    '<span class="submits">提交作答</span></div></div></div>'
)

#: 快速作答参数：把等待压到毫秒级（生产默认 10s 由模块常量保证）。
FAST = {
    "dismiss_timeout_s": 0.05,
    # T26：提交后等平台自己关弹层的上限（真机答错时平台永远不关，4s 后改去点 ×）。
    "post_submit_auto_dismiss_s": 0.05,
    "close_timeout_s": 0.02,
    "poll_s": 0.001,
    "click_timeout_ms": 100,
}

#: 快照里白名单属性（与 QUIZ_PROBE_SPEC 对齐）。
SNAPSHOT_ATTRS = frozenset(QUIZ_PROBE_SPEC["attr_names"])  # type: ignore[arg-type]
#: HTML 里的空元素（不用压栈）。
VOID_TAGS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input",
     "link", "meta", "param", "source", "track", "wbr", "use", "path"}
)

# =============================================================================
# 假对象：最小 DOM + 假页 + 假鼠标 + 假 locator
# =============================================================================


class FakeNode:
    """假 DOM 节点（own_text 只存直接文本；checked/rect 由假页维护）。"""

    __slots__ = ("attrs", "checked", "children", "own_text", "parent", "rect", "tag")

    def __init__(self, tag: str, attrs: dict[str, str], parent: FakeNode | None) -> None:
        self.tag = tag
        self.attrs = attrs
        self.parent = parent
        self.children: list[FakeNode] = []
        self.own_text = ""
        self.checked = False
        self.rect = (0.0, 0.0, 0.0, 0.0)

    @property
    def cls(self) -> tuple[str, ...]:
        """class token 列表。"""
        return tuple(str(self.attrs.get("class", "")).split())

    def ancestors(self) -> tuple[FakeNode, ...]:
        """祖先链（由近到远）。"""
        out: list[FakeNode] = []
        node = self.parent
        while node is not None:
            out.append(node)
            node = node.parent
        return tuple(out)


class _DomBuilder(HTMLParser):
    """把 HTML 片段建成最小 DOM（元素 + 直接文本）。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = FakeNode("#root", {}, None)
        self._stack = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = FakeNode(tag, {key: (value or "") for key, value in attrs}, self._stack[-1])
        self._stack[-1].children.append(node)
        if tag not in VOID_TAGS:
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = FakeNode(tag, {key: (value or "") for key, value in attrs}, self._stack[-1])
        self._stack[-1].children.append(node)

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self._stack) - 1, 0, -1):
            if self._stack[index].tag == tag:
                del self._stack[index:]
                break

    def handle_data(self, data: str) -> None:
        self._stack[-1].own_text += data


def build_dom(html_text: str) -> FakeNode:
    """HTML 片段 → 假 DOM 根。"""
    builder = _DomBuilder()
    builder.feed(html_text)
    builder.close()
    return builder.root


class FakeMouse:
    """假鼠标：click(坐标) 记录坐标并派发到假页（真实鼠标事件的替身）。"""

    def __init__(self, page: FakeQuizPage) -> None:
        self.page = page

    async def click(self, x: float, y: float) -> None:
        self.page.on_click(float(x), float(y))

    async def dblclick(self, x: float, y: float) -> None:
        self.page.on_click(float(x), float(y))


class FakeKeyboard:
    """假键盘：press(key) 记录按键并派发到假页（T21 的 Escape 关闭策略用）。"""

    def __init__(self, page: FakeQuizPage) -> None:
        self.page = page

    async def press(self, key: str) -> None:
        self.page.on_key(str(key))


class FakeLocator:
    """够用的 Playwright Locator 投影（count / nth / is_visible / bounding_box / locator / click）。

    ``click`` 故意抛 AssertionError：本项目**禁止** DOM 合成点击（真机会被平台拦），
    生产代码只能走 ``page.mouse.click(坐标)``；测试里任何一次合成点击都会立刻炸出来。

    ``locator(inner)`` 是 T21 的关键：它把作用域**限定在当前元素内部**
    （等价 Playwright 的链式定位），用来证明「容器内 0 选项、容器外 4 个」时不会被误判。
    """

    def __init__(
        self,
        page: FakeQuizPage,
        selector: str,
        index: int = 0,
        scope: str | None = None,
    ) -> None:
        self.page = page
        self.selector = selector
        self.index = index
        self.scope = scope

    @property
    def first(self) -> FakeLocator:
        return FakeLocator(self.page, self.selector, 0, self.scope)

    def nth(self, index: int) -> FakeLocator:
        return FakeLocator(self.page, self.selector, index, self.scope)

    def locator(self, selector: str) -> FakeLocator:
        """链式定位：只在当前 locator 的元素内部匹配（严格限定作用域）。"""
        scope = f"{self.scope} {self.selector}" if self.scope else self.selector
        return FakeLocator(self.page, selector, 0, scope)

    def nodes(self) -> list[FakeNode]:
        """当前 selector 命中的节点（顺序 = 文档先序；有 scope 时只在作用域内部）。"""
        nodes = self.page.query_nodes(self.selector)
        if self.scope is None:
            return nodes
        scopes = self.page.query_nodes(self.scope)
        return [
            node
            for node in nodes
            if any(self.page.contains(scope, node) for scope in scopes)
        ]

    async def count(self) -> int:
        return len(self.nodes())

    async def is_visible(self) -> bool:
        nodes = self.nodes()
        return self.index < len(nodes) and self.page.is_visible(nodes[self.index])

    async def bounding_box(self) -> dict[str, float] | None:
        nodes = self.nodes()
        if self.index >= len(nodes) or not self.page.is_visible(nodes[self.index]):
            return None
        x, y, width, height = nodes[self.index].rect
        return {"x": x, "y": y, "width": width, "height": height}

    async def click(self, timeout: float | None = None) -> None:
        del timeout
        self.page.synthetic_clicks += 1
        raise AssertionError(
            "禁止合成点击（locator.click / element.click）：真机会被平台拦，必须用 page.mouse.click"
        )

    async def scroll_into_view_if_needed(self, timeout: float | None = None) -> None:
        del timeout


class FakeQuizPage:
    """合成 DOM 的假页：探针返回真机同 schema 快照，鼠标点击真的改 DOM 模型状态。

    关键约束（与真机一致）：

    * ``evaluate(QUIZ_PROBE_JS)`` 返回「可见候选容器 + 节点快照」，标记映射记在 ``_marks``；
    * ``evaluate(QUIZ_HIT_TEST_JS)`` 按坐标算最上层节点（可配 ``covered=True`` 模拟遮罩）；
    * ``mouse.click`` 派发到 :meth:`on_click`：点选项改 checked、点提交/关闭让弹层消失；
    * ``locator(...).click()`` 一律 AssertionError + 计数（合成点击被禁用）。
    """

    def __init__(
        self,
        html_text: str = SINGLE_CHOICE_HTML,
        *,
        present: bool = True,
        selectable: bool = True,
        dismiss_on_submit: bool = True,
        submit_dismiss_after: int = 1,
        submit_settles: bool = False,
        settled_submit_text: str = "已提交",
        feedback_html: str | None = None,
        close_works: bool = True,
        close_modes: frozenset[str] | None = None,
        mask_closes: bool = False,
        escape_closes: bool = False,
        ready_html: str | None = None,
        content_ready_after: int = 1,
        reload_clears: bool = True,
        redraw_before_click: int = 0,
        redraw_before_submit: int = 0,
        redraw_html: str | None = None,
        close_error: Exception | None = None,
        submit_error: Exception | None = None,
        click_error: Exception | None = None,
        covered: bool = False,
        probe_error: Exception | None = None,
        probe_payload: object = None,
        body_text: str = "整页可见文本：课时标题 / 弹题 / 按钮",
        page_html: str = "<html><body>整页 HTML</body></html>",
        url: str = COURSE_URL,
    ) -> None:
        self.root = build_dom(html_text)
        self.present = present
        self.selectable = selectable
        self.dismiss_on_submit = dismiss_on_submit
        #: T24：第 N 次提交点击后弹层才消失（1 = 一次就消失；2 = 第一次被忽略）。
        self.submit_dismiss_after = max(1, int(submit_dismiss_after))
        #: T26：提交点击后弹层没消失（平台留在反馈页）时，把按钮改成「已提交」+ 禁用，
        #: 并把 feedback_html 插进容器（真机 2026-12-16 13:50 答错场景）。
        self.submit_settles = submit_settles
        self.settled_submit_text = settled_submit_text
        self.feedback_html = feedback_html
        self.close_works = close_works
        #: 哪种关闭方式真的能关掉弹层（None = 用 close_works；元素 = {"close-box", "icon"}）。
        self.close_modes = close_modes
        self.mask_closes = mask_closes
        self.escape_closes = escape_closes
        #: 内容异步加载：第 N 次查容器内计数后才把 ready_html 渲染出来。
        self.ready_html = ready_html
        self.content_ready_after = content_ready_after
        self.content_polls = 0
        self.content_revealed = ready_html is None
        self.reload_clears = reload_clears
        #: T23 平台重绘模拟：>0 = 接下来 N 次「点选项前」命中测试返回节点已不在 DOM，
        #: 并做一次整棵 DOM 重建（探针标记全部失效，下次探测重新打标记）。
        self.redraw_before_click = redraw_before_click
        self.redraw_before_submit = redraw_before_submit
        #: 重绘后的 DOM（None = 同结构重建；给其他 HTML = 结构真的变了）。
        self.redraw_html = redraw_html
        self.redraw_count = 0
        self.close_error = close_error
        self.submit_error = submit_error
        self.click_error = click_error
        self.covered = covered
        self.probe_error = probe_error
        self.probe_payload = probe_payload
        self.body_text = body_text
        self.page_html = page_html
        self.url = url
        self.viewport_size = {"width": 1440, "height": 900}
        self.mouse = FakeMouse(self)
        self.keyboard = FakeKeyboard(self)
        self.option_clicks: list[int] = []
        self.submit_clicks = 0
        self.close_clicks = 0
        #: 关闭点击的来源（close-box / icon），按点击顺序（T21 策略顺序断言用）。
        self.close_sources: list[str] = []
        self.mask_clicks = 0
        self.mask_points: list[tuple[float, float]] = []
        self.key_presses: list[str] = []
        self.reload_calls = 0
        self.synthetic_clicks = 0
        self.clicks: list[tuple[float, float]] = []
        self.clicked_roles: list[str] = []
        self.probe_calls = 0
        self.probe_arg: object = None
        self.screenshot_calls: list[dict[str, Any]] = []
        self.screenshot_error: Exception | None = None
        self.front_calls = 0
        self._container: FakeNode | None = None
        self._marks: dict[str, FakeNode] = {}
        self._layout()

    # ---- DOM 工具 ------------------------------------------------------
    def elements(self) -> list[FakeNode]:
        """全部元素节点（文档先序）。"""
        return self.subtree(self.root)[1:]

    def subtree(self, node: FakeNode) -> list[FakeNode]:
        """子树元素（先序，含自身）。"""
        out: list[FakeNode] = []
        stack = [node]
        while stack:
            current = stack.pop()
            out.append(current)
            stack.extend(reversed(current.children))
        return out

    def subtree_text(self, node: FakeNode) -> str:
        """子树文本（直接文本按文档顺序拼、压空白）。"""
        parts = [child.own_text for child in self.subtree(node) if child.own_text.strip()]
        return " ".join(" ".join(parts).split())

    @staticmethod
    def contains(ancestor: FakeNode, node: FakeNode) -> bool:
        """anchor 是否包含 node（含自身）。"""
        current: FakeNode | None = node
        while current is not None:
            if current is ancestor:
                return True
            current = current.parent
        return False

    @staticmethod
    def is_visible(node: FakeNode) -> bool:
        """按 style + 几何判可见（与真机探针口径接近）。"""
        style = str(node.attrs.get("style", "")).lower().replace(" ", "")
        if "display:none" in style or "visibility:hidden" in style:
            return False
        return node.rect[2] >= 2.0 and node.rect[3] >= 2.0

    def _layout(self) -> None:
        """给每个元素分配互不重叠的小矩形（坐标点击/命中测试用）。"""
        for index, node in enumerate(self.elements()):
            column, row = index % 20, index // 20
            node.rect = (20.0 + column * 60.0, 20.0 + row * 40.0, 50.0, 24.0)

    @staticmethod
    def html_of(node: FakeNode) -> str:
        """把假节点渲染回 HTML（采集落盘用）。"""
        attrs = "".join(f' {key}="{value}"' for key, value in node.attrs.items())
        inner = html_lib.escape(node.own_text)
        inner += "".join(FakeQuizPage.html_of(child) for child in node.children)
        if node.tag in VOID_TAGS:
            return f"<{node.tag}{attrs}>"
        return f"<{node.tag}{attrs}>{inner}</{node.tag}>"

    def snapshot_of(self, root: FakeNode) -> tuple[SnapshotCandidate, dict[int, FakeNode]]:
        """把假 DOM 子树序列化成与真机探针同 schema 的快照。"""
        nodes: list[SnapshotNode] = []
        mapping: dict[int, FakeNode] = {}

        def walk(node: FakeNode, parent_id: int) -> None:
            node_id = len(nodes)
            mapping[node_id] = node
            x, y, width, height = node.rect
            nodes.append(
                SnapshotNode(
                    id=node_id,
                    parent=parent_id,
                    tag=node.tag,
                    cls=node.cls,
                    text=" ".join(node.own_text.split())[:300],
                    rect=(x, y, width, height),
                    visible=self.is_visible(node),
                    checked=node.checked or node.attrs.get("aria-checked") == "true",
                    disabled=node.attrs.get("aria-disabled") == "true",
                    attrs=tuple(
                        (key, str(value))
                        for key, value in node.attrs.items()
                        if key in SNAPSHOT_ATTRS
                    ),
                )
            )
            for child in node.children:
                walk(child, node_id)

        walk(root, -1)
        candidate = SnapshotCandidate(
            index=0,
            matched_selector="",
            evidence="fake-dom",
            root=0,
            nodes=tuple(nodes),
            visible_text=self.subtree_text(root),
            html=self.html_of(root),
        )
        return candidate, mapping

    def query_nodes(self, selector: str) -> list[FakeNode]:
        """整页上跑选择器（假 locator 用；复用生产 query 层保证与解析一致）。"""
        if not self.present:
            return []
        if selector in QUIZ_READY_SELECTORS:
            self._advance_content()
        if selector == QUIZ_CONTAINER_SELECTOR:
            return [self._container] if self._container is not None else []
        if selector.startswith("[data-lumina-quiz-node="):
            node = self._marks.get(selector)
            return [node] if node is not None else []
        body, mapping = self.snapshot_of(self.root)
        return [mapping[node_id] for node_id in query_snapshot(body, selector)]

    def _advance_content(self) -> None:
        """模拟「题目内容异步加载」：第 N 次查容器内计数后才把内容渲染出来（T21）。"""
        if self.ready_html is None or self.content_revealed:
            return
        self.content_polls += 1
        if self.content_polls < self.content_ready_after:
            return
        self.root = build_dom(self.ready_html)
        self.content_revealed = True
        self._layout()
        self._marks = {}
        self._container = None

    def _redraw(self) -> None:
        """模拟平台重绘：整棵 DOM 换新（探针标记/容器标记全部失效，下次探测重新打）。"""
        self.redraw_count += 1
        if self.redraw_html is not None:
            self.root = build_dom(self.redraw_html)
            self._layout()
        self._marks = {}
        self._container = None

    # ---- 探针 ----------------------------------------------------------
    def looks_quizish(self, node: FakeNode) -> bool:
        """JS 侧同款粗筛（只决定要不要多抓一个候选，不决定是否弹题）。"""
        nodes = self.subtree(node)
        optionish = sum(
            1
            for child in nodes
            if "option" in child.cls or "answer" in child.cls or child.tag == "input"
        )
        if optionish >= 2:
            return True
        text = self.subtree_text(node)
        if not any(word in text for word in QUIZ_PROBE_SPEC["hint_words"]):
            return False
        return any(
            child.tag == "button"
            or child.attrs.get("role") == "button"
            or any("submit" in token for token in child.cls)
            for child in nodes
        )

    def probe(self) -> dict[str, object]:
        """按 spec 找候选容器并序列化（与 QUIZ_PROBE_JS 同 schema）。"""
        schema = QUIZ_PROBE_SPEC["schema"]
        if not self.present:
            return {"schema": schema, "found": False}
        body, mapping = self.snapshot_of(self.root)
        spec = QUIZ_PROBE_SPEC

        def lookup(selectors: Any, evidence: str) -> list[tuple[FakeNode, str, str]]:
            found: list[tuple[FakeNode, str, str]] = []
            for selector in selectors:
                for node_id in query_snapshot(body, selector):
                    node = mapping[node_id]
                    if not self.is_visible(node):
                        continue
                    found.append((node, str(selector), evidence))
                if found:
                    break
            return found

        picks = lookup(spec["measured_containers"], "measured-container")
        if not picks:
            fallback: list[tuple[FakeNode, str, str]] = []
            for selectors, evidence in (
                (spec["candidates"], "candidate-selector"),
                (spec["relaxed"], "relaxed-keyword"),
                (spec["containers"], "modal-container"),
            ):
                fallback.extend(lookup(selectors, evidence))
            kept: list[tuple[FakeNode, str, str]] = []
            for node, selector, evidence in fallback:
                if any(
                    other is node or self.contains(other, node) or self.contains(node, other)
                    for other, _, _ in kept
                ):
                    continue
                if not self.looks_quizish(node):
                    continue
                kept.append((node, selector, evidence))
                if len(kept) >= 4:
                    break
            picks = kept
        self._marks = {}
        self._container = None
        candidates: list[dict[str, object]] = []
        for cand_index, (root, selector, evidence) in enumerate(picks):
            candidate, node_map = self.snapshot_of(root)
            for node_id, node in node_map.items():
                self._marks[node_selector(cand_index, node_id)] = node
            self._container = root
            candidates.append(
                {
                    "matched_selector": selector,
                    "evidence": evidence,
                    "root": 0,
                    "nodes": [_node_dict(node) for node in candidate.nodes],
                    "visible_text": candidate.visible_text,
                    "html": candidate.html,
                }
            )
        if not candidates:
            return {"schema": schema, "found": False}
        return {
            "schema": schema,
            "found": True,
            "viewport": dict(self.viewport_size),
            "candidates": candidates,
        }

    # ---- 命中测试 / 鼠标点击 -------------------------------------------
    def node_at(self, x: float, y: float) -> FakeNode | None:
        """坐标最上层节点（矩形互不重叠，等价 elementFromPoint）。"""
        for node in self.elements():
            left, top, width, height = node.rect
            if left <= x <= left + width and top <= y <= top + height:
                return node
        return None

    def hit_payload(self, arg: object) -> dict[str, object]:
        """QUIZ_HIT_TEST_JS 的假实现（可配 covered 模拟被遮罩挡住）。"""
        point = arg if isinstance(arg, (list, tuple)) else (0.0, 0.0, "")
        x, y, selector = float(point[0]), float(point[1]), str(point[2])
        if self.covered:
            return {"target": True, "inside": False, "tag": "div", "cls": "el-overlay-dialog"}
        target = self._marks.get(selector)
        if target is None and self.present:
            # 平台选择器（.close-box / svg.icon-close / 容器 class）也要能命中（T21 关闭策略用）
            matches = self.query_nodes(selector)
            target = matches[0] if matches else None
        if target is not None and self.present:
            role, _ = self.classify(target)
            pending = (role == "option" and self.redraw_before_click > 0) or (
                role == "submit" and self.redraw_before_submit > 0
            )
            if pending:
                if role == "option":
                    self.redraw_before_click -= 1
                else:
                    self.redraw_before_submit -= 1
                self._redraw()
                return {"target": False, "inside": False, "tag": None, "cls": ""}
        if target is None or not self.present:
            return {"target": False, "inside": False, "tag": None, "cls": ""}
        hit = self.node_at(x, y)
        inside = hit is not None and (hit is target or self.contains(target, hit))
        return {
            "target": True,
            "inside": inside,
            "tag": hit.tag if hit is not None else None,
            "cls": " ".join(hit.cls) if hit is not None else "",
        }

    def classify(self, node: FakeNode) -> tuple[str, FakeNode | None]:
        """点到了什么：close / submit / option（按节点与祖先的 class、tag 判）。"""
        chain = (node, *node.ancestors())
        for current in chain:
            if current.tag in ("svg", "use") or any("close" in token for token in current.cls):
                return "close", current
        for current in chain:
            if current.tag == "button" or any("submit" in token for token in current.cls):
                return "submit", current
        for current in chain:
            if "option" in current.cls or "answer-item" in current.cls:
                return "option", current
        return "", None

    def option_nodes(self) -> list[FakeNode]:
        """选项节点（文档先序）。"""
        return [node for node in self.elements() if "option" in node.cls]

    def select_option(self, element: FakeNode) -> None:
        """改选项选中态（单选互斥 / 多选切换）。"""
        checkbox = any(
            child.tag == "input" and child.attrs.get("type") == "checkbox"
            for child in self.subtree(element)
        )
        if checkbox:
            element.checked = not element.checked
            return
        for node in self.option_nodes():
            node.checked = node is element

    def on_click(self, x: float, y: float) -> None:
        """真实鼠标点击的派发（记录坐标 + 改 DOM 模型状态）。"""
        self.clicks.append((x, y))
        node = self.node_at(x, y)
        if node is None:
            # 点到节点外面 = 点容器外遮罩（T21 第四级关闭策略）
            self.clicked_roles.append("mask")
            self.mask_clicks += 1
            self.mask_points.append((x, y))
            if self.present and self.mask_closes:
                self.present = False
            return
        if not self.present:
            self.clicked_roles.append("")
            return
        role, element = self.classify(node)
        self.clicked_roles.append(role)
        if role == "close":
            source = self.close_source_of(node)
            self.close_clicks += 1
            self.close_sources.append(source)
            if self.close_error is not None:
                raise self.close_error
            allowed = (
                self.close_works
                if self.close_modes is None
                else source in self.close_modes
            )
            if allowed:
                self.present = False
            return
        if role == "submit":
            self.submit_clicks += 1
            if self.submit_error is not None:
                raise self.submit_error
            if self.dismiss_on_submit and self.submit_clicks >= self.submit_dismiss_after:
                self.present = False
                return
            if self.submit_settles:
                self._settle_submit()
            return
        if role == "option" and element is not None:
            self.option_clicks.append(self.option_nodes().index(element))
            if self.click_error is not None:
                raise self.click_error
            if not self.selectable:
                return
            self.select_option(element)

    def _settle_submit(self) -> None:
        """T26：平台收下答案后**留在反馈页**——提交按钮变「已提交」+ 禁用、容器里塞判题反馈。

        真机（2026-12-16 13:50）：答错后弹层不关，按钮文本「提交作答」→「已提交」（禁用态），
        容器里多出「回答错误 正确答案: C」。这条路径下再点提交没有任何效果，只能点 × 关。
        """
        submit = next(
            (node for node in self.elements() if "submit-btn" in node.cls),
            None,
        )
        if submit is None:
            submit = next((node for node in self.elements() if "submit" in node.cls), None)
        if submit is not None:
            for element in self.subtree(submit):
                element.own_text = ""
            submit.own_text = self.settled_submit_text
            submit.attrs["aria-disabled"] = "true"
        if self.feedback_html:
            container = self._container if self._container is not None else self.root
            for child in build_dom(self.feedback_html).children:
                child.parent = container
                container.children.append(child)
        # 追加节点后重建几何（点击/命中测试都按矩形中心点，几何必须是新的）。
        self._layout()

    @staticmethod
    def close_source_of(node: FakeNode) -> str:
        """这次关闭点击落在哪种关闭入口上（close-box / icon / other）。"""
        chain = (node, *node.ancestors())
        for current in chain:
            if current.tag in ("svg", "use"):
                return "icon"
            if "close-box" in current.cls:
                return "close-box"
        return "other"

    def on_key(self, key: str) -> None:
        """真实按键的派发（Escape 关闭策略）。"""
        self.key_presses.append(key)
        if key == "Escape" and self.present and self.escape_closes:
            self.present = False

    async def reload(self) -> None:
        """模拟「重载课程页」（T21 关闭失败兜底）：真机 reload 会整页重建 DOM。"""
        self.reload_calls += 1
        if self.reload_clears:
            self.present = False
            self._container = None
            self._marks = {}

    # ---- Playwright Page 投影 ------------------------------------------
    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator(self, selector)

    async def evaluate(self, expression: str, arg: object = None) -> object:
        if expression is QUIZ_PROBE_JS:
            self.probe_calls += 1
            self.probe_arg = arg
            if self.probe_error is not None:
                raise self.probe_error
            if self.probe_payload is not None:
                return self.probe_payload
            return self.probe()
        if expression is QUIZ_HIT_TEST_JS:
            return self.hit_payload(arg)
        if expression is QUIZ_BODY_TEXT_JS:
            return self.body_text
        raise AssertionError(f"假页不认识这个脚本：{expression[:40]}")

    async def screenshot(self, path: str | None = None, full_page: bool = False) -> None:
        self.screenshot_calls.append({"path": path, "full_page": full_page})
        if self.screenshot_error is not None:
            raise self.screenshot_error
        if path is not None:
            Path(path).write_bytes(b"PNG")

    async def content(self) -> str:
        return self.page_html

    async def bring_to_front(self) -> None:
        self.front_calls += 1


def _node_dict(node: SnapshotNode) -> dict[str, object]:
    """快照节点 → JSON 形态（假页探针返回用；与真机 schema 对齐）。"""
    rect = node.rect
    return {
        "id": node.id,
        "parent": node.parent,
        "tag": node.tag,
        "cls": list(node.cls),
        "text": node.text,
        "rect": (
            None
            if rect is None
            else {"x": rect[0], "y": rect[1], "width": rect[2], "height": rect[3]}
        ),
        "visible": node.visible,
        "checked": node.checked,
        "disabled": node.disabled,
        "attrs": dict(node.attrs),
    }


def assert_no_synthetic_clicks(page: FakeQuizPage) -> None:
    """断言整个流程一次合成点击都没用（真机会被平台拦）。"""
    assert page.synthetic_clicks == 0, "出现了被禁用的合成点击（locator.click / element.click）"

#: AI 随堂练习但结构里没有选项 / 没有关闭按钮（覆盖降级分支）。
AI_EMPTY_HTML = (
    '<div class="ai-test-question-wrapper">'
    '<div class="header-box"><div class="right-box">'
    '<p class="tit">AI随堂练习</p>'
    '<p class="tips"><span>「AI 随堂练习的表现不会影响您的课程成绩」</span></p>'
    '</div></div>'
    '<div class="question-body"></div></div>'
)

#: 非 AI 练习、结构解析不到选项（容器在、提交在、选项 0）：验证「解析不到 → 转人工」
UNPARSEABLE_QUIZ_HTML = (
    '<div class="quiz-panel"><div class="ques"></div>'
    '<div class="submit-footer"><div class="submit-btn">'
    '<span class="submits">提交作答</span></div></div></div>'
)

#: 没有提交按钮的普通弹题（考「没有提交入口」降级）。
NO_SUBMIT_HTML = (
    '<div class="quiz-panel"><div class="ques"><div class="item">'
    '<div class="row"><span class="type">1、[单选题] </span>'
    '<span class="question">没有提交按钮的题</span></div>'
    '<div class="options">'
    '<div class="option"><span class="class-question-select">A</span>'
    '<span class="answer">甲</span></div>'
    '<div class="option"><span class="class-question-select">B</span>'
    '<span class="answer">乙</span></div>'
    "</div></div></div></div>"
)


async def quiz_of(page: FakeQuizPage) -> QuizInfo:
    """探测并断言「这个假页确实有弹题」（测试里少写重复断言）。"""
    info = await detect_quiz(page)
    assert info is not None, "假页应该探测到弹题"
    return info


def _payload_of(page: FakeQuizPage) -> dict[str, object]:
    """让假页跑一遍探针，返回原始快照（测纯函数解析用）。"""
    payload = page.probe()
    assert isinstance(payload, dict)
    return payload

# =============================================================================
# 1. 真机 fixture：实测选择器解析（1 题 2 选项 / 判断题 / 提交 / 关闭 / AI 练习）
# =============================================================================


def test_fixture_is_real_dom_without_probe_marks() -> None:
    """fixture 是 T18 真机 dump 去掉探针标记后的 DOM（别把标记当平台结构）。"""
    assert FIXTURE_PATH.is_file()
    assert "data-lumina-quiz=" not in AI_PRACTICE_HTML
    assert "data-lumina-quiz-option=" not in AI_PRACTICE_HTML
    assert 'class="ai-test-question-wrapper"' in AI_PRACTICE_HTML
    assert 'class="header-box"' in AI_PRACTICE_HTML
    assert 'class="tit"' in AI_PRACTICE_HTML
    assert "icon-close" in AI_PRACTICE_HTML
    assert 'class="options"' in AI_PRACTICE_HTML
    assert 'class="class-question-select"' in AI_PRACTICE_HTML
    assert 'class="answer"' in AI_PRACTICE_HTML
    assert "提交作答" in AI_PRACTICE_HTML
    assert QUIZ_AI_CONTAINER_SELECTORS == (".ai-test-question-wrapper",)


async def test_fixture_selectors_hit_real_structure() -> None:
    """实测选择器在真机 DOM 上各命中 1 题 / 2 选项 / 1 提交 / 1 关闭。"""
    page = FakeQuizPage(AI_PRACTICE_HTML)
    assert await detect_quiz(page) is not None
    candidates = parse_snapshot(_payload_of(page))
    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.matched_selector == QUIZ_MEASURED_CONTAINER_SELECTOR
    assert candidate.evidence == "measured-container"
    assert candidate.container_class == "ai-test-question-wrapper"
    assert len(query_snapshot(candidate, ".ques .item")) == 1
    assert len(query_snapshot(candidate, ".question")) == 1
    assert len(query_snapshot(candidate, ".options .option")) == 2
    assert len(query_snapshot(candidate, ".class-question-select")) == 2
    assert len(query_snapshot(candidate, ".answer")) == 2
    assert len(query_snapshot(candidate, ".submit-footer .submit-btn")) == 1
    assert len(query_snapshot(candidate, ".close-box svg.icon-close")) == 1
    # 生产链路真的把 spec 传给了探针（不是 JS 里硬编码另一份选择器）
    assert isinstance(page.probe_arg, dict)
    assert page.probe_arg["measured_containers"] == [QUIZ_MEASURED_CONTAINER_SELECTOR]


def test_fixture_parses_one_question_two_options_judge() -> None:
    """真机 fixture：1 题 2 选项、题型「判断题」、提交按钮「提交作答」、AI 练习识别为 True。"""
    info = parse_quiz_snapshot(_payload_of(FakeQuizPage(AI_PRACTICE_HTML)))
    assert info is not None
    assert info.is_ai_practice is True
    assert info.ai_title == "AI随堂练习"
    assert info.kind is QuizKind.JUDGE
    assert len(info.questions) == 1
    question = info.questions[0]
    assert question.type_prefix == "1、[判断题]"
    assert "经典设计" in question.stem
    assert "以用户需求为核心" in question.stem
    assert [option.text for option in question.options] == ["A、对", "B、错"]
    assert len(info.options) == 2
    assert info.option_texts == ("A、对", "B、错")
    assert info.has_submit is True
    assert info.submit_text == "提交作答"
    assert info.has_close is True
    assert info.close_node is not None and info.close_rect is not None
    assert info.candidate_index == 0
    assert info.question is not None and info.question == question.stem
    # 判断题规则策略：选「对」（真机这道题的答案是 A 对）
    assert select_rule_targets(info) == (0,)
    # 指纹稳定（上层据此做「同一题不重复点」去重）
    assert info.signature.startswith("judge|")


def test_parse_snapshot_rejects_bad_payloads() -> None:
    """found=false / 乱类型 / 坏候选：一律不误报，坏候选只丢自己。"""
    assert parse_snapshot(None) == ()
    assert parse_snapshot([1, 2, 3]) == ()
    assert parse_snapshot({"found": False}) == ()
    assert parse_snapshot({"found": True, "candidates": "坏值"}) == ()
    assert parse_snapshot({"found": True, "candidates": [{"nodes": "坏"}, {}]}) == ()
    assert parse_quiz_snapshot({"found": True, "candidates": [{"nodes": "坏"}]}) is None


def test_parse_quiz_snapshot_ignores_plain_dialog() -> None:
    """学前必读之类的普通 .el-dialog 不能被误判成弹题（否则会乱点页面）。"""
    page = FakeQuizPage(
        '<div class="el-dialog"><p class="tips">学前必读：请先阅读课程须知</p>'
        '<button>确定</button></div>'
    )
    assert parse_quiz_snapshot(_payload_of(page)) is None


def test_legacy_topic_title_selector_is_still_a_candidate() -> None:
    """spec 的 .topic-title（真机 0 命中）只当老结构回滚兜底，仍保留在候选表里。"""
    assert QUIZ_TOPIC_TITLE_SELECTOR in QUIZ_CANDIDATE_SELECTORS
    assert "提交作答" in quiz_module.QUIZ_SUBMIT_TEXTS

# =============================================================================
# 2. 探测：真机结构 / 合成结构 / 降级
# =============================================================================


async def test_detect_quiz_parses_synthetic_structures() -> None:
    single = await quiz_of(FakeQuizPage(SINGLE_CHOICE_HTML))
    assert single.kind is QuizKind.SINGLE
    assert single.option_texts == ("A、逻辑回归", "B、生成对抗网络")
    assert single.is_ai_practice is False
    assert single.has_submit is True

    multiple = await quiz_of(FakeQuizPage(MULTIPLE_CHOICE_HTML))
    assert multiple.kind is QuizKind.MULTIPLE
    assert multiple.option_texts == ("A. 线性回归", "B. 决策树")

    judge = await quiz_of(FakeQuizPage(JUDGE_HTML))
    assert judge.kind is QuizKind.JUDGE
    assert select_rule_targets(judge) == (1,)  # 「正确」= 第 1 个


async def test_detect_quiz_degrades_without_page_support() -> None:
    """没有弹题 / 页面不支持 evaluate：都返回 None，不抛异常（播放层按无弹题继续）。"""
    assert await detect_quiz(FakeQuizPage(present=False)) is None
    assert await detect_quiz(object()) is None

    class ExplodingPage:
        async def evaluate(self, expression: str, arg: object = None) -> object:
            raise RuntimeError("页面还没 load 完")

        def locator(self, selector: str) -> object:
            raise AssertionError("不该走到 locator")

    assert await detect_quiz(ExplodingPage()) is None

# =============================================================================
# 3. 策略（T23）：两种弹题都默认真实鼠标作答 + 提交；关闭只作显式可选的兜底
# =============================================================================


async def test_ai_practice_answers_directly_without_any_close_click() -> None:
    """T23：AI 随堂练习**一次关闭点击都不做**，直接真实鼠标作答 + 提交后弹层消失。

    真机 2026-12-16 12:10：4 种关闭策略 × 2 轮共 8 次点击全部无效，而且点击触发平台重绘、
    把选项句柄捣碎。即使关闭按钮「看起来能点」，也不许再试（这条用例的 close_works 默认为真）。
    """
    page = FakeQuizPage(AI_PRACTICE_HTML)
    quiz = await quiz_of(page)

    result = await answer_quiz(page, quiz, **FAST)

    assert result.status is QuizStatus.ANSWERED
    assert result.ok is True and result.needs_human is False
    assert result.dismissed is False
    assert "作答" in result.reason
    assert page.present is False
    # 关键断言：关闭点击 = 0（close-box / icon / Escape / 遮罩全部不碰）
    assert page.close_clicks == 0
    assert page.close_sources == []
    assert page.key_presses == []
    assert page.mask_clicks == 0
    assert page.option_clicks == [0]  # 判断题选「对」
    assert page.submit_clicks == 1
    assert_no_synthetic_clicks(page)


async def test_ai_practice_never_reloads_even_with_reload_callback() -> None:
    """AI 练习直接作答：即使给了 reload_resume，也不会走「关闭失败 → 重载」那条路。"""
    page = FakeQuizPage(AI_PRACTICE_HTML)
    quiz = await quiz_of(page)
    calls: list[str] = []

    async def reload_resume() -> bool:
        calls.append("reload")
        await page.reload()
        return True

    result = await answer_quiz(page, quiz, reload_resume=reload_resume, **FAST)

    assert result.status is QuizStatus.ANSWERED
    assert calls == []
    assert page.reload_calls == 0
    assert page.close_clicks == 0
    assert page.option_clicks == [0]
    assert page.submit_clicks == 1
    assert_no_synthetic_clicks(page)


async def test_option_node_redrawn_before_click_is_reprobed_then_succeeds() -> None:
    """T23 重绘场景：第一次点选前节点已失效（平台重绘）→ 重新探测拿新句柄后成功。"""
    page = FakeQuizPage(AI_PRACTICE_HTML, redraw_before_click=1)
    quiz = await quiz_of(page)

    result = await answer_quiz(page, quiz, **FAST)

    assert result.status is QuizStatus.ANSWERED
    assert page.redraw_count == 1
    assert page.option_clicks == [0]  # 失效那次没有真的点下去，重新探测后只成功点了一次
    assert page.submit_clicks == 1
    assert page.close_clicks == 0
    assert page.present is False
    assert_no_synthetic_clicks(page)


async def test_persistent_redraw_reports_stale_instead_of_crashing() -> None:
    """平台一直重绘（每次命中测试都失效）→ STALE：重新探测 N 次后明确失败，不假装成功。"""
    page = FakeQuizPage(AI_PRACTICE_HTML, redraw_before_click=99)
    quiz = await quiz_of(page)

    result = await answer_quiz(page, quiz, **FAST)

    assert result.status is QuizStatus.STALE
    assert "STALE" in result.reason
    assert result.needs_human is True
    assert page.option_clicks == []  # 一次都没真的点下去
    assert page.submit_clicks == 0
    assert page.close_clicks == 0
    assert page.redraw_count >= QUIZ_REPROBE_ATTEMPTS
    assert_no_synthetic_clicks(page)


async def test_redraw_that_removes_options_reports_redrawn() -> None:
    """重绘后弹层还在、选项却全没了 → REDRAWN（不闷头点旧节点，也不假装成功）。"""
    page = FakeQuizPage(
        ORDINARY_QUIZ_WITH_CLOSE_HTML,
        redraw_before_click=1,
        redraw_html=UNPARSEABLE_QUIZ_HTML,
    )
    quiz = await quiz_of(page)

    result = await answer_quiz(page, quiz, **FAST)

    assert result.status is QuizStatus.REDRAWN
    assert "REDRAWN" in result.reason
    assert page.option_clicks == []
    assert page.submit_clicks == 0
    assert page.close_clicks == 0  # 默认不关闭
    assert_no_synthetic_clicks(page)


async def test_submit_button_redrawn_before_click_is_reprobed_then_succeeds() -> None:
    """提交：点提交前按钮句柄失效 → 重新定位提交按钮再点，成功提交一次。"""
    page = FakeQuizPage(AI_PRACTICE_HTML, redraw_before_submit=1)
    quiz = await quiz_of(page)

    result = await answer_quiz(page, quiz, **FAST)

    assert result.status is QuizStatus.ANSWERED
    assert page.submit_clicks == 1
    assert page.present is False
    assert page.close_clicks == 0
    assert_no_synthetic_clicks(page)


async def test_ai_practice_without_close_button_answers_directly() -> None:
    """AI 练习但没找到关闭按钮 → 不用关闭（原因写清楚），直接作答。"""
    # AI 随堂练习但没有关闭按钮：有选项 + 提交，验证「退到作答」
    page = FakeQuizPage(
        '<div class="ai-test-question-wrapper"><div class="header-box">'
        '<div class="right-box"><p class="tit">AI随堂练习</p></div></div>'
        '<div class="ques"><div class="item">'
        '<div class="row"><span class="type">1、[判断题] </span>'
        '<span class="question">没有关闭按钮的判断题</span></div>'
        '<div class="options">'
        '<div class="option"><span class="class-question-select">A</span>'
        '<span class="answer">对</span></div>'
        '<div class="option"><span class="class-question-select">B</span>'
        '<span class="answer">错</span></div>'
        "</div></div></div>"
        '<div class="submit-footer"><div class="submit-btn">'
        '<span class="submits">提交作答</span></div></div></div>'
    )
    quiz = await quiz_of(page)
    assert quiz.is_ai_practice is True
    assert quiz.has_close is False

    result = await answer_quiz(page, quiz, **FAST)

    assert result.status is QuizStatus.ANSWERED
    assert page.close_clicks == 0  # 没有 .close-box / svg，关闭按钮一次都没点
    assert page.option_clicks == [0]
    assert page.submit_clicks == 1
    assert "作答" in result.reason
    assert_no_synthetic_clicks(page)


async def test_non_ai_quiz_answers_directly_by_default() -> None:
    """T23 默认口径：非 AI 弹题也直接作答，关闭点击 = 0（即使它有可点的关闭按钮）。"""
    page = FakeQuizPage(ORDINARY_QUIZ_WITH_CLOSE_HTML)
    quiz = await quiz_of(page)
    assert quiz.is_ai_practice is False
    assert quiz.has_close is True  # 有关闭按钮，但默认不点它

    result = await answer_quiz(page, quiz, **FAST)

    assert result.status is QuizStatus.ANSWERED
    assert page.close_clicks == 0
    assert page.close_sources == []
    assert page.key_presses == []
    assert page.mask_clicks == 0
    assert page.option_clicks == [0]
    assert page.submit_clicks == 1
    assert page.present is False
    assert_no_synthetic_clicks(page)


async def test_prefer_close_non_ai_true_tries_close_first() -> None:
    """prefer_close_non_ai=True：普通弹题恢复「先关闭」，关掉就不作答（四级策略保留）。"""
    page = FakeQuizPage(ORDINARY_QUIZ_WITH_CLOSE_HTML)
    quiz = await quiz_of(page)
    close_rect = quiz.close_rect
    assert close_rect is not None

    result = await answer_quiz(page, quiz, prefer_close_non_ai=True, **FAST)

    assert result.status is QuizStatus.DISMISSED
    assert result.dismissed is True
    assert page.close_sources == ["close-box"]
    assert page.option_clicks == [] and page.submit_clicks == 0
    click_x, click_y = page.clicks[0]
    assert close_rect[0] <= click_x <= close_rect[0] + close_rect[2]
    assert close_rect[1] <= click_y <= close_rect[1] + close_rect[3]
    assert_no_synthetic_clicks(page)


async def test_ordinary_quiz_answers_directly() -> None:
    """普通弹题（非 AI 练习）：直接真实鼠标点第一个选项 + 提交。"""
    page = FakeQuizPage(SINGLE_CHOICE_HTML)
    quiz = await quiz_of(page)

    result = await answer_quiz(page, quiz, **FAST)

    assert result.status is QuizStatus.ANSWERED
    assert result.ok is True and result.dismissed is False
    assert result.selected == (0,)
    assert page.option_clicks == [0]
    assert page.submit_clicks == 1
    assert page.close_clicks == 0
    assert page.present is False
    assert_no_synthetic_clicks(page)
    assert page.clicks  # 每次点击都是真实鼠标坐标
    for point in page.clicks:
        assert page.node_at(*point) is not None, f"点击坐标 {point} 没落在任何可点节点上"


async def test_judge_quiz_picks_true_option() -> None:
    page = FakeQuizPage(JUDGE_HTML)
    result = await answer_quiz(page, await quiz_of(page), **FAST)
    assert result.status is QuizStatus.ANSWERED
    assert result.selected == (1,)
    assert page.option_clicks == [1]


async def test_multiple_choice_selects_all() -> None:
    page = FakeQuizPage(MULTIPLE_CHOICE_HTML)
    result = await answer_quiz(page, await quiz_of(page), **FAST)
    assert result.status is QuizStatus.ANSWERED
    assert result.selected == (0, 1)
    assert page.option_clicks == [0, 1]
    assert page.submit_clicks == 1


async def test_multi_question_selects_one_per_question_then_submits_once() -> None:
    """多题：每题各点一个（全局序号 0、2），最后只提交一次。"""
    page = FakeQuizPage(MULTI_QUESTION_HTML)
    quiz = await quiz_of(page)
    assert len(quiz.questions) == 2
    assert select_rule_targets(quiz) == (0, 2)

    result = await answer_quiz(page, quiz, **FAST)

    assert result.status is QuizStatus.ANSWERED
    assert page.option_clicks == [0, 2]
    assert page.submit_clicks == 1
    assert_no_synthetic_clicks(page)

# =============================================================================
# 3b. T21：异步内容就绪 / 四级关闭策略 / 关闭失败重载续播 / 严格容器作用域
# =============================================================================


def test_t21_empty_content_fixture_is_new_machine_evidence() -> None:
    """10:09 真机 fixture：容器在、.ques 是空的、关闭按钮和提交按钮都在（内容异步加载）。"""
    assert EMPTY_CONTENT_PATH.is_file()
    assert 'class="ai-test-question-wrapper"' in AI_EMPTY_CONTENT_HTML
    assert 'class="ques"></div>' in AI_EMPTY_CONTENT_HTML
    assert 'class="close-box"' in AI_EMPTY_CONTENT_HTML
    assert "icon-close" in AI_EMPTY_CONTENT_HTML
    assert "提交作答" in AI_EMPTY_CONTENT_HTML
    # 容器里没有任何选项（内容还没加载）
    assert "class=\"option\"" not in AI_EMPTY_CONTENT_HTML
    assert "class=\"item\"" not in AI_EMPTY_CONTENT_HTML


async def test_parse_is_strictly_scoped_inside_container() -> None:
    """容器内 0 选项、容器外 4 个 → 仍判无选项（解析/计数严格限定容器内部）。"""
    page = FakeQuizPage(AI_PAGE_WITH_OUTSIDE_OPTIONS)
    quiz = await detect_quiz(page)
    assert quiz is not None
    assert quiz.is_ai_practice is True
    # 容器内没有题也没有选项：整页那 4 个 .options .option 全在容器外面
    assert quiz.questions == ()
    assert quiz.options == ()
    # 容器内计数 = 0（不是整页的 4）
    assert await container_content_counts(page, quiz) == (0, 0)
    # 链式 locator 的作用域就是容器内部（T21 的解析口径）
    assert await page.locator(".ai-test-question-wrapper").locator(".options .option").count() == 0
    assert await page.locator(".options .option").count() == 4  # 整页确实是 4 个
    hits, _ = await quiz_module.count_quiz_selector_hits(page, (".options .option",))
    assert hits[".options .option"] == 4


async def test_detect_waits_for_async_content_then_parses() -> None:
    """未就绪 → 等待（虚拟时钟）→ 就绪后重新解析出 1 题 2 选项。"""
    clock = FakeClock()
    page = FakeQuizPage(
        AI_EMPTY_CONTENT_HTML,
        ready_html=AI_PRACTICE_HTML,
        content_ready_after=4,  # 第 4 次容器内计数查询后才把内容渲染出来
    )
    quiz = await detect_quiz(
        page,
        wait_ready=True,
        ready_wait_s=QUIZ_READY_WAIT_S,
        poll_s=0.5,
        clock=clock.now,
        sleep=clock.sleep,
    )

    assert quiz is not None
    assert quiz.content_ready is True
    assert quiz.container_item_count == 1
    assert quiz.container_option_count == 2
    assert quiz.kind is QuizKind.JUDGE
    assert len(quiz.questions) == 1 and len(quiz.options) == 2
    assert clock.now() > 0.0  # 真的等过（不是抢跑）
    assert page.content_polls >= page.content_ready_after


async def test_detect_reports_content_not_ready_then_answer_needs_human() -> None:
    """内容一直不就绪：content_ready=False；T23 不再关闭，所以作答只能是 NEED_HUMAN。"""
    clock = FakeClock()
    page = FakeQuizPage(AI_EMPTY_CONTENT_HTML)
    quiz = await detect_quiz(
        page,
        wait_ready=True,
        ready_wait_s=0.2,
        poll_s=0.05,
        clock=clock.now,
        sleep=clock.sleep,
    )
    assert quiz is not None
    assert quiz.content_ready is False
    assert quiz.container_item_count == 0 and quiz.container_option_count == 0
    assert quiz.options == ()
    assert clock.now() >= 0.2  # 等满上限才放弃

    result = await answer_quiz(page, quiz, **FAST)
    assert result.status is QuizStatus.NEED_HUMAN
    assert "选项" in result.reason
    assert page.close_clicks == 0  # T23：AI 练习不再尝试关闭
    assert_no_synthetic_clicks(page)


async def test_close_strategy_close_box_center() -> None:
    """策略 a：点 .close-box 的几何中心（仅显式开启关闭的普通弹题走这条路径）。"""
    page = FakeQuizPage(ORDINARY_QUIZ_WITH_CLOSE_HTML)
    quiz = await quiz_of(page)
    box = page.query_nodes(".close-box")[0].rect

    result = await answer_quiz(page, quiz, prefer_close_non_ai=True, **FAST)

    assert result.status is QuizStatus.DISMISSED
    assert page.close_sources == ["close-box"]
    click_x, click_y = page.clicks[0]
    assert box[0] <= click_x <= box[0] + box[2]
    assert box[1] <= click_y <= box[1] + box[3]
    assert_no_synthetic_clicks(page)


async def test_close_strategy_icon_when_close_box_ignored() -> None:
    """策略 b：.close-box 点了没反应 → 点 svg.icon-close 中心。"""
    page = FakeQuizPage(ORDINARY_QUIZ_WITH_CLOSE_HTML, close_modes=frozenset({"icon"}))
    quiz = await quiz_of(page)

    result = await answer_quiz(page, quiz, prefer_close_non_ai=True, **FAST)

    assert result.status is QuizStatus.DISMISSED
    assert page.close_sources == ["close-box", "icon"]
    assert page.key_presses == []  # 没用到 Escape（第二级就成功了）
    assert_no_synthetic_clicks(page)


async def test_close_strategy_escape_when_clicks_ignored() -> None:
    """策略 c：两级点击都无效 → 按 Escape（真实按键）。"""
    page = FakeQuizPage(
        ORDINARY_QUIZ_WITH_CLOSE_HTML, close_modes=frozenset(), escape_closes=True
    )
    quiz = await quiz_of(page)

    result = await answer_quiz(page, quiz, prefer_close_non_ai=True, **FAST)

    assert result.status is QuizStatus.DISMISSED
    assert page.close_sources == ["close-box", "icon"]
    assert page.key_presses == ["Escape"]
    assert page.mask_clicks == 0  # 没走到第四级
    assert_no_synthetic_clicks(page)


async def test_close_strategy_mask_when_all_else_ignored() -> None:
    """策略 d：点击无效且 Escape 无效 → 点容器外遮罩（视口边缘、避开容器矩形）。"""
    page = FakeQuizPage(
        ORDINARY_QUIZ_WITH_CLOSE_HTML, close_modes=frozenset(), mask_closes=True
    )
    quiz = await quiz_of(page)
    container = quiz.container_rect
    assert container is not None

    result = await answer_quiz(page, quiz, prefer_close_non_ai=True, **FAST)

    assert result.status is QuizStatus.DISMISSED
    assert page.close_sources == ["close-box", "icon"]
    assert page.key_presses == ["Escape"]
    assert page.mask_clicks == 1
    point = page.mask_points[0]
    x, y, width, height = container
    assert not (x <= point[0] <= x + width and y <= point[1] <= y + height)
    assert_no_synthetic_clicks(page)


async def test_close_all_failed_reloads_and_reactivates() -> None:
    """（显式开启关闭的普通弹题）四级 × 两轮全失败 → 重载课程页 + 重新激活续播。"""
    page = FakeQuizPage(ORDINARY_QUIZ_WITH_CLOSE_HTML, close_modes=frozenset())
    quiz = await quiz_of(page)
    calls: list[str] = []

    async def reload_resume() -> bool:
        calls.append("reload")
        await page.reload()
        calls.append("activate")
        return True

    result = await answer_quiz(
        page, quiz, prefer_close_non_ai=True, reload_resume=reload_resume, **FAST
    )

    assert result.status is QuizStatus.RELOAD_RESUMED
    assert result.ok is True and result.reloaded is True
    assert calls == ["reload", "activate"]
    assert page.reload_calls == 1
    # 关闭是四级 × 两轮，才轮到重载
    assert page.close_sources == ["close-box", "icon"] * QUIZ_CLOSE_ROUNDS
    assert page.key_presses == ["Escape"] * QUIZ_CLOSE_ROUNDS
    assert page.mask_clicks == QUIZ_CLOSE_ROUNDS
    # 重载成功后不再盲目作答/提交
    assert page.option_clicks == [] and page.submit_clicks == 0
    assert "重载" in result.reason
    assert_no_synthetic_clicks(page)


async def test_close_all_failed_reload_still_present_goes_human() -> None:
    """重载后弹层仍在 → 转人工（不再盲目作答，也不再重载第二次）。"""
    page = FakeQuizPage(
        ORDINARY_QUIZ_WITH_CLOSE_HTML, close_modes=frozenset(), reload_clears=False
    )
    quiz = await quiz_of(page)
    reloads: list[int] = []

    async def reload_resume() -> bool:
        reloads.append(1)
        await page.reload()
        return True

    result = await answer_quiz(
        page, quiz, prefer_close_non_ai=True, reload_resume=reload_resume, **FAST
    )

    assert result.status is QuizStatus.NEED_HUMAN
    assert result.needs_human is True
    assert len(reloads) == 1 and page.reload_calls == 1
    assert "重载" in result.reason and "转人工" in result.reason
    assert page.option_clicks == [] and page.submit_clicks == 0


async def test_reload_failure_reprobes_then_answers() -> None:
    """重载能力返回 False → 回到作答前重新探测弹层，再走作答（T23）。"""
    page = FakeQuizPage(ORDINARY_QUIZ_WITH_CLOSE_HTML, close_modes=frozenset())
    quiz = await quiz_of(page)
    probes: list[int] = []

    async def reload_resume() -> bool:
        probes.append(1)
        return False

    result = await answer_quiz(
        page, quiz, prefer_close_non_ai=True, reload_resume=reload_resume, **FAST
    )

    assert result.status is QuizStatus.ANSWERED
    assert probes == [1]
    assert page.option_clicks == [0]  # 重新探测后仍然能点中最新句柄
    assert page.submit_clicks == 1
    assert "关闭失败" in result.reason and "作答" in result.reason
    assert_no_synthetic_clicks(page)


async def test_capture_quiz_records_content_not_ready(tmp_path) -> None:
    """dump 的 meta 要能一眼看出「内容没就绪」：content_ready=false + 容器内 0/0。"""
    page = FakeQuizPage(AI_EMPTY_CONTENT_HTML)
    dump = await capture_quiz(page, tmp_path / "quiz-empty")

    meta = json.loads(dump.meta_path.read_text(encoding="utf-8"))
    assert meta["schema"] == "lumina.quiz/2"
    assert meta["is_ai_practice"] is True
    assert meta["content_ready"] is False
    assert meta["container_counts"] == {"items": 0, "options": 0}
    assert any("异步" in warning for warning in meta["warnings"])
    assert meta["options"] == []


def test_t21_strategy_and_timeout_constants_are_finite() -> None:
    """关闭策略顺序与上限是生产默认值（不是 0 / 不是 None，顺序固定）。"""
    assert QUIZ_CLOSE_STRATEGIES == ("close-box", "close-icon", "escape", "mask")
    assert QUIZ_CLOSE_STEP_TIMEOUT_S == 2.0
    assert QUIZ_CLOSE_ROUNDS == 2
    assert QUIZ_READY_SELECTORS == (".ques .item", ".options .option")
    assert QUIZ_READY_WAIT_S == 8.0
    assert PlaybackConfig().quiz_ready_wait_s == 8.0

# =============================================================================
# 4. 点击失败路径：命中被遮挡 / 点完没选中 / 没有提交入口 / 弹层不消失
# =============================================================================


async def test_click_blocked_by_overlay_reports_blocked_without_clicking() -> None:
    """命中测试发现点击点被遮罩挡住 → CLICK_BLOCKED，且一次鼠标都没点（不白点）。"""
    page = FakeQuizPage(SINGLE_CHOICE_HTML, covered=True)
    quiz = await quiz_of(page)

    result = await answer_quiz(page, quiz, **FAST)

    assert result.status is QuizStatus.CLICK_BLOCKED
    assert "遮挡" in result.reason
    assert "el-overlay-dialog" in result.reason
    assert page.clicks == []
    assert page.option_clicks == []
    assert page.submit_clicks == 0
    assert page.present is True
    assert_no_synthetic_clicks(page)


async def test_selection_state_invisible_is_still_answered(
    caplog: Any,
) -> None:
    """T24 真机事实：点完读不到 selected 态（平台用样式表达选中）也照样作答成功。

    真机 2026-12-16 13:14：日志判「点选选项 0（A、对）3 次后仍然是未选中状态（平台没接收
    这次点击）」，可同一时刻用户截图里 A 已经变成选中样式（蓝色圆点）——平台用样式/伪元素
    表达选中，class 不变、aria/checked 也读不到。T24 成功判据 = **提交 + 弹层消失**，
    选中态读数只写进日志/dump 的 info 字段，绝不再当作失败理由。
    """
    page = FakeQuizPage(SINGLE_CHOICE_HTML, selectable=False)
    with caplog.at_level(logging.INFO, logger="core.playback.quiz"):
        result = await answer_quiz(page, await quiz_of(page), **FAST)

    assert result.status is QuizStatus.ANSWERED
    assert result.ok is True
    assert page.option_clicks == [0]  # 只点一次：不再为「读不到选中态」反复点
    assert page.submit_clicks == 1
    assert page.present is False
    # 选中态读数只进日志 info（诊断用），不进失败理由
    assert any("选中态读数" in record.getMessage() for record in caplog.records)
    assert "未选中" not in result.reason
    assert_no_synthetic_clicks(page)


async def test_click_mouse_error_returns_click_failed() -> None:
    page = FakeQuizPage(SINGLE_CHOICE_HTML, click_error=RuntimeError("元素被遮罩挡住"))
    result = await answer_quiz(page, await quiz_of(page), **FAST)
    assert result.status is QuizStatus.CLICK_FAILED
    assert "元素被遮罩挡住" in result.reason
    assert page.submit_clicks == 0


async def test_page_without_mouse_refuses_to_click() -> None:
    """页面没有 mouse 能力时**拒绝**合成点击（真机会被平台拦），返回明确失败。"""
    page = FakeQuizPage(SINGLE_CHOICE_HTML)
    quiz = await quiz_of(page)
    del page.mouse  # 模拟「拿不到真实鼠标能力」

    result = await answer_quiz(page, quiz, **FAST)

    assert result.status is QuizStatus.CLICK_FAILED
    assert "mouse" in result.reason
    assert page.synthetic_clicks == 0
    assert page.option_clicks == []


async def test_no_options_returns_need_human_and_dumps(tmp_path) -> None:
    """解析不到选项：NEED_HUMAN + 立刻 dump（这是定选择器最需要的证据）。"""
    page = FakeQuizPage(AI_EMPTY_HTML)
    quiz = await quiz_of(page)
    assert quiz.options == ()
    dump_dir = tmp_path / "quiz-nope"

    result = await answer_quiz(page, quiz, dump_dir=dump_dir, **FAST)

    assert result.status is QuizStatus.NEED_HUMAN
    assert "选项" in result.reason
    assert result.dump_dir == dump_dir
    assert (dump_dir / "quiz.html").is_file()
    assert (dump_dir / "meta.json").is_file()
    assert (dump_dir / "visible-text.txt").is_file()
    assert page.option_clicks == []
    assert page.submit_clicks == 0
    assert_no_synthetic_clicks(page)


async def test_missing_submit_and_overlay_stays_returns_submit_failed() -> None:
    """没有提交按钮、弹层也不自己消失：SUBMIT_FAILED（明确说没有提交入口）。"""
    page = FakeQuizPage(NO_SUBMIT_HTML)
    quiz = await quiz_of(page)
    assert quiz.has_submit is False

    result = await answer_quiz(page, quiz, **FAST)

    assert result.status is QuizStatus.SUBMIT_FAILED
    assert "提交" in result.reason
    assert page.present is True
    assert page.submit_clicks == 0


async def test_submit_but_overlay_not_dismissed_returns_not_dismissed() -> None:
    """提交两次（首次 + 重试 1 次）弹层都不消失 → NOT_DISMISSED，且等待有上限（不挂死）。"""
    page = FakeQuizPage(SINGLE_CHOICE_HTML, dismiss_on_submit=False)
    started = time.perf_counter()

    result = await answer_quiz(page, await quiz_of(page), **FAST)

    elapsed = time.perf_counter() - started
    assert result.status is QuizStatus.NOT_DISMISSED
    assert "没有消失" in result.reason
    assert page.submit_clicks == QUIZ_SUBMIT_ATTEMPTS  # 首次 + 重试 1 次，有上限
    assert page.present is True
    assert elapsed < 1.0


async def test_submit_retried_once_when_overlay_not_dismissed() -> None:
    """T24：第一次提交后弹层没消失 → 重新探测并重试提交 1 次；第二次消失 = ANSWERED。"""
    page = FakeQuizPage(SINGLE_CHOICE_HTML, submit_dismiss_after=2)
    result = await answer_quiz(page, await quiz_of(page), **FAST)

    assert result.status is QuizStatus.ANSWERED
    assert result.ok is True
    assert page.submit_clicks == 2  # 首次没消失 + 重试一次
    assert page.present is False
    assert "提交 2 次" in result.reason
    assert_no_synthetic_clicks(page)


async def test_submit_twice_still_present_goes_human() -> None:
    """T24：两次提交后弹层仍在 → NOT_DISMISSED（转人工），不假装成功。"""
    page = FakeQuizPage(SINGLE_CHOICE_HTML, submit_dismiss_after=99)
    result = await answer_quiz(page, await quiz_of(page), **FAST)

    assert result.status is QuizStatus.NOT_DISMISSED
    assert result.needs_human is True
    assert page.submit_clicks == QUIZ_SUBMIT_ATTEMPTS
    assert page.present is True
    assert "没有消失" in result.reason
    assert_no_synthetic_clicks(page)


async def test_submit_mouse_error_returns_submit_failed() -> None:
    page = FakeQuizPage(SINGLE_CHOICE_HTML, submit_error=RuntimeError("按钮被禁用"))
    result = await answer_quiz(page, await quiz_of(page), **FAST)
    assert result.status is QuizStatus.SUBMIT_FAILED
    assert "按钮被禁用" in result.reason
    assert page.submit_clicks == 1


async def test_non_rule_strategies_go_straight_to_human() -> None:
    """ai 未接入 / None / 未知策略：都不点任何东西，直接 NEED_HUMAN。"""
    for strategy in ("ai", None, "magic"):
        page = FakeQuizPage(SINGLE_CHOICE_HTML)
        result = await answer_quiz(
            page, await quiz_of(page), strategy=strategy, **FAST
        )
        assert result.status is QuizStatus.NEED_HUMAN
        assert result.reason
        assert page.clicks == []
        assert page.option_clicks == []
        assert page.submit_clicks == 0
        assert page.present is True

# =============================================================================
# 4.5 T26：提交后留在反馈页 → 显式点 × 关闭（真机答错场景）
# =============================================================================


async def test_wrong_answer_feedback_page_closed_with_real_click() -> None:
    """答错留在反馈页（按钮「已提交」禁用）→ 真实鼠标点 × 关掉 = ANSWERED_WITH_CLOSE。

    真机 2026-12-16 13:50：第一次提交后 10s 弹层没消失，重新探测按钮已变「已提交」，
    再点提交是无效点击，白等 35s 靠用户手动点 ×。T26 的正确路径：提交 1 次 + 关闭 1 次。
    """
    page = FakeQuizPage(
        AI_PRACTICE_HTML,
        dismiss_on_submit=False,
        submit_settles=True,
        feedback_html=WRONG_ANSWER_FEEDBACK_HTML,
    )
    quiz = await quiz_of(page)
    # 虚拟时钟：等待只推进假时间，不真的睡（整条「提交 → 等 4s 自动关 → 点 ×」都是上限内的短等待）。
    clock = FakeClock()
    started = time.perf_counter()

    result = await answer_quiz(page, quiz, clock=clock.now, sleep=clock.sleep, **FAST)

    assert time.perf_counter() - started < 1.0
    assert clock.now() <= 1.0
    assert result.status is QuizStatus.ANSWERED_WITH_CLOSE
    assert result.ok is True and result.needs_human is False
    assert result.closed_after_answer is True
    assert result.dismissed is False
    assert page.submit_clicks == 1  # 不再对「已提交」禁用按钮做无效重试
    assert page.close_clicks == 1  # 只点一次 ×
    assert page.close_sources == ["close-box"]
    assert page.present is False
    assert "平台已收下答案" in result.reason
    assert "回答错误" in result.reason
    assert "正确答案: C" in result.reason
    assert_no_synthetic_clicks(page)


async def test_correct_answer_auto_dismiss_needs_no_close_click() -> None:
    """答对时平台自己关弹层 → ANSWERED，一次关闭点击都不做（真机答对场景）。"""
    page = FakeQuizPage(AI_PRACTICE_HTML)

    result = await answer_quiz(page, await quiz_of(page), **FAST)

    assert result.status is QuizStatus.ANSWERED
    assert result.ok is True
    assert "自动消失" in result.reason
    assert page.submit_clicks == 1
    assert page.close_clicks == 0
    assert page.present is False
    assert_no_synthetic_clicks(page)


async def test_submit_not_accepted_keeps_retry_submit_branch() -> None:
    """提交按钮仍是「提交作答」可点（第一次没被平台接受）→ 保留重试提交 1 次。"""
    page = FakeQuizPage(SINGLE_CHOICE_HTML, submit_dismiss_after=2)

    result = await answer_quiz(page, await quiz_of(page), **FAST)

    assert result.status is QuizStatus.ANSWERED
    assert page.submit_clicks == 2
    assert page.close_clicks == 0
    assert "提交 2 次" in result.reason
    assert_no_synthetic_clicks(page)


async def test_feedback_page_close_twice_failed_goes_human() -> None:
    """平台已收下答案但点关闭两次都无效 → NOT_DISMISSED（转人工），不假装成功。"""
    page = FakeQuizPage(
        AI_PRACTICE_HTML,
        dismiss_on_submit=False,
        submit_settles=True,
        feedback_html=WRONG_ANSWER_FEEDBACK_HTML,
        close_modes=frozenset(),  # 点了没反应（真机 T21 的关闭无效场景）
    )

    result = await answer_quiz(page, await quiz_of(page), **FAST)

    assert result.status is QuizStatus.NOT_DISMISSED
    assert result.needs_human is True
    assert page.submit_clicks == 1
    assert page.close_clicks == QUIZ_POST_SUBMIT_CLOSE_ATTEMPTS == 2
    assert page.present is True
    assert "反馈页" in result.reason
    assert "回答错误" in result.reason
    assert_no_synthetic_clicks(page)


def test_parse_quiz_feedback_variants() -> None:
    """反馈解析：回答错误 / 回答正确 / 正确答案 X（字母、对错、没有反馈）。"""
    assert parse_quiz_feedback("回答错误 正确答案: C") == ("回答错误 正确答案: C", "C")
    assert parse_quiz_feedback("回答正确") == ("回答正确", None)
    assert parse_quiz_feedback("回答错误 正确答案：对") == ("回答错误 正确答案：对", "对")
    assert parse_quiz_feedback("") == ("", None)
    assert parse_quiz_feedback("1、[判断题] 平台不会生成新样本") == ("", None)


def test_parse_quiz_feedback_from_container_text() -> None:
    """反馈块在容器里 → 解析进 QuizInfo（feedback_text / correct_answer 两个字段）。"""
    page = FakeQuizPage(QUIZ_WITH_FEEDBACK_HTML)

    info = parse_quiz_snapshot(_payload_of(page))

    assert info is not None
    assert info.feedback_text == "回答错误 正确答案: C"
    assert info.correct_answer == "C"
    # 还没提交：按钮仍是可点的「提交」（禁用态只有提交后才会出现）
    assert info.submit_disabled is False


async def test_capture_quiz_records_feedback_fields(tmp_path) -> None:
    """dump meta 带 feedback_text / correct_answer（统计规则作答准确率用）。"""
    page = FakeQuizPage(QUIZ_WITH_FEEDBACK_HTML)

    dump = await capture_quiz(page, tmp_path / "quiz-feedback")

    meta = json.loads(dump.meta_path.read_text(encoding="utf-8"))
    assert meta["feedback_text"] == "回答错误 正确答案: C"
    assert meta["correct_answer"] == "C"
    assert meta["submit_disabled"] is False


def test_t26_strategy_constants() -> None:
    """T26 口径：自动消失上限 4s、关闭重试 1 次（首次 + 重试）、「已提交」是收题证据。"""
    assert QUIZ_POST_SUBMIT_AUTO_DISMISS_S == 4.0
    assert QUIZ_POST_SUBMIT_CLOSE_ATTEMPTS == 2
    assert QUIZ_SUBMIT_DONE_TEXTS == ("已提交",)


# =============================================================================
# 5. DOM 采集：产物结构 / 脱敏 / 容错
# =============================================================================


async def test_capture_quiz_writes_expected_files(tmp_path) -> None:
    page = FakeQuizPage(AI_PRACTICE_HTML)
    dump = await capture_quiz(page, tmp_path / "quiz-1", note="T18 真机 fixture")

    assert dump.out_dir == tmp_path / "quiz-1"
    assert dump.html_path.is_file()
    assert dump.screenshot_path is not None and dump.screenshot_path.is_file()
    assert dump.visible_text_path.is_file()
    assert dump.meta_path.is_file()

    meta = json.loads(dump.meta_path.read_text(encoding="utf-8"))
    assert meta["schema"] == "lumina.quiz/2"
    assert meta["note"] == "T18 真机 fixture"
    # T21：内容就绪 + 容器内计数（严格限定容器，不是整页命中数）
    assert meta["content_ready"] is True
    assert meta["container_counts"] == {"items": 1, "options": 2}
    assert meta["ready_wait_s"] == QUIZ_READY_WAIT_S
    assert meta["kind"] == "judge"
    assert meta["is_ai_practice"] is True
    assert meta["ai_title"] == "AI随堂练习"
    assert meta["matched_selector"] == QUIZ_MEASURED_CONTAINER_SELECTOR
    assert meta["has_submit"] is True
    assert meta["submit_text"] == "提交作答"
    assert meta["has_close"] is True
    assert "经典设计" in (meta["question"] or "")
    assert [option["text"] for option in meta["options"]] == ["A、对", "B、错"]
    # 候选表里的每个选择器都要有命中数（定选择器时一眼看出哪个 0 命中）
    for selector in QUIZ_CANDIDATE_SELECTORS:
        assert selector in meta["selector_hits"]
    for selector in QUIZ_AI_CONTAINER_SELECTORS:
        assert meta["selector_hits"][selector] >= 1
    assert meta["files"]["html"] == "quiz.html"

    html_text = dump.html_path.read_text(encoding="utf-8")
    assert "ai-test-question-wrapper" in html_text
    # 本模块自己的标记不能混进 dump（否则下次看 dump 会误以为平台 DOM 自带标记）
    assert "data-lumina-quiz" not in html_text
    assert "经典设计" in dump.visible_text_path.read_text(encoding="utf-8")


async def test_capture_quiz_strips_scripts_and_redacts_url(tmp_path) -> None:
    container_html = (
        '<div class="ai-test-question-wrapper"><script>alert(1)</script>'
        '<div class="question" onclick="steal()">题干</div></div>'
    )
    payload = {
        "schema": QUIZ_PROBE_SPEC["schema"],
        "found": True,
        "candidates": [
            {
                "matched_selector": QUIZ_MEASURED_CONTAINER_SELECTOR,
                "evidence": "measured-container",
                "root": 0,
                "nodes": [
                    _node_dict(
                        SnapshotNode(
                            id=0,
                            tag="div",
                            cls=("ai-test-question-wrapper",),
                            rect=(10.0, 10.0, 400.0, 300.0),
                        )
                    ),
                    _node_dict(
                        SnapshotNode(
                            id=1,
                            parent=0,
                            tag="div",
                            cls=("question",),
                            text="题干",
                            rect=(20.0, 20.0, 300.0, 40.0),
                        )
                    ),
                ],
                "visible_text": "题干",
                "html": container_html,
            }
        ],
    }
    page = FakeQuizPage(AI_PRACTICE_HTML, probe_payload=payload)
    page.url = "https://studywisdomh5.zhihuishu.com/study/index?token=SECRET&courseId=7"

    dump = await capture_quiz(page, tmp_path / "quiz-2")

    html_text = dump.html_path.read_text(encoding="utf-8")
    assert "<script>" not in html_text
    assert "onclick" not in html_text
    assert "题干" in html_text
    meta = json.loads(dump.meta_path.read_text(encoding="utf-8"))
    assert "SECRET" not in meta["url"]
    assert "courseId=7" in meta["url"]


async def test_capture_quiz_tolerates_screenshot_failure(tmp_path) -> None:
    page = FakeQuizPage(AI_PRACTICE_HTML)
    page.screenshot_error = RuntimeError("Target closed")
    dump = await capture_quiz(page, tmp_path / "quiz-3")
    assert dump.screenshot_path is None
    assert any("截图" in warning for warning in dump.warnings)
    assert dump.html_path.is_file() and dump.meta_path.is_file()


async def test_capture_quiz_falls_back_to_page_html(tmp_path) -> None:
    """探针没命中（弹层已消失）时退回整页 HTML，并在警告里说清楚。"""
    page = FakeQuizPage(AI_PRACTICE_HTML, present=False)
    page.page_html = "<html><body>整页 HTML 快照</body></html>"
    dump = await capture_quiz(page, tmp_path / "quiz-4")
    assert "整页 HTML 快照" in dump.html_path.read_text(encoding="utf-8")
    assert any("整页" in warning for warning in dump.warnings)


def test_dump_dir_naming_and_collision_suffix(tmp_path) -> None:
    from datetime import datetime

    stamp = datetime(2026, 12, 16, 9, 1, 47)
    first = new_quiz_dump_dir(tmp_path, now=stamp)
    assert first.name == "quiz-20261216-090147"
    assert first.parent == tmp_path
    assert not first.exists()  # 只命名不创建
    first.mkdir()
    second = new_quiz_dump_dir(tmp_path, now=stamp)
    assert second.name == "quiz-20261216-090147-2"


def test_default_dump_root_is_diag_dir() -> None:
    from core.playback.quiz import default_quiz_dump_root

    root = default_quiz_dump_root()
    assert root.name == "_诊断"
    assert root.parent.name == "01-仓库"

# =============================================================================
# 6. wisdom 接线：实测容器快路径 + 候选快照兜底（不重复报）
# =============================================================================


async def test_wisdom_overlays_uses_measured_container_without_probe() -> None:
    """实测容器命中时走已知规则：报一条 QUIZ、阻塞、不跑探针。"""
    page = FakeQuizPage(AI_PRACTICE_HTML)
    overlays = await WisdomAdapter().overlays(page)
    quizzes = [overlay for overlay in overlays if overlay.kind is OverlayKind.QUIZ]
    assert len(quizzes) == 1
    assert quizzes[0].handle == QUIZ_MEASURED_CONTAINER_SELECTOR
    assert quizzes[0].blocking is True
    assert "AI 随堂练习" in (quizzes[0].detail or "")
    assert page.probe_calls == 0


async def test_wisdom_overlays_falls_back_to_quiz_probe() -> None:
    """实测容器 0 命中（老结构）时，靠 quiz 候选快照仍能报出 QUIZ，且只报一条。"""
    page = FakeQuizPage(SINGLE_CHOICE_HTML)
    overlays = await WisdomAdapter().overlays(page)
    quizzes = [overlay for overlay in overlays if overlay.kind is OverlayKind.QUIZ]
    assert len(quizzes) == 1
    assert "quiz" in (quizzes[0].handle or "")
    assert quizzes[0].blocking is True
    assert page.probe_calls == 1


async def test_wisdom_overlays_swallows_quiz_probe_errors() -> None:
    """探针抛异常时按「没有弹题」继续（不能挡住目录/激活链路）。"""
    page = FakeQuizPage(SINGLE_CHOICE_HTML, probe_error=RuntimeError("页面还没 load 完"))
    assert await WisdomAdapter().overlays(page) == ()

# =============================================================================
# 7. lesson_runner 接线：关得掉/答得掉就继续播，答不掉就交人工
# =============================================================================


class FakeClock:
    """虚拟时钟：sleep 只推进虚拟时间并通知 ticker（播放/停滞判定都吃这个时间）。"""

    def __init__(self) -> None:
        self._now = 0.0
        self._tickers: list[Any] = []

    def now(self) -> float:
        return self._now

    def on_tick(self, ticker: Any) -> None:
        self._tickers.append(ticker)

    async def sleep(self, delay: float) -> None:
        step = max(0.0, delay)
        self._now += step
        for ticker in self._tickers:
            ticker(step)


class FakeVideo:
    """假 <video>：按虚拟时钟前进，可播完。"""

    def __init__(self, duration: float = 10.0) -> None:
        self.duration = duration
        self.current_time = 0.0
        self.paused = True
        self.ended = False
        self.muted = False
        self.playback_rate = 1.0
        self.play_calls = 0
        self.pause_calls = 0
        self.seek_calls: list[float] = []

    def tick(self, elapsed: float) -> None:
        if self.paused or self.ended:
            return
        self.current_time = min(self.duration, self.current_time + elapsed)
        if self.current_time >= self.duration:
            self.ended = True
            self.paused = True

    def play(self) -> bool:
        self.play_calls += 1
        if self.ended:
            self.current_time = 0.0
            self.ended = False
        self.paused = False
        return True

    def pause(self) -> None:
        self.pause_calls += 1
        self.paused = True

    def seek(self, seconds: float) -> None:
        self.seek_calls.append(seconds)
        self.current_time = min(max(0.0, seconds), self.duration)
        self.ended = False


class QuizVideoPage(FakeQuizPage):
    """播放页 + 弹题的合体假页：video 走 video_control 的脚本，其余走 quiz 探针。

    ``lose_video_after_quiz=True``：弹题处理完（``present=False``）后 ``<video>`` 读不到，
    复现 T23 真机「人工等待结束后读回 rate=?/paused=?/t=?」→ 旧代码 AttributeError 的场景。
    """

    def __init__(
        self, video: FakeVideo, *, lose_video_after_quiz: bool = False, **kwargs: Any
    ) -> None:
        super().__init__(**kwargs)
        self.video = video
        self.lose_video_after_quiz = lose_video_after_quiz

    async def evaluate(self, expression: str, arg: object = None) -> object:
        video = self.video
        if expression is JS_READ_STATE:
            if self.lose_video_after_quiz and not self.present:
                return None
            return {
                "currentTime": video.current_time,
                "duration": video.duration,
                "paused": video.paused,
                "ended": video.ended,
                "muted": video.muted,
                "playbackRate": video.playback_rate,
                "readyState": 4,
            }
        if expression is JS_APPLY_SETTINGS:
            muted, rate = arg  # type: ignore[misc]
            video.muted = bool(muted)
            video.playback_rate = float(rate)
            return True
        if expression is JS_PLAY:
            return video.play()
        if expression is JS_PAUSE_VIDEO:
            video.pause()
            return True
        if expression is JS_SEEK:
            video.seek(float(arg[0]))  # type: ignore[index]
            return True
        return await super().evaluate(expression, arg)


class QuizAdapter:
    """假适配器：弹层在时只报 QUIZ 干扰、平台进度 0；处理掉之后进度 100。"""

    id = "fake-quiz"
    display_name = "假弹题适配器"
    url_hints: tuple[str, ...] = ()
    probe_markers: tuple[str, ...] = ()
    exclusive = False

    def __init__(self, page: QuizVideoPage) -> None:
        self.page = page
        self.overlay_calls = 0
        self.activate_calls = 0

    async def catalog(self, page: Any) -> Any:
        raise NotImplementedError("播放接线单测不需要目录采集")

    async def activate(self, page: Any, lesson: Any) -> None:
        self.activate_calls += 1
        return None

    async def is_active(self, page: Any, lesson: Any) -> bool:
        return True

    async def progress(self, page: Any, lesson: Any = None) -> PlatformProgress:
        percent = 0.0 if self.page.present else 100.0
        return PlatformProgress(lesson_percent=percent, source=ProgressSource.DOM)

    async def overlays(self, page: Any) -> tuple[Overlay, ...]:
        self.overlay_calls += 1
        if not self.page.present:
            return ()
        return (
            Overlay(
                kind=OverlayKind.QUIZ,
                handle=QUIZ_MEASURED_CONTAINER_SELECTOR,
                detail="假弹题（真机 DOM fixture）",
                blocking=True,
            ),
        )


LESSON = Lesson(index=0, title="1.1.1 判别式/生成式AI", level=3, duration_s=10.0)


def test_playback_config_quiz_close_switch_defaults_off() -> None:
    """T23：普通弹题「先关闭」是显式开关，默认关（两种弹题都默认直接作答）。"""
    config = PlaybackConfig()
    assert config.quiz_prefer_close_non_ai is False
    assert config.quiz_auto_answer is True  # 需求基线 D08：弹题自动作答默认开启


def make_config(clock: FakeClock, **overrides: Any) -> PlaybackConfig:
    defaults: dict[str, Any] = {
        "poll_s": 0.05,
        "stall_s": 0.5,
        "confirm_s": 0.1,
        "overlay_wait_s": 0.3,
        "activation_timeout_s": 0.2,
        "video_ready_timeout_s": 0.1,
        "quiz_ready_wait_s": 0.1,  # T21：虚拟时钟下别真等 8s
        "clock": clock.now,
        "sleep": clock.sleep,
    }
    defaults.update(overrides)
    return PlaybackConfig(**defaults)


async def test_lesson_runner_answers_quiz_then_keeps_playing(tmp_path) -> None:
    """答得掉：不发 human.required，规则作答成功后继续播到 100% → COMPLETED + dump 落盘。"""
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    clock.on_tick(video.tick)
    page = QuizVideoPage(video, html_text=SINGLE_CHOICE_HTML)
    adapter = QuizAdapter(page)
    sink = MemorySink()
    config = make_config(clock, quiz_dump_root=tmp_path, quiz_archive_path=tmp_path / "userdata" / "quiz-archive.jsonl")

    outcome = await learn_lesson(page, adapter, LESSON, config, sink)

    assert outcome.status is LessonStatus.COMPLETED
    assert outcome.ok is True
    assert page.option_clicks == [0]
    assert page.submit_clicks == 1
    assert "human.required" not in sink.kinds()
    rule_events = [
        event
        for event in sink.events
        if isinstance(event, OverlayDetected) and event.action == "rule_answer"
    ]
    assert len(rule_events) == 1
    assert rule_events[0].overlay_kind is OverlayKind.QUIZ
    # 首次命中自动采集 DOM（下次真机遇到弹题就把这个目录发回来）
    dumps = sorted(tmp_path.glob("quiz-*"))
    assert len(dumps) == 1
    assert (dumps[0] / "quiz.html").is_file()
    assert (dumps[0] / "meta.json").is_file()
    assert (dumps[0] / "visible-text.txt").is_file()


async def test_lesson_runner_answers_ai_practice_then_keeps_playing(tmp_path) -> None:
    """T23：AI 随堂练习直接作答 + 提交（关闭点击 0 次），之后继续播到 100%。"""
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    clock.on_tick(video.tick)
    page = QuizVideoPage(video, html_text=AI_PRACTICE_HTML)
    adapter = QuizAdapter(page)
    sink = MemorySink()
    config = make_config(clock, quiz_dump_root=tmp_path, quiz_archive_path=tmp_path / "userdata" / "quiz-archive.jsonl")

    outcome = await learn_lesson(page, adapter, LESSON, config, sink)

    assert outcome.status is LessonStatus.COMPLETED
    assert page.close_clicks == 0  # 关键：关闭点击一次都没有
    assert page.key_presses == [] and page.mask_clicks == 0
    assert page.option_clicks == [0]
    assert page.submit_clicks == 1
    assert page.reload_calls == 0
    assert "human.required" not in sink.kinds()
    assert_no_synthetic_clicks(page)


async def test_lesson_runner_hands_unparseable_quiz_to_human(tmp_path) -> None:
    """解析不到选项（非 AI 练习）：发 human.required + 窗口前置，超时 → INTERRUPTED_OVERLAY。"""
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    clock.on_tick(video.tick)
    page = QuizVideoPage(video, html_text=UNPARSEABLE_QUIZ_HTML)
    adapter = QuizAdapter(page)
    sink = MemorySink()
    config = make_config(clock, quiz_dump_root=tmp_path, quiz_archive_path=tmp_path / "userdata" / "quiz-archive.jsonl")

    outcome = await learn_lesson(page, adapter, LESSON, config, sink)

    assert outcome.status is LessonStatus.INTERRUPTED_OVERLAY
    assert "human.required" in sink.kinds()
    failed = [
        event
        for event in sink.events
        if isinstance(event, OverlayDetected) and event.action == "rule_answer_failed"
    ]
    assert len(failed) == 1
    assert "选项" in (failed[0].detail or "")
    assert page.front_calls == 1  # 转人工前把窗口前置
    assert page.option_clicks == []
    assert list(tmp_path.glob("quiz-*"))  # 仍然 dump 了一份（定选择器要它）


async def test_lesson_runner_reloads_and_reactivates_on_close_failure(tmp_path) -> None:
    """（显式开启关闭的普通弹题）关闭全失败 → 重载 + 重新激活 → 继续播到 100%。"""
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    clock.on_tick(video.tick)
    page = QuizVideoPage(
        video,
        html_text=ORDINARY_QUIZ_WITH_CLOSE_HTML,
        close_modes=frozenset(),
    )
    adapter = QuizAdapter(page)
    sink = MemorySink()
    config = make_config(
        clock, quiz_dump_root=tmp_path, quiz_archive_path=tmp_path / "userdata" / "quiz-archive.jsonl", quiz_prefer_close_non_ai=True
    )

    outcome = await learn_lesson(page, adapter, LESSON, config, sink)

    assert outcome.status is LessonStatus.COMPLETED
    assert page.reload_calls == 1  # 每课时最多重载一次
    assert adapter.activate_calls >= 2  # 首次激活 + 重载后重新激活
    assert page.option_clicks == [] and page.submit_clicks == 0  # 关闭失败不盲目作答
    assert "human.required" not in sink.kinds()  # 不再白等 300s 人工
    reload_events = [
        event
        for event in sink.events
        if isinstance(event, OverlayDetected) and event.action == "quiz_reload_resume"
    ]
    assert len(reload_events) == 1
    assert "重载" in (reload_events[0].detail or "")
    assert_no_synthetic_clicks(page)


async def test_lesson_runner_reloads_at_most_once_then_human(tmp_path) -> None:
    """重载后弹层仍在 → 转人工；本课不会重载第二次（防死循环）。"""
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    clock.on_tick(video.tick)
    page = QuizVideoPage(
        video,
        html_text=ORDINARY_QUIZ_WITH_CLOSE_HTML,
        close_modes=frozenset(),
        reload_clears=False,
    )
    adapter = QuizAdapter(page)
    sink = MemorySink()
    config = make_config(
        clock, quiz_dump_root=tmp_path, quiz_archive_path=tmp_path / "userdata" / "quiz-archive.jsonl", quiz_prefer_close_non_ai=True
    )

    outcome = await learn_lesson(page, adapter, LESSON, config, sink)

    assert outcome.status is LessonStatus.INTERRUPTED_OVERLAY
    assert page.reload_calls == 1  # 只重载一次
    assert "human.required" in sink.kinds()


async def test_lesson_runner_video_state_none_after_quiz_reports_failed_player(tmp_path) -> None:
    """T23：弹题处理完读不到 <video> 状态 → FAILED_PLAYER「视频状态不可读」，不 AttributeError。"""
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    clock.on_tick(video.tick)
    page = QuizVideoPage(
        video, html_text=SINGLE_CHOICE_HTML, lose_video_after_quiz=True
    )
    adapter = QuizAdapter(page)
    sink = MemorySink()
    config = make_config(clock, quiz_dump_root=tmp_path, quiz_archive_path=tmp_path / "userdata" / "quiz-archive.jsonl")

    outcome = await learn_lesson(page, adapter, LESSON, config, sink)

    assert outcome.status is LessonStatus.FAILED_PLAYER
    assert "视频状态不可读" in outcome.reason
    assert "current_time" not in outcome.reason  # 不允许再出现旧 AttributeError 文案
    assert "NoneType" not in outcome.reason
    assert page.option_clicks == [0]  # 作答本身是成功的，崩在恢复播放阶段
    assert page.submit_clicks == 1
    assert_no_synthetic_clicks(page)

async def test_lesson_runner_can_disable_quiz_auto_answer(tmp_path) -> None:
    """quiz_auto_answer=False：一点不点，直接走原有人工等待（回归保护）。"""
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    clock.on_tick(video.tick)
    page = QuizVideoPage(video, html_text=AI_PRACTICE_HTML)
    adapter = QuizAdapter(page)
    sink = MemorySink()
    config = make_config(clock, quiz_auto_answer=False, quiz_dump_root=tmp_path, quiz_archive_path=tmp_path / "userdata" / "quiz-archive.jsonl")

    outcome = await learn_lesson(page, adapter, LESSON, config, sink)

    assert outcome.status is LessonStatus.INTERRUPTED_OVERLAY
    assert page.clicks == []
    assert page.close_clicks == 0
    assert page.option_clicks == []
    assert page.submit_clicks == 0
    assert "human.required" in sink.kinds()
    assert not [
        event
        for event in sink.events
        if isinstance(event, OverlayDetected) and event.action.startswith("rule_answer")
    ]
    assert not list(tmp_path.glob("quiz-*"))  # 没开自动处理就不采集

# =============================================================================
# 8. 所有等待有上限：整组 scenarios 真实耗时 < 2s；点击路径只用真实鼠标
# =============================================================================


async def test_quiz_scenarios_wall_clock_under_two_seconds() -> None:
    """直接作答 / 无选项 / 选中态读不到 / 提交重试 / 两次不消失 / 关闭+重载 场景合计 < 2s。"""
    started = time.perf_counter()
    statuses: list[QuizStatus] = []

    ai_page = FakeQuizPage(AI_PRACTICE_HTML)
    statuses.append((await answer_quiz(ai_page, await quiz_of(ai_page), **FAST)).status)

    no_options = FakeQuizPage(AI_EMPTY_HTML)
    statuses.append(
        (await answer_quiz(no_options, await quiz_of(no_options), **FAST)).status
    )

    not_selectable = FakeQuizPage(SINGLE_CHOICE_HTML, selectable=False)
    statuses.append(
        (await answer_quiz(not_selectable, await quiz_of(not_selectable), **FAST)).status
    )

    # T24 提交重试：第一次提交不消失、第二次才消失
    retried = FakeQuizPage(SINGLE_CHOICE_HTML, submit_dismiss_after=2)
    statuses.append((await answer_quiz(retried, await quiz_of(retried), **FAST)).status)

    stuck = FakeQuizPage(SINGLE_CHOICE_HTML, dismiss_on_submit=False)
    statuses.append((await answer_quiz(stuck, await quiz_of(stuck), **FAST)).status)

    # T26 答错留反馈页：真实鼠标点 × 1 次关掉 / 关闭两次都无效
    feedback = FakeQuizPage(
        AI_PRACTICE_HTML,
        dismiss_on_submit=False,
        submit_settles=True,
        feedback_html=WRONG_ANSWER_FEEDBACK_HTML,
    )
    statuses.append((await answer_quiz(feedback, await quiz_of(feedback), **FAST)).status)

    feedback_stuck = FakeQuizPage(
        AI_PRACTICE_HTML,
        dismiss_on_submit=False,
        submit_settles=True,
        close_modes=frozenset(),
    )
    statuses.append(
        (await answer_quiz(feedback_stuck, await quiz_of(feedback_stuck), **FAST)).status
    )

    happy = FakeQuizPage(SINGLE_CHOICE_HTML)
    statuses.append((await answer_quiz(happy, await quiz_of(happy), **FAST)).status)

    # 最坏情况（显式开启关闭）：四级 × 两轮关闭全失败 + 重载续播
    reload_page = FakeQuizPage(ORDINARY_QUIZ_WITH_CLOSE_HTML, close_modes=frozenset())

    async def _reload_resume() -> bool:
        await reload_page.reload()
        return True

    statuses.append(
        (
            await answer_quiz(
                reload_page,
                await quiz_of(reload_page),
                prefer_close_non_ai=True,
                reload_resume=_reload_resume,
                **FAST,
            )
        ).status
    )

    elapsed = time.perf_counter() - started
    assert statuses == [
        QuizStatus.ANSWERED,  # AI 练习直接作答（不关闭）
        QuizStatus.NEED_HUMAN,
        QuizStatus.ANSWERED,  # T24 选中态读不到也照样作答成功
        QuizStatus.ANSWERED,  # T24 提交重试 1 次后弹层消失
        QuizStatus.NOT_DISMISSED,  # 提交两次都不消失
        QuizStatus.ANSWERED_WITH_CLOSE,  # T26 答错留反馈页：提交 1 次 + 点 × 1 次
        QuizStatus.NOT_DISMISSED,  # T26 平台已收题但点 × 两次都无效
        QuizStatus.ANSWERED,
        QuizStatus.RELOAD_RESUMED,
    ]
    assert elapsed < 2.0
    # 生产默认值必须是「有上限的有限值」（不是 None / 不是 0）
    from core.playback.quiz import (
        QUIZ_CLICK_TIMEOUT_MS,
        QUIZ_CLOSE_TIMEOUT_S,
        QUIZ_DISMISS_TIMEOUT_S,
        QUIZ_POLL_S,
        QUIZ_POST_SUBMIT_AUTO_DISMISS_S,
        QUIZ_POST_SUBMIT_CLOSE_ATTEMPTS,
        QUIZ_PREFER_CLOSE_AI,
        QUIZ_PREFER_CLOSE_NON_AI,
    )

    assert QUIZ_DISMISS_TIMEOUT_S == 10.0
    assert QUIZ_CLOSE_TIMEOUT_S == 5.0
    assert QUIZ_POLL_S == 0.5
    assert QUIZ_CLICK_TIMEOUT_MS == 3000
    assert QUIZ_SUBMIT_ATTEMPTS == 2  # T24：首次 + 重试 1 次，有上限
    # T26：提交后先等 4s 自动消失，再点 ×（首次 + 重试 1 次）
    assert QUIZ_POST_SUBMIT_AUTO_DISMISS_S == 4.0
    assert QUIZ_POST_SUBMIT_CLOSE_ATTEMPTS == 2
    # T23 口径：两种弹题都默认直接作答，关闭只作显式可选的兜底
    assert QUIZ_PREFER_CLOSE_AI is False
    assert QUIZ_PREFER_CLOSE_NON_AI is False


def test_measured_selectors_are_used_by_parser() -> None:
    """解析用的选择器就是真机实测的那几条（别在 JS 里另写一份 class 名）。"""
    assert QUIZ_MEASURED_CONTAINER_SELECTOR in QUIZ_PROBE_SPEC["measured_containers"]
    assert ".ques .item" in quiz_module.QUIZ_QUESTION_ITEM_SELECTORS
    assert ".question" in quiz_module.QUIZ_STEM_SELECTORS
    assert ".type" in quiz_module.QUIZ_TYPE_SELECTORS
    assert ".options .option" in quiz_module.QUIZ_OPTION_SELECTORS
    assert ".class-question-select" in quiz_module.QUIZ_OPTION_LABEL_SELECTORS
    assert ".answer" in quiz_module.QUIZ_OPTION_TEXT_SELECTORS
    assert ".submit-footer .submit-btn" in quiz_module.QUIZ_SUBMIT_SELECTORS
    assert ".close-box svg.icon-close" in quiz_module.QUIZ_CLOSE_SELECTORS
    assert "提交作答" in quiz_module.QUIZ_SUBMIT_TEXTS


def test_quiz_module_never_uses_synthetic_clicks() -> None:
    """源码级护栏：生产代码只允许 mouse.click(坐标)，探针/HIT 测试里不许出现 .click(。"""
    source = Path(quiz_module.__file__).read_text(encoding="utf-8")
    assert "mouse.click(" in source
    assert 'getattr(page, "mouse", None)' in source
    assert "locator.click(" not in source
    assert "element.click(" not in source
    assert ".click(" not in quiz_module.QUIZ_PROBE_JS
    assert ".click(" not in quiz_module.QUIZ_HIT_TEST_JS

