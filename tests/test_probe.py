"""课型探测单测：候选顺序、catalog.json 结构、进度解析、脱敏与快照落盘（不碰浏览器）。"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from core.diagnose.catalog_spec import (
    CATALOG_SPECS,
    DEFAULT_CANDIDATE_ORDER,
    CatalogProbeResult,
    LessonProbe,
    build_catalog_document,
    catalog_status,
    detect_catalog,
    parse_progress,
    resolve_candidate_order,
)
from core.diagnose.snapshot import (
    MASK,
    SnapshotError,
    capture,
    count_selector_hits,
    is_sensitive_param,
    normalize_selectors,
    redact_params,
    redact_url,
    strip_scripts_from_html,
)

COURSE_URL = (
    "https://onlineweb.zhihuishu.com/onlinestuh5?courseId=42&token=secret-token-value"
)


class FakeLocator:
    """只返回固定命中数的 locator 桩。"""

    def __init__(self, count: int) -> None:
        self._count = count

    async def count(self) -> int:
        return self._count


class FakePage:
    """快照测试用的最小 Page 桩（content/screenshot/title/evaluate/locator）。"""

    def __init__(self, *, counts: dict[str, int] | None = None) -> None:
        self.url = COURSE_URL
        self.viewport_size = {"width": 1440, "height": 900}
        self.counts = counts or {}
        self.screenshot_calls: list[dict] = []

    async def content(self) -> str:
        return "<html><body><div class=child-info>课时</div></body></html>"

    async def screenshot(self, path: str, full_page: bool = False) -> None:
        self.screenshot_calls.append({"path": path, "full_page": full_page})
        Path(path).write_bytes(b"PNG")

    async def title(self) -> str:
        return "假课程页"

    async def evaluate(self, script: str) -> str:
        return "Mozilla/5.0 (FakePage)"

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator(self.counts.get(selector, 0))


class ClosedPage:
    """content() 直接抛错，模拟页面已关闭。"""

    @property
    def url(self) -> str:
        return ""

    async def content(self) -> str:
        raise RuntimeError("target page, context or browser has been closed")


def test_catalog_specs_cover_five_course_types() -> None:
    """spec 的 5 类课型齐全，ai_smart 是观察位（无选择器）。"""
    assert list(CATALOG_SPECS) == ["legacy", "wisdom", "fusion", "hike", "ai_smart"]
    for platform_id in ("legacy", "wisdom", "fusion", "hike"):
        spec = CATALOG_SPECS[platform_id]
        assert spec.has_selectors, platform_id
        assert spec.item and spec.title and spec.progress, platform_id
    ai_smart = CATALOG_SPECS["ai_smart"]
    assert not ai_smart.has_selectors
    assert ai_smart.status == "unsupported"
    assert ai_smart.spec_key == "ai-smart"
    # spec/selectors.yaml 明确 fusion 没有 course_title，保持 None，不臆造
    assert CATALOG_SPECS["fusion"].course_title is None
    assert CATALOG_SPECS["wisdom"].progress_attribute == "aria-valuenow"


def test_resolve_candidate_order_default() -> None:
    """默认候选顺序 = wisdom → legacy → fusion（spec detection.default_order）。"""
    assert DEFAULT_CANDIDATE_ORDER == ("wisdom", "legacy", "fusion")
    assert resolve_candidate_order("https://onlineweb.zhihuishu.com/onlinestuh5") == (
        "wisdom",
        "legacy",
        "fusion",
    )


def test_resolve_candidate_order_branches() -> None:
    """hike 独占（不降级）；fusioncourseh5 走 fusion 优先。"""
    assert resolve_candidate_order("https://hike.zhihuishu.com/course/1") == ("hike",)
    assert resolve_candidate_order("https://HIKE.ZHIHUISHU.COM/x") == ("hike",)
    assert resolve_candidate_order("https://fusioncourseh5.zhihuishu.com/study/index") == (
        "fusion",
        "wisdom",
        "legacy",
    )
    # 真实融合课链接（wisdom-mooc）不含 fusioncourseh5，走默认顺序（spec 待实测项）
    assert resolve_candidate_order("https://wisdom-mooc.zhihuishu.com/study/index") == (
        "wisdom",
        "legacy",
        "fusion",
    )


def test_detect_catalog_first_hit_wins() -> None:
    """按候选顺序取第一个命中，不是取命中最多（与上游语义一致）。"""
    results = [
        CatalogProbeResult("wisdom", count=0),
        CatalogProbeResult("legacy", count=2),
        CatalogProbeResult("fusion", count=9),
    ]
    assert detect_catalog(("wisdom", "legacy", "fusion"), results) == "legacy"


def test_detect_catalog_returns_none_when_all_miss() -> None:
    """全都没命中 → None（CLI 退出码 3）。"""
    results = [CatalogProbeResult(platform_id) for platform_id in CATALOG_SPECS]
    assert detect_catalog(DEFAULT_CANDIDATE_ORDER, results) is None


def test_hike_branch_never_falls_back() -> None:
    """hike URL 只试 hike：即使别的课型有命中也不算识别（spec 明确不降级）。"""
    results = [
        CatalogProbeResult("hike", count=0),
        CatalogProbeResult("wisdom", count=5),
    ]
    order = resolve_candidate_order("https://hike.zhihuishu.com/x")
    assert detect_catalog(order, results) is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("100%", 100.0),
        ("66%", 66.0),
        (" 88 % ", 88.0),
        ("66.9", 66.0),
        ("-5", 0.0),
        ("120", 100.0),
        ("0%", 0.0),
        ("", None),
        ("   ", None),
        (None, None),
        ("abc", None),
        ("nan", None),
        ("inf", None),
    ],
)
def test_parse_progress(raw: str | None, expected: float | None) -> None:
    """进度解析：去百分号 → float → 截断 → 夹紧；读不到返回 None（不用 0.0 冒充）。"""
    assert parse_progress(raw) == expected


def test_catalog_status() -> None:
    """状态判定：观察位 / 出错 / 命中 / 未命中。"""
    assert catalog_status(CATALOG_SPECS["ai_smart"], CatalogProbeResult("ai_smart")) == "unsupported"
    assert (
        catalog_status(CATALOG_SPECS["legacy"], CatalogProbeResult("legacy", error="boom"))
        == "error"
    )
    assert catalog_status(CATALOG_SPECS["legacy"], CatalogProbeResult("legacy", count=3)) == "hit"
    assert catalog_status(CATALOG_SPECS["legacy"], CatalogProbeResult("legacy")) == "miss"


def test_build_catalog_document_structure() -> None:
    """catalog.json 结构、抽样课时数、脱敏与 JSON 可序列化。"""
    results = [
        CatalogProbeResult(
            "legacy",
            count=2,
            lessons=(
                LessonProbe(index=0, title="1.1 绪论", progress=50.0, raw_progress="50%"),
                LessonProbe(index=1, title=None, error="读标题失败：TimeoutError"),
            ),
        ),
        CatalogProbeResult("wisdom", count=0),
        CatalogProbeResult("fusion", count=0, error="统计 item 失败：TimeoutError"),
        CatalogProbeResult("hike", count=0),
        CatalogProbeResult("ai_smart", count=0),
    ]
    document = build_catalog_document(
        url=COURSE_URL,
        results=results,
        candidate_order=("wisdom", "legacy", "fusion"),
        detected="legacy",
        note="单测",
        browser={"channel": "msedge", "headless": True, "version": "159.0"},
        page_title="假课程页",
        waited_ms=900,
        warnings=["一条警告"],
    )
    assert document["schema"] == "lumina.catalog/1"
    assert "captured_at" in document
    datetime.fromisoformat(document["captured_at"])
    assert document["url"].endswith("courseId=42&token=REDACTED")
    assert "secret-token-value" not in json.dumps(document, ensure_ascii=False)
    assert document["detection"]["candidate_order"] == ["wisdom", "legacy", "fusion"]
    assert document["detection"]["detected"] == "legacy"
    assert document["detection"]["waited_ms"] == 900
    assert document["detection"]["wait_timed_out"] is False
    assert document["page"]["title"] == "假课程页"
    assert document["browser"]["channel"] == "msedge"
    assert document["warnings"] == ["一条警告"]
    catalogs = document["catalogs"]
    assert set(catalogs) == set(CATALOG_SPECS)
    assert catalogs["legacy"]["status"] == "hit"
    assert catalogs["legacy"]["count"] == 2
    assert catalogs["legacy"]["lessons"][0]["title"] == "1.1 绪论"
    assert catalogs["legacy"]["lessons"][0]["progress"] == 50.0
    assert catalogs["legacy"]["lessons"][1]["error"]
    assert catalogs["wisdom"]["status"] == "miss"
    assert catalogs["fusion"]["status"] == "error"
    assert catalogs["ai_smart"]["status"] == "unsupported"
    assert catalogs["ai_smart"]["item_selector"] is None
    assert catalogs["legacy"]["selectors"]["item"] == ".clearfix.video"
    # 抽样上限默认 3 个课时
    assert document["lesson_preview_limit"] == 3
    json.dumps(document, ensure_ascii=False)


def test_build_catalog_document_truncates_lessons() -> None:
    """每个课型最多落 preview_limit 个课时。"""
    lessons = tuple(LessonProbe(index=index, title=f"课时 {index}") for index in range(5))
    document = build_catalog_document(
        url="https://example.com/course",
        results=[CatalogProbeResult("legacy", count=5, lessons=lessons)],
    )
    assert len(document["catalogs"]["legacy"]["lessons"]) == 3
    assert document["detection"]["detected"] is None


def test_build_catalog_document_rejects_unknown_ids() -> None:
    """未知课型 id 直接报错（避免静默写坏 catalog.json）。"""
    with pytest.raises(ValueError):
        build_catalog_document(url="https://x.com", results=[], candidate_order=("bogus",))
    with pytest.raises(ValueError):
        build_catalog_document(url="https://x.com", results=[], detected="bogus")


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "https://x.com/a?courseId=1&token=abc#/play",
            "https://x.com/a?courseId=1&token=REDACTED#/play",
        ),
        ("about:blank", "about:blank"),
        ("", ""),
        ("https://x.com/path", "https://x.com/path"),
        ("https://u:pass@x.com/p", "https://u:REDACTED@x.com/p"),
        (
            "https://x.com/?access_token=zzz&api_key=k&courseId=9",
            "https://x.com/?access_token=REDACTED&api_key=REDACTED&courseId=9",
        ),
        (
            "https://x.com/#access_token=abc&tab=1",
            "https://x.com/#access_token=REDACTED&tab=1",
        ),
        ("https://x.com/?debug", "https://x.com/?debug"),
    ],
)
def test_redact_url(url: str, expected: str) -> None:
    """URL 脱敏：只打码凭证类值，路径与普通参数原样保留。"""
    assert redact_url(url) == expected


def test_redact_url_handles_invalid_url() -> None:
    """解析失败的 URL 原样返回（脱敏不能把探测流程搞崩）。"""
    broken = "https://[::1"
    assert redact_url(broken) == broken


@pytest.mark.parametrize(
    ("name", "sensitive"),
    [
        ("token", True),
        ("accessToken", True),
        ("access_token", True),
        ("sessionid", True),
        ("JSESSIONID", True),
        ("sign", True),
        ("sig", True),
        ("sid", True),
        ("key", True),
        ("apiKey", True),
        ("api_key", True),
        ("courseId", False),
        ("hotkey", False),
        ("", False),
    ],
)
def test_is_sensitive_param(name: str, sensitive: bool) -> None:
    """凭证字段识别：token/auth/session/sign 类打码，业务字段不动。"""
    assert is_sensitive_param(name) is sensitive


def test_redact_params_keeps_order_and_blank_values() -> None:
    """参数顺序保持不变；无值参数保持无值。"""
    assert redact_params("a=1&token=t&b=2") == f"a=1&token={MASK}&b=2"
    assert redact_params("debug") == "debug"
    assert redact_params("") == ""


def test_strip_scripts_from_html() -> None:
    """去脚本化：script 标签与行内 on* 事件属性都被去掉。"""
    html = "<html><script>alert(1)</script><body onclick=x><p>正文</p></body></html>"
    stripped = strip_scripts_from_html(html)
    assert "<script" not in stripped.lower()
    assert "alert(1)" not in stripped
    assert "onclick" not in stripped
    assert "<p>正文</p>" in stripped


def test_normalize_selectors() -> None:
    """选择器输入既能是 mapping 也能是列表。"""
    assert normalize_selectors({"a": ".a"}) == {"a": ".a"}
    assert normalize_selectors([".a", ".b"]) == {".a": ".a", ".b": ".b"}
    assert normalize_selectors(None) == {}


async def test_capture_writes_snapshot_and_redacts(tmp_path: Path) -> None:
    """快照落三件套；meta.json 脱敏且带选择器命中统计。"""
    page = FakePage(counts={".child-info.hasvideo": 12})
    snapshot = await capture(
        page,
        tmp_path / "snap",
        "单测快照",
        selectors={"item": ".child-info.hasvideo", "missing": ".nope"},
        browser_version="159.0.4402.55",
    )
    assert snapshot.html_path.exists()
    assert snapshot.screenshot_path is not None and snapshot.screenshot_path.exists()
    assert snapshot.meta_path.exists()
    assert snapshot.warnings == ()
    meta = json.loads(snapshot.meta_path.read_text(encoding="utf-8"))
    assert meta["schema"] == "lumina.snapshot/1"
    assert meta["note"] == "单测快照"
    assert meta["url"].endswith("courseId=42&token=REDACTED")
    assert "secret-token-value" not in json.dumps(meta, ensure_ascii=False)
    assert meta["title"] == "假课程页"
    assert meta["user_agent"] == "Mozilla/5.0 (FakePage)"
    assert meta["browser_version"] == "159.0.4402.55"
    assert meta["viewport"] == {"width": 1440, "height": 900}
    assert meta["selector_hits"] == {"item": 12, "missing": 0}
    assert meta["files"] == {"html": "page.html", "screenshot": "page.png"}
    html = snapshot.html_path.read_text(encoding="utf-8")
    assert "child-info" in html
    assert page.screenshot_calls[0]["full_page"] is True


async def test_capture_strip_scripts_option(tmp_path: Path) -> None:
    """strip_scripts=True 时归档的 HTML 已去脚本。"""
    page = FakePage()
    page.content = lambda: None  # type: ignore[method-assign]

    async def content() -> str:
        return "<html><script>bad()</script><body>ok</body></html>"

    page.content = content  # type: ignore[method-assign]
    snapshot = await capture(page, tmp_path / "snap2", strip_scripts=True, screenshot=False)
    html = snapshot.html_path.read_text(encoding="utf-8")
    assert "bad()" not in html
    assert "ok" in html
    assert snapshot.screenshot_path is None


async def test_capture_raises_snapshot_error_when_page_closed(tmp_path: Path) -> None:
    """拿不到 HTML（页面关闭）→ SnapshotError，不静默写空文件。"""
    with pytest.raises(SnapshotError):
        await capture(ClosedPage(), tmp_path / "snap3", "关闭")


async def test_count_selector_hits_without_locator() -> None:
    """页面对象不支持 locator 时跳过统计并记警告（单测桩场景）。"""

    class Plain:
        pass

    hits, warnings = await count_selector_hits(Plain(), {"a": ".a"})
    assert hits == {}
    assert warnings
