"""适配器注册表与空实现适配器单测（不碰浏览器、不联网）。"""

from __future__ import annotations

import pytest

from core.platform.adapters import (
    ADAPTER_CLASSES,
    AiSmartAdapter,
    FusionAdapter,
    HikeAdapter,
    LegacyAdapter,
)
from core.platform.base import CourseAdapter, DetectionProbe
from core.platform.registry import (
    DEFAULT_ADAPTER_IDS,
    DuplicateAdapterError,
    Registry,
    UnsupportedPlatformError,
    build_default_registry,
)

HUGE_URL = "https://example.com/course/1"


class FakePage:
    """只满足 PageLike 的假页面（证明适配器不依赖 Playwright）。"""

    def __init__(self, url: str) -> None:
        self.url = url


class FakeAdapter:
    """可配置命中规则的假适配器，用于注册表行为测试。"""

    def __init__(self, adapter_id: str, *, hint: str = "", exclusive: bool = False) -> None:
        self.id = adapter_id
        self.display_name = adapter_id
        self.url_hints = (hint,) if hint else ()
        self.probe_markers = ()
        self.exclusive = exclusive

    def matches(self, url: str, probe: DetectionProbe | None = None) -> bool:
        return bool(self.url_hints) and self.url_hints[0] in url

    async def catalog(self, page):  # pragma: no cover - 未使用
        raise NotImplementedError

    async def activate(self, page, lesson):  # pragma: no cover - 未使用
        raise NotImplementedError

    async def is_active(self, page, lesson):  # pragma: no cover - 未使用
        raise NotImplementedError

    async def progress(self, page, lesson=None):  # pragma: no cover - 未使用
        raise NotImplementedError

    async def overlays(self, page):  # pragma: no cover - 未使用
        raise NotImplementedError


def test_five_adapters_are_exported() -> None:
    ids = [adapter_cls().id for adapter_cls in ADAPTER_CLASSES]
    assert len(ids) == 5
    assert set(ids) == set(DEFAULT_ADAPTER_IDS)


@pytest.mark.parametrize("adapter_cls", ADAPTER_CLASSES)
def test_adapters_satisfy_protocol(adapter_cls: type) -> None:
    adapter = adapter_cls()
    assert isinstance(adapter, CourseAdapter)
    assert adapter.id and adapter.display_name


def test_default_registry_registers_only_implemented_wisdom() -> None:
    """P0-1：默认注册表只注册已实现课型（wisdom）；其余四类只登记为「暂不支持」。"""
    registry = build_default_registry()
    assert len(registry) == 1
    assert registry.ids() == ("wisdom",)
    assert registry.detect("https://studywisdomh5.zhihuishu.com/x").id == "wisdom"
    # 已知但未实现的课型：detect 返回 None（不能拿到空壳适配器去抛 NotImplementedError）
    assert registry.detect("https://hike.zhihuishu.com/course/1") is None
    assert registry.detect("https://fusioncourseh5.zhihuishu.com/x") is None
    assert registry.detect("https://studyh5.zhihuishu.com/videoStudy.html") is None
    assert set(registry.unsupported_ids) == {"legacy", "fusion", "hike", "ai_smart"}
    # 适配器代码仍在（接口测试仍覆盖），只是默认注册表不再注册空壳
    assert len(ADAPTER_CLASSES) == 5


def test_unknown_url_falls_back_to_implemented_wisdom() -> None:
    """上游 default_order 仍保留，但候选链只含已实现的 wisdom（未注册的不参与）。"""
    registry = build_default_registry()
    assert registry.detect(HUGE_URL) is None
    assert registry.resolve(HUGE_URL).id == "wisdom"
    chain = [adapter.id for adapter in registry.candidates(HUGE_URL)]
    assert chain == ["wisdom"]
    assert "ai_smart" not in chain
    assert "legacy" not in chain and "fusion" not in chain


def test_probe_markers_identify_implemented_and_explain_unsupported() -> None:
    """探测标记：已实现的 wisdom 可命中；未实现的 fusion/hike 给出「暂不支持」说明。"""
    registry = build_default_registry()
    wisdom_probe = DetectionProbe(markers=frozenset({".child-info.hasvideo"}))
    assert registry.detect(HUGE_URL, wisdom_probe).id == "wisdom"
    fusion_probe = DetectionProbe(markers=frozenset({".chapter-item"}))
    assert registry.detect(HUGE_URL, fusion_probe) is None
    assert registry.candidates(HUGE_URL, fusion_probe) == ()
    detail = registry.explain_unsupported(HUGE_URL, fusion_probe)
    assert detail is not None and "该课型暂不支持" in detail and "fusion" in detail
    with pytest.raises(UnsupportedPlatformError) as excinfo:
        registry.resolve(HUGE_URL, fusion_probe)
    assert "暂不支持" in str(excinfo.value)
    hike_probe = DetectionProbe(markers=frozenset({".file-item"}))
    assert registry.detect(HUGE_URL, hike_probe) is None
    assert "hike" in (registry.explain_unsupported(HUGE_URL, hike_probe) or "")


def test_hike_is_exclusive_and_unsupported_never_degrades_to_wisdom() -> None:
    """hike 仍独占：命中已知未实现课型时不能用 fallback 猜成 wisdom 去跑。"""
    registry = build_default_registry()
    url = "https://hike.zhihuishu.com/course/1"
    assert registry.candidates(url) == ()
    with pytest.raises(UnsupportedPlatformError) as excinfo:
        registry.resolve(url)
    assert "该课型暂不支持" in str(excinfo.value)
    assert "hike" in str(excinfo.value)
    assert "hike" in (registry.explain_unsupported(url) or "")
    # 未知 URL（不命中任何未实现课型）仍按既有 fallback 选 wisdom
    assert registry.resolve(HUGE_URL).id == "wisdom"


def test_custom_fallback_order_is_respected() -> None:
    """自定义 fallback_order 只在已注册（已实现）适配器里选。"""
    registry = Registry(fallback_order=("legacy", "wisdom"))
    legacy = FakeAdapter("legacy", hint="legacy.example")
    registry.register(legacy)
    assert registry.resolve(HUGE_URL) is legacy
    default = build_default_registry(fallback_order=("legacy",))
    # legacy 未注册：不得因为写在 fallback 里就被选中
    assert default.candidates(HUGE_URL) == ()
    with pytest.raises(UnsupportedPlatformError):
        default.resolve(HUGE_URL)


def test_resolve_raises_when_nothing_registered() -> None:
    registry = Registry()
    with pytest.raises(UnsupportedPlatformError) as excinfo:
        registry.resolve(HUGE_URL)
    assert excinfo.value.url == HUGE_URL
    assert excinfo.value.tried == ()


def test_register_get_contains_and_unregister() -> None:
    registry = Registry()
    adapter = FakeAdapter("fake", hint="fake.example")
    registry.register(adapter)
    assert "fake" in registry
    assert registry.get("fake") is adapter
    assert registry.try_get("fake") is adapter
    assert registry.try_get("missing") is None
    with pytest.raises(KeyError):
        registry.get("missing")
    registry.unregister("fake")
    assert "fake" not in registry
    registry.unregister("fake")


def test_duplicate_registration_requires_override() -> None:
    registry = Registry()
    registry.register(FakeAdapter("fake"))
    with pytest.raises(DuplicateAdapterError):
        registry.register(FakeAdapter("fake"))
    registry.register(FakeAdapter("fake"), override=True)
    assert len(registry) == 1


def test_adapter_without_id_is_rejected() -> None:
    class NoIdAdapter(FakeAdapter):
        def __init__(self) -> None:
            super().__init__("")

    with pytest.raises(ValueError):
        Registry().register(NoIdAdapter())


def test_priority_orders_matching_candidates() -> None:
    registry = Registry()
    low = FakeAdapter("low", hint="same.example")
    high = FakeAdapter("high", hint="same.example")
    registry.register(low, priority=50)
    registry.register(high, priority=10)
    assert [adapter.id for adapter in registry.matches("https://same.example/x")] == [
        "high",
        "low",
    ]
    assert registry.detect("https://same.example/x") is high


@pytest.mark.parametrize("adapter_cls", [LegacyAdapter, FusionAdapter, HikeAdapter])
async def test_unimplemented_methods_raise_with_todo(adapter_cls: type) -> None:
    """仍为空实现的课型：方法体必须是明确的 TODO 异常，不允许静默返回。

    wisdom 已由 T10 实现（覆盖见 tests/test_wisdom_adapter.py 的真机 fixture 回放），
    所以从这份「必须抛 NotImplementedError」的名单里移出。
    """
    adapter = adapter_cls()
    page = FakePage(HUGE_URL)
    with pytest.raises(NotImplementedError, match="T5"):
        await adapter.catalog(page)
    with pytest.raises(NotImplementedError, match="T5"):
        await adapter.activate(page, None)
    with pytest.raises(NotImplementedError, match="T5"):
        await adapter.is_active(page, None)
    with pytest.raises(NotImplementedError, match="T5"):
        await adapter.progress(page)
    with pytest.raises(NotImplementedError, match="T5"):
        await adapter.overlays(page)


def test_matches_uses_url_hints_weakly() -> None:
    assert LegacyAdapter().matches("https://studyh5.zhihuishu.com/videoStudy.html")
    assert not LegacyAdapter().matches(HUGE_URL)
    assert HikeAdapter().matches("https://hike.zhihuishu.com/x")
    assert not AiSmartAdapter().matches(HUGE_URL)


def test_probe_markers_make_probe_only_adapter_matchable() -> None:
    adapter = FusionAdapter()
    probe = DetectionProbe(markers=frozenset({".chapter-content-second"}))
    assert adapter.matches(HUGE_URL, probe)
    assert not adapter.matches(HUGE_URL)
