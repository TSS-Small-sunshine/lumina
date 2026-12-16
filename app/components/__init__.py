"""可复用控件：进度环、状态徽章、日志面板、统计块。

全部只依赖 ``app.theme`` 的设计 token 与 ``resources/qss`` 的 objectName 契约，
不直接写死颜色，方便浅/深主题一起切换。
"""

from __future__ import annotations

from .badge import BADGE_STATES, StatusBadge, repolish
from .breakpoints import (
    BP_COMPACT,
    BP_NORMAL,
    BP_WIDE,
    AdaptiveRow,
    ResponsivePage,
    breakpoint_for,
)
from .log_panel import LEVEL_TEXT, LogEntry, LogPanel, LogRow
from .progress_ring import ProgressRing, css_color
from .stat import StatBlock

__all__ = [
    "BADGE_STATES",
    "BP_COMPACT",
    "BP_NORMAL",
    "BP_WIDE",
    "LEVEL_TEXT",
    "AdaptiveRow",
    "LogEntry",
    "LogPanel",
    "LogRow",
    "ProgressRing",
    "ResponsivePage",
    "StatBlock",
    "StatusBadge",
    "breakpoint_for",
    "css_color",
    "repolish",
]
