"""关于页（静态版）：运行环境 + 许可与免责。

需求 H4 要求在界面里能查到：GPLv3、第三方组件、LGPL 可替换声明、
「仅供学习研究、24 小时内删除」的使用声明。环境信息是假数据，
真值等 G4 环境自检接进来再替换。
"""

from __future__ import annotations

from typing import Final

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QWidget,
)
from qfluentwidgets import FluentIcon

from app.components import StatusBadge
from app.pages.base import (
    Page,
    add_rows,
    make_icon,
    make_label,
    make_push_button,
    make_section_card,
    make_setting_row,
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


class AboutPage(Page):
    """关于页：一眼看清「跑在什么环境、受什么许可、有什么风险」。"""

    page_id = "AboutPage"
    page_title = "关于"
    page_subtitle = "运行环境、许可与免责"

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        self.header_actions.addWidget(
            StatusBadge("GPL-3.0", state="info"), 0, Qt.AlignmentFlag.AlignVCenter
        )

        self.environment_card = self._build_environment_card()
        self.license_card = self._build_license_card()

        grid = QGridLayout()
        grid.setSpacing(16)
        grid.addWidget(self.environment_card, 0, 0)
        grid.addWidget(self.license_card, 0, 1)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        self.body.addLayout(grid)

        footer = make_label(
            f"拾光 Lumina v{VERSION} · 2026-12-15 · GPL-3.0-or-later", "Muted"
        )
        footer.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.body.addWidget(footer)
        self.body.addStretch(1)

    def _build_environment_card(self) -> QFrame:
        card, layout = make_section_card("运行环境")
        version_value = make_label(f"v{VERSION}", "Value")
        python_value = make_label("3.12.10", "Muted")
        python_value.setFont(mono_font(12))
        ui_value = make_label("PySide6 6.11.2", "Muted")
        ui_value.setFont(mono_font(12))
        self.view_history_button = make_push_button("查看记录", "SecondaryButton")
        add_rows(
            layout,
            [
                make_setting_row("版本", "预览版，功能仍在按里程碑推进", version_value),
                make_setting_row(
                    "内核", "Playwright · 事件流 JSONL", StatusBadge("就绪", state="ok")
                ),
                make_setting_row(
                    "浏览器", "Microsoft Edge 131.0（系统自带）", StatusBadge("已连接", state="ok")
                ),
                make_setting_row(
                    "登录状态", "持久化 profile · 剩余有效期 6 天", StatusBadge("有效", state="ok")
                ),
                make_setting_row("Python", "uv 管理的项目虚拟环境", python_value),
                make_setting_row(
                    "界面", "PySide6 + PySide6-Fluent-Widgets 1.11.3", ui_value
                ),
                make_setting_row(
                    "最近一次运行", "今天 19:53 · 完成 7 节", self.view_history_button
                ),
            ],
        )
        return card

    def _build_license_card(self) -> QFrame:
        card, layout = make_section_card("许可与免责")
        self.notice_lines: list[QWidget] = []
        for icon, text in NOTICES:
            line = self._notice_line(icon, text)
            self.notice_lines.append(line)
            layout.addWidget(line)
        return card

    def _notice_line(self, icon: FluentIcon, text: str) -> QWidget:
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 7, 0, 7)
        layout.setSpacing(10)
        layout.addWidget(make_icon(icon, 16), 0, Qt.AlignmentFlag.AlignTop)
        layout.addWidget(make_label(text, "Muted", wrap=True), 1)
        return row


__all__ = ["NOTICES", "VERSION", "AboutPage"]
