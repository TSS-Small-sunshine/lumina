"""状态徽章：``QLabel`` + 主题 QSS 的 ``#Badge`` / ``#StatusPill`` + 动态属性 ``state``。

主题契约（``resources/qss/*/cards.qss``）用属性选择器给四种状态着色::

    QLabel#Badge[state="ok"]      # 成功
    QLabel#Badge[state="warn"]    # 警告
    QLabel#Badge[state="error"]   # 失败
    QLabel#Badge[state="running"] # 运行中（强调色）

改 ``state`` 属性后 Qt 不会自动重算样式，所以要 ``unpolish/polish`` 一遍。
"""

from __future__ import annotations

from typing import Final

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QWidget

#: 主题 QSS 认识的徽章状态
BADGE_STATES: Final[tuple[str, ...]] = ("info", "ok", "warn", "error", "running")


def repolish(widget: QWidget) -> None:
    """动态属性（state/level）变化后重新套一遍 QSS。"""
    style = widget.style()
    style.unpolish(widget)
    style.polish(widget)
    widget.update()


class StatusBadge(QLabel):
    """圆角状态徽章。``pill=True`` 时用 ``#StatusPill``（页头运行状态那种胶囊）。"""

    def __init__(
        self,
        text: str = "",
        *,
        state: str = "info",
        pill: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(text, parent)
        self.setObjectName("StatusPill" if pill else "Badge")
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setState(state)

    def state(self) -> str:
        """当前状态（主题 QSS 选择器用的动态属性）。"""
        return str(self.property("state") or "info")

    def setState(self, state: str) -> None:
        """切换状态并立即重算样式。"""
        if state not in BADGE_STATES:
            raise ValueError(f"未知徽章状态 {state!r}，可选 {list(BADGE_STATES)}")
        self.setProperty("state", state)
        repolish(self)

    #: snake_case 别名（页面代码里两种写法都能读）
    set_state = setState


__all__ = ["BADGE_STATES", "StatusBadge", "repolish"]
