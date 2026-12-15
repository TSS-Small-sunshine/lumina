"""页面：运行 / 课程 / 资料 / 设置 / 关于（对应需求 F1 的五页导航）。"""

from __future__ import annotations

from .about_page import AboutPage
from .courses_page import CoursesPage
from .library_page import LibraryPage
from .run_page import RunPage
from .settings_page import SettingsPage

__all__ = [
    "AboutPage",
    "CoursesPage",
    "LibraryPage",
    "RunPage",
    "SettingsPage",
]
