"""T17 · 课中弹题（quiz）单测：假页 + 合成 DOM 快照，不启动浏览器、不联网。

覆盖（需求 D3/D4/D5 + 本任务验收清单）：

1. 探测：单选 / 多选 / 判断题解析、探针字段容错、页面不支持或探针抛错时降级为「没弹题」；
2. 规则作答：单选点第一个、多选全选、判断题选「正确」；每次点选后校验 selected；
3. 失败路径全部有明确原因（不静默）：无选项 / 点不中 / 点完没选中 / 没提交按钮 /
   提交后弹层不消失 / AI 策略未接入 / 策略为 None；
4. DOM 采集：quiz.html + quiz.png + meta.json + visible-text.txt，脚本被剥离、URL 脱敏、
   候选选择器命中数落盘；截图失败只记 warning；
5. wisdom 接线：spec 的 .topic-title 命中时走已知规则，0 命中时用 detect_quiz 兜底（不重复报）；
6. 全部等待有上限：整组场景真实耗时 < 2s。

假页口径：FakeQuizPage 用 Python 建模一份合成 DOM（弹层容器 + 选项 + 提交按钮），
按 JS 常量分发（QUIZ_PROBE_JS / QUIZ_BODY_TEXT_JS），点选/提交会真的改模型状态，
所以断言的是「探针 → 点选 → 复核 → 提交 → 弹层消失」这条真实链路，而不是 mock 调用次数。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any

from core.events import MemorySink, OverlayDetected, OverlayKind
from core.platform.adapters.wisdom import WisdomAdapter
from core.platform.base import Lesson, Overlay, PlatformProgress, ProgressSource
from core.playback.lesson_runner import (
    JS_PAUSE_VIDEO,
    LessonStatus,
    PlaybackConfig,
    learn_lesson,
)
from core.playback.quiz import (
    QUIZ_BODY_TEXT_JS,
    QUIZ_CANDIDATE_SELECTORS,
    QUIZ_CONTAINER_SELECTOR,
    QUIZ_PROBE_JS,
    QUIZ_SUBMIT_SELECTOR,
    QUIZ_TOPIC_TITLE_SELECTOR,
    QuizInfo,
    QuizKind,
    QuizOption,
    QuizStatus,
    answer_quiz,
    capture_quiz,
    detect_quiz,
    new_quiz_dump_dir,
    option_selector,
    parse_quiz_probe,
    select_rule_targets,
)
from core.playback.video_control import JS_APPLY_SETTINGS, JS_PLAY, JS_READ_STATE, JS_SEEK

COURSE_URL = "https://studywisdomh5.zhihuishu.com/study/index?recruitAndCourseId=abc"

#: 合成 DOM 片段（单选的典型形态：标题 + 一组 el-radio + 提交按钮）。
SINGLE_CHOICE_HTML = (
    "<div class='quiz-panel'>"
    "<div class='topic-title'>1. 下列哪项属于判别式模型？</div>"
    "<label class='el-radio'><input type='radio' name='q1'>"
    "<span class='el-radio__label'>A. 逻辑回归</span></label>"
    "<label class='el-radio'><input type='radio' name='q1'>"
    "<span class='el-radio__label'>B. 生成对抗网络</span></label>"
    "<button class='el-button'>提交</button>"
    "</div>"
)

#: 合成 DOM 片段（多选：带 checkbox 的一组选项）。
MULTIPLE_CHOICE_HTML = (
    "<div class='quiz-panel'>"
    "<div class='topic-title'>2. 以下属于监督学习的有？</div>"
    "<label class='el-checkbox'><input type='checkbox'>A. 线性回归</label>"
    "<label class='el-checkbox'><input type='checkbox'>B. 决策树</label>"
    "<button class='el-button'>交卷</button>"
    "</div>"
)

#: 快速作答参数：把等待压到毫秒级（生产默认 10s 由模块常量保证）。
FAST = {
    "dismiss_timeout_s": 0.05,
    "poll_s": 0.001,
    "click_timeout_ms": 100,
}

# =============================================================================
# 假对象：合成 DOM 的假页 / 定位器
# =============================================================================


@dataclass
class FakeOption:
    """假页里的一个选项（checked 会被点选动作真正改掉）。"""

    text: str
    checked: bool = False
    disabled: bool = False


class FakeQuizPage:
    """合成 DOM 的假页：模型里有弹层/选项/提交按钮，按 JS 常量分发。"""

    def __init__(
        self,
        *,
        html: str = SINGLE_CHOICE_HTML,
        kind: str = "single",
        options: list[FakeOption] | None = None,
        question: str = "1. 下列哪项属于判别式模型？",
        matched: str = QUIZ_TOPIC_TITLE_SELECTOR,
        has_submit: bool = True,
        submit_text: str = "提交",
        dismiss_on_submit: bool = True,
        selectable: bool = True,
        click_error: Exception | None = None,
        submit_error: Exception | None = None,
        present: bool = True,
        page_html: str = "<html><body>整页 HTML</body></html>",
    ) -> None:
        self.container_html = html
        self.kind = kind
        self.options = options if options is not None else [
            FakeOption("A. 逻辑回归"),
            FakeOption("B. 生成对抗网络"),
        ]
        self.question = question
        self.matched = matched
        self.has_submit = has_submit
        self.submit_text = submit_text
        self.dismiss_on_submit = dismiss_on_submit
        self.selectable = selectable
        self.click_error = click_error
        self.submit_error = submit_error
        self.present = present
        self.page_html = page_html
        self.url = COURSE_URL
        self.viewport_size = {"width": 1440, "height": 900}
        self.option_clicks: list[int] = []
        self.submit_clicks = 0
        self.screenshot_calls: list[dict[str, Any]] = []
        self.screenshot_error: Exception | None = None
        #: 采集时诊断选择器的命中数（默认全 0，按需覆盖）。
        self.selector_counts: dict[str, int] = {}
        self.probe_calls = 0

    # ---- 模型动作 ------------------------------------------------------
    def click_option(self, index: int) -> None:
        self.option_clicks.append(index)
        if self.click_error is not None:
            raise self.click_error
        if not self.selectable:
            return  # 点了但平台没接收：checked 不变
        if self.kind == "multiple":
            self.options[index].checked = not self.options[index].checked
        else:
            for position, option in enumerate(self.options):
                option.checked = position == index

    def click_submit(self) -> None:
        self.submit_clicks += 1
        if self.submit_error is not None:
            raise self.submit_error
        if self.dismiss_on_submit:
            self.present = False

    # ---- 探针 ----------------------------------------------------------
    def payload(self) -> dict[str, object]:
        if not self.present:
            return {"found": False}
        return {
            "schema": "lumina.quiz-probe/1",
            "found": True,
            "matched_selector": self.matched,
            "evidence": "candidate-selector",
            "kind": self.kind,
            "question": self.question,
            "options": [
                {
                    "index": index,
                    "text": option.text,
                    "checked": option.checked,
                    "disabled": option.disabled,
                }
                for index, option in enumerate(self.options)
            ],
            "has_submit": self.has_submit,
            "submit_text": self.submit_text if self.has_submit else None,
            "container_selector": QUIZ_CONTAINER_SELECTOR,
            "container_class": "quiz-panel",
            "container_html": self.container_html,
            "visible_text": "1. 下列哪项属于判别式模型？ A. 逻辑回归 B. 生成对抗网络 提交",
        }

    # ---- Playwright Page 投影 ------------------------------------------
    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator(self, selector)

    async def evaluate(self, expression: str, arg: object = None) -> object:
        if expression is QUIZ_PROBE_JS:
            self.probe_calls += 1
            return self.payload()
        if expression is QUIZ_BODY_TEXT_JS:
            return "整页可见文本：课时标题 / 弹题 / 按钮"
        raise AssertionError(f"假页不认识这个脚本：{expression[:40]}")

    async def screenshot(self, path: str | None = None, full_page: bool = False) -> None:
        self.screenshot_calls.append({"path": path, "full_page": full_page})
        if self.screenshot_error is not None:
            raise self.screenshot_error
        if path is not None:
            from pathlib import Path

            Path(path).write_bytes(b"PNG")

    async def content(self) -> str:
        return self.page_html


class FakeLocator:
    """够用的 Playwright Locator 投影（count / first / nth / click）。"""

    def __init__(self, page: FakeQuizPage, selector: str, *, index: int = 0) -> None:
        self.page = page
        self.selector = selector
        self.index = index

    @property
    def first(self) -> FakeLocator:
        return FakeLocator(self.page, self.selector, index=0)

    def nth(self, index: int) -> FakeLocator:
        return FakeLocator(self.page, self.selector, index=index)

    def _option_index(self) -> int | None:
        prefix = "[data-lumina-quiz-option="
        if not self.selector.startswith(prefix):
            return None
        digits = "".join(char for char in self.selector[len(prefix) :] if char.isdigit())
        return int(digits) if digits else None

    async def count(self) -> int:
        page = self.page
        if self.selector == QUIZ_CONTAINER_SELECTOR:
            return 1 if page.present else 0
        if self.selector == QUIZ_SUBMIT_SELECTOR:
            return 1 if page.present and page.has_submit else 0
        option_index = self._option_index()
        if option_index is not None:
            return 1 if page.present and 0 <= option_index < len(page.options) else 0
        return page.selector_counts.get(self.selector, 0)

    async def click(self, timeout: float | None = None) -> None:
        page = self.page
        if self.selector == QUIZ_SUBMIT_SELECTOR:
            page.click_submit()
            return
        option_index = self._option_index()
        if option_index is not None:
            page.click_option(option_index)
            return
        raise AssertionError(f"假页不支持点击这个选择器：{self.selector}")
# =============================================================================
# 1. 探针解析（纯函数：直接喂合成 DOM 快照，不碰页面）
# =============================================================================


def test_parse_single_choice_snapshot() -> None:
    """单选快照：题型 / 题干 / 选项 / 提交按钮 / 命中证据都要解析出来。"""
    page = FakeQuizPage()
    info = parse_quiz_probe(page.payload())
    assert info is not None
    assert info.kind is QuizKind.SINGLE
    assert info.question == "1. 下列哪项属于判别式模型？"
    assert info.option_texts == ("A. 逻辑回归", "B. 生成对抗网络")
    assert info.has_submit is True and info.submit_text == "提交"
    assert info.matched_selector == QUIZ_TOPIC_TITLE_SELECTOR
    assert info.container_html.startswith("<div class='quiz-panel'>")
    assert "判别式" in info.visible_text
    assert info.signature.startswith("single|")


def test_parse_rejects_non_quiz_and_bad_payloads() -> None:
    """found=false / 乱类型 / 空串一律 None（不把「没有弹题」误报成有题）。"""
    assert parse_quiz_probe({"found": False}) is None
    assert parse_quiz_probe(None) is None
    assert parse_quiz_probe([1, 2, 3]) is None
    # found=true 但字段全是垃圾：仍返回 QuizInfo（容器找到了，只是没选项 → 该交人工）
    info = parse_quiz_probe({"found": True, "options": "坏值", "kind": "???"})
    assert info is not None
    assert info.kind is QuizKind.UNKNOWN
    assert info.options == ()
    assert info.has_options is False
    assert info.container_selector == QUIZ_CONTAINER_SELECTOR


def test_select_rule_targets_per_kind() -> None:
    """规则策略：单选第一个 / 多选全选 / 判断选「正确」/ 全 disabled 时无目标。"""
    single = QuizInfo(
        kind=QuizKind.SINGLE,
        options=(QuizOption(0, "A. 逻辑回归"), QuizOption(1, "B. GAN")),
    )
    assert select_rule_targets(single) == (0,)

    multiple = QuizInfo(
        kind=QuizKind.MULTIPLE,
        options=(QuizOption(0, "A"), QuizOption(1, "B"), QuizOption(2, "C", disabled=True)),
    )
    assert select_rule_targets(multiple) == (0, 1)

    judge = QuizInfo(
        kind=QuizKind.JUDGE,
        options=(QuizOption(0, "A. 错误"), QuizOption(1, "B. 正确")),
    )
    assert select_rule_targets(judge) == (1,)

    assert select_rule_targets(QuizInfo(options=(QuizOption(0, "A", disabled=True),))) == ()


def test_option_selector_is_mark_based() -> None:
    assert option_selector(3) == "[data-lumina-quiz-option='3']"

# =============================================================================
# 2. 探测：正常 / 没有弹题 / 页面不支持
# =============================================================================


async def test_detect_quiz_returns_info_for_synthetic_dom() -> None:
    page = FakeQuizPage(kind="multiple", html=MULTIPLE_CHOICE_HTML, options=[
        FakeOption("A. 线性回归"),
        FakeOption("B. 决策树"),
    ])
    info = await detect_quiz(page)
    assert info is not None
    assert info.kind is QuizKind.MULTIPLE
    assert len(info.options) == 2
    assert page.probe_calls == 1


async def test_detect_quiz_degrades_when_no_quiz_or_no_page_support() -> None:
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
# 3. 规则作答：成功路径（单选 / 多选 / 判断）
# =============================================================================


async def test_rule_answer_single_choice_clicks_first_and_submits() -> None:
    page = FakeQuizPage()
    result = await answer_quiz(page, await detect_quiz(page), **FAST)
    assert result.status is QuizStatus.ANSWERED
    assert result.ok is True and result.needs_human is False
    assert result.selected == (0,)
    assert page.option_clicks == [0]
    assert page.submit_clicks == 1
    assert page.present is False  # 弹层真的消失了
    assert result.elapsed_s < 2.0


async def test_rule_answer_multiple_choice_selects_all() -> None:
    page = FakeQuizPage(
        kind="multiple",
        html=MULTIPLE_CHOICE_HTML,
        options=[FakeOption("A. 线性回归"), FakeOption("B. 决策树")],
        submit_text="交卷",
    )
    result = await answer_quiz(page, await detect_quiz(page), **FAST)
    assert result.status is QuizStatus.ANSWERED
    assert result.selected == (0, 1)
    assert [option.checked for option in page.options] == [True, True]
    assert page.submit_clicks == 1


async def test_rule_answer_judge_picks_correct_option() -> None:
    page = FakeQuizPage(
        kind="judge",
        options=[FakeOption("A. 错误"), FakeOption("B. 正确")],
        question="2. 判别式模型需要生成新样本。（）",
    )
    result = await answer_quiz(page, await detect_quiz(page), **FAST)
    assert result.status is QuizStatus.ANSWERED
    assert result.selected == (1,)
    assert page.option_clicks == [1]

# =============================================================================
# 4. 失败路径：全部有明确 reason（不静默）
# =============================================================================


async def test_no_options_returns_need_human_and_dumps(tmp_path) -> None:
    """解析不到选项：NEED_HUMAN + 立刻 dump（这是定选择器最需要的证据）。"""
    page = FakeQuizPage(options=[], kind="unknown", has_submit=False)
    dump_dir = tmp_path / "quiz-nope"
    result = await answer_quiz(
        page, await detect_quiz(page), dump_dir=dump_dir, **FAST
    )
    assert result.status is QuizStatus.NEED_HUMAN
    assert "选项" in result.reason
    assert result.dump_dir == dump_dir
    assert (dump_dir / "quiz.html").is_file()
    assert (dump_dir / "meta.json").is_file()
    assert (dump_dir / "visible-text.txt").is_file()
    assert page.option_clicks == []
    assert page.submit_clicks == 0


async def test_click_not_registered_returns_click_failed() -> None:
    """点了但平台没接收（checked 不变）：重试一次后仍失败 → CLICK_FAILED，不假装成功。"""
    page = FakeQuizPage(selectable=False)
    result = await answer_quiz(page, await detect_quiz(page), **FAST)
    assert result.status is QuizStatus.CLICK_FAILED
    assert "未选中" in result.reason
    assert len(page.option_clicks) == 2  # 第一次 + 重试一次
    assert page.submit_clicks == 0


async def test_click_exception_returns_click_failed() -> None:
    page = FakeQuizPage(click_error=RuntimeError("元素被遮罩挡住"))
    result = await answer_quiz(page, await detect_quiz(page), **FAST)
    assert result.status is QuizStatus.CLICK_FAILED
    assert "元素被遮罩挡住" in result.reason


async def test_missing_submit_and_overlay_stays_returns_submit_failed() -> None:
    """没有提交按钮、弹层也不自己消失：SUBMIT_FAILED（明确说没有提交入口）。"""
    page = FakeQuizPage(has_submit=False, dismiss_on_submit=False)
    result = await answer_quiz(page, await detect_quiz(page), **FAST)
    assert result.status is QuizStatus.SUBMIT_FAILED
    assert "提交" in result.reason
    assert page.present is True


async def test_submit_but_overlay_not_dismissed_returns_not_dismissed() -> None:
    """提交点了但弹层 10s（测试压到 50ms）不消失 → NOT_DISMISSED，且等待有上限。"""
    page = FakeQuizPage(dismiss_on_submit=False)
    started = time.perf_counter()
    result = await answer_quiz(page, await detect_quiz(page), **FAST)
    elapsed = time.perf_counter() - started
    assert result.status is QuizStatus.NOT_DISMISSED
    assert "没有消失" in result.reason
    assert page.submit_clicks == 1
    assert elapsed < 1.0  # 上限生效，不是挂死


async def test_submit_click_exception_returns_submit_failed() -> None:
    page = FakeQuizPage(submit_error=RuntimeError("按钮被禁用"))
    result = await answer_quiz(page, await detect_quiz(page), **FAST)
    assert result.status is QuizStatus.SUBMIT_FAILED
    assert "按钮被禁用" in result.reason


async def test_non_rule_strategies_go_straight_to_human() -> None:
    """ai 未接入 / None / 未知策略：都不点任何东西，直接 NEED_HUMAN。"""
    for strategy in ("ai", None, "magic"):
        page = FakeQuizPage()
        result = await answer_quiz(
            page, await detect_quiz(page), strategy=strategy, **FAST
        )
        assert result.status is QuizStatus.NEED_HUMAN
        assert result.reason
        assert page.option_clicks == []
        assert page.submit_clicks == 0
        assert page.present is True

# =============================================================================
# 5. DOM 采集：产物结构 / 脱敏 / 容错
# =============================================================================


async def test_capture_quiz_writes_expected_files(tmp_path) -> None:
    page = FakeQuizPage()
    page.selector_counts = {
        QUIZ_TOPIC_TITLE_SELECTOR: 1,
        "[class*='quiz']": 1,
        "[class*='question']": 0,
    }
    dump = await capture_quiz(page, tmp_path / "quiz-1", note="T17 首次命中")
    assert dump.out_dir == tmp_path / "quiz-1"
    assert dump.html_path.is_file()
    assert dump.screenshot_path is not None and dump.screenshot_path.is_file()
    assert dump.visible_text_path.is_file()
    assert dump.meta_path.is_file()

    meta = json.loads(dump.meta_path.read_text(encoding="utf-8"))
    assert meta["schema"] == "lumina.quiz/1"
    assert meta["note"] == "T17 首次命中"
    assert meta["kind"] == "single"
    assert meta["question"].startswith("1.")
    assert [option["text"] for option in meta["options"]] == [
        "A. 逻辑回归",
        "B. 生成对抗网络",
    ]
    assert meta["matched_selector"] == QUIZ_TOPIC_TITLE_SELECTOR
    assert meta["selector_hits"][QUIZ_TOPIC_TITLE_SELECTOR] == 1
    assert meta["selector_hits"]["[class*='question']"] == 0
    # 候选表里的每个选择器都要有命中数（定选择器时一眼看出哪个 0 命中）
    for selector in QUIZ_CANDIDATE_SELECTORS:
        assert selector in meta["selector_hits"]
    assert meta["files"]["html"] == "quiz.html"
    assert "判别式" in dump.visible_text_path.read_text(encoding="utf-8")


async def test_capture_quiz_strips_scripts_and_redacts_url(tmp_path) -> None:
    page = FakeQuizPage(
        html=(
            "<div class='quiz-panel'><script>alert(1)</script>"
            "<div class='topic-title' onclick='steal()'>题</div></div>"
        ),
    )
    page.url = "https://studywisdomh5.zhihuishu.com/study/index?token=SECRET&courseId=7"
    dump = await capture_quiz(page, tmp_path / "quiz-2")
    html = dump.html_path.read_text(encoding="utf-8")
    assert "<script>" not in html
    assert "onclick" not in html
    meta = json.loads(dump.meta_path.read_text(encoding="utf-8"))
    assert "SECRET" not in meta["url"]
    assert "courseId=7" in meta["url"]


async def test_capture_quiz_tolerates_screenshot_failure(tmp_path) -> None:
    page = FakeQuizPage()
    page.screenshot_error = RuntimeError("Target closed")
    dump = await capture_quiz(page, tmp_path / "quiz-3")
    assert dump.screenshot_path is None
    assert any("截图" in warning for warning in dump.warnings)
    assert dump.html_path.is_file() and dump.meta_path.is_file()


async def test_capture_quiz_falls_back_to_page_html(tmp_path) -> None:
    """探针没命中（弹层已消失）时退回整页 HTML，并在警告里说清楚。"""
    page = FakeQuizPage(present=False)
    page.page_html = "<html><body>整页 HTML 快照</body></html>"
    dump = await capture_quiz(page, tmp_path / "quiz-4")
    assert "整页 HTML 快照" in dump.html_path.read_text(encoding="utf-8")
    assert any("整页" in warning for warning in dump.warnings)


def test_dump_dir_naming_and_collision_suffix(tmp_path) -> None:
    from datetime import datetime

    stamp = datetime(2026, 12, 16, 8, 15, 30)
    first = new_quiz_dump_dir(tmp_path, now=stamp)
    assert first.name == "quiz-20261216-081530"
    assert first.parent == tmp_path
    assert not first.exists()  # 只命名不创建
    first.mkdir()
    second = new_quiz_dump_dir(tmp_path, now=stamp)
    assert second.name == "quiz-20261216-081530-2"


def test_default_dump_root_is_diag_dir() -> None:
    from core.playback.quiz import default_quiz_dump_root

    root = default_quiz_dump_root()
    assert root.name == "_诊断"
    assert root.parent.name == "01-仓库"
# =============================================================================
# 6. wisdom 接线：已知选择器快路径 + detect_quiz 探针兜底
# =============================================================================


class FakeOverlayLocator:
    """wisdom.overlays 用到的 locator 子集（count / nth / is_visible / bounding_box）。"""

    def __init__(self, selector: str, count: int = 0) -> None:
        self.selector = selector
        self._count = count

    async def count(self) -> int:
        return self._count

    def nth(self, index: int) -> FakeOverlayLocator:
        return FakeOverlayLocator(self.selector, 1 if index < self._count else 0)

    async def is_visible(self) -> bool:
        return self._count > 0

    async def bounding_box(self) -> dict[str, float] | None:
        if self._count <= 0:
            return None
        return {"x": 10.0, "y": 10.0, "width": 300.0, "height": 200.0}


class FakeOverlayPage:
    """wisdom.overlays 的假页：已知干扰层选择器默认 0 命中，只有 quiz 探针有内容。"""

    def __init__(
        self,
        payload: object = None,
        *,
        topic_title_visible: bool = False,
        raise_on_probe: bool = False,
    ) -> None:
        self.payload = payload
        self.topic_title_visible = topic_title_visible
        self.raise_on_probe = raise_on_probe
        self.url = COURSE_URL
        self.viewport_size = {"width": 1440, "height": 900}
        self.probe_calls = 0

    def locator(self, selector: str) -> FakeOverlayLocator:
        count = 1 if (self.topic_title_visible and selector == QUIZ_TOPIC_TITLE_SELECTOR) else 0
        return FakeOverlayLocator(selector, count)

    async def evaluate(self, expression: str, arg: object = None) -> object:
        if expression is QUIZ_PROBE_JS:
            self.probe_calls += 1
            if self.raise_on_probe:
                raise RuntimeError("页面还没 load 完")
            return self.payload if self.payload is not None else {"found": False}
        raise AssertionError(f"假页不认识这个脚本：{expression[:40]}")


async def test_wisdom_overlays_falls_back_to_quiz_probe() -> None:
    """spec 的 .topic-title 0 命中（真机现状）时，靠 quiz 探针仍能报出 QUIZ。"""
    payload = FakeQuizPage(matched=".quiz-panel").payload()
    page = FakeOverlayPage(payload)
    overlays = await WisdomAdapter().overlays(page)
    quizzes = [overlay for overlay in overlays if overlay.kind is OverlayKind.QUIZ]
    assert len(quizzes) == 1
    assert quizzes[0].handle == ".quiz-panel"
    assert quizzes[0].blocking is True
    assert "弹题" in (quizzes[0].detail or "")
    assert page.probe_calls == 1


async def test_wisdom_overlays_known_selector_wins_and_probe_is_skipped() -> None:
    """已知规则命中 QUIZ 时不再跑探针，也不会重复报两条（省一次 evaluate）。"""
    payload = FakeQuizPage(matched=".quiz-panel").payload()
    page = FakeOverlayPage(payload, topic_title_visible=True)
    overlays = await WisdomAdapter().overlays(page)
    quizzes = [overlay for overlay in overlays if overlay.kind is OverlayKind.QUIZ]
    assert len(quizzes) == 1
    assert quizzes[0].handle == QUIZ_TOPIC_TITLE_SELECTOR
    assert page.probe_calls == 0


async def test_wisdom_overlays_swallows_quiz_probe_errors() -> None:
    """探针抛异常时按「没有弹题」继续（不能挡住目录/激活链路）。"""
    page = FakeOverlayPage(raise_on_probe=True)
    assert await WisdomAdapter().overlays(page) == ()

# =============================================================================
# 7. lesson_runner 接线：答得掉就继续播，答不掉就交人工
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
    """播放页 + 弹题的合体假页：video 走 video_control 的脚本，其余走 quiz 探针。"""

    def __init__(self, video: FakeVideo, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.video = video
        self.front_calls = 0

    async def evaluate(self, expression: str, arg: object = None) -> object:
        video = self.video
        if expression is JS_READ_STATE:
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

    async def bring_to_front(self) -> None:
        self.front_calls += 1


class QuizAdapter:
    """假适配器：弹层在时只报 QUIZ 干扰、平台进度 0；答掉之后进度 100。"""

    id = "fake-quiz"
    display_name = "假弹题适配器"
    url_hints: tuple[str, ...] = ()
    probe_markers: tuple[str, ...] = ()
    exclusive = False

    def __init__(self, page: QuizVideoPage) -> None:
        self.page = page
        self.overlay_calls = 0

    async def catalog(self, page: Any) -> Any:
        raise NotImplementedError("播放接线单测不需要目录采集")

    async def activate(self, page: Any, lesson: Any) -> None:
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
                handle=QUIZ_TOPIC_TITLE_SELECTOR,
                detail="假弹题（合成 DOM）",
                blocking=True,
            ),
        )


LESSON = Lesson(index=0, title="1.1.1 判别式/生成式AI", level=3, duration_s=10.0)


def make_config(clock: FakeClock, **overrides: Any) -> PlaybackConfig:
    defaults: dict[str, Any] = {
        "poll_s": 0.05,
        "stall_s": 0.5,
        "confirm_s": 0.1,
        "overlay_wait_s": 0.3,
        "activation_timeout_s": 0.2,
        "video_ready_timeout_s": 0.1,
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
    page = QuizVideoPage(video)
    adapter = QuizAdapter(page)
    sink = MemorySink()
    config = make_config(clock, quiz_dump_root=tmp_path)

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


async def test_lesson_runner_hands_unparseable_quiz_to_human(tmp_path) -> None:
    """解析不到选项：发 human.required + 窗口前置，超时 → INTERRUPTED_OVERLAY（有界）。"""
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    clock.on_tick(video.tick)
    page = QuizVideoPage(
        video, options=[], kind="unknown", has_submit=False, html="<div class='quiz-panel'></div>"
    )
    adapter = QuizAdapter(page)
    sink = MemorySink()
    config = make_config(clock, quiz_dump_root=tmp_path)

    outcome = await learn_lesson(page, adapter, LESSON, config, sink)

    assert outcome.status is LessonStatus.INTERRUPTED_OVERLAY
    kinds = sink.kinds()
    assert "human.required" in kinds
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


async def test_lesson_runner_can_disable_quiz_auto_answer(tmp_path) -> None:
    """quiz_auto_answer=False：一点不点，直接走原有人工等待（回归保护）。"""
    clock = FakeClock()
    video = FakeVideo(duration=10.0)
    clock.on_tick(video.tick)
    page = QuizVideoPage(video)
    adapter = QuizAdapter(page)
    sink = MemorySink()
    config = make_config(clock, quiz_auto_answer=False, quiz_dump_root=tmp_path)

    outcome = await learn_lesson(page, adapter, LESSON, config, sink)

    assert outcome.status is LessonStatus.INTERRUPTED_OVERLAY
    assert page.option_clicks == []
    assert page.submit_clicks == 0
    assert "human.required" in sink.kinds()
    assert not [
        event
        for event in sink.events
        if isinstance(event, OverlayDetected) and event.action.startswith("rule_answer")
    ]
    assert not list(tmp_path.glob("quiz-*"))  # 没开自动作答就不采集

# =============================================================================
# 8. 所有等待有上限：整组 scenarios 真实耗时 < 2s
# =============================================================================


async def test_quiz_scenarios_wall_clock_under_two_seconds() -> None:
    """无选项 / 点不中 / 提交后不消失 / 正常作答 四个最坏场景合计真实耗时 < 2s。"""
    started = time.perf_counter()
    statuses: list[QuizStatus] = []

    no_options = FakeQuizPage(options=[], has_submit=False)
    statuses.append(
        (await answer_quiz(no_options, await detect_quiz(no_options), **FAST)).status
    )

    not_selectable = FakeQuizPage(selectable=False)
    statuses.append(
        (await answer_quiz(not_selectable, await detect_quiz(not_selectable), **FAST)).status
    )

    stuck = FakeQuizPage(dismiss_on_submit=False)
    statuses.append((await answer_quiz(stuck, await detect_quiz(stuck), **FAST)).status)

    happy = FakeQuizPage()
    statuses.append((await answer_quiz(happy, await detect_quiz(happy), **FAST)).status)

    elapsed = time.perf_counter() - started
    assert statuses == [
        QuizStatus.NEED_HUMAN,
        QuizStatus.CLICK_FAILED,
        QuizStatus.NOT_DISMISSED,
        QuizStatus.ANSWERED,
    ]
    assert elapsed < 2.0
    # 生产默认值必须是「有上限的有限值」（不是 None / 不是 0）
    from core.playback.quiz import (
        QUIZ_CLICK_TIMEOUT_MS,
        QUIZ_DISMISS_TIMEOUT_S,
        QUIZ_POLL_S,
    )

    assert QUIZ_DISMISS_TIMEOUT_S == 10.0
    assert QUIZ_POLL_S == 0.5
    assert QUIZ_CLICK_TIMEOUT_MS == 3000

