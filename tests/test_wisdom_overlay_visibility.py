"""T20 · wisdom 干扰层可见性判定 + 激活 blocked 证据单测（假页，不启动浏览器）。

真机背景（2026-12-16 09:37）：`learn_course --max-lessons 1 --rate 1.5` 在 0.7s 内把整节课
记成失败，原因是 `activate()` 发现「captcha：易盾安全验证」。但易盾的容器是 SDK 预创建的：
`#tcaptcha_transform_dy` 是一个 y=-1000000 的离屏容器，`.yidun_popup .yidun_modal` 可能是
opacity:0 等着淡入、祖先被 transform 平移出屏的对话框。只按 `is_visible()` 判必然误报。

本组用例用假页喂「离屏 / 视口内」的探针事实，断言：

1. 离屏容器（rect y=-1000000 / 祖先 translate(-1000000px) / 祖先 fixed 在视口外 /
   opacity:0 / 0x0）→ **不阻断**，激活正常走完；
2. 视口内的真弹窗 → 阻断，且 blocked 异常带上 overlays 与现场证据（rect/视口/判定原因），
   播放层据此转人工等待（见 tests/test_playback_overlay.py）；
3. 探针不可用（老假页 / evaluate 抛错）→ 退回 locator + 视口判定（不倒退功能）。
"""

from __future__ import annotations

from typing import Any

import pytest

from core.events import OverlayKind
from core.platform.adapters import wisdom as wisdom_module
from core.platform.adapters.wisdom import (
    CURRENT_IDS_JS,
    HIT_TEST_JS,
    LESSON_SELECTOR,
    OVERLAY_PROBE_JS,
    OVERLAY_PROBE_SCHEMA,
    POPUP_CLOSE_SELECTOR,
    OverlayStyle,
    WisdomActivateBlockedError,
    WisdomAdapter,
    collect_overlay_evidence,
    judge_overlay_visibility,
    transformed_offset,
)
from core.platform.base import Lesson

COURSE_URL = "https://studywisdomh5.zhihuishu.com/study/index?recruitAndCourseId=7&token=SECRET"
TARGET_ID = "part1002167790"
OTHER_ID = "part1001764449"
SORT_NO = {TARGET_ID: "1.2", OTHER_ID: "1.1.1"}
VIEWPORT = (1440, 900)

MODAL_SELECTOR = ".yidun_popup .yidun_modal"
TCAPTCHA_SELECTOR = "[id^='tcaptcha_transform']"


def rect_dict(x: float, y: float, width: float, height: float) -> dict[str, float]:
    return {"x": x, "y": y, "width": width, "height": height}


def style_dict(
    rect: tuple[float, float, float, float] | None = None,
    *,
    tag: str = "div",
    cls: str = "yidun_modal",
    display: str = "block",
    visibility: str = "visible",
    opacity: float = 1.0,
    position: str = "fixed",
    transform: str = "none",
) -> dict[str, Any]:
    return {
        "tag": tag,
        "cls": cls,
        "display": display,
        "visibility": visibility,
        "opacity": opacity,
        "position": position,
        "transform": transform,
        "rect": None if rect is None else rect_dict(*rect),
    }


def candidate(
    rect: tuple[float, float, float, float] | None,
    *,
    ancestors: tuple[dict[str, Any], ...] = (),
    html: str = "",
    **style_kwargs: Any,
) -> dict[str, Any]:
    """造一个探针候选：own style + 可选祖先链（顺序：父 → 祖父）。"""
    return {
        "index": 0,
        "rect": None if rect is None else rect_dict(*rect),
        "chain": [style_dict(rect, **style_kwargs), *ancestors],
        "html": html,
    }


class FakeLessonNode:
    """课时节点（Playwright Locator 的最小投影）。"""

    def __init__(self, page: FakePage, lesson_id: str) -> None:
        self.page = page
        self.lesson_id = lesson_id

    def locator(self, selector: str) -> FakeLessonNode:
        return self

    @property
    def first(self) -> FakeLessonNode:
        return self

    def nth(self, index: int) -> FakeLessonNode:
        return self

    async def count(self) -> int:
        return 1

    async def is_visible(self) -> bool:
        return True

    async def bounding_box(self) -> dict[str, float]:
        kind = getattr(self, "kind", "node")
        if kind == "title":
            return rect_dict(110.0, 105.0, 60.0, 20.0)
        return rect_dict(100.0, 100.0, 200.0, 30.0)

    async def get_attribute(self, name: str) -> str | None:
        if name == "id":
            return self.lesson_id
        if name == "class":
            tokens = "child-info cur hasvideo"
            return tokens + (" current" if self.page.current == self.lesson_id else "")
        return None

    async def scroll_into_view_if_needed(self, timeout: float | None = None) -> None:
        return None

    def with_kind(self, kind: str) -> FakeLessonNode:
        clone = FakeLessonNode(self.page, self.lesson_id)
        clone.kind = kind
        return clone


class EmptyLocator:
    """命中 0 个元素的 locator（关闭按钮 / 未命中的选择器）。"""

    def __init__(self, page: FakePage, selector: str) -> None:
        self.page = page
        self.selector = selector

    @property
    def first(self) -> EmptyLocator:
        return self

    def nth(self, index: int) -> EmptyLocator:
        return self

    async def count(self) -> int:
        return 0

    async def is_visible(self) -> bool:
        return False

    async def bounding_box(self) -> None:
        return None


class ProbeLocator:
    """探针选择器的 locator 投影：count 是命中数，几何取自探针里同一个候选。

    真实 Playwright 页面上，``locator`` 与 ``evaluate`` 看的是同一份 DOM；这里也让两者
    用同一份假数据，兜底路径（探针不可用）才有意义。
    """

    def __init__(self, page: FakePage, selector: str) -> None:
        self.page = page
        self.selector = selector
        self.index = 0

    @property
    def first(self) -> ProbeLocator:
        return self.nth(0)

    def nth(self, index: int) -> ProbeLocator:
        clone = ProbeLocator(self.page, self.selector)
        clone.index = index
        return clone

    def _candidates(self) -> list[dict[str, Any]]:
        return list(self.page.probes.get(self.selector, []))

    async def count(self) -> int:
        return len(self._candidates())

    async def is_visible(self) -> bool:
        return self.index < len(self._candidates())

    async def bounding_box(self) -> dict[str, float] | None:
        candidates = self._candidates()
        if self.index >= len(candidates):
            return None
        rect = candidates[self.index].get("rect")
        return dict(rect) if isinstance(rect, dict) else None


class FakeMouse:
    def __init__(self, page: FakePage) -> None:
        self.page = page
        self.clicks: list[tuple[float, float]] = []

    async def click(self, x: float, y: float) -> None:
        self.clicks.append((x, y))
        self.page.current = TARGET_ID

    async def dblclick(self, x: float, y: float) -> None:
        await self.click(x, y)


class FakePage:
    """假课程页：课时节点 + current 标记 + 探针事实 + 鼠标事件。"""

    def __init__(
        self,
        *,
        probes: dict[str, list[dict[str, Any]]] | None = None,
        current: str = OTHER_ID,
        probe_error: Exception | None = None,
    ) -> None:
        self.probes = dict(probes or {})
        self.current = current
        self.probe_error = probe_error
        self.url = COURSE_URL
        self.viewport_size = {"width": VIEWPORT[0], "height": VIEWPORT[1]}
        self.mouse = FakeMouse(self)
        self.front_calls = 0
        self.screenshots: list[tuple[str | None, bool]] = []
        self.page_html = "<html><body>整页 HTML 快照</body></html>"
        self.probe_selectors: list[str] = []

    # ---- Playwright Page 投影 ------------------------------------------
    def locator(self, selector: str) -> Any:
        if selector.startswith("#"):
            lesson_id = selector[1:]
            if lesson_id in SORT_NO:
                return FakeLessonNode(self, lesson_id)
            return EmptyLocator(self, selector)
        if selector == POPUP_CLOSE_SELECTOR:
            return EmptyLocator(self, selector)
        if selector == LESSON_SELECTOR:
            return FakeLessonNode(self, TARGET_ID)
        if selector in self.probes:
            return ProbeLocator(self, selector)
        return EmptyLocator(self, selector)

    async def evaluate(self, expression: str, arg: Any = None) -> Any:
        if expression == OVERLAY_PROBE_JS:
            return self.probe(arg)
        if expression == CURRENT_IDS_JS:
            return [{"id": self.current, "sort_no": SORT_NO.get(self.current)}]
        if expression == HIT_TEST_JS:
            return {"self": True, "tag": "SPAN", "cls": "child-name", "node_id": arg[2]}
        raise AssertionError(f"假页不认识这个脚本：{expression[:40]}")

    async def screenshot(self, path: str | None = None, full_page: bool = False) -> None:
        self.screenshots.append((path, full_page))
        if path is not None:
            from pathlib import Path

            Path(path).write_bytes(b"PNG")

    async def content(self) -> str:
        return self.page_html

    async def bring_to_front(self) -> None:
        self.front_calls += 1

    # ---- 探针 ------------------------------------------------------------
    def probe(self, spec: Any) -> dict[str, Any]:
        if self.probe_error is not None:
            raise self.probe_error
        selector = str(spec["selector"])
        self.probe_selectors.append(selector)
        found = self.probes.get(selector, [])
        html_limit = int(spec.get("html_limit") or 0)
        candidates = []
        for index, item in enumerate(found):
            payload = dict(item)
            payload["index"] = index
            if html_limit <= 0:
                payload["html"] = ""
            else:
                payload["html"] = str(payload.get("html") or "")[:html_limit]
            candidates.append(payload)
        return {
            "schema": spec.get("schema"),
            "selector": selector,
            "viewport": {"width": VIEWPORT[0], "height": VIEWPORT[1]},
            "count": len(found),
            "candidates": candidates,
        }


def target_lesson() -> Lesson:
    return Lesson(index=0, title="从数据到知识", level=3, lesson_id=TARGET_ID, sort_no="1.2")


@pytest.fixture(autouse=True)
def _fast_polling(monkeypatch: pytest.MonkeyPatch) -> None:
    """把激活观察/轮询压到毫秒级（这些用例不该真等 1.5s）。"""
    monkeypatch.setattr(wisdom_module, "STRATEGY_OBSERVE_MS", 40)
    monkeypatch.setattr(wisdom_module, "ACTIVATE_POLL_MS", 5)
    monkeypatch.setattr(wisdom_module, "CLICK_TIMEOUT_MS", 300)


# =============================================================================
# 1. 纯函数：transform / 可见性判定
# =============================================================================


def test_transformed_offset_parses_matrix_and_translate() -> None:
    """易盾的 computed transform 是 matrix(...)：要能取出 -1000000 的平移量。"""
    assert transformed_offset("none") is None
    assert transformed_offset("") is None
    assert transformed_offset("matrix(1, 0, 0, 1, -1000000, 0)") == (-1000000.0, 0.0)
    assert transformed_offset("matrix(1, 0, 0, 1, 0, -999999.5)") == (0.0, -999999.5)
    assert transformed_offset("translate(-1000000px, 0px)") == (-1000000.0, 0.0)
    assert transformed_offset("translateX(-1000000px)") == (-1000000.0, 0.0)
    assert transformed_offset("translateY(24px)") == (0.0, 24.0)
    assert transformed_offset("translate(50%, 0)") is None  # 百分比不猜


def test_judge_rejects_invisible_and_offscreen_candidates() -> None:
    """宽高为 0 / display:none / visibility:hidden / opacity:0 / 视口外都不算可见。"""
    viewport = VIEWPORT
    assert judge_overlay_visibility(None, (), viewport)[0] is False
    assert judge_overlay_visibility((0.0, 0.0, 0.0, 0.0), (), viewport)[0] is False
    assert judge_overlay_visibility((10.0, 10.0, 100.0, 40.0), (), viewport)[0] is True
    hidden, reason = judge_overlay_visibility(
        (10.0, 10.0, 100.0, 40.0), (OverlayStyle(display="none"),), viewport
    )
    assert hidden is False and "display:none" in reason
    hidden, reason = judge_overlay_visibility(
        (10.0, 10.0, 100.0, 40.0), (OverlayStyle(visibility="hidden"),), viewport
    )
    assert hidden is False and "visibility:hidden" in reason
    hidden, reason = judge_overlay_visibility(
        (10.0, 10.0, 100.0, 40.0), (OverlayStyle(opacity=0.0),), viewport
    )
    assert hidden is False and "opacity" in reason
    hidden, reason = judge_overlay_visibility((0.0, -1000000.0, 300.0, 153.0), (), viewport)
    assert hidden is False and "视口不相交" in reason
    hidden, reason = judge_overlay_visibility(
        (10.0, 10.0, 100.0, 40.0),
        (OverlayStyle(), OverlayStyle(tag="div", transform="matrix(1, 0, 0, 1, -1000000, 0)")),
        viewport,
    )
    assert hidden is False and "transform" in reason
    hidden, reason = judge_overlay_visibility(
        (10.0, 10.0, 100.0, 40.0),
        (
            OverlayStyle(),
            OverlayStyle(
                tag="div",
                position="fixed",
                rect=(0.0, -1000000.0, 300.0, 153.0),
            ),
        ),
        viewport,
    )
    assert hidden is False and "position:fixed" in reason

# =============================================================================
# 2. 假页：离屏容器不阻断 / 视口内弹窗阻断
# =============================================================================


async def test_offscreen_tcaptcha_container_is_not_blocking_and_activation_runs() -> None:
    """离屏预加载的易盾容器（y=-1000000）→ 不阻断，激活照常点下去（真机误报的修法）。"""
    page = FakePage(
        probes={
            TCAPTCHA_SELECTOR: [
                candidate((0.0, -1000000.0, 300.0, 153.0), cls="", position="static")
            ]
        }
    )
    adapter = WisdomAdapter()

    assert await adapter.overlays(page) == ()
    assert await adapter.blocking_overlays(page) == ()
    outcome = await adapter.activate(page, target_lesson())

    assert outcome is not None
    assert page.current == TARGET_ID  # 真的点下去了
    assert page.mouse.clicks


async def test_in_viewport_yidun_modal_blocks_and_carries_evidence() -> None:
    """视口内的真弹窗 → 阻断，异常带 overlays + 现场证据（rect/视口/判定原因）。"""
    page = FakePage(
        probes={
            MODAL_SELECTOR: [
                candidate(
                    (420.0, 300.0, 600.0, 300.0),
                    html="<div class='yidun_modal'>请完成安全验证</div>",
                )
            ],
            TCAPTCHA_SELECTOR: [
                candidate((0.0, -1000000.0, 300.0, 153.0), cls="", position="static")
            ],
        }
    )
    adapter = WisdomAdapter()

    overlays = await adapter.overlays(page)
    assert [overlay.kind for overlay in overlays] == [OverlayKind.CAPTCHA]
    assert overlays[0].handle == MODAL_SELECTOR and overlays[0].blocking is True

    with pytest.raises(WisdomActivateBlockedError) as raised:
        await adapter.activate(page, target_lesson())

    err = raised.value
    assert err.overlays and err.overlays[0].handle == MODAL_SELECTOR
    assert page.mouse.clicks == []  # 明知被验证挡住就不乱点
    evidence = err.evidence
    assert isinstance(evidence, dict)
    assert evidence["schema"] == OVERLAY_PROBE_SCHEMA
    assert evidence["viewport"] == {"width": VIEWPORT[0], "height": VIEWPORT[1]}
    assert "SECRET" not in str(evidence["url"])
    assert "recruitAndCourseId=7" in str(evidence["url"])
    rules = {rule["selector"]: rule for rule in evidence["rules"]}
    modal_rule = rules[MODAL_SELECTOR]
    assert modal_rule["visible_count"] == 1 and modal_rule["blocking"] is True
    modal_candidate = modal_rule["candidates"][0]
    assert modal_candidate["visible"] is True
    assert modal_candidate["rect"] == rect_dict(420.0, 300.0, 600.0, 300.0)
    assert "视口" in modal_candidate["reason"]
    tcaptcha_rule = rules[TCAPTCHA_SELECTOR]
    assert tcaptcha_rule["visible_count"] == 0
    assert "视口不相交" in tcaptcha_rule["candidates"][0]["reason"]
    assert "请完成安全验证" in evidence["overlay_html"]


async def test_ancestor_offscreen_transform_is_not_blocking() -> None:
    """自身 rect 看着在视口里，但祖先被 translate(-1000000px) 平移出屏 → 不算遮挡。"""
    page = FakePage(
        probes={
            MODAL_SELECTOR: [
                candidate(
                    (420.0, 300.0, 600.0, 300.0),
                    ancestors=(
                        style_dict(
                            (420.0, 300.0, 600.0, 300.0),
                            cls="yidun_popup",
                            transform="matrix(1, 0, 0, 1, -1000000, 0)",
                        ),
                    ),
                )
            ]
        }
    )

    assert await WisdomAdapter().overlays(page) == ()


async def test_ancestor_fixed_outside_viewport_is_not_blocking() -> None:
    """祖先 position:fixed 且在视口外（rect y=-1000000）→ 不算遮挡。"""
    page = FakePage(
        probes={
            TCAPTCHA_SELECTOR: [
                candidate(
                    (0.0, 0.0, 300.0, 153.0),
                    ancestors=(
                        style_dict(
                            (0.0, -1000000.0, 300.0, 153.0),
                            cls="tcaptcha",
                            position="fixed",
                        ),
                    ),
                )
            ]
        }
    )

    assert await WisdomAdapter().overlays(page) == ()


async def test_opacity_zero_modal_is_not_blocking() -> None:
    """SDK 预创建、opacity:0 等着淡入的对话框 → 不算遮挡（is_visible 会误判成 True）。"""
    page = FakePage(
        probes={
            MODAL_SELECTOR: [candidate((420.0, 300.0, 600.0, 300.0), opacity=0.0)],
        }
    )

    assert await WisdomAdapter().overlays(page) == ()


async def test_zero_size_rect_is_not_blocking() -> None:
    page = FakePage(
        probes={MODAL_SELECTOR: [candidate((0.0, 0.0, 0.0, 0.0))]},
    )

    assert await WisdomAdapter().overlays(page) == ()


async def test_probe_failure_falls_back_to_locator_viewport_check() -> None:
    """探针不可用（老假页 / evaluate 抛错）→ 退回 locator + 视口判定，不倒退功能。"""
    page = FakePage(probe_error=RuntimeError("页面还没 load 完"))
    adapter = WisdomAdapter()

    # 兜底路径下 locator 命中 0（EmptyLocator）→ 没有遮挡，激活能走完
    assert await adapter.overlays(page) == ()
    await adapter.activate(page, target_lesson())
    assert page.current == TARGET_ID

# =============================================================================
# 3. 证据采集：rules / 候选 rect+视口+判定 / 脱敏 URL / overlay.html
# =============================================================================


async def test_collect_overlay_evidence_records_rect_viewport_and_verdict() -> None:
    """证据里每个候选都带 rect / visible / reason；离屏容器与真弹窗能一眼分开。"""
    page = FakePage(
        probes={
            MODAL_SELECTOR: [
                candidate(
                    (420.0, 300.0, 600.0, 300.0),
                    html="<div class='yidun_modal'>请完成安全验证</div>",
                )
            ],
            TCAPTCHA_SELECTOR: [
                candidate((0.0, -1000000.0, 300.0, 153.0), cls="", position="static")
            ],
        }
    )
    blocking = await WisdomAdapter().blocking_overlays(page)
    evidence = await collect_overlay_evidence(page, blocking=blocking, note="单测")

    assert evidence["note"] == "单测"
    assert evidence["viewport"] == {"width": VIEWPORT[0], "height": VIEWPORT[1]}
    assert "SECRET" not in str(evidence["url"])
    rules = {rule["selector"]: rule for rule in evidence["rules"]}
    assert set(rules) >= {MODAL_SELECTOR, TCAPTCHA_SELECTOR}
    assert rules[MODAL_SELECTOR]["hit_count"] >= 1
    assert rules[MODAL_SELECTOR]["candidates"][0]["visible"] is True
    assert rules[TCAPTCHA_SELECTOR]["candidates"][0]["visible"] is False
    assert "y=-1e+06" in rules[TCAPTCHA_SELECTOR]["candidates"][0]["reason"]
    assert "请完成安全验证" in str(evidence["overlay_html"])

