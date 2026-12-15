"""probe_catalog.py v2 的导航/iframe 行为单测（假 Page / 假帧，不碰真浏览器）。

覆盖任务要求的三条：

1. 直连课程页被弹回首页 → 导航校验失败 → 退出码 4（并落 catalog.json/last-attempt）；
2. 按课程名点卡片进入成功 → 继续探测 → 退出码 0；
3. iframe 里命中 fusion → 采用该帧结果（detection.frame_index 指向 iframe）。

另补一条：--enter-by-name 选不中 → 退出码 5（首页课程列表仍然落盘）。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_TOOLS_DIR = _REPO_ROOT / "tools"
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

import probe_catalog  # noqa: E402

STUDENT_HOME = "https://onlineweb.zhihuishu.com/onlinestuh5"
WISDOM_COURSE = "https://wisdom-mooc.zhihuishu.com/study/index?recruitAndCourseId=4e5a"
FUSION_COURSE = "https://fusioncourseh5.zhihuishu.com/study/index?courseId=1"


class FakeLocator:
    """Playwright Locator 的最小桩（count/nth/first/click/取属性/取文本）。"""

    def __init__(self, target: Any, selector: str, index: int | None = None) -> None:
        self._target = target
        self._selector = selector
        self._index = index

    @property
    def first(self) -> FakeLocator:
        return FakeLocator(self._target, self._selector, 0)

    def nth(self, index: int) -> FakeLocator:
        return FakeLocator(self._target, self._selector, index)

    async def count(self) -> int:
        total = self._target.count_for(self._selector)
        if self._index is None:
            return total
        return 1 if self._index < total else 0

    async def click(self, timeout: int | None = None, **kwargs: Any) -> None:
        await self._target.click_for(self._selector)

    async def get_attribute(self, name: str, timeout: int | None = None) -> str | None:
        return self._target.attribute_for(self._selector, name)

    async def inner_text(self, timeout: int | None = None) -> str:
        return self._target.text_for(self._selector)


class FakeFrame:
    """帧桩：选择器命中数 + 课名/进度文本。"""

    def __init__(
        self,
        url: str,
        *,
        counts: dict[str, int] | None = None,
        name: str = "",
        html: str = "<html><body>frame</body></html>",
    ) -> None:
        self.url = url
        self.name = name
        self.counts = counts or {}
        self.html = html

    def count_for(self, selector: str) -> int:
        total = 0
        for part in selector.split(","):
            total += self.counts.get(part.strip(), 0)
        return total

    def attribute_for(self, selector: str, name: str) -> str | None:
        if name == "aria-valuenow":
            return "100"
        return None

    def text_for(self, selector: str) -> str:
        return "1.1 绪论"

    async def click_for(self, selector: str) -> None:
        raise AssertionError(f"帧不应该被点击：{selector}")

    async def content(self) -> str:
        return self.html

    async def evaluate(self, script: str) -> Any:
        return None

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator(self, selector)


class FakeContext:
    """浏览器上下文桩（只用于「是否开了新标签页」的检查）。"""

    def __init__(self, pages: list[Any]) -> None:
        self.pages = pages


class FakePage:
    """页面桩：goto/url/evaluate/capture 需要的最小能力。"""

    def __init__(
        self,
        *,
        url: str = STUDENT_HOME,
        rows: list[dict[str, Any]] | None = None,
        frames: list[FakeFrame] | None = None,
        click_url: str | None = None,
        goto_map: dict[str, str] | None = None,
        title: str = "假页面",
    ) -> None:
        self.url = url
        self.rows = rows or []
        self.frames = frames or [FakeFrame(url)]
        self.main_frame = self.frames[0]
        self.click_url = click_url
        self.goto_map = goto_map or {}
        self._title = title
        self.viewport_size = {"width": 1440, "height": 900}
        self.screenshot_calls: list[str] = []
        self.context = FakeContext([self])

    async def goto(
        self, url: str, wait_until: str | None = None, timeout: int | None = None
    ) -> None:
        self.url = self.goto_map.get(url, url)

    async def content(self) -> str:
        return "<html><body><div class=hoverList>home</div></body></html>"

    async def screenshot(self, path: str, full_page: bool = False) -> None:
        self.screenshot_calls.append(path)
        Path(path).write_bytes(b"PNG")

    async def title(self) -> str:
        return self._title

    async def evaluate(self, script: str, *args: Any) -> Any:
        if script.strip() == probe_catalog.COURSE_LIST_JS.strip():
            return self.rows
        return "Mozilla/5.0 (FakePage)"

    def count_for(self, selector: str) -> int:
        return 0

    def attribute_for(self, selector: str, name: str) -> str | None:
        return None

    def text_for(self, selector: str) -> str:
        return ""

    async def click_for(self, selector: str) -> None:
        if self.click_url is None:
            raise RuntimeError("这个假页面没有配置点击目标")
        self.url = self.click_url

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator(self, selector)


class FakeSession:
    """BrowserSession 的最小桩。"""

    def __init__(self, page: FakePage, version: str = "159.0.4402.55") -> None:
        self._page = page
        self._version = version
        self.closed = False

    @property
    def page(self) -> FakePage:
        return self._page

    @property
    def browser_version(self) -> str:
        return self._version

    async def open(self) -> FakeSession:
        return self

    async def close(self) -> None:
        self.closed = True


def _args(tmp_path: Path, *extra: str) -> Any:
    """拼一份 CLI 参数（测试统一关掉真等待）。"""
    argv = [
        "--out",
        str(tmp_path / "out"),
        "--headless",
        "--settle",
        "0",
        "--detect-timeout",
        "300",
        "--nav-wait",
        "200",
        "--hold-after-nav",
        "0",
        "--card-wait",
        "0.2",
        *extra,
    ]
    return probe_catalog.build_parser().parse_args(argv)


def _course_row(name: str = "舌尖上的云南") -> dict[str, Any]:
    """首页 courseName 行（与真机 COURSE_LIST_JS 返回结构一致）。"""
    return {
        "index": 0,
        "partition": "共享课",
        "name": name,
        "progress": "100.0%",
        "href": None,
    }


async def test_direct_url_bounced_home_returns_exit_4(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """直连课程页但页面被弹回学生首页 → 导航校验失败 → 退出码 4。"""
    monkeypatch.setattr(probe_catalog, "_PROBE_SETTLE_S", 0.0)
    page = FakePage(url=STUDENT_HOME, goto_map={WISDOM_COURSE: STUDENT_HOME})
    session = FakeSession(page)
    args = _args(tmp_path, "--url", WISDOM_COURSE)
    code = await probe_catalog.run_probe(args, session_factory=lambda config: session)
    assert code == probe_catalog.EXIT_NAV_FAILED == 4
    out = tmp_path / "out"
    catalog = json.loads((out / "catalog.json").read_text(encoding="utf-8"))
    navigation = catalog["navigation"]
    assert navigation["entered"] is False
    assert len(navigation["attempts"]) == 3
    assert all(item["verdict"] == "home" for item in navigation["attempts"])
    assert all(
        item["url"].startswith("https://onlineweb.zhihuishu.com") for item in navigation["attempts"]
    )
    assert (out / "homepage.html").exists()
    assert (out / "homepage.png").exists()
    assert (out / "last-attempt.html").exists()
    assert (out / "dom_candidates.json").exists()
    assert session.closed is True


async def test_enter_by_name_click_enters_course_and_probes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """按课程名点卡片进入成功 → 继续探测（wisdom 命中）→ 退出码 0。"""
    monkeypatch.setattr(probe_catalog, "_PROBE_SETTLE_S", 0.0)
    main_frame = FakeFrame(
        WISDOM_COURSE,
        counts={".child-info.hasvideo": 2},
        html="<html><body><div class=child-info hasvideo></div></body></html>",
    )
    page = FakePage(
        url=STUDENT_HOME,
        rows=[_course_row()],
        frames=[main_frame],
        click_url=WISDOM_COURSE,
        title="假课程页",
    )
    session = FakeSession(page)
    args = _args(tmp_path, "--enter-by-name", "舌尖上的云南")
    code = await probe_catalog.run_probe(args, session_factory=lambda config: session)
    out = tmp_path / "out"
    assert code == probe_catalog.EXIT_OK == 0
    catalog = json.loads((out / "catalog.json").read_text(encoding="utf-8"))
    assert catalog["mode"] == "enter-by-name"
    assert catalog["navigation"]["entered"] is True
    assert catalog["detection"]["detected"] == "wisdom"
    assert catalog["detection"]["frame_index"] == 0
    assert catalog["catalogs"]["wisdom"]["count"] == 2
    courses = json.loads((out / "courses.json").read_text(encoding="utf-8"))
    assert courses["selected"]["name"] == "舌尖上的云南"
    assert courses["selected"]["progress"] == 100.0
    assert (out / "course.html").exists()
    assert (out / "course.png").exists()
    assert (out / "dom_candidates.json").exists()


async def test_iframe_fusion_hit_uses_frame_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """内容在 iframe：主帧 0 命中、融合帧命中 → 采用该帧结果。"""
    monkeypatch.setattr(probe_catalog, "_PROBE_SETTLE_S", 0.0)
    main_frame = FakeFrame(STUDENT_HOME, counts={})
    fusion_frame = FakeFrame(
        FUSION_COURSE,
        counts={".chapter-item": 5, ".chapter-content-second.current": 1},
        name="fusion-frame",
        html="<html><body><div class=chapter-item>融合课</div></body></html>",
    )
    page = FakePage(
        url=STUDENT_HOME,
        rows=[_course_row()],
        frames=[main_frame, fusion_frame],
        click_url=FUSION_COURSE,
    )
    session = FakeSession(page)
    args = _args(tmp_path, "--course-index", "0")
    code = await probe_catalog.run_probe(args, session_factory=lambda config: session)
    out = tmp_path / "out"
    assert code == probe_catalog.EXIT_OK == 0
    catalog = json.loads((out / "catalog.json").read_text(encoding="utf-8"))
    assert catalog["detection"]["detected"] == "fusion"
    assert catalog["detection"]["frame_index"] == 1
    assert catalog["catalogs"]["fusion"]["count"] == 5
    assert catalog["frames"][0]["item_hits"]["fusion"] == 0
    assert catalog["frames"][1]["item_hits"]["fusion"] == 5
    assert (out / "course-frame.html").exists()
    assert catalog["snapshots"]["course_frame"]["html"] == "course-frame.html"


async def test_enter_by_name_not_found_returns_exit_5(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """首页有课程但名字对不上 → 退出码 5，且 courses.json 已经落盘。"""
    monkeypatch.setattr(probe_catalog, "_PROBE_SETTLE_S", 0.0)
    page = FakePage(url=STUDENT_HOME, rows=[_course_row()])
    session = FakeSession(page)
    args = _args(tmp_path, "--enter-by-name", "不存在的课")
    code = await probe_catalog.run_probe(args, session_factory=lambda config: session)
    out = tmp_path / "out"
    assert code == probe_catalog.EXIT_COURSE_NOT_FOUND == 5
    courses = json.loads((out / "courses.json").read_text(encoding="utf-8"))
    assert len(courses["cards"]) == 1
    assert courses["selected"] is None


HOME_HTML = """
<html><body><div id="sharingClassed">
  <div><ul class="datalist"><div class="hoverList"><dl>
    <dt><div class="item-left-course">
      <div class="courseName">舌尖上的云南</div>
      <div class="processNum">100.0%</div>
    </div></dt>
  </dl></div></ul></div>
</div></body></html>
"""


class HtmlOnlyPage(FakePage):
    """evaluate 被沙箱挡住、只能拿 HTML 的页面（退化解析路径）。"""

    async def evaluate(self, script: str, *args: Any) -> Any:
        if script.strip() == probe_catalog.COURSE_LIST_JS.strip():
            raise RuntimeError("qiankun sandbox blocked evaluate")
        return "Mozilla/5.0 (FakePage)"

    async def content(self) -> str:
        return HOME_HTML


async def test_course_list_falls_back_to_html_when_evaluate_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """JS 抽取失败时用 page.content() 纯函数解析首页（退化路径不丢课程）。"""
    monkeypatch.setattr(probe_catalog, "_PROBE_SETTLE_S", 0.0)
    main_frame = FakeFrame(WISDOM_COURSE, counts={".child-info.hasvideo": 1})
    page = HtmlOnlyPage(
        url=STUDENT_HOME,
        frames=[main_frame],
        click_url=WISDOM_COURSE,
    )
    session = FakeSession(page)
    args = _args(tmp_path, "--enter-by-name", "舌尖上的云南")
    code = await probe_catalog.run_probe(args, session_factory=lambda config: session)
    out = tmp_path / "out"
    assert code == probe_catalog.EXIT_OK == 0
    courses = json.loads((out / "courses.json").read_text(encoding="utf-8"))
    assert [card["name"] for card in courses["cards"]] == ["舌尖上的云南"]
    assert courses["cards"][0]["progress"] == 100.0


async def test_entered_but_no_catalog_returns_exit_3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """已进课程页但 5 类课型全 0 命中 → 退出码 3（仍写 frames/catalog 供定选择器）。"""
    monkeypatch.setattr(probe_catalog, "_PROBE_SETTLE_S", 0.0)
    page = FakePage(
        url=STUDENT_HOME,
        rows=[_course_row()],
        frames=[FakeFrame(STUDENT_HOME, counts={})],
        click_url=WISDOM_COURSE,
    )
    session = FakeSession(page)
    args = _args(tmp_path, "--enter-by-name", "舌尖上的云南")
    code = await probe_catalog.run_probe(args, session_factory=lambda config: session)
    out = tmp_path / "out"
    assert code == probe_catalog.EXIT_UNRECOGNIZED == 3
    catalog = json.loads((out / "catalog.json").read_text(encoding="utf-8"))
    assert catalog["detection"]["detected"] is None
    assert catalog["detection"]["wait_timed_out"] is True
    assert catalog["navigation"]["entered"] is True
    assert (out / "dom_candidates.json").exists()


async def test_direct_url_success_probes_course_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """直连课程页且导航校验通过 → 正常探测（退出码 0，mode=direct-url）。"""
    monkeypatch.setattr(probe_catalog, "_PROBE_SETTLE_S", 0.0)
    page = FakePage(url=STUDENT_HOME)
    page.frames = [FakeFrame(WISDOM_COURSE, counts={".child-info.hasvideo": 3})]
    page.main_frame = page.frames[0]
    page.goto_map = {WISDOM_COURSE: WISDOM_COURSE}
    session = FakeSession(page)
    args = _args(tmp_path, "--url", WISDOM_COURSE)
    code = await probe_catalog.run_probe(args, session_factory=lambda config: session)
    out = tmp_path / "out"
    assert code == probe_catalog.EXIT_OK == 0
    catalog = json.loads((out / "catalog.json").read_text(encoding="utf-8"))
    assert catalog["mode"] == "direct-url"
    assert catalog["navigation"]["entered"] is True
    assert catalog["detection"]["detected"] == "wisdom"
    assert (out / "homepage.html").exists()
    assert (out / "course.html").exists()


@pytest.mark.parametrize(
    ("url", "verdict"),
    [
        (STUDENT_HOME, "home"),
        ("https://login.zhihuishu.com/?origin=zhs", "login"),
        (WISDOM_COURSE, "course"),
        (FUSION_COURSE, "course"),
        ("https://hike.zhihuishu.com/course/1", "course"),
        ("https://stuonline.zhihuishu.com/stuonline/x", "platform-other"),
        ("https://example.com/study/index", "foreign"),
        ("", "unknown"),
    ],
)
def test_classify_course_nav_verdicts(url: str, verdict: str) -> None:
    """导航校验结论矩阵（退出码 4 的判据）。"""
    assert probe_catalog.classify_course_nav(url)[0].value == verdict
