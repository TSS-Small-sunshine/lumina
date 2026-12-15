"""设置页（静态版）：六组分组设置卡。

分组照需求基线 §6 与 ``_原型/ui-fluent`` 的设置页：
浏览器 / 账号与凭证 / 播放 / 调度与通知 / AI / 诊断。

控件按技术栈映射表选型：开关 ``SwitchButton``、下拉 ``ComboBox``、滑块 ``Slider``、
输入 ``LineEdit``（全部来自 qfluentwidgets），并同时打上主题契约的 objectName
（``#FormInput`` / ``#FormCombo`` / ``#PrimaryButton`` …）。

静态版只做界面：不落盘、不校验、不联网。唯一的「活」行为是 —— AI 总开关控制下方
字段可用性（默认关闭，需求 D07），主题开关由主窗口接线（Ctrl+J / 标题栏按钮同步）。
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QSpinBox,
    QWidget,
)
from qfluentwidgets import ComboBox, LineEdit, Slider, SwitchButton

from app.pages.base import (
    Page,
    add_rows,
    make_label,
    make_push_button,
    make_section_card,
    make_setting_row,
    mono_font,
)
from app.theme import is_dark


def _combo(items: list[str], *, width: int = 240) -> ComboBox:
    """主题契约的 ``#FormCombo`` 下拉。"""
    combo = ComboBox()
    combo.setObjectName("FormCombo")
    combo.addItems(items)
    combo.setFixedWidth(width)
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
    width: int = 260,
) -> LineEdit:
    """主题契约的 ``#FormInput`` 输入框；``password=True`` 时不回显。"""
    edit = LineEdit()
    edit.setObjectName("FormInput")
    edit.setText(text)
    if placeholder:
        edit.setPlaceholderText(placeholder)
    if password:
        edit.setEchoMode(LineEdit.EchoMode.Password)
    edit.setFixedWidth(width)
    return edit


def _spin(minimum: int, maximum: int, value: int, suffix: str = "", *, width: int = 130) -> QSpinBox:
    """主题契约的 ``#FormSpin`` 数值输入（时长/天数这类纯数字项）。"""
    spin = QSpinBox()
    spin.setObjectName("FormSpin")
    spin.setRange(minimum, maximum)
    spin.setValue(value)
    if suffix:
        spin.setSuffix(suffix)
    spin.setFixedWidth(width)
    return spin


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
    return holder


class SettingsPage(Page):
    """设置页：分组卡片 + 即时生效（静态版不落盘）。"""

    page_id = "SettingsPage"
    page_title = "设置"
    page_subtitle = "所有改动即时生效，无需重启"

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        self.browser_card = self._build_browser_group()
        self.account_card = self._build_account_group()
        self.playback_card = self._build_playback_group()
        self.schedule_card = self._build_schedule_group()
        self.ai_card = self._build_ai_group()
        self.diagnose_card = self._build_diagnose_group()
        for card in (
            self.browser_card,
            self.account_card,
            self.playback_card,
            self.schedule_card,
            self.ai_card,
            self.diagnose_card,
        ):
            self.body.addWidget(card)

        note = make_label(
            "静态版界面：设置项暂不落盘，配置读写（pydantic + JSON）随 v0.2 接入。", "Muted"
        )
        self.body.addWidget(note)
        self.body.addStretch(1)

    # ---------- 浏览器 ----------

    def _build_browser_group(self) -> QFrame:
        card, layout = make_section_card("浏览器")
        self.browser_combo = _combo(["Microsoft Edge（系统自带）", "Google Chrome"])
        self.credential_combo = _combo(
            ["复用本地登录状态（推荐）", "导入 cookies.json", "连接已登录的浏览器"]
        )
        self.theme_switch = _switch(checked=is_dark())
        add_rows(
            layout,
            [
                make_setting_row("运行方式", "使用系统浏览器，不额外安装内核", self.browser_combo),
                make_setting_row("登录凭证", "持久化 profile，登录一次长期有效", self.credential_combo),
                make_setting_row(
                    "外观", "深色主题；也可用 Ctrl+J 或标题栏按钮切换", self.theme_switch
                ),
            ],
        )
        return card

    # ---------- 账号与凭证 ----------

    def _build_account_group(self) -> QFrame:
        card, layout = make_section_card("账号与凭证")
        self.memory_combo = _combo(
            ["只记登录态（默认）", "记账号", "记账号 + 密码（DPAPI 加密）"]
        )
        self.autologin_switch = _switch(checked=True)
        self.credential_storage = _value_label("Windows DPAPI")
        add_rows(
            layout,
            [
                make_setting_row(
                    "记忆策略", "三档：只记登录态 / 记账号 / 记账号 + 密码", self.memory_combo
                ),
                make_setting_row(
                    "自动登录", "登录态失效时用已保存的账号密码重登", self.autologin_switch
                ),
                make_setting_row(
                    "凭证存储", "密码只在本地加密保存，日志与诊断包一律脱敏", self.credential_storage
                ),
            ],
        )
        return card

    # ---------- 播放 ----------

    def _build_playback_group(self) -> QFrame:
        card, layout = make_section_card("播放")
        self.mute_switch = _switch(checked=True)
        self.speed_slider = Slider()
        self.speed_slider.setRange(100, 180)
        self.speed_slider.setValue(180)
        self.speed_slider.setFixedWidth(180)
        self.speed_value = _value_label("1.8x")
        self.speed_slider.valueChanged.connect(self._on_speed_changed)
        self.autoplay_overlay_switch = _switch(checked=True)
        self.captcha_switch = _switch(checked=True)
        add_rows(
            layout,
            [
                make_setting_row("静音播放", "不影响其他声音输出", self.mute_switch),
                make_setting_row(
                    "播放倍速", "平台上限 1.8x，超过会被打回", _inline(self.speed_slider, self.speed_value)
                ),
                make_setting_row(
                    "自动处理弹题", "识别课中弹题并作答，失败则暂停等待", self.autoplay_overlay_switch
                ),
                make_setting_row(
                    "人机验证提醒", "检测到验证时弹窗 + 提示音，解完自动继续", self.captcha_switch
                ),
            ],
        )
        return card

    def _on_speed_changed(self, value: int) -> None:
        """滑块值（100–180）显示成 1.0x–1.8x。"""
        self.speed_value.setText(f"{value / 100:.1f}x")

    # ---------- 调度与通知 ----------

    def _build_schedule_group(self) -> QFrame:
        card, layout = make_section_card("调度与通知")
        self.daily_switch = _switch(checked=True)
        self.notify_switch = _switch(checked=True)
        self.limit_spin = _spin(0, 600, 120, " 分钟")
        add_rows(
            layout,
            [
                make_setting_row(
                    "每日自动运行", "22:00 启动，完成或到时限后停止", self.daily_switch
                ),
                make_setting_row(
                    "完成通知", "课程跑完或失败时发系统通知", self.notify_switch
                ),
                make_setting_row("单次时长上限", "0 表示不限制", self.limit_spin),
            ],
        )
        return card

    # ---------- AI ----------

    def _build_ai_group(self) -> QFrame:
        card, layout = make_section_card("AI")
        self.ai_switch = _switch(checked=False)
        self.ai_hint = make_label("AI 默认关闭：开启前不读资料、不调用任何外部接口", "Muted")
        layout.addWidget(self.ai_hint)

        self.chat_base_input = _line("https://api.siliconflow.cn/v1", width=300)
        self.chat_model_input = _line("Qwen/Qwen2.5-7B-Instruct")
        self.chat_key_input = _line(
            "", placeholder="sk-…（只存本地，DPAPI 加密）", password=True
        )
        self.embedding_base_input = _line("https://api.siliconflow.cn/v1", width=300)
        self.embedding_model_input = _line("BAAI/bge-m3")
        self.embedding_key_input = _line("", placeholder="sk-…", password=True)
        self.test_connection_button = make_push_button("测试连接", "SecondaryButton")
        self.purge_button = make_push_button("清空本地 AI 数据", "DangerButton")

        add_rows(
            layout,
            [
                make_setting_row(
                    "启用 AI", "默认关闭；开启后才会读取资料并调用你配置的接口", self.ai_switch
                ),
            ],
        )

        layout.addSpacing(10)
        layout.addWidget(make_label("问答模型 · chat", "SectionKicker"))
        add_rows(
            layout,
            [
                make_setting_row("接口地址", "OpenAI 兼容接口，可换自建或别的云", self.chat_base_input),
                make_setting_row("模型", "无 Key / 调用失败时退回规则作答", self.chat_model_input),
                make_setting_row("API Key", "只存本地，日志与诊断包脱敏", self.chat_key_input),
            ],
        )

        layout.addSpacing(10)
        layout.addWidget(make_label("向量模型 · embedding", "SectionKicker"))
        add_rows(
            layout,
            [
                make_setting_row(
                    "接口地址", "推荐硅基流动，BAAI/bge-m3 免费额度够用", self.embedding_base_input
                ),
                make_setting_row("模型", "索引只存在本地，题目/资料不出机器", self.embedding_model_input),
                make_setting_row("API Key", "与问答 Key 分开配置", self.embedding_key_input),
                make_setting_row(
                    "连通性", "只发一次最小请求，失败不影响主流程", self.test_connection_button
                ),
                make_setting_row(
                    "隐私", "删除归档的弹题与问答记录（不可恢复）", self.purge_button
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

    # ---------- 诊断 ----------

    def _build_diagnose_group(self) -> QFrame:
        card, layout = make_section_card("诊断")
        self.log_level_combo = _combo(["INFO", "DEBUG", "WARN"], width=140)
        self.log_keep_spin = _spin(7, 365, 30, " 天", width=110)
        self.export_button = make_push_button("导出诊断包", "SecondaryButton")
        add_rows(
            layout,
            [
                make_setting_row("日志级别", "debug 只在排查问题时打开", self.log_level_combo),
                make_setting_row("日志保留", "超期自动轮转删除", self.log_keep_spin),
                make_setting_row(
                    "诊断包", "日志 + 脱敏配置 + 环境信息，打包成一个 zip", self.export_button
                ),
            ],
        )
        return card

    def set_theme_state(self, dark: bool) -> None:
        """由主窗口在切主题后调用，同步「外观」开关而不触发信号。"""
        blocker = self.theme_switch.blockSignals(True)
        self.theme_switch.setChecked(dark)
        self.theme_switch.blockSignals(blocker)


__all__ = ["SettingsPage"]
