"""设置页：五组设置卡（外观 / 播放 / 运行 / 数据 / 关于），T30 重排。

分组从 T6 的七张卡收成五组，按「用户脑子里的事」排：外观（主题与适配）、播放、运行
（课程链接 / 倍速 / 模式 / 浏览器与账号 / 调度）、数据（AI、日志与诊断）、关于。

版式（T30 的两条硬要求）：

* **每个控件都能跟着窗口窄下来**：说明文字一律换行，控件改成「最小 + 最大宽度」
  而不是写死宽度；compact（< 1200px）时标签与控件**上下排布**，不再被右侧裁掉；
* **整页纵向滚动、不出现横向滚动条**：页面基类已是 `QScrollArea` + `widgetResizable`，
  这里只要保证内容的最小宽度不超过视口（三档宽度都由 tests/test_pages.py 断言
  `horizontalScrollBar().maximum() == 0`）。

真正接线的分组：**「运行」**（课程链接 / 播放倍速 / 模式 / 单次最多课时数 / 静音，改动即
落盘 `userdata/config.json`，运行页点「开始」时读这份）、**「AI 服务」**（写 `userdata/ai.json`）
与主题开关。浏览器 / 凭证 / 调度 / 日志等尚未实现的控件一律禁用并标注「未实现」，
不给「能改」的错觉；S-05 起文案如实说明「API Key 仅本机可逆混淆（非加密）、登录 cookie
明文保存在 userdata/、诊断包含个人信息需自行确认」。
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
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
from app.diagnostics import APP_VERSION
from app.pages.base import (
    Page,
    make_label,
    make_push_button,
    make_section_card,
    mono_font,
)
from app.paths import userdata_dir
from app.theme import is_dark
from app.workers import AsyncWorker
from core.ai import AiClient, AiConfig, load_ai_config
from core.ai import save_ai_config as write_ai_config
from core.ai.config import (
    MAX_CONTEXT_CHARS,
    MAX_TIMEOUT_S,
    MIN_CONTEXT_CHARS,
    MIN_TIMEOUT_S,
)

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

#: AI 表单改完到落盘之间的防抖（毫秒）：既不会每敲一个字写一次盘，也不会丢改动
AI_SAVE_DEBOUNCE_MS: int = 400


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
    """右对齐的等宽小字，用于「1.8x」「未加密（明文）」这类只读值。"""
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
    page_subtitle = "「运行」「AI 服务」改完即保存；标有「未实现」的项暂不生效"

    #: AI 配置已落盘（主窗口据此让资料页重读 ai.json，不必重启）
    ai_config_saved = Signal()

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        config_path: Path | str | None = None,
        ai_config_path: Path | str | None = None,
        ai_client_factory: Callable[[AiConfig], Any] | None = None,
    ) -> None:
        """``config_path`` / ``ai_config_path`` / ``ai_client_factory`` 只给测试注入。

        省略时：运行配置写 ``userdata/config.json``，AI 配置写 ``userdata/ai.json``，
        「测试连接」用真的 :class:`core.ai.AiClient`（**只有用户点按钮才发请求**）。
        """
        #: 配置文件路径（None = userdata/config.json；测试注入临时文件）
        self._config_path = config_path
        #: AI 配置路径（None = userdata/ai.json；测试注入临时文件）
        self._ai_config_path = ai_config_path
        #: AI 客户端工厂（测试注入假客户端，不联网）
        self._ai_client_factory = ai_client_factory
        #: 「测试连接」的后台线程（同一时刻只允许一个）
        self._probe_worker: AsyncWorker | None = None
        #: 全部自适应设置行（切档时统一置紧凑 / 展开）
        self._rows: list[AdaptiveRow] = []
        super().__init__(parent)

        self.appearance_card = self._build_appearance_group()
        self.playback_card = self._build_playback_group()
        self.run_card = self._build_run_group()
        self.data_card = self._build_data_group()
        self.ai_card = self._build_ai_group()
        self.about_card = self._build_about_group()
        for card in (
            self.appearance_card,
            self.playback_card,
            self.run_card,
            self.data_card,
            self.ai_card,
            self.about_card,
        ):
            self.body.addWidget(card)

        note = make_label(
            "「运行」写入 userdata/config.json，「AI 服务」写入 userdata/ai.json，改完即保存；"
            "标有「未实现」的开关 / 下拉只是占位，当前版本不会生效（隐藏或禁用，不会悄悄改配置）。",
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
        """播放相关：只保留真正接线的「静音播放」；未实现的开关禁用并标注。

        播放倍速统一到「运行」分组的 rate_slider（同一份 userdata/config.json），
        这里不再放第二套互相矛盾的倍速控件。
        """
        card, layout = make_section_card("播放")
        config = load_config(self._config_path)
        # 静音开关必须读已保存的 config.mute，不能写死 True（否则改任一运行设置都会把 mute 覆盖回 True）。
        self.mute_switch = _switch(checked=config.mute)
        self.autoplay_overlay_switch = _switch(checked=True)
        self.autoplay_overlay_switch.setEnabled(False)
        self.autoplay_overlay_switch.setToolTip("未实现：当前版本始终按内置规则自动处理弹题，开关不生效")
        self.captcha_switch = _switch(checked=False)
        self.captcha_switch.setEnabled(False)
        self.captcha_switch.setToolTip("未实现：人机验证只在运行页显示「需要你处理」，暂无弹窗 / 提示音")
        add_adaptive_rows(
            layout,
            [
                self._row(
                    "静音播放",
                    "传给播放层；改完即保存到 config.json（重开页面仍读这份）",
                    self.mute_switch,
                ),
                self._row(
                    "自动处理弹题（未实现）",
                    "当前版本始终按内置规则自动作答，这个开关禁用、不生效",
                    self.autoplay_overlay_switch,
                ),
                self._row(
                    "人机验证提醒（未实现）",
                    "弹窗 / 提示音尚未实现；验证出现时只在运行页状态胶囊显示「需要你处理」并等待",
                    self.captcha_switch,
                ),
            ],
        )
        return card

    # ---------- 运行 ----------

    def _build_run_group(self) -> QFrame:
        """「运行」分组：运行页点「开始」时读的就是这几项（落盘 userdata/config.json）。

        只有真正写入 config.json 并被运行页消费的控件才保持可编辑（课程链接 / 播放倍速 /
        模式 / 单次最多课时数 / 静音）；浏览器、凭证、调度等未实现项一律禁用并标「未实现」。
        """
        card, layout = make_section_card("运行")
        config = load_config(self._config_path)

        self.course_url_input = _line(
            config.course_url,
            placeholder="https://... 课程播放页链接",
            width=520,
        )
        # 链接为空时不让光标/滚动位置乱跳；有内容时先露出 https:// 开头而不是结尾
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
                    "粘贴课程播放页 URL（学习/复习都从这门课开始）；空链接无法开始",
                    self.course_url_input,
                    alignment=None,
                ),
                self._row(
                    "播放倍速",
                    "1.0~1.8x；平台按墙钟计进度，1.5x 最稳（再高不会更省时间）",
                    _inline(self.rate_slider, self.rate_value),
                ),
                self._row("模式", "学习=只跑待学课时；复习=全量重跑", self.mode_combo),
                self._row("单次最多课时数", "0 表示不限；跑满即停", self.max_lessons_spin),
            ],
        )
        self.course_url_hint = make_label("", "Muted", wrap=True)
        layout.addWidget(self.course_url_hint)

        # 浏览器与账号（T6 的「浏览器 / 账号与凭证」两张卡并到运行下：都是「怎么跑」）
        # 这些控件当前没有配置字段可接 → 全部禁用 +（未实现），不再给「能改」的错觉。
        self._sub_kicker(layout, "浏览器与账号")
        self.browser_combo = _combo(["Microsoft Edge（系统自带）", "Google Chrome"])
        self.browser_combo.setEnabled(False)
        self.browser_combo.setToolTip("未实现：当前版本固定使用系统浏览器")
        self.credential_combo = _combo(
            [
                "复用本地登录态（当前唯一实现）",
                "导入 cookies.json（未实现）",
                "连接已登录的浏览器（未实现）",
            ]
        )
        self.credential_combo.setEnabled(False)
        self.credential_combo.setToolTip("未实现：当前只复用本地登录态")
        self.memory_combo = _combo(
            [
                "只记登录态（当前唯一实现）",
                "记账号（未实现）",
                "记账号 + 密码（未实现）",
            ]
        )
        self.memory_combo.setEnabled(False)
        self.memory_combo.setToolTip("未实现：当前不保存账号或密码")
        self.autologin_switch = _switch(checked=False)
        self.autologin_switch.setEnabled(False)
        self.autologin_switch.setToolTip("未实现：登录态失效时请在打开的浏览器里手动重新登录")
        self.credential_storage = _value_label("未加密（明文）")
        add_adaptive_rows(
            layout,
            [
                self._row(
                    "运行方式（未实现）",
                    "当前版本固定使用系统浏览器，这个下拉禁用、不生效",
                    self.browser_combo,
                ),
                self._row(
                    "登录凭证（未实现）",
                    "当前只复用本地登录态（持久 profile）；导入 cookies / 连接已登录浏览器尚未实现",
                    self.credential_combo,
                ),
                self._row(
                    "记忆策略（未实现）",
                    "当前只复用本地登录态；记账号 / 记密码尚未实现",
                    self.memory_combo,
                ),
                self._row(
                    "自动登录（未实现）",
                    "未实现：登录态失效时请在打开的浏览器里手动重新登录",
                    self.autologin_switch,
                ),
                self._row(
                    "凭证存储",
                    "不保存账号密码；登录态（cookie）以明文 JSON 存在 userdata/，请勿外发",
                    self.credential_storage,
                ),
            ],
        )

        # 调度与通知（同样是「怎么跑」）：没有配置字段，全部禁用并标「未实现」。
        self._sub_kicker(layout, "调度")
        self.daily_switch = _switch(checked=False)
        self.daily_switch.setEnabled(False)
        self.notify_switch = _switch(checked=False)
        self.notify_switch.setEnabled(False)
        self.limit_spin = _spin(0, 600, 0, " 分钟")
        self.limit_spin.setEnabled(False)
        add_adaptive_rows(
            layout,
            [
                self._row(
                    "每日自动运行（未实现）",
                    "尚未实现定时调度；开关禁用，不会在 22:00 自动启动",
                    self.daily_switch,
                ),
                self._row(
                    "完成通知（未实现）",
                    "尚未实现系统通知；跑完 / 失败只在运行页与日志里显示",
                    self.notify_switch,
                ),
                self._row(
                    "单次时长上限（未实现）",
                    "尚未接入运行配置；当前只能通过「单次最多课时数」限制本轮",
                    self.limit_spin,
                ),
            ],
        )

        # 保存失败要能看见（userdata 只读 / 磁盘满时不能假装已保存）。
        self.run_save_status = make_label("", "Muted", wrap=True)
        layout.addWidget(self.run_save_status)

        # 改动即落盘：运行页点「开始」时读的就是这份（避免「界面上改了但没保存」）
        self.course_url_input.textChanged.connect(self._save_run_config)
        self.rate_slider.valueChanged.connect(self._save_run_config)
        self.mode_combo.currentIndexChanged.connect(self._save_run_config)
        self.max_lessons_spin.valueChanged.connect(self._save_run_config)
        self.mute_switch.checkedChanged.connect(self._save_run_config)
        self._refresh_url_hint()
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

    def _refresh_url_hint(self, config: AppConfig | None = None) -> None:
        """课程链接为空 / 非法时给出就地提示（不再静默回填或静默丢弃）。"""
        url = (
            config.course_url if config is not None else self.course_url_input.text().strip()
        )
        if url.lower().startswith(("http://", "https://")):
            self.course_url_hint.setText("")
        else:
            self.course_url_hint.setText(
                "未填写有效的课程链接（需以 http:// 或 https:// 开头）："
                "运行页点「开始」会被拒绝，并提示先到「设置 → 运行」填写。"
            )

    def _save_run_config(self, *_args: object) -> bool:
        """控件变更 → 落盘；失败时在页面上写明（绝不假装已保存）。"""
        config = self.run_config()
        saved = save_config(config, self._config_path)
        if saved:
            self.run_save_status.setText("")
        else:
            self.run_save_status.setText(
                "保存失败：无法写入 userdata/config.json（检查目录是否可写 / 磁盘空间），"
                "当前改动尚未生效。"
            )
        self._refresh_url_hint(config)
        return saved

    # ---------- 数据 ----------

    def _build_data_group(self) -> QFrame:
        """数据：AI（默认关闭）+ 数据清理 + 日志与诊断。"""
        card, layout = make_section_card("数据")

        self.ai_hint = make_label(
            "AI 的开关与接口在下面的「AI 服务」分组：默认关闭，关闭时只做本地检索，不联网",
            "Muted",
            wrap=True,
        )
        layout.addWidget(self.ai_hint)
        self.purge_button = make_push_button("清空本地 AI 数据", "DangerButton")
        self.purge_button.setToolTip(
            "删除 userdata/ai.json 里的 AI 配置与 API Key（先确认，不可恢复）"
        )
        add_adaptive_rows(
            layout,
            [
                self._row(
                    "AI 数据",
                    "删除 userdata/ai.json 的 AI 配置与 API Key（先确认，不可恢复）；"
                    "不影响资料库与学习记录",
                    self.purge_button,
                ),
            ],
        )

        self._sub_kicker(layout, "日志与诊断")
        self.log_level_combo = _combo(["INFO", "DEBUG", "WARN"], width=150)
        self.log_level_combo.setEnabled(False)
        self.log_keep_spin = _spin(7, 365, 30, " 天", width=120)
        self.log_keep_spin.setEnabled(False)
        self.export_button = make_push_button("导出诊断包", "SecondaryButton")
        add_adaptive_rows(
            layout,
            [
                self._row(
                    "日志级别（未实现）", "尚未接入：日志级别暂不可配置", self.log_level_combo
                ),
                self._row(
                    "日志保留（未实现）",
                    "尚未接入：日志轮转 / 保留天数暂不可配置",
                    self.log_keep_spin,
                ),
                self._row(
                    "诊断包",
                    "日志 + 脱敏配置 + 环境信息打包成 zip；配置密钥已脱敏，但可能含课程 / 题目等"
                    "个人信息，导出前请确认内容",
                    self.export_button,
                ),
            ],
        )
        self.purge_button.clicked.connect(lambda: self.purge_local_ai_data())
        return card

    def _ai_config_file(self) -> Path:
        """本地 AI 配置文件（userdata/ai.json；测试注入临时路径时跟着走）。"""
        if self._ai_config_path is not None:
            return Path(self._ai_config_path)
        return userdata_dir() / "ai.json"

    def purge_local_ai_data(self) -> bool:
        """清空本地 AI 数据：确认后删除 ai.json，并把「AI 服务」表单恢复为默认值。

        Returns:
            ``True`` = 已删除并刷新 UI；``False`` = 用户取消或删除失败。
        """
        answer = QMessageBox.question(
            self,
            "清空本地 AI 数据",
            "将删除本地 userdata/ai.json 里的 AI 配置与 API Key（不可恢复）。\n"
            "不会删除资料库、学习记录与归档。\n\n确定清空吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            self.ai_test_result.setText("已取消清空本地 AI 数据")
            return False
        target = self._ai_config_file()
        try:
            target.unlink(missing_ok=True)
        except OSError as err:
            self.ai_test_result.setText(f"清空失败：{err}")
            return False
        # 回到默认值并刷新表单（屏蔽信号，避免刚删完又因为 setChecked 触发保存写回 ai.json）。
        self._load_ai_fields(load_ai_config(self._ai_config_path))
        self.ai_test_result.setText("已清空本地 AI 数据：ai.json 已删除，AI 已关闭")
        self.ai_config_saved.emit()
        return True

    def _load_ai_fields(self, config: AiConfig) -> None:
        """把 AI 配置回填到全部控件（不触发保存）。"""
        if self._ai_save_timer.isActive():
            self._ai_save_timer.stop()
        widgets = (
            self.ai_switch,
            self.chat_base_input,
            self.chat_model_input,
            self.embedding_model_input,
            self.ai_timeout_spin,
            self.ai_context_spin,
        )
        previous = [widget.blockSignals(True) for widget in widgets]
        try:
            self.ai_switch.setChecked(config.enabled)
            self.chat_base_input.setText(config.base_url)
            self.chat_model_input.setText(config.chat_model)
            self.embedding_model_input.setText(config.embedding_model)
            self.ai_timeout_spin.setValue(int(config.timeout_s))
            self.ai_context_spin.setValue(config.max_context_chars)
            self.chat_key_input.clear()
        finally:
            for widget, blocked in zip(widgets, previous, strict=True):
                widget.blockSignals(blocked)
        self.ai_config = config
        self._set_ai_enabled(config.enabled)
        self._apply_ai_config(config)

    # ---------- AI 服务（T32：写 userdata/ai.json，改动即时生效） ----------

    def _build_ai_group(self) -> QFrame:
        """「AI 服务」分组：开关 / 接口 / 密钥 / 模型 / 请求参数 / 测试连接。

        所有改动都落到 ``userdata/ai.json``（:mod:`core.ai.config` 负责归一化与原子写），
        资料页每次提问都会重读这份配置，所以**改完立刻生效、不用重启**。
        """
        card, layout = make_section_card("AI 服务")
        config = load_ai_config(self._ai_config_path)
        self.ai_config = config

        # 防抖保存：先建定时器，后面任何控件触发都不会碰到未初始化的属性
        self._ai_save_timer = QTimer(self)
        self._ai_save_timer.setSingleShot(True)
        self._ai_save_timer.setInterval(AI_SAVE_DEBOUNCE_MS)
        self._ai_save_timer.timeout.connect(lambda: self.save_ai_config())

        self.ai_switch = _switch(checked=config.enabled)
        self.ai_intro = make_label(
            "改动即时写入 userdata/ai.json；API Key 仅做本机可逆混淆（非加密），请勿把 ai.json "
            "外发；诊断包会脱敏配置，但导出前仍请确认内容",
            "Muted",
            wrap=True,
        )
        layout.addWidget(self.ai_intro)
        add_adaptive_rows(
            layout,
            [
                self._row(
                    "启用 AI",
                    "默认关闭；关闭时只用离线关键词检索，不读资料、不联网",
                    self.ai_switch,
                ),
            ],
        )

        self._sub_kicker(layout, "问答模型 · chat")
        self.chat_base_input = _line(config.base_url, placeholder="https://.../v1", width=420)
        self.chat_model_input = _line(config.chat_model)
        self.chat_key_input = _line(
            "", placeholder=self._key_placeholder(config), password=True
        )
        self.ai_key_state = _value_label(config.masked() or "未配置")
        add_adaptive_rows(
            layout,
            [
                self._row(
                    "接口地址",
                    "OpenAI 兼容接口根地址（换成自建或别的云都行）",
                    self.chat_base_input,
                    alignment=None,
                ),
                self._row(
                    "模型", "对话模型名，例如 gpt-4o-mini / Qwen2.5-7B-Instruct", self.chat_model_input
                ),
                self._row(
                    "API Key",
                    "留空表示不修改；输入后回车或失焦即保存，界面只显示脱敏值",
                    _inline(self.chat_key_input, self.ai_key_state),
                ),
            ],
        )

        self._sub_kicker(layout, "向量模型 · embedding")
        self.embedding_model_input = _line(config.embedding_model)
        add_adaptive_rows(
            layout,
            [
                self._row(
                    "模型", "建向量索引时用；v1 检索默认只走关键词，可以先不动", self.embedding_model_input
                ),
            ],
        )

        self._sub_kicker(layout, "请求参数")
        self.ai_timeout_spin = _spin(
            int(MIN_TIMEOUT_S), int(MAX_TIMEOUT_S), int(config.timeout_s), " 秒"
        )
        self.ai_context_spin = _spin(
            MIN_CONTEXT_CHARS, MAX_CONTEXT_CHARS, config.max_context_chars, " 字", width=160
        )
        add_adaptive_rows(
            layout,
            [
                self._row("请求超时", "单次调用最长等多久（1~600 秒）", self.ai_timeout_spin),
                self._row("上下文上限", "一次问答最多喂多少字资料（200~20000）", self.ai_context_spin),
            ],
        )

        self._sub_kicker(layout, "连通性")
        self.ai_test_button = make_push_button("测试连接", "SecondaryButton")
        self.ai_test_result = make_label(
            "还没测试：只发一次最小请求，失败会给出错误分类", "Muted", wrap=True
        )
        add_adaptive_rows(
            layout,
            [
                self._row(
                    "测试连接", "验证地址 / 密钥 / 模型名是否配对（不测检索）", self.ai_test_button
                ),
            ],
        )
        layout.addWidget(self.ai_test_result)

        #: AI 关闭时禁用的控件（开关本身永远可点，否则用户没法再打开）
        self.ai_fields: list[QWidget] = [
            self.chat_base_input,
            self.chat_model_input,
            self.chat_key_input,
            self.embedding_model_input,
            self.ai_timeout_spin,
            self.ai_context_spin,
            self.ai_test_button,
        ]

        # 改动即落盘：文本走 400ms 防抖，开关 / 数值 / 密钥失焦立即保存
        self.chat_base_input.textChanged.connect(self._schedule_ai_save)
        self.chat_model_input.textChanged.connect(self._schedule_ai_save)
        self.embedding_model_input.textChanged.connect(self._schedule_ai_save)
        self.ai_timeout_spin.valueChanged.connect(self._schedule_ai_save)
        self.ai_context_spin.valueChanged.connect(self._schedule_ai_save)
        self.chat_key_input.editingFinished.connect(self._on_api_key_edited)
        self.ai_test_button.clicked.connect(lambda: self.test_ai_connection())
        self.ai_switch.checkedChanged.connect(self._set_ai_enabled)
        self._set_ai_enabled(config.enabled)
        return card

    @staticmethod
    def _key_placeholder(config: AiConfig) -> str:
        """密钥输入框的占位文案：已经配过就把脱敏值写在占位里。"""
        masked = config.masked()
        if masked:
            return f"留空表示不修改（当前 {masked}）"
        return "sk-…（只存本地；本地 Ollama 一类服务可以不填）"

    def ai_config_from_fields(self, *, api_key: str | None = None) -> AiConfig:
        """把表单值组装成 :class:`AiConfig`（密钥留空 = 沿用已保存的那份）。

        Args:
            api_key: 刚输入、还没写进输入框历史的那份密钥（``None`` = 读输入框）。
        """
        typed = (api_key if api_key is not None else self.chat_key_input.text()).strip()
        stored = load_ai_config(self._ai_config_path)
        return AiConfig(
            enabled=self.ai_switch.isChecked(),
            base_url=self.chat_base_input.text().strip(),
            api_key=typed or stored.api_key,
            chat_model=self.chat_model_input.text().strip(),
            embedding_model=self.embedding_model_input.text().strip(),
            timeout_s=self.ai_timeout_spin.value(),
            max_context_chars=self.ai_context_spin.value(),
        )

    def save_ai_config(self, *, api_key: str | None = None) -> AiConfig:
        """落盘 ``userdata/ai.json`` 并刷新脱敏提示（返回归一化后的配置）。

        Args:
            api_key: 刚输入的新密钥（密钥框会被清空，所以由调用方显式传进来）。
        """
        if self._ai_save_timer.isActive():
            self._ai_save_timer.stop()
        config = self.ai_config_from_fields(api_key=api_key)
        saved = write_ai_config(config, self._ai_config_path)
        self.ai_config = config
        self._apply_ai_config(config)
        if not saved:
            self.ai_test_result.setText("配置写入失败：检查 userdata 目录是否可写")
        self.ai_config_saved.emit()
        return config

    def _apply_ai_config(self, config: AiConfig) -> None:
        """把配置回写到「当前密钥」提示与占位文案（不覆盖用户正在输入的内容）。"""
        self.ai_key_state.setText(config.masked() or "未配置")
        self.chat_key_input.setPlaceholderText(self._key_placeholder(config))

    def _schedule_ai_save(self, *_args: object) -> None:
        """控件变更 → 防抖保存（每敲一个字就写盘太吵，400ms 足够跟手）。"""
        self._ai_save_timer.start()

    def _on_api_key_edited(self) -> None:
        """密钥框失焦 / 回车：有内容就保存并清空输入，只留脱敏值。"""
        typed = self.chat_key_input.text().strip()
        if not typed:
            return
        self.chat_key_input.clear()
        self.save_ai_config(api_key=typed)

    def _set_ai_enabled(self, enabled: bool) -> None:
        """AI 总开关（D07：默认关闭）：联动字段可用性，并把开关状态落盘。"""
        for field in self.ai_fields:
            field.setEnabled(enabled)
        if enabled != self.ai_config.enabled:
            self.save_ai_config()

    def test_ai_connection(self) -> bool:
        """「测试连接」：后台线程发一次最小请求，失败按错误分类提示。

        Returns:
            ``True`` 表示已经开跑（上一次还没回来时返回 ``False``）。
        """
        if self._probe_worker is not None and self._probe_worker.isRunning():
            return False
        form = self.ai_config_from_fields()
        # 测试与开关无关：配置对就应当能连上，所以探针配置强制 enabled=True
        probe = AiConfig(
            enabled=True,
            base_url=form.base_url,
            api_key=form.api_key,
            chat_model=form.chat_model,
            embedding_model=form.embedding_model,
            timeout_s=form.timeout_s,
            max_context_chars=form.max_context_chars,
        )
        self.ai_test_button.setEnabled(False)
        self.ai_test_result.setText(f"正在测试 {probe.base_url}（{probe.chat_model}）…")
        worker = AsyncWorker(lambda: self._probe_coro(probe), parent=self)
        worker.done.connect(self._on_probe_done)
        worker.failed.connect(self._on_probe_failed)
        worker.finished.connect(self._on_probe_finished)
        self._probe_worker = worker
        worker.start()
        return True

    async def _probe_coro(self, config: AiConfig) -> int:
        """探针协程：一次 ``chat``（内容只有 ``ping``），返回回复字数。"""
        factory = self._ai_client_factory
        client = factory(config) if factory is not None else AiClient(config)
        try:
            reply = await client.chat(
                [{"role": "user", "content": "ping"}], model=config.chat_model
            )
        finally:
            close = getattr(client, "aclose", None)
            if callable(close):
                await close()
        return len(reply)

    def _on_probe_done(self, chars: object) -> None:
        """探针成功：报出返回字数（够证明地址 / 密钥 / 模型都对）。"""
        self.ai_test_result.setText(f"连接成功：模型返回 {int(chars or 0)} 字")

    def _on_probe_failed(self, kind: str, message: str) -> None:
        """探针失败：分类 + 下一步建议（消息由 app.workers 分类给出）。"""
        self.ai_test_result.setText(f"连接失败（{kind}）：{message}")

    def _on_probe_finished(self) -> None:
        """探针线程收尾：按开关状态恢复按钮（否则按钮会一直禁用）。"""
        self.ai_test_button.setEnabled(self.ai_switch.isChecked())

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

    # ---------- 生命周期 ----------

    def shutdown(self, timeout_ms: int = 3000) -> None:
        """关窗时等「测试连接」线程收尾（同上：别让 QThread 被强拆）。"""
        worker = self._probe_worker
        if worker is not None and worker.isRunning():
            worker.wait(timeout_ms)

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
