"""进度环：QPainter 自绘的确定进度圆环（进度环控件）。

qfluentwidgets 的 ``Ring`` 是「不确定进度」用的菊花图，不能表达确定百分比，
所以按原型 ``_原型/ui-fluent/src/App.tsx`` 里的 ``<Ring>`` 用 QPainter 重画：
底轨 + 渐变圆弧 + 中心「61% / 总进度」。

颜色一律取 :mod:`app.theme.design_tokens` 的 token（``ring_track`` / ``accent`` /
``accent_2`` / ``text`` / ``text_muted``），因此换主题后需要 :meth:`ProgressRing.refresh_theme`
重绘一次——主窗口切主题时会统一调用（见 ``app/main_window.py``）。
"""

from __future__ import annotations

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QBrush, QColor, QFont, QLinearGradient, QPainter, QPen
from PySide6.QtWidgets import QSizePolicy, QWidget

from app.theme import current_theme, get_palette


def css_color(value: str) -> QColor:
    """把设计 token 里的 CSS 颜色转成 ``QColor``。

    支持 ``#rrggbb`` 与令牌里大量使用的 ``rgba(r, g, b, a)``（alpha 取 0–255，
    与 CSS 的 0–1 不同，是 Qt 习惯写法）。
    """
    text = value.strip()
    if text.startswith("rgba(") and text.endswith(")"):
        parts = [part.strip() for part in text[5:-1].split(",")]
        if len(parts) == 4:
            red, green, blue = (int(float(part)) for part in parts[:3])
            alpha = max(0, min(255, int(float(parts[3]))))
            return QColor(red, green, blue, alpha)
    return QColor(text)


class ProgressRing(QWidget):
    """确定进度圆环（0–100）。"""

    def __init__(
        self,
        value: int = 0,
        *,
        diameter: int = 148,
        thickness: int = 11,
        caption: str = "总进度",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._value = 0
        self._caption = caption
        self._thickness = thickness
        self.setFixedSize(diameter, diameter)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setAccessibleName(caption)
        self.setValue(value)

    def value(self) -> int:
        """当前进度（0–100）。"""
        return self._value

    def setValue(self, value: int) -> None:
        """设置进度；越界值自动夹到 0–100。"""
        self._value = max(0, min(100, int(value)))
        self.setToolTip(f"{self._caption} {self._value}%")
        self.update()

    def refresh_theme(self) -> None:
        """主题切换后重绘（颜色在 paintEvent 里按当前 token 现取）。"""
        self.update()

    def paintEvent(self, event) -> None:
        """画底轨、渐变圆弧与中心文字。"""
        palette = get_palette(current_theme())
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        pad = self._thickness / 2 + 2
        rect = QRectF(self.rect()).adjusted(pad, pad, -pad, -pad)

        track = QPen(css_color(palette.ring_track), self._thickness)
        track.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(track)
        painter.drawArc(rect, 0, 360 * 16)

        if self._value > 0:
            gradient = QLinearGradient(rect.topLeft(), rect.bottomRight())
            gradient.setColorAt(0.0, QColor(palette.accent))
            gradient.setColorAt(1.0, QColor(palette.accent_2))
            arc = QPen(QBrush(gradient), self._thickness)
            arc.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(arc)
            painter.drawArc(rect, 90 * 16, -round(self._value * 3.6 * 16))

        value_rect = QRectF(0, self.height() / 2 - 32, self.width(), 32)
        value_font = QFont(painter.font())
        value_font.setPixelSize(26)
        value_font.setWeight(QFont.Weight.DemiBold)
        painter.setFont(value_font)
        painter.setPen(QColor(palette.text))
        painter.drawText(value_rect, Qt.AlignmentFlag.AlignCenter, f"{self._value}%")

        caption_font = QFont(painter.font())
        caption_font.setPixelSize(10)
        painter.setFont(caption_font)
        painter.setPen(QColor(palette.text_muted))
        caption_rect = QRectF(0, self.height() / 2 + 2, self.width(), 20)
        painter.drawText(caption_rect, Qt.AlignmentFlag.AlignCenter, self._caption)


__all__ = ["ProgressRing", "css_color"]
