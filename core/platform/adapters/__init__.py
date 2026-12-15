"""平台适配器：legacy / wisdom / fusion / hike / ai_smart（T4 空实现，T5 填）。

注册顺序即探测优先级（见 ``core.platform.registry.build_default_registry``）。
"""

from __future__ import annotations

from core.platform.adapters.ai_smart import AiSmartAdapter
from core.platform.adapters.fusion import FusionAdapter
from core.platform.adapters.hike import HikeAdapter
from core.platform.adapters.legacy import LegacyAdapter
from core.platform.adapters.wisdom import WisdomAdapter
from core.platform.base import BaseCourseAdapter

__all__ = [
    "ADAPTER_CLASSES",
    "AiSmartAdapter",
    "FusionAdapter",
    "HikeAdapter",
    "LegacyAdapter",
    "WisdomAdapter",
]

#: 注册表工厂按这个顺序注册（顺序无关，真正优先级在 registry 里配）。
ADAPTER_CLASSES: tuple[type[BaseCourseAdapter], ...] = (
    HikeAdapter,
    FusionAdapter,
    WisdomAdapter,
    LegacyAdapter,
    AiSmartAdapter,
)
