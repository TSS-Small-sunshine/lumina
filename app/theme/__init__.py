"""主题：设计 token、QSS 生成与深浅主题切换。

对外最小 API::

    from app.theme import apply_theme, toggle_theme

    apply_theme(app, dark=True)   # 按深色渲染 QSS 并套到 QApplication
    toggle_theme()                # 浅 <-> 深 切换（自动取当前 QApplication）

改配色只改 :mod:`app.theme.design_tokens`，QSS 模板由 :mod:`app.theme.qss` 渲染。
"""

from __future__ import annotations

from . import design_tokens, qss
from .design_tokens import (
    BRAND_ACCENT,
    BRAND_ACCENT_2,
    DARK,
    FONT_FAMILY,
    FONT_MONO,
    LIGHT,
    PALETTES,
    Palette,
    get_palette,
)
from .qss import (
    THEMES,
    apply_theme,
    current_theme,
    is_dark,
    qss_dir,
    qss_files,
    render,
    render_file,
    render_theme,
    toggle_theme,
    token_map,
)

__all__ = [
    "BRAND_ACCENT",
    "BRAND_ACCENT_2",
    "DARK",
    "FONT_FAMILY",
    "FONT_MONO",
    "LIGHT",
    "PALETTES",
    "THEMES",
    "Palette",
    "apply_theme",
    "current_theme",
    "design_tokens",
    "get_palette",
    "is_dark",
    "qss",
    "qss_dir",
    "qss_files",
    "render",
    "render_file",
    "render_theme",
    "toggle_theme",
    "token_map",
]
