"""主窗口：FluentWindow 派生、五页导航、主题装配与浅/深切换入口。

主题装配（需求 F5）保持 T3 交付时的三件事，不改变原有行为：

1. ``setThemeColor`` 星光蓝 ``#8ab4ff``，与 :data:`app.theme.design_tokens.BRAND_ACCENT` 同源；
2. ``setMicaEffectEnabled(True)`` 毛玻璃（Win11 生效，Win10 自动回退纯色；离屏截图传 ``mica=False``）；
3. :func:`app.theme.apply_theme` 渲染并套用当前主题的 QSS。

页面装配（需求 F1）：``addSubInterface`` 按「运行 / 课程 / 资料 / 设置 / 关于」挂五页。
切主题时除了重套 QSS，还会遍历子控件调 ``refresh_theme()``——进度环、日志面板这些
自绘控件不走 QSS，得按新 token 重画。

切换入口：标题栏「外观」按钮 + ``Ctrl+J`` + 设置页的「外观」开关（三处状态互相同步）。

内核装配（T25 M3-a）：主窗口持有 :class:`app.bus.EventBus` 与**懒创建**的
:class:`app.runner_worker.RunnerWorker`（第一次点运行页的「开始」才建线程），
把 bus 传给运行页；关窗时先请 worker 停止并有限等待，避免 QThread 被强杀。

T28 追加两件事：

1. **侧栏底部的当前账号卡**（``addUserCard``）：昵称首字母圆形头像 + 昵称 + 学校，
   订阅 ``account.detected`` 实时更新，没读到就显示「未登录 / 未检测」（不编假名字）；
2. 课程页的「用这门课开始」→ 把学习页 URL 写进设置页（改动即落盘）并切到运行页，
   **不自动开跑**；课程页的「刷新课程列表」与运行页共用同一个 worker，靠
   ``RunnerWorker.mode`` 让两页的 ``failed`` / ``started`` 互不串台。
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from PySide6.QtGui import QCloseEvent, QKeySequence, QShortcut
from PySide6.QtWidgets import QApplication, QWidget
from qfluentwidgets import (
    FluentIcon,
    FluentWindow,
    NavigationItemPosition,
    TransparentToolButton,
    setThemeColor,
)

from app.bus import EventBus
from app.pages import AboutPage, CoursesPage, LibraryPage, RunPage, SettingsPage
from app.paths import userdata_dir
from app.theme import apply_theme, is_dark
from app.theme.design_tokens import BRAND_ACCENT
from core.library import LibraryIndex

APP_TITLE = "拾光 Lumina"
THEME_SHORTCUT = "Ctrl+J"

#: 默认窗口尺寸（原型截图 1440×1000 按 1180×800 收，留出侧栏与标题栏）
WINDOW_SIZE = (1180, 800)

#: 侧栏底部账号卡的导航键（qfluentwidgets 用来注册这一项，不能和页面 page_id 撞）。
ACCOUNT_ROUTE_KEY = "LuminaAccountCard"
#: 没读到账号时的展示文案（不猜、不编一个假名字）。
ACCOUNT_UNKNOWN_TITLE = "未登录"
ACCOUNT_UNKNOWN_SUBTITLE = "未检测到账号"
#: 头像占位（qfluentwidgets 的 AvatarWidget 会把首字母画在圆形底上）。
ACCOUNT_UNKNOWN_AVATAR = "?"


class MainWindow(FluentWindow):
    """主窗口：主题装配 + 五页导航。"""

    def __init__(
        self,
        *,
        dark: bool | None = None,
        mica: bool = True,
        bus: EventBus | None = None,
        worker_factory: Callable[[], Any] | None = None,
        config_path: Path | str | None = None,
    ) -> None:
        """``bus`` / ``worker_factory`` / ``config_path`` 只在测试里注入；默认自建。"""
        super().__init__()
        self.setObjectName("LuminaMainWindow")
        self.setWindowTitle(APP_TITLE)
        self.resize(*WINDOW_SIZE)

        # 1) 强调色：深色用星光蓝，浅色由 apply_theme 换成同色系加深的 #3f6fd8（对比度）
        setThemeColor(BRAND_ACCENT, save=False)
        # 2) Mica 毛玻璃（mica=False 只给离屏截图用：offscreen 没有 DWM，毛玻璃会退化成白块）
        self.setMicaEffectEnabled(mica)
        # 3) 套用 QSS（dark=None 时沿用当前全局主题）
        apply_theme(QApplication.instance(), dark=is_dark() if dark is None else dark)

        # 内核装配：事件总线共享给运行页；worker 懒创建（第一次点「开始」才建线程）
        self.bus = bus if bus is not None else EventBus(self)
        self._worker_factory = worker_factory
        self._worker: Any = None
        self._config_path = config_path

        self.run_page = RunPage(
            self,
            bus=self.bus,
            worker_factory=self._ensure_worker,
            config_path=config_path,
        )
        self.courses_page = CoursesPage(
            self,
            bus=self.bus,
            worker_factory=self._ensure_worker,
            config_path=config_path,
        )
        # 资料库 / AI 配置跟着配置文件走：测试注入临时 config.json 时不会读写真实 userdata；
        # 没注入时用 :mod:`app.paths` 统一解析的目录（打包后是 exe 同目录 `userdata/`）。
        data_dir = Path(config_path).parent if config_path is not None else userdata_dir()
        library_db = data_dir / "library.db"
        ai_config_path = data_dir / "ai.json"
        self.library_page = LibraryPage(
            self,
            index_factory=lambda: LibraryIndex(db_path=library_db),
            ai_config_path=ai_config_path,
        )
        self.settings_page = SettingsPage(
            self, config_path=config_path, ai_config_path=ai_config_path
        )
        self.about_page = AboutPage(self)
        # 关于页的「查看记录」→ 运行页「运行记录」tab（UI-06）
        self.about_page.view_history_requested.connect(self._show_run_history)
        self.pages = [
            self.run_page,
            self.courses_page,
            self.library_page,
            self.settings_page,
            self.about_page,
        ]
        self._setup_navigation()

        # T28：课程页「用这门课开始」→ 写配置 + 切到运行页（**不自动开跑**）
        self.courses_page.start_course_requested.connect(self._on_course_chosen)
        self.courses_page.add_course_requested.connect(
            lambda: self.switch_to(self.settings_page)
        )
        # T28：侧栏底部的「当前账号」卡（昵称首字母头像 + 昵称 + 学校）
        #: 最近一次读到的账号（None = 还没读到；测试/调试看这里）
        self.account_name: str | None = None
        self.account_school: str | None = None
        self.account_card = self._create_account_card()
        self.bus.subscribe(self._on_event)

        # T32：设置页改了 AI 配置 → 资料页重读（提问立刻用新配置，不用重启）
        self.settings_page.ai_config_saved.connect(self.library_page.reload_ai_config)
        # 设置页的「导出诊断包」复用运行页的入口（路径与脱敏逻辑只写一份）
        self.settings_page.export_button.clicked.connect(
            lambda: self.run_page.export_diagnostics()
        )

        self._theme_button = self._create_theme_button()
        self._theme_shortcut = QShortcut(QKeySequence(THEME_SHORTCUT), self)
        self._theme_shortcut.activated.connect(self.toggle_theme)
        self._sync_theme_tooltip()

        # 设置页「外观」开关与标题栏 / Ctrl+J 共用同一套主题逻辑
        self.settings_page.theme_switch.checkedChanged.connect(self._on_theme_switch)
        self._sync_theme_switch()

    def _setup_navigation(self) -> None:
        """按需求 F1 的顺序挂载五页（objectName 即路由键，见各页面 page_id）。"""
        for page, icon, text in (
            (self.run_page, FluentIcon.PLAY, "运行"),
            (self.courses_page, FluentIcon.EDUCATION, "课程"),
            (self.library_page, FluentIcon.LIBRARY, "资料"),
            (self.settings_page, FluentIcon.SETTING, "设置"),
            (self.about_page, FluentIcon.INFO, "关于"),
        ):
            self.addSubInterface(page, icon, text, NavigationItemPosition.TOP)
        # 原型是常驻展开的侧栏（图标 + 文字）；用户可以点汉堡按钮收回图标态
        nav = self.navigationInterface
        nav.expand(useAni=False)
        # 关掉指示条滑动动画：程序化切页时动画跑不完会留下「上一页高亮」，
        # 选中态改为立即切换（截图与测试也要确定性）
        nav.setIndicatorAnimationEnabled(False)
        self.stackedWidget.setCurrentWidget(self.run_page)

    def switch_to(self, page: QWidget | int, *, animated: bool = False) -> QWidget:
        """切页（传页面对象或 ``pages`` 下标），返回切换后的当前页。

        FluentWindow 的 ``StackedWidget`` 默认做 300ms 弹出动画，动画跑完才算真正
        切过去；程序化切页（托盘菜单、快捷键、测试）要的是立刻到位，所以默认把
        动画关掉，需要动画时显式传 ``animated=True``。
        """
        target = self.pages[page] if isinstance(page, int) else page
        if not animated:
            animation_enabled = self.stackedWidget.isAnimationEnabled()
            self.stackedWidget.setAnimationEnabled(False)
            try:
                self.stackedWidget.setCurrentWidget(target)
            finally:
                self.stackedWidget.setAnimationEnabled(animation_enabled)
        else:
            self.stackedWidget.setCurrentWidget(target)
        # 同步侧栏选中态：FluentWindow 只在点导航时自己同步，程序化切页得手动来
        self.navigationInterface.setCurrentItem(target.objectName())
        return self.stackedWidget.currentWidget()

    # ---------- 当前账号（T28） ----------

    def _create_account_card(self) -> Any:
        """侧栏底部的账号卡：昵称首字母圆形头像 + 昵称 + 学校（点一下去设置页）。

        用 qfluentwidgets 的 ``addUserCard``：它本身就是「头像 + 标题 + 副标题」的导航位，
        折叠侧栏时会自动缩成头像。没读到账号时显示「未登录 / 未检测」。
        """
        card = self.navigationInterface.addUserCard(
            ACCOUNT_ROUTE_KEY,
            title=ACCOUNT_UNKNOWN_TITLE,
            subtitle=ACCOUNT_UNKNOWN_SUBTITLE,
            onClick=lambda: self.switch_to(self.settings_page),
            position=NavigationItemPosition.BOTTOM,
        )
        card.setName(ACCOUNT_UNKNOWN_AVATAR)
        card.setToolTip("当前登录账号；点一下去设置页的「账号与凭证」")
        return card

    def _on_event(self, event: object) -> None:
        """主窗口只关心 ``account.detected``（其余事件由运行页 / 课程页自己处理）。"""
        if str(getattr(event, "kind", "") or "") != "account.detected":
            return
        try:
            self.update_account(
                str(getattr(event, "display_name", "") or "").strip() or None,
                str(getattr(event, "school", "") or "").strip() or None,
                bool(getattr(event, "logged_in", True)),
            )
        except Exception:  # 账号展示再出问题也不该拖垮窗口
            return

    def update_account(
        self,
        display_name: str | None,
        school: str | None = None,
        logged_in: bool = True,
    ) -> None:
        """把账号信息写进侧栏卡（读不到昵称就显示「未登录 / 未检测」）。

        Args:
            display_name: 昵称原文；``None`` = 没读到。
            school: 学校名；``None`` = 没读到。
            logged_in: 登录探针的判定（决定副标题文案）。
        """
        self.account_name = display_name
        self.account_school = school
        # 关于页「登录状态」行跟着真实账号事件走（不再写死「有效 · 剩余有效期 6 天」）。
        self.about_page.update_account(display_name, school, logged_in)
        if display_name:
            self.account_card.setName(display_name)
            self.account_card.setTitle(display_name)
            self.account_card.setSubtitle(school or "已登录")
            return
        self.account_card.setName(ACCOUNT_UNKNOWN_AVATAR)
        self.account_card.setTitle(ACCOUNT_UNKNOWN_TITLE if not logged_in else "未检测到账号")
        self.account_card.setSubtitle(school or ACCOUNT_UNKNOWN_SUBTITLE)

    def _show_run_history(self) -> None:
        """关于页「查看记录」：切到运行页并打开「运行记录」tab。"""
        self.switch_to(self.run_page)
        self.run_page.set_tab("history")

    # ---------- 课程页 → 运行页（T28） ----------

    def _on_course_chosen(self, entry_url: str) -> None:
        """「用这门课开始」：把链接同步进设置页（改动即落盘）并切到运行页。

        **不自动开跑**：是否开始由用户在运行页点「开始」决定（避免误点就开始刷课时）。
        """
        url = (entry_url or "").strip()
        if not url:
            return
        self.settings_page.course_url_input.setText(url)  # 设置页 textChanged → 落盘
        self.switch_to(self.run_page)
        self.run_page.log_panel.append(
            "info", f"已选课程链接：{url}（点「开始」开跑）"
        )


    def toggle_theme(self) -> None:
        """浅/深主题切换（标题栏按钮、Ctrl+J 或设置页开关）。"""
        apply_theme(QApplication.instance(), dark=not is_dark())
        self._refresh_theme()
        self._sync_theme_tooltip()
        self._sync_theme_switch()

    def _refresh_theme(self) -> None:
        """让自绘控件（进度环、日志面板…）按新 token 重画。"""
        for widget in self.findChildren(QWidget):
            refresh = getattr(widget, "refresh_theme", None)
            if callable(refresh):
                refresh()

    def _create_theme_button(self) -> TransparentToolButton:
        """标题栏放一个「外观」按钮，点击即切主题。"""
        button = TransparentToolButton(FluentIcon.BRIGHTNESS, self)
        button.clicked.connect(self.toggle_theme)
        self.titleBar.hBoxLayout.insertWidget(1, button)
        return button

    def _on_theme_switch(self, checked: bool) -> None:
        """设置页「外观」开关：勾选 = 深色。"""
        if checked != is_dark():
            self.toggle_theme()

    def _sync_theme_switch(self) -> None:
        """把当前主题状态回写到设置页开关（不触发信号）。"""
        self.settings_page.set_theme_state(is_dark())

    def _sync_theme_tooltip(self) -> None:
        target = "浅色" if is_dark() else "深色"
        self._theme_button.setToolTip(f"切换到{target}主题（{THEME_SHORTCUT}）")

    # ---------- 内核 worker 装配 ----------

    @property
    def worker(self) -> Any:
        """内核工作线程（懒创建：没点过「开始」时为 None）。"""
        return self._worker

    def _ensure_worker(self) -> Any:
        """懒创建 RunnerWorker（注入的 worker_factory 优先，测试用替身）。"""
        if self._worker is None:
            factory = self._worker_factory
            if factory is not None:
                self._worker = factory()
            else:
                # 延迟导入：静态 UI（离屏冒烟）不该为了一个按钮就把 Playwright 拉起来
                from app.runner_worker import RunnerWorker

                self._worker = RunnerWorker(self.bus, parent=self)
        return self._worker

    def shutdown_worker(self) -> None:
        """请内核停止并有限等待线程退出（关窗/托盘退出时调）。"""
        worker = self._worker
        if worker is None:
            return
        shutdown = getattr(worker, "shutdown", None)
        if callable(shutdown):
            shutdown()

    def closeEvent(self, event: QCloseEvent) -> None:
        """关窗：先停内核与页面的后台线程（QThread 活着被强拆会崩），再交给基类。"""
        self.shutdown_worker()
        for page in (self.library_page, self.settings_page):
            shutdown = getattr(page, "shutdown", None)
            if callable(shutdown):
                shutdown()
        super().closeEvent(event)


__all__ = [
    "ACCOUNT_ROUTE_KEY",
    "ACCOUNT_UNKNOWN_AVATAR",
    "ACCOUNT_UNKNOWN_SUBTITLE",
    "ACCOUNT_UNKNOWN_TITLE",
    "APP_TITLE",
    "MainWindow",
    "THEME_SHORTCUT",
    "WINDOW_SIZE",
]
