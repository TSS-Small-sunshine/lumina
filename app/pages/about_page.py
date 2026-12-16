"""关于页：版本 / 许可 / 链接（左）与第三方依赖列表（右），compact 时上下堆叠。

需求 H4 要求在界面里能查到：GPLv3、第三方组件、LGPL 可替换声明、
「仅供学习研究、24 小时内删除」的使用声明。

T30 重排（真机 1180×760 下右栏长列表被裁、文本墙读不动）：

* 左栏两张卡：**运行环境**（版本 / 内核 / 浏览器 / Python / 界面 + 状态徽章）与
  **许可与免责**（五条声明 + 三处链接）；
* 右栏一张卡：**第三方依赖**（名称 / 版本 / 许可 / 用途），逐行列出，不再塞进一段文本墙；
* 三档断点：compact（< 1200）三张卡竖着堆，normal / wide 左两右一；
* 声明正文允许换行、行距放宽（`line-height:160%` 只对富文本 QLabel 生效，普通 QLabel 的
  QSS 没有 line-height，所以这里用富文本渲染），整页仍由页面基类纵向滚动。
"""

from __future__ import annotations

import html
import platform
from typing import Final

import PySide6
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QFrame, QGridLayout, QHBoxLayout, QVBoxLayout, QWidget
from qfluentwidgets import FluentIcon

from app.components import StatusBadge
from app.components.breakpoints import (
    BP_COMPACT,
    AdaptiveRow,
    ResponsivePage,
    add_adaptive_rows,
    place,
)
from app.diagnostics import EDGE_UNKNOWN, detect_edge_version
from app.pages.base import (
    Page,
    make_card,
    make_icon,
    make_label,
    make_push_button,
    make_section_card,
    mono_font,
)

#: 版本号（后续统一收口到 version.py）
VERSION: Final[str] = "0.1.0"

#: 许可与免责条目（图标, 文案）
NOTICES: Final[tuple[tuple[FluentIcon, str], ...]] = (
    (
        FluentIcon.CERTIFICATE,
        "本程序以 GPL-3.0-or-later 发布（依赖 GPLv3 的 PySide6-Fluent-Widgets）；"
        "完整源码见 GitHub 仓库 TSS-Small-sunshine/lumina。",
    ),
    (
        FluentIcon.INFO,
        "第三方组件：PySide6（LGPLv3，onedir 打包、Qt 库可替换）、"
        "PySide6-Frameless-Window（LGPLv3）、Playwright（Apache-2.0）、"
        "Pillow（MIT-CMU）、httpx（BSD-3）、tenacity（Apache-2.0）。"
        "详见仓库根目录 THIRD-PARTY-NOTICES.md。",
    ),
    (
        FluentIcon.INFO,
        "平台适配知识参考 Autovisor（MIT，© 2024 PengChengxu）；"
        "未使用 M7A 的代码、图标与角色素材。",
    ),
    (
        FluentIcon.INFO,
        "仅供学习与研究使用：请在 24 小时内删除本程序及其产生的全部数据。",
    ),
    (
        FluentIcon.HELP,
        "自动化操作存在账号风险（含封禁），使用后果自负。",
    ),
)

#: 右栏第三方依赖列表（名称, 版本, 许可, 用途）
DEPENDENCIES: Final[tuple[tuple[str, str, str, str], ...]] = (
    ("PySide6", "6.11.2", "LGPLv3", "Qt for Python：界面与渲染（onedir 打包，Qt 库可替换）"),
    ("PySide6-Fluent-Widgets", "1.11.3", "GPLv3", "Fluent 控件库（导航、按钮、开关、下拉）"),
    ("PySideSix-Frameless-Window", "0.8.1", "LGPLv3", "无边框窗口与标题栏"),
    ("Playwright", "1.49+", "Apache-2.0", "驱动系统浏览器做页面自动化"),
    ("pydantic", "2.9+", "MIT", "事件模型与配置校验"),
    ("httpx", "0.28+", "BSD-3", "HTTP 客户端（AI 接口 / 诊断）"),
    ("tenacity", "9+", "Apache-2.0", "有界重试"),
    ("Pillow", "11+", "MIT-CMU", "截图与图片处理"),
)

#: 三处外部链接（只展示文本，不在界面里打开浏览器：v0.1 不联网）
LINKS: Final[tuple[tuple[str, str], ...]] = (
    ("源码仓库", "github.com/TSS-Small-sunshine/lumina"),
    ("第三方声明", "THIRD-PARTY-NOTICES.md"),
    ("许可全文", "LICENSE（GPL-3.0-or-later）"),
)


class AboutPage(ResponsivePage, Page):
    """关于页：一眼看清「跑在什么环境、受什么许可、有什么风险」。"""

    page_id = "AboutPage"
    page_title = "关于"
    page_subtitle = "运行环境、许可与免责"

    #: 「查看记录」被点：主窗口接住后切到运行页的「运行记录」tab（UI-06）。
    view_history_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        self.header_actions.addWidget(
            StatusBadge("GPL-3.0", state="info"), 0, Qt.AlignmentFlag.AlignVCenter
        )

        self.environment_card = self._build_environment_card()
        self.license_card = self._build_license_card()
        self.dependency_card = self._build_dependency_card()

        self.about_grid = QGridLayout()
        self.about_grid.setSpacing(16)
        place(self.about_grid, self.environment_card, 0, 0)
        place(self.about_grid, self.license_card, 1, 0)
        place(self.about_grid, self.dependency_card, 0, 1, row_span=2)
        self.about_grid.setColumnStretch(0, 1)
        self.about_grid.setColumnStretch(1, 1)
        self.body.addLayout(self.about_grid)

        footer = make_label(
            f"拾光 Lumina v{VERSION} · 2026-12-15 · GPL-3.0-or-later", "Muted"
        )
        footer.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.body.addWidget(footer)
        self.body.addStretch(1)
        self.install_breakpoints()

    # ---------- 左栏：运行环境 ----------

    def _build_environment_card(self) -> QFrame:
        """运行环境读真值：Python / PySide6 用 runtime 版本，Edge 用本机目录探测。

        UI-16：不再写死「Edge 131.0 / 已连接 / 有效 · 剩余有效期 6 天」。登录状态订阅
        account.detected（主窗口转给 :meth:`update_account`），没读到就显示「未检测」。
        """
        card, layout = make_section_card("运行环境")
        version_value = make_label(f"v{VERSION}", "Value")
        python_value = make_label(platform.python_version(), "Muted")
        python_value.setFont(mono_font(12))
        ui_value = make_label(f"PySide6 {PySide6.__version__}", "Muted")
        ui_value.setFont(mono_font(12))
        self.view_history_button = make_push_button("查看记录", "SecondaryButton")
        self.view_history_button.setToolTip("切到运行页的「运行记录」tab")
        self.view_history_button.clicked.connect(self.view_history_requested.emit)
        edge_version = detect_edge_version()
        edge_found = edge_version != EDGE_UNKNOWN
        self.browser_badge = StatusBadge("已安装" if edge_found else "未检测", state="ok" if edge_found else "info")
        self.browser_row = self._row(
            "浏览器",
            (
                f"Microsoft Edge {edge_version}（系统自带，本机探测）"
                if edge_found
                else "未检测到系统 Microsoft Edge（请确认已安装）"
            ),
            self.browser_badge,
        )
        self.login_badge = StatusBadge("未检测", state="info")
        self.login_row = self._row(
            "登录状态", "尚未检测；以侧栏当前账号为准", self.login_badge
        )
        self.env_rows = [
            self._row("版本", "预览版，功能仍在按里程碑推进", version_value),
            self._row("内核", "Playwright · 事件流 JSONL", StatusBadge("就绪", state="ok")),
            self.browser_row,
            self.login_row,
            self._row("Python", "uv 管理的项目虚拟环境", python_value),
            self._row("界面", "PySide6 + PySide6-Fluent-Widgets 1.11.3", ui_value),
            self._row(
                "最近一次运行", "最近 5 次历史见运行页「最近运行」", self.view_history_button
            ),
        ]
        add_adaptive_rows(layout, self.env_rows)
        return card

    def update_account(
        self,
        display_name: str | None,
        school: str | None = None,
        logged_in: bool = True,
    ) -> None:
        """主窗口在 account.detected 后调用：把真实账号状态写进「登录状态」行。"""
        if display_name:
            suffix = f" · {school}" if school else ""
            self.login_row.desc_label.setText(f"当前账号：{display_name}{suffix}")
            self.login_badge.setText("已登录")
            self.login_badge.setState("ok")
        elif logged_in:
            self.login_row.desc_label.setText("尚未检测到账号；以侧栏当前账号为准")
            self.login_badge.setText("未检测")
            self.login_badge.setState("info")
        else:
            self.login_row.desc_label.setText("未登录：请在浏览器里完成登录（以侧栏当前账号为准）")
            self.login_badge.setText("未登录")
            self.login_badge.setState("warn")

    def _row(self, title: str, desc: str, control: QWidget) -> AdaptiveRow:
        """一行环境信息（与设置页同一套自适应行）。"""
        return AdaptiveRow(title, desc, control, parent=self)

    # ---------- 左栏：许可与免责 ----------

    def _build_license_card(self) -> QFrame:
        card, layout = make_section_card("许可与免责")
        self.notice_lines: list[QWidget] = []
        for icon, text in NOTICES:
            line = self._notice_line(icon, text)
            self.notice_lines.append(line)
            layout.addWidget(line)
            layout.addSpacing(6)

        layout.addSpacing(8)
        layout.addWidget(make_label("相关链接", "SectionKicker"))
        for name, target in LINKS:
            layout.addWidget(self._link_line(name, target))
        return card

    def _notice_line(self, icon: FluentIcon, text: str) -> QWidget:
        """一条声明：图标 + 可换行正文（行距 160%，读起来不挤）。"""
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 4, 0, 4)
        layout.setSpacing(10)
        layout.addWidget(make_icon(icon, 16), 0, Qt.AlignmentFlag.AlignTop)
        label = make_label("", "Muted")
        label.setWordWrap(True)
        # QSS 没有 line-height，富文本的 <p> 才有：行距放宽一格，长段才好读
        label.setTextFormat(Qt.TextFormat.RichText)
        label.setText(f'<p style="margin:0; line-height:160%">{html.escape(text)}</p>')
        layout.addWidget(label, 1)
        return row

    @staticmethod
    def _link_line(name: str, target: str) -> QWidget:
        """一行链接：名称 + 等宽地址（可选中复制，不自动打开浏览器）。"""
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 6, 0, 6)
        layout.setSpacing(12)
        layout.addWidget(make_label(name, "CardTitle"), 0, Qt.AlignmentFlag.AlignVCenter)
        address = make_label(target, "Muted")
        address.setFont(mono_font(11))
        address.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        address.setWordWrap(True)
        layout.addWidget(address, 1, Qt.AlignmentFlag.AlignVCenter)
        return row

    # ---------- 右栏：第三方依赖 ----------

    def _build_dependency_card(self) -> QFrame:
        """第三方依赖：一行一个组件，许可用徽章单独着色（不再是一段文本墙）。"""
        card = make_card("Card")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(20, 14, 20, 16)
        layout.setSpacing(6)
        layout.addWidget(make_label("第三方依赖", "CardTitle"))
        layout.addWidget(
            make_label(
                "只列直接依赖；许可全文见 THIRD-PARTY-NOTICES.md", "CardSubtitle", wrap=True
            )
        )
        layout.addSpacing(4)
        for name, version, license_name, note in DEPENDENCIES:
            layout.addWidget(self._dependency_line(name, version, license_name, note))
        layout.addStretch(1)
        return card

    @staticmethod
    def _dependency_line(name: str, version: str, license_name: str, note: str) -> QWidget:
        """一行依赖：名称 + 版本（等宽）+ 用途说明 + 许可徽章。"""
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 7, 0, 7)
        layout.setSpacing(10)
        title = make_label(name, "CardTitle")
        title.setMinimumWidth(150)
        layout.addWidget(title, 0, Qt.AlignmentFlag.AlignVCenter)
        version_label = make_label(version, "Muted")
        version_label.setFont(mono_font(11))
        version_label.setMinimumWidth(56)
        layout.addWidget(version_label, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(make_label(note, "CardSubtitle", wrap=True), 1)
        layout.addWidget(
            StatusBadge(license_name, state="info"), 0, Qt.AlignmentFlag.AlignVCenter
        )
        return row

    # ---------- 自适应 ----------

    def apply_breakpoint(self, mode: str) -> None:
        """compact 时三张卡竖着堆；normal / wide 左两右一。"""
        if mode == BP_COMPACT:
            place(self.about_grid, self.environment_card, 0, 0)
            place(self.about_grid, self.license_card, 1, 0)
            place(self.about_grid, self.dependency_card, 2, 0)
            self.about_grid.setColumnStretch(1, 0)
        else:
            place(self.about_grid, self.environment_card, 0, 0)
            place(self.about_grid, self.license_card, 1, 0)
            place(self.about_grid, self.dependency_card, 0, 1, row_span=2)
            self.about_grid.setColumnStretch(1, 1)


__all__ = ["DEPENDENCIES", "LINKS", "NOTICES", "VERSION", "AboutPage"]
