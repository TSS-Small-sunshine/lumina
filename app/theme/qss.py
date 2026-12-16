"""QSS 生成与加载：把 :mod:`app.theme.design_tokens` 渲染成 Qt 样式表。

模板放在 ``resources/qss/{light,dark}/*.qss``，占位符 ``{{token}}`` 由
:func:`token_map` 替换。新增界面样式时两套主题目录各加一个同名 .qss 文件即可，
文件名语义化：main_window / sidebar / cards / log_panel / controls。

选择器契约（页面与组件给控件设这些 objectName 就能吃到样式）：

- ``#LuminaRoot`` / ``#PageRoot``：页面根容器（渐变底）
- ``#PageTitle`` / ``#PageSubtitle`` / ``#SectionKicker`` / ``#Muted``
- ``#SideBar`` / ``#NavItem`` / ``#BrandName`` / ``#BrandMark``
- ``#Card`` / ``#HeroCard`` / ``#AddCard`` / ``#Badge`` / ``#StatusPill`` / ``#Progress``
- ``#LogPanel`` / ``#LogView`` / ``#LogLevel`` / ``#LogTime``
- ``#FormInput`` / ``#FormCombo`` / ``#FormSpin`` / ``#PrimaryButton`` /
  ``#SecondaryButton`` / ``#DangerButton``

规则只落在上述 objectName 上，**不写** ``QWidget`` / ``QPushButton`` 这类全局选择器，
避免覆盖 qfluentwidgets 自绘控件的外观与动画。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING, Final

from app.paths import resource_dir

from .design_tokens import (
    FONT_TOKENS,
    PALETTES,
    RADIUS_TOKENS,
    SPACING_TOKENS,
    Palette,
    get_palette,
)

if TYPE_CHECKING:
    from PySide6.QtWidgets import QApplication

THEMES: Final[tuple[str, ...]] = ("light", "dark")
DEFAULT_THEME: Final[str] = "dark"

_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"\{\{\s*([A-Za-z0-9_]+)\s*\}\}")
_current_theme: str = DEFAULT_THEME


def resources_dir() -> Path:
    """``resources/`` 目录（源码运行=仓库下，打包后=``_MEIPASS/resources``，都不依赖 CWD）。"""
    return resource_dir() / "resources"


def qss_dir(theme: str | bool | Palette = "") -> Path:
    """某一主题的 QSS 模板目录。"""
    name = get_palette(theme or _current_theme).name
    return resources_dir() / "qss" / name


def qss_files(theme: str | bool | Palette = "") -> tuple[Path, ...]:
    """某一主题下的全部 .qss 模板（按文件名排序，保证渲染结果稳定）。"""
    directory = qss_dir(theme)
    if not directory.is_dir():
        return ()
    return tuple(sorted(directory.glob("*.qss")))


def token_map(theme: str | bool | Palette = "") -> dict[str, str]:
    """颜色 + 间距 + 圆角 + 字体的完整 token 映射。"""
    palette: Palette = get_palette(theme or _current_theme)
    values: dict[str, str] = {}
    values.update(palette.tokens())
    values.update(SPACING_TOKENS)
    values.update(RADIUS_TOKENS)
    values.update(FONT_TOKENS)
    return values


def render(text: str, theme: str | bool | Palette = "") -> str:
    """把一段 QSS 模板里的 ``{{token}}`` 替换成当前主题的值。

    出现未知 token 时直接抛 ``ValueError``：宁可渲染失败，也不要静默留下占位符。
    """
    values = token_map(theme)
    unknown = sorted(set(_TOKEN_RE.findall(text)) - values.keys())
    if unknown:
        raise ValueError(f"QSS 模板里有未知 token：{unknown}")
    return _TOKEN_RE.sub(lambda match: values[match.group(1)], text)


def render_file(path: Path | str, theme: str | bool | Palette = "") -> str:
    """渲染单个 QSS 模板文件。"""
    return render(Path(path).read_text(encoding="utf-8"), theme)


def render_theme(theme: str | bool | Palette = "") -> str:
    """把某一主题的全部模板拼成一份完整 QSS 文本。"""
    palette = get_palette(theme or _current_theme)
    files = qss_files(palette)
    if not files:
        raise FileNotFoundError(f"主题 {palette.name!r} 下没有任何 .qss 模板：{qss_dir(palette)}")
    chunks = [f"/* 拾光 Lumina · {palette.name} 主题 · 由 app/theme/qss.py 生成，勿手改 */"]
    for path in files:
        chunks.append(f"/* ---------- {path.name} ---------- */")
        chunks.append(render_file(path, palette).rstrip())
    return "\n\n".join(chunks) + "\n"


def current_theme() -> str:
    """当前生效的主题名（``"light"`` / ``"dark"``）。"""
    return _current_theme


def is_dark() -> bool:
    """当前是否深色主题。"""
    return _current_theme == "dark"


def apply_theme(app: QApplication | None = None, dark: bool = False) -> str:
    """按 ``dark`` 渲染 QSS 并套到 ``app`` 上，返回渲染出的 QSS 文本。

    ``app`` 传 ``None`` 时只更新内部主题状态与返回值（便于无 GUI 自检/单测）。
    """
    global _current_theme
    theme = "dark" if dark else "light"
    qss_text = render_theme(theme)
    _current_theme = theme
    if app is not None:
        _apply_to_qt(app, get_palette(theme), qss_text)
    return qss_text


def toggle_theme(app: QApplication | None = None) -> str:
    """在浅/深之间切换并重新套用；``app`` 省略时取当前 QApplication（可能为 None）。"""
    return apply_theme(app if app is not None else _default_app(), dark=not is_dark())


def _apply_to_qt(app: QApplication, palette: Palette, qss_text: str) -> None:
    """把主题同步给 qfluentwidgets（主题 + 强调色）并设置应用级样式表。"""
    from qfluentwidgets import Theme, setTheme, setThemeColor

    setTheme(Theme.DARK if palette.is_dark else Theme.LIGHT, save=False)
    setThemeColor(palette.accent, save=False)
    app.setStyleSheet(qss_text)


def _default_app() -> QApplication | None:
    """懒取当前 QApplication；纯数据环境下（未装/未建 Qt）返回 None。"""
    try:
        from PySide6.QtWidgets import QApplication
    except ImportError:
        return None
    return QApplication.instance()


__all__ = [
    "DEFAULT_THEME",
    "PALETTES",
    "THEMES",
    "apply_theme",
    "current_theme",
    "is_dark",
    "qss_dir",
    "qss_files",
    "render",
    "render_file",
    "render_theme",
    "resources_dir",
    "toggle_theme",
    "token_map",
]
