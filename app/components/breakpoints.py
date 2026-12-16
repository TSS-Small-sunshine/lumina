"""自适应基础：三档断点 + 页面响应式钩子 + 会换行的设置行（T30）。

真机 1180px 宽下运行页/设置页右侧被裁、出现横向滚动条，根因是版式写死：控件固定宽、
长说明不换行、一行塞太多控件。这里给出共用工具，页面只声明「窄下来怎么排」：

**三档断点**（按窗口宽度算，不是按页面宽度——侧栏展开时页面会窄 200px，但用户感知的是
窗口宽度；页面单独运行（测试/预览）时退回自身宽度）：

============ ================= ================================================
档位         窗口宽度          页面怎么做
============ ================= ================================================
compact      < 1200            单列：标签与控件上下排布、统计 2 列、按钮换行、
                               日志落到进度卡下方
normal       1200 ~ 1500       主区仍上下叠，说明与控件左右排，按钮一行
wide         > 1500            主区左右分栏（进度卡 | 实时日志）
============ ================= ================================================

**为什么用 mixin 而不是改页面基类**：`app/pages/base.py` 是四个页面共用的版式契约，
断点只是「某些页面需要」的能力；把 `ResponsivePage` 混进需要的页面，别动基类。

用法（页面 `__init__` 末尾）::

    class SettingsPage(ResponsivePage, Page):
        def apply_breakpoint(self, mode: str) -> None:
            for row in self._rows:
                row.set_compact(mode == BP_COMPACT)

        # __init__ 末尾
        self.install_breakpoints()
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

__all__ = [
    "BP_COMPACT",
    "BP_NORMAL",
    "BP_WIDE",
    "COMPACT_MAX_WIDTH",
    "WIDE_MIN_WIDTH",
    "AdaptiveRow",
    "ResponsivePage",
    "add_adaptive_rows",
    "breakpoint_for",
    "host_width",
    "layout_columns",
    "place",
]

#: 紧凑档（窗口宽度小于此值）
BP_COMPACT: Final = "compact"
#: 常规档（默认档）
BP_NORMAL: Final = "normal"
#: 宽屏档（窗口宽度大于此值）
BP_WIDE: Final = "wide"

#: compact 上界（不含）：1180 默认窗口落在这里
COMPACT_MAX_WIDTH: Final = 1200
#: wide 下界（不含）：1500 以上才值得左右分栏
WIDE_MIN_WIDTH: Final = 1500


def breakpoint_for(width: int) -> str:
    """宽度 → 档位：< 1200 紧凑 / 1200~1500 常规 / > 1500 宽屏。"""
    if width < COMPACT_MAX_WIDTH:
        return BP_COMPACT
    if width > WIDE_MIN_WIDTH:
        return BP_WIDE
    return BP_NORMAL


def host_width(widget: QWidget) -> int:
    """页面按哪个宽度判档：嵌入主窗口时用窗口宽度，独立使用（测试/预览）时用自身宽度。

    为什么不用页面自身宽度：FluentWindow 展开侧栏后页面会窄 ~210px，而「窗口 1180」
    是用户实际看到的尺寸，档位跟着窗口走才和真机观感一致。
    """
    window = widget.window()
    if window is not None and window is not widget and window.width() > 0:
        return window.width()
    return widget.width()


def place(
    layout: QGridLayout,
    widget: QWidget,
    row: int,
    column: int,
    *,
    row_span: int = 1,
    column_span: int = 1,
    alignment: Qt.AlignmentFlag | None = None,
) -> None:
    """把控件放到网格指定格；同一控件换格时先从旧格摘掉（否则会留下空占位）。"""
    layout.removeWidget(widget)
    if alignment is None:
        layout.addWidget(widget, row, column, row_span, column_span)
    else:
        layout.addWidget(widget, row, column, row_span, column_span, alignment)


def layout_columns(
    layout: QGridLayout,
    widgets: Sequence[QWidget],
    columns: int,
    *,
    alignment: Qt.AlignmentFlag | None = None,
) -> None:
    """把一串控件按「每行 columns 个」重排（统计块 3 列 ↔ 2 列的开关）。"""
    count = max(1, columns)
    for index, widget in enumerate(widgets):
        place(layout, widget, index // count, index % count, alignment=alignment)


def _divider() -> QFrame:
    """1px 分隔线（与 `app.pages.base.make_divider` 同一个主题契约 objectName）。"""
    divider = QFrame()
    divider.setObjectName("Divider")
    divider.setFixedHeight(1)
    return divider


class ResponsivePage:
    """页面响应式钩子：resize / show 时按 :func:`breakpoint_for` 切档。

    子类实现 :meth:`apply_breakpoint`（只做重排，不碰业务状态），并在 `__init__`
    末尾调 :meth:`install_breakpoints`。mix 必须写在 `Page` 前面
    （`class XxxPage(ResponsivePage, Page)`），这样 `super().resizeEvent` 才会走到基类。
    """

    #: 当前档位（未 install 之前是 None，此时 resize / show 不做事）
    _breakpoint: str | None = None

    def install_breakpoints(self) -> None:
        """构造末尾调用：按当前宽度先排一次（首次 apply 一定会触发）。"""
        self._breakpoint = None
        self.sync_breakpoint()

    @property
    def breakpoint(self) -> str:
        """当前档位（compact / normal / wide）。"""
        return self._breakpoint or BP_NORMAL

    def sync_breakpoint(self) -> str:
        """按当前宽度重算档位；变了才调 `apply_breakpoint`，返回档位。"""
        mode = breakpoint_for(host_width(self))
        if mode != self._breakpoint:
            self._breakpoint = mode
            self.apply_breakpoint(mode)
        return mode

    def apply_breakpoint(self, mode: str) -> None:
        """子类重写：档位变化时重排版式（默认什么都不做）。"""

    def resizeEvent(self, event) -> None:
        """窗口尺寸变了就重算档位（页面由布局跟着 resize，所以这里一定跑得到）。"""
        super().resizeEvent(event)
        if self._breakpoint is not None:
            self.sync_breakpoint()

    def showEvent(self, event) -> None:
        """首次显示时补算一次（构造时窗口可能还没定尺寸）。"""
        super().showEvent(event)
        if self._breakpoint is not None:
            self.sync_breakpoint()


class AdaptiveRow(QWidget):
    """一行设置：左「标题 + 说明」，右控件。

    normal / wide 时左右排；compact 时说明换行、控件落到下一行左对齐——窄窗口下
    长说明不会再撑出一条横向滚动条（真机 1180 下设置页被裁的直接原因）。
    """

    def __init__(
        self,
        title: str,
        desc: str,
        control: QWidget,
        *,
        control_alignment: Qt.AlignmentFlag | None = Qt.AlignmentFlag.AlignRight,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._control_alignment = control_alignment
        self._compact = False

        self.grid = QGridLayout(self)
        self.grid.setContentsMargins(0, 11, 0, 11)
        self.grid.setHorizontalSpacing(24)
        self.grid.setVerticalSpacing(6)
        self.grid.setColumnStretch(0, 1)

        self.text_box = QWidget(self)
        text_layout = QVBoxLayout(self.text_box)
        text_layout.setContentsMargins(0, 0, 0, 0)
        text_layout.setSpacing(3)
        self.title_label = QLabel(title, self.text_box)
        self.title_label.setObjectName("CardTitle")
        self.desc_label = QLabel(desc, self.text_box)
        self.desc_label.setObjectName("CardSubtitle")
        # 说明一律允许换行：不换行的长说明会把整行的最小宽度顶到 600px 以上
        self.desc_label.setWordWrap(True)
        self.desc_label.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum
        )
        text_layout.addWidget(self.title_label)
        text_layout.addWidget(self.desc_label)

        self.control = control
        self.control.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed
        )
        self._apply()

    @property
    def is_compact(self) -> bool:
        """当前是不是「标签在上、控件在下」的紧凑排布（测试断言用）。"""
        return self._compact

    def set_compact(self, compact: bool) -> None:
        """切换「上下排布 / 左右排布」（档位没变时不重排）。"""
        if compact == self._compact:
            return
        self._compact = compact
        self._apply()

    def _apply(self) -> None:
        place(self.grid, self.text_box, 0, 0)
        if self._compact:
            place(
                self.grid,
                self.control,
                1,
                0,
                alignment=Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            )
        elif self._control_alignment is None:
            # 不给对齐 = 撑满整格（长输入框用它，右侧不再留一截空）
            place(self.grid, self.control, 0, 1)
        else:
            place(
                self.grid,
                self.control,
                0,
                1,
                alignment=self._control_alignment | Qt.AlignmentFlag.AlignVCenter,
            )


def add_adaptive_rows(layout: QVBoxLayout, rows: Sequence[AdaptiveRow]) -> None:
    """按顺序塞自适应设置行，行与行之间补 1px 分隔线（对应 base.add_rows 的版式）。"""
    first = True
    for row in rows:
        if not first:
            layout.addWidget(_divider())
        layout.addWidget(row)
        first = False
