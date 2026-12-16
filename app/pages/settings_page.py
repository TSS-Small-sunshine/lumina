"""设置页：五组设置卡（外观 / 播放 / 运行 / 数据 / 关于），T30 重排。

分组从 T6 的七张卡收成五组，按「用户脑子里的事」排：外观（主题与适配）、播放、运行
（课程链接 / 倍速 / 模式 / 浏览器与账号 / 调度）、数据（AI、日志与诊断）、关于。

版式（T30 的两条硬要求）：

* **每个控件都能跟着窗口窄下来**：说明文字一律换行，控件改成「最小 + 最大宽度」
  而不是写死宽度；compact（< 1200px）时标签与控件**上下排布**，不再被右侧裁掉；
* **整页纵向滚动、不出现横向滚动条**：页面基类已是 `QScrollArea` + `widgetResizable`，
  这里只要保证内容的最小宽度不超过视口（三档宽度都由 tests/test_pages.py 断言
  `horizontalScrollBar().maximum() == 0`）。

「运行」分组的改动仍然**改动即落盘** `userdata/config.json`，运行页点「开始」时读的就是
这份（见 :mod:`app.config`）；其余分组仍是静态展示。已有的「活」行为照旧：AI 总开关
控制下方字段可用性（需求 D07）、主题开关由主窗口接线（Ctrl+J / 标题栏按钮同步）。
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import ComboBox, LineEdit, Slider, SwitchButton

from app.components.breakpoints import (
    BP_COMPACT,
    AdaptiveRow,
    ResponsivePage,
    add_adaptive_rows,
    host_width,
)
from app.config import (
    MAX_RATE,
    MIN_RATE,
    MODE_LEARN,
    MODE_REVIEW,
    AppConfig,
    load_config,
    save_config,
)
from app.pages.base import (
    Page,
    make_label,
    make_push_button,
    make_section_card,
    mono_font,
)
from app.theme import is_dark

#: 「运行」分组模式下拉的显示文案（键是落盘值：learn / review）。
RUN_MODE_LABELS: dict[str, str] = {
    MODE_LEARN: "学习（只跑待学课时）",
    MODE_REVIEW: "复习（全量重跑）",
}

#: 断点 → 人话（「界面适配」那行显示当前档位与窗口宽度）
BREAKPOINT_LABELS: dict[str, str] = {
    BP_COMPACT: "紧凑",
    "normal": "常规",
    "wide": "宽屏",
}

#: 外观分组的版本信息（与 about_page.VERSION 同源，避免两处各写一份）
APP_VERSION: str = "0.1.0"


def _combo(items: list[str], *, width: int = 260) -> ComboBox:
    """主题契约的 `#FormCombo` 下拉（给上限不给死宽：窄窗口能收）。"""
    combo = ComboBox()
    combo.setObjectName("FormCombo")
    combo.addItems(items)
    combo.setMinimumWidth(180)
    combo.setMaximumWidth(width)
    return combo


def _switch(*, checked: bool = False) -> SwitchButton:
    """开关（qfluentwidgets 自绘，不套 QSS）。"""
    switch = SwitchButton()
    switch.setOnText("开")
    switch.setOffText("关")
    switch.setChecked(checked)
    return switch


def _line(
    text: str = "",
    *,
    placeholder: str = "",
    password: bool = False,
    width: int = 320,
    minimum: int = 200,
) -> LineEdit:
    """主题契约的 `#FormInput` 输入框；`password=True` 时不回显。"""
    edit = LineEdit()
    edit.setObjectName("FormInput")
    edit.setText(text)
    if placeholder:
        edit.setPlaceholderText(placeholder)
    if password:
        edit.setEchoMode(LineEdit.EchoMode.Password)
    edit.setMinimumWidth(minimum)
    edit.setMaximumWidth(width)
    return edit


def _spin(
    minimum: int, maximum: int, value: int, suffix: str = "", *, width: int = 140
) -> QSpinBox:
    """主题契约的 `#FormSpin` 数值输入（时长/天数这类纯数字项）。"""
    spin = QSpinBox()
    spin.setObjectName("FormSpin")
    spin.setRange(minimum, maximum)
    spin.setValue(value)
    if suffix:
        spin.setSuffix(suffix)
    spin.setMinimumWidth(100)
    spin.setMaximumWidth(width)
    return spin


def _slider(minimum: int, maximum: int, value: int, *, width: int = 200) -> Slider:
    """主题滑块：qfluentwidgets 的 Slider 默认是**竖直**的，这里显式转成横向。"""
    slider = Slider()
    slider.setOrientation(Qt.Orientation.Horizontal)
    slider.setRange(minimum, maximum)
    slider.setValue(value)
    slider.setFixedWidth(width)
    slider.setFixedHeight(28)
    return slider


def _value_label(text: str) -> QLabel:
    """右对齐的等宽小字，用于「Windows DPAPI」「1.8x」这类只读值。"""
    label = make_label(text, "Muted")
    label.setFont(mono_font(12))
    label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
    return label


def _inline(*widgets: QWidget, spacing: int = 8) -> QWidget:
    """把几个控件横着排成「右侧控件」。"""
    holder = QWidget()
    layout = QHBoxLayout(holder)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(spacing)
    for widget in widgets:
        layout.addWidget(widget)
    # 不加尾部 stretch：compact 下这行会撑满整格，stretch 会把「1.8x」推到最右边
    return holder


class SettingsPage(ResponsivePage, Page):
    """设置页：五组卡片 + 行内自适应（窄窗口标签与控件上下排布）。"""

    page_id = "SettingsPage"
    page_title = "设置"
    page_subtitle = "所有改动即时生效，无需重启"

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        config_path: Path | str | None = None,
    ) -> None:
        #: 配置文件路径（None = userdata/config.json；测试注入临时文件）
        self._config_path = config_path
        #: 全部自适应设置行（切档时统一置紧凑 / 展开）
        self._rows: list[AdaptiveRow] = []
        super().__init__(parent)

        self.appearance_card = self._build_appearance_group()
        self.playback_card = self._build_playback_group()
        self.run_card = self._build_run_group()
        self.data_card = self._build_data_group()
        self.about_card = self._build_about_group()
        for card in (
            self.appearance_card,
            self.playback_card,
            self.run_card,
            self.data_card,
            self.about_card,
        ):
            self.body.addWidget(card)

        note = make_label(
            "「运行」分组的改动会立即存到 userdata/config.json，点运行页的「开始」即生效；"
            "其余分组仍是静态版，配置读写随后续任务接入。",
            "Muted",
            wrap=True,
        )
        self.body.addWidget(note)
        self.body.addStretch(1)
        self.install_breakpoints()

    # ---------- 行工厂 ----------

    def _row(
        self,
        title: str,
        desc: str,
        control: QWidget,
        *,
        alignment: Qt.AlignmentFlag | None = Qt.AlignmentFlag.AlignRight,
    ) -> AdaptiveRow:
        """建一行设置并登记（切档时按 compact 决定左右排还是上下排）。"""
        row = AdaptiveRow(title, desc, control, control_alignment=alignment, parent=self)
        self._rows.append(row)
        return row

    @staticmethod
    def _sub_kicker(layout: QVBoxLayout, text: str) -> None:
        """分组内的二级小标题（浏览器与账号 / 调度 / AI …）。"""
        layout.addSpacing(10)
        layout.addWidget(make_label(text, "SectionKicker"))
        layout.addSpacing(2)

    # ---------- 外观 ----------

    def _build_appearance_group(self) -> QFrame:
        card, layout = make_section_card("外观")
        self.theme_switch = _switch(checked=is_dark())
        self.breakpoint_label = _value_label("常规")
        add_adaptive_rows(
            layout,
            [
                self._row(
                    "深色主题",
                    "勾选后整窗切深色；也可以按 Ctrl+J 或用标题栏的「外观」按钮切换",
                    self.theme_switch,
                ),
                self._row(
                    "界面适配",
                    "窗口变窄时自动收紧间距、把控件移到说明下面（三档：紧凑 / 常规 / 宽屏）",
                    self.breakpoint_label,
                ),
            ],
        )
        return card

    # ---------- 播放 ----------

    def _build_playback_group(self) -> QFrame:
        card, layout = make_section_card("播放")
        self.mute_switch = _switch(checked=True)
        self.speed_slider = _slider(100, 180, 180)
        self.speed_value = _value_label("1.8x")
        self.speed_slider.valueChanged.connect(self._on_speed_changed)
        self.autoplay_overlay_switch = _switch(checked=True)
        self.captcha_switch = _switch(checked=True)
        add_adaptive_rows(
            layout,
            [
                self._row("静音播放", "不影响其他声音输出", self.mute_switch),
                self._row(
                    "播放倍速",
                    "平台上限 1.8x，超过会被打回",
                    _inline(self.speed_slider, self.speed_value),
                ),
                self._row(
                    "自动处理弹题",
                    "识别课中弹题并作答，失败则暂停等待",
                    self.autoplay_overlay_switch,
                ),
                self._row(
                    "人机验证提醒",
                    "检测到验证时弹窗 + 提示音，解完自动继续",
                    self.captcha_switch,
                ),
            ],
        )
        return card

    def _on_speed_changed(self, value: int) -> None:
        """滑块值（100–180）显示成 1.0x–1.8x。"""
        self.speed_value.setText(f"{value / 100:.1f}x")

    # ---------- 运行 ----------

    def _build_run_group(self) -> QFrame:
        """「运行」分组：运行页点「开始」时读的就是这四项（落盘 userdata/config.json）。"""
        card, layout = make_section_card("运行")
        config = load_config(self._config_path)

        self.course_url_input = _line(
            config.course_url,
            placeholder="https://... 课程播放页链接",
            width=520,
        )
        # 默认链接很长：光标归位，让输入框先露出 https:// 开头而不是结尾
        self.course_url_input.setCursorPosition(0)
        self.rate_slider = _slider(
            round(MIN_RATE * 100), round(MAX_RATE * 100), round(config.rate * 100)
        )
        self.rate_value = _value_label(f"{config.rate:.1f}x")
        self.rate_slider.valueChanged.connect(self._on_rate_changed)

        self.mode_combo = _combo(list(RUN_MODE_LABELS.values()), width=250)
        self.mode_combo.setCurrentIndex(1 if config.is_review else 0)

        self.max_lessons_spin = _spin(0, 999, config.max_lessons, " 节")
        self.max_lessons_spin.setToolTip("0 = 不限；跑满这个节数就停下")

        add_adaptive_rows(
            layout,
            [
                self._row(
                    "课程链接",
                    "粘贴课程播放页 URL（学习/复习都从这门课开始）",
                    self.course_url_input,
                    alignment=None,
                ),
                self._row(
                    "倍速",
                    "1.0~1.8x；平台按墙钟计进度，1.5x 最稳（再高不会更省时间）",
                    _inline(self.rate_slider, self.rate_value),
                ),
                self._row("模式", "学习=只跑待学课时；复习=全量重跑", self.mode_combo),
                self._row("单次最多课时数", "0 表示不限；跑满即停", self.max_lessons_spin),
            ],
        )

        # 浏览器与账号（T6 的「浏览器 / 账号与凭证」两张卡并到运行下：都是「怎么跑」）
        self._sub_kicker(layout, "浏览器与账号")
        self.browser_combo = _combo(["Microsoft Edge（系统自带）", "Google Chrome"])
        self.credential_combo = _combo(
            ["复用本地登录状态（推荐）", "导入 cookies.json", "连接已登录的浏览器"]
        )
        self.memory_combo = _combo(
            ["只记登录态（默认）", "记账号", "记账号 + 密码（DPAPI 加密）"]
        )
        self.autologin_switch = _switch(checked=True)
        self.credential_storage = _value_label("Windows DPAPI")
        add_adaptive_rows(
            layout,
            [
                self._row("运行方式", "使用系统浏览器，不额外安装内核", self.browser_combo),
                self._row(
                    "登录凭证", "持久化 profile，登录一次长期有效", self.credential_combo
                ),
                self._row(
                    "记忆策略", "三档：只记登录态 / 记账号 / 记账号 + 密码", self.memory_combo
                ),
                self._row(
                    "自动登录", "登录态失效时用已保存的账号密码重登", self.autologin_switch
                ),
                self._row(
                    "凭证存储",
                    "密码只在本地加密保存，日志与诊断包一律脱敏",
                    self.credential_storage,
                ),
            ],
        )

        # 调度与通知（同样是「怎么跑」）
        self._sub_kicker(layout, "调度")
        self.daily_switch = _switch(checked=True)
        self.notify_switch = _switch(checked=True)
        self.limit_spin = _spin(0, 600, 120, " 分钟")
        add_adaptive_rows(
            layout,
            [
                self._row(
                    "每日自动运行", "22:00 启动，完成或到时限后停止", self.daily_switch
                ),
                self._row("完成通知", "课程跑完或失败时发系统通知", self.notify_switch),
                self._row("单次时长上限", "0 表示不限制", self.limit_spin),
            ],
        )

        # 改动即落盘：运行页点「开始」时读的就是这份（避免「界面上改了但没保存」）
        self.course_url_input.textChanged.connect(self._save_run_config)
        self.rate_slider.valueChanged.connect(self._save_run_config)
        self.mode_combo.currentIndexChanged.connect(self._save_run_config)
        self.max_lessons_spin.valueChanged.connect(self._save_run_config)
        self.mute_switch.checkedChanged.connect(self._save_run_config)
        return card

    def _on_rate_changed(self, value: int) -> None:
        """倍速滑块值（100–180）显示成 1.0x–1.8x。"""
        self.rate_value.setText(f"{value / 100:.1f}x")

    def run_config(self) -> AppConfig:
        """把「运行」分组的控件值组装成 :class:`AppConfig`（非法值由它归一化兜底）。"""
        return AppConfig(
            course_url=self.course_url_input.text().strip(),
            rate=self.rate_slider.value() / 100.0,
            mode=MODE_REVIEW if self.mode_combo.currentIndex() == 1 else MODE_LEARN,
            max_lessons=self.max_lessons_spin.value(),
            mute=self.mute_switch.isChecked(),
        )

    def _save_run_config(self, *_args: object) -> None:
        """控件变更 → 落盘（失败只 warning，绝不让设置页崩）。"""
        save_config(self.run_config(), self._config_path)

    # ---------- 数据 ----------

    def _build_data_group(self) -> QFrame:
        """数据：AI（默认关闭）+ 数据清理 + 日志与诊断。"""
        card, layout = make_section_card("数据")

        self.ai_switch = _switch(checked=False)
        self.ai_hint = make_label(
            "AI 默认关闭：开启前不读资料、不调用任何外部接口", "Muted", wrap=True
        )
        layout.addWidget(self.ai_hint)
        add_adaptive_rows(
            layout,
            [
                self._row(
                    "启用 AI",
                    "默认关闭；开启后才会读取资料并调用你配置的接口",
                    self.ai_switch,
                ),
            ],
        )

        self._sub_kicker(layout, "问答模型 · chat")
        self.chat_base_input = _line("https://api.siliconflow.cn/v1", width=360)
        self.chat_model_input = _line("Qwen/Qwen2.5-7B-Instruct")
        self.chat_key_input = _line(
            "", placeholder="sk-…（只存本地，DPAPI 加密）", password=True
        )
        add_adaptive_rows(
            layout,
            [
                self._row(
                    "接口地址",
                    "OpenAI 兼容接口，可换自建或别的云",
                    self.chat_base_input,
                    alignment=None,
                ),
                self._row(
                    "模型", "无 Key / 调用失败时退回规则作答", self.chat_model_input
                ),
                self._row("API Key", "只存本地，日志与诊断包脱敏", self.chat_key_input),
            ],
        )

        self._sub_kicker(layout, "向量模型 · embedding")
        self.embedding_base_input = _line("https://api.siliconflow.cn/v1", width=360)
        self.embedding_model_input = _line("BAAI/bge-m3")
        self.embedding_key_input = _line("", placeholder="sk-…", password=True)
        self.test_connection_button = make_push_button("测试连接", "SecondaryButton")
        self.purge_button = make_push_button("清空本地 AI 数据", "DangerButton")
        add_adaptive_rows(
            layout,
            [
                self._row(
                    "接口地址",
                    "推荐硅基流动，BAAI/bge-m3 免费额度够用",
                    self.embedding_base_input,
                    alignment=None,
                ),
                self._row(
                    "模型",
                    "索引只存在本地，题目/资料不出机器",
                    self.embedding_model_input,
                ),
                self._row("API Key", "与问答 Key 分开配置", self.embedding_key_input),
                self._row(
                    "连通性", "只发一次最小请求，失败不影响主流程", self.test_connection_button
                ),
                self._row(
                    "隐私", "删除归档的弹题与问答记录（不可恢复）", self.purge_button
                ),
            ],
        )

        self._sub_kicker(layout, "日志与诊断")
        self.log_level_combo = _combo(["INFO", "DEBUG", "WARN"], width=150)
        self.log_keep_spin = _spin(7, 365, 30, " 天", width=120)
        self.export_button = make_push_button("导出诊断包", "SecondaryButton")
        add_adaptive_rows(
            layout,
            [
                self._row("日志级别", "debug 只在排查问题时打开", self.log_level_combo),
                self._row("日志保留", "超期自动轮转删除", self.log_keep_spin),
                self._row(
                    "诊断包",
                    "日志 + 脱敏配置 + 环境信息，打包成一个 zip",
                    self.export_button,
                ),
            ],
        )

        self.ai_fields: list[QWidget] = [
            self.chat_base_input,
            self.chat_model_input,
            self.chat_key_input,
            self.embedding_base_input,
            self.embedding_model_input,
            self.embedding_key_input,
            self.test_connection_button,
            self.purge_button,
        ]
        self._set_ai_enabled(False)
        self.ai_switch.checkedChanged.connect(self._set_ai_enabled)
        return card

    def _set_ai_enabled(self, enabled: bool) -> None:
        """AI 总开关联动下方字段（D07：默认关闭）。"""
        for field in self.ai_fields:
            field.setEnabled(enabled)

    # ---------- 关于 ----------

    def _build_about_group(self) -> QFrame:
        """关于：版本 / 许可 / 第三方声明（详细列表在「关于」页）。"""
        card, layout = make_section_card("关于")
        add_adaptive_rows(
            layout,
            [
                self._row("版本", "预览版，功能仍在按里程碑推进", _value_label(f"v{APP_VERSION}")),
                self._row(
                    "许可",
                    "GPL-3.0-or-later：本程序及其衍生作品需同样开源",
                    _value_label("GPL-3.0-or-later"),
                ),
                self._row(
                    "第三方声明",
                    "依赖与许可全文见仓库根目录 THIRD-PARTY-NOTICES.md，「关于」页有列表",
                    _value_label("THIRD-PARTY-NOTICES.md"),
                ),
            ],
        )
        return card

    # ---------- 主题与自适应 ----------

    def set_theme_state(self, dark: bool) -> None:
        """由主窗口在切主题后调用，同步「外观」开关而不触发信号。"""
        blocker = self.theme_switch.blockSignals(True)
        self.theme_switch.setChecked(dark)
        self.theme_switch.blockSignals(blocker)

    def apply_breakpoint(self, mode: str) -> None:
        """compact 时每行改成「标签在上、控件在下」；其余保持左右排。"""
        compact = mode == BP_COMPACT
        for row in self._rows:
            row.set_compact(compact)
        if hasattr(self, "breakpoint_label"):
            label = BREAKPOINT_LABELS.get(mode, mode)
            self.breakpoint_label.setText(f"{label} · {host_width(self)}px")


__all__ = ["APP_VERSION", "BREAKPOINT_LABELS", "RUN_MODE_LABELS", "SettingsPage"]
