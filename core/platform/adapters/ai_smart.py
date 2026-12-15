"""ai_smart —— 智慧树新版 AI 课程（观察位，T4 空实现，T5 只做体检）。

上游依据：``README.md:139`` —— 带 AI 角标的课程尚未适配，表现是识别不到课时、
停在加载中或单视频无限循环；``spec/selectors.yaml`` → ``catalogs.ai-smart`` 全部「待实测」。

策略（需求 B2 / 方案保底线）：
* 本适配器**不猜选择器、不进 fallback**；识别到只出「不可自动跑」的结论 + DOM 快照，
  由 UI 引导用户手动处理，避免整轮卡死；
* ``url_hints`` / ``probe_markers`` 故意留空：真实特征到手后再填（待实测）。

T5 TODO：
* 抓一次真实 AI 课的 DOM 快照，确认目录/播放器/进度特征后补类属性；
* ``catalog`` 至少能返回 ``UnsupportedPlatformError`` 风格的明确失败原因。
"""

from __future__ import annotations

from typing import ClassVar

from core.platform.base import BaseCourseAdapter

__all__ = ["AiSmartAdapter"]


class AiSmartAdapter(BaseCourseAdapter):
    """智慧树新版 AI 课适配器（观察位）：只声明身份，识别特征待实测。"""

    id: ClassVar[str] = "ai_smart"
    display_name: ClassVar[str] = "智慧树新版 AI 课程（观察位，暂不可自动跑）"
    url_hints: ClassVar[tuple[str, ...]] = ()
    probe_markers: ClassVar[tuple[str, ...]] = ()
    exclusive: ClassVar[bool] = False
