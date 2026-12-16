"""适配器注册表：按 URL + 探测结果选课型，并给出 fallback 顺序。

选择规则（依据 ``spec/selectors.yaml`` 的 ``detection.candidate_resolution``）：
1. 先按适配器 ``matches`` 命中收集候选，按注册优先级排序；
2. 命中的适配器若声明 ``exclusive``（hike：URL 含 hike.zhihuishu.com 后不降级），
   直接返回它，不再尝试其它课型；
3. 都没有命中时，按 ``fallback_order`` 依次兜底，
   默认顺序 = 上游 ``default_order``：wisdom → legacy → fusion；
4. 都不行抛 :class:`UnsupportedPlatformError`，由 runner 转成「不可跑」的结束原因。

``ai_smart``（新版 AI 课）刻意**不进** fallback：上游未适配，命中只做体检，
误当 legacy 跑会整轮卡死。

T5 扩展点：
* 新增课型 = 写一个 ``BaseCourseAdapter`` 子类 + 在 :func:`build_default_registry` 里
  调一次 ``register``，不需要改状态机/runner；
* 探测顺序（先采哪个课型的目录特征）由 T5 的 probe 脚本决定，注册表只消费结果。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from core.platform.base import CourseAdapter, DetectionProbe

__all__ = [
    "DEFAULT_ADAPTER_IDS",
    "DEFAULT_FALLBACK_ORDER",
    "DuplicateAdapterError",
    "IMPLEMENTED_ADAPTER_IDS",
    "Registry",
    "UnsupportedPlatformError",
    "build_default_registry",
]

#: 注册表默认兜底顺序 = 上游 ``modules/lesson_navigation.py:96`` 的 default_order。
DEFAULT_FALLBACK_ORDER: tuple[str, ...] = ("wisdom", "legacy", "fusion")

#: 首发五类课型（需求 D15），顺序无关，仅用于自检/UI 展示。
DEFAULT_ADAPTER_IDS: tuple[str, ...] = ("legacy", "wisdom", "fusion", "hike", "ai_smart")
#: 已经实现、可以自动跑的课型（P0-1）：只注册这些。其余适配器代码保留，但只登记为
#: 「已知但暂不支持」，默认注册表不注册 —— 避免识别到空壳适配器后抛 NotImplementedError
#: 把整轮判成 FATAL_ERROR，而是给出明确的 UNSUPPORTED「该课型暂不支持」。
IMPLEMENTED_ADAPTER_IDS: tuple[str, ...] = ("wisdom",)


class DuplicateAdapterError(ValueError):
    """同一个 id 注册两次（除非显式 ``override=True``）。"""


class UnsupportedPlatformError(LookupError):
    """URL 与所有候选都不匹配：课程不在首发支持范围内。"""

    def __init__(self, url: str, tried: Iterable[str], *, detail: str | None = None) -> None:
        self.url = url
        self.tried = tuple(tried)
        self.detail = detail
        if detail:
            super().__init__(detail)
        else:
            joined = ", ".join(self.tried) or "无候选"
            super().__init__(f"无法识别课型：{url}（已尝试 {joined}）")


@dataclass(frozen=True, slots=True)
class _Entry:
    adapter: CourseAdapter
    priority: int
    seq: int


class Registry:
    """课型适配器注册表（注册 / 查询 / 选择）。

    优先级：``priority`` 越小越先被选；相同优先级按注册顺序。
    """

    __slots__ = ("_entries", "_fallback_order", "_seq", "_unsupported")

    def __init__(self, fallback_order: Iterable[str] = DEFAULT_FALLBACK_ORDER) -> None:
        self._entries: dict[str, _Entry] = {}
        self._fallback_order: tuple[str, ...] = tuple(fallback_order)
        self._seq = 0
        #: 已识别但尚未实现的课型适配器（只用于给出「暂不支持」的解释，不参与 detect/resolve）
        self._unsupported: list[CourseAdapter] = []

    # ---- 注册 / 查询 -------------------------------------------------------
    def register(
        self,
        adapter: CourseAdapter,
        *,
        priority: int = 100,
        override: bool = False,
    ) -> CourseAdapter:
        """注册一个适配器；id 重复时抛 :class:`DuplicateAdapterError`。"""
        adapter_id = getattr(adapter, "id", "")
        if not adapter_id:
            raise ValueError("适配器必须有非空 id")
        if adapter_id in self._entries and not override:
            raise DuplicateAdapterError(f"适配器 id 重复：{adapter_id}")
        self._entries[adapter_id] = _Entry(adapter=adapter, priority=priority, seq=self._seq)
        self._seq += 1
        return adapter

    def unregister(self, adapter_id: str) -> None:
        """注销适配器（不存在时静默，方便测试清理）。"""
        self._entries.pop(adapter_id, None)

    def register_unsupported(self, adapter: CourseAdapter) -> CourseAdapter:
        """登记一个「已知但尚未实现」的课型（不参与 detect；只用于给出明确的不支持说明）。"""
        adapter_id = getattr(adapter, "id", "")
        if not adapter_id:
            raise ValueError("适配器必须有非空 id")
        self._unsupported = [item for item in self._unsupported if item.id != adapter_id]
        self._unsupported.append(adapter)
        return adapter

    @property
    def unsupported_ids(self) -> tuple[str, ...]:
        """已识别但尚未实现的课型 id。"""
        return tuple(item.id for item in self._unsupported)

    def unsupported_for(
        self, url: str, probe: DetectionProbe | None = None
    ) -> CourseAdapter | None:
        """URL / 探测是否命中「已知但未实现」的课型；命中返回那个适配器（仅用于解释）。"""
        hits = [item for item in self._unsupported if item.matches(url, probe)]
        for adapter in hits:
            if getattr(adapter, "exclusive", False):
                return adapter
        return hits[0] if hits else None

    def explain_unsupported(
        self, url: str, probe: DetectionProbe | None = None
    ) -> str | None:
        """命中「已知但未实现」课型时返回人话说明；不是这种 URL 返回 ``None``。"""
        adapter = self.unsupported_for(url, probe)
        if adapter is None:
            return None
        supported = "、".join(self.ids()) or "（无）"
        name = getattr(adapter, "display_name", "") or adapter.id
        return (
            f"该课型暂不支持：{name}（{adapter.id}）；当前仅支持：{supported}。"
            "该课型的适配器尚未实现，本轮没有开始学习"
        )

    def get(self, adapter_id: str) -> CourseAdapter:
        """按 id 取适配器；不存在抛 ``KeyError``。"""
        try:
            return self._entries[adapter_id].adapter
        except KeyError:
            raise KeyError(f"未注册的适配器：{adapter_id}") from None

    def try_get(self, adapter_id: str) -> CourseAdapter | None:
        """按 id 取适配器；不存在返回 ``None``。"""
        entry = self._entries.get(adapter_id)
        return entry.adapter if entry is not None else None

    def __contains__(self, adapter_id: object) -> bool:
        return isinstance(adapter_id, str) and adapter_id in self._entries

    def __len__(self) -> int:
        return len(self._entries)

    @property
    def fallback_order(self) -> tuple[str, ...]:
        return self._fallback_order

    def ids(self) -> tuple[str, ...]:
        """已注册 id（按优先级顺序，便于 UI 展示与自检）。"""
        return tuple(entry.adapter.id for entry in self._sorted_entries())

    def adapters(self) -> tuple[CourseAdapter, ...]:
        """已注册适配器（按优先级顺序）。"""
        return tuple(entry.adapter for entry in self._sorted_entries())

    # ---- 选择 -------------------------------------------------------------
    def matches(self, url: str, probe: DetectionProbe | None = None) -> tuple[CourseAdapter, ...]:
        """URL/探测命中的适配器（按优先级排序，不含 fallback）。"""
        hits = [
            entry.adapter for entry in self._sorted_entries() if entry.adapter.matches(url, probe)
        ]
        return tuple(hits)

    def detect(self, url: str, probe: DetectionProbe | None = None) -> CourseAdapter | None:
        """只靠 URL/探测识别；识别不出返回 ``None``（不抛异常）。"""
        hits = self.matches(url, probe)
        for adapter in hits:
            if getattr(adapter, "exclusive", False):
                return adapter
        return hits[0] if hits else None

    def candidates(
        self,
        url: str,
        probe: DetectionProbe | None = None,
        *,
        fallback_order: Iterable[str] | None = None,
    ) -> tuple[CourseAdapter, ...]:
        """尝试顺序 = 命中项（exclusive 时只有它自己）+ fallback 链，已去重。"""
        hits = self.matches(url, probe)
        for adapter in hits:
            if getattr(adapter, "exclusive", False):
                return (adapter,)
        if not hits and self.unsupported_for(url, probe) is not None:
            # 能识别成「已知但未实现」的课型：不靠 fallback 猜成 wisdom（那会跑错课型）
            return ()
        order = tuple(fallback_order) if fallback_order is not None else self._fallback_order
        chain: list[CourseAdapter] = list(hits)
        seen = {adapter.id for adapter in chain}
        for adapter_id in order:
            if adapter_id in seen:
                continue
            adapter = self.try_get(adapter_id)
            if adapter is None:
                continue
            if getattr(adapter, "exclusive", False):
                # exclusive 适配器只在自己命中时用，不能当别人的兜底
                continue
            chain.append(adapter)
            seen.add(adapter.id)
        return tuple(chain)

    def resolve(
        self,
        url: str,
        probe: DetectionProbe | None = None,
        *,
        fallback_order: Iterable[str] | None = None,
    ) -> CourseAdapter:
        """选出一个适配器；一个都没有时抛 :class:`UnsupportedPlatformError`。"""
        chain = self.candidates(url, probe, fallback_order=fallback_order)
        if not chain:
            detail = self.explain_unsupported(url, probe)
            if detail is not None:
                raise UnsupportedPlatformError(url, self.ids(), detail=detail)
            raise UnsupportedPlatformError(url, self.ids())
        return chain[0]

    def _sorted_entries(self) -> list[_Entry]:
        return sorted(self._entries.values(), key=lambda entry: (entry.priority, entry.seq))


def build_default_registry(*, fallback_order: Iterable[str] = DEFAULT_FALLBACK_ORDER) -> Registry:
    """默认注册表：**只注册已实现的课型**（P0-1：当前只有 wisdom）。

    其余四类（legacy / fusion / hike / ai_smart）适配器代码保留、并登记为「已知但未实现」；
    命中它们的 URL 时 :meth:`Registry.detect` 仍返回 ``None``，但 :meth:`Registry.resolve`
    与 :meth:`Registry.explain_unsupported` 会给出「该课型暂不支持」的明确说明，Runner 据此
    以 ``RunStopCause.UNSUPPORTED`` 收尾（而不是让空壳适配器抛 NotImplementedError →
    FATAL_ERROR）。新增已实现课型时把它加进 :data:`IMPLEMENTED_ADAPTER_IDS` 即可。
    """
    from core.platform.adapters import ADAPTER_CLASSES

    registry = Registry(fallback_order=fallback_order)
    priorities = {"hike": 10, "fusion": 20, "wisdom": 30, "legacy": 40, "ai_smart": 90}
    for adapter_cls in ADAPTER_CLASSES:
        adapter = adapter_cls()
        if adapter.id in IMPLEMENTED_ADAPTER_IDS:
            registry.register(adapter, priority=priorities.get(adapter.id, 100))
        else:
            registry.register_unsupported(adapter)
    return registry
