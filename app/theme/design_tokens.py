"""设计 token：拾光 Lumina 的颜色 / 间距 / 圆角唯一来源（纯数据、无副作用）。

取值来自已验收原型 `_原型/ui-fluent/src/app.css`：

- 主色：星光蓝 ``#8ab4ff`` → 鸢尾紫 ``#c9a6ff``（深色主题下的品牌色）
- 浅色主题为对比度改用同色系加深版本 ``#3f6fd8`` / ``#8a5cd6``（与原型一致）
- 成功 ``#5fd39a`` · 警告 ``#ffc76b`` · 错误 ``#ff7b72``
- 圆角：卡片 14 / 控件 7~10 / 徽章 999
- 间距：4px 栅格，8 / 12 / 16 / 24 / 32

QSS 生成器（:mod:`app.theme.qss`）读 :meth:`Palette.tokens` 与 ``*_TOKENS`` 渲染模板，
模板占位符写法 ``{{token}}``。**改配色只改本文件**，不要手改 ``resources/qss/**/*.qss``。
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from typing import Final

# 品牌色（渐变两端），与主题无关；用于 setThemeColor 与渐变强调控件。
BRAND_ACCENT: Final[str] = "#8ab4ff"
BRAND_ACCENT_2: Final[str] = "#c9a6ff"


@dataclass(frozen=True, slots=True)
class Palette:
    """一套主题的全部颜色；字段值可直接写进 QSS。

    ``name`` / ``is_dark`` 是元数据，不参与 QSS 变量替换。
    """

    name: str = field(metadata={"qss": False})
    is_dark: bool = field(metadata={"qss": False})

    # 窗口底色与氛围光（氛围光给自绘控件用，QSS 无法叠多层渐变）
    bg_a: str
    bg_b: str
    glow_accent: str
    glow_iris: str

    # 表面层次
    surface: str
    surface_hover: str
    surface_pressed: str
    surface_solid: str

    # 侧边栏
    sidebar: str
    sidebar_hover: str
    sidebar_active: str

    # 描边与文本
    border: str
    border_strong: str
    text: str
    text_muted: str
    text_disabled: str
    placeholder: str

    # 强调色（渐变两端 + 交互态 + 半透明底）
    accent: str
    accent_2: str
    accent_hover: str
    accent_pressed: str
    accent_soft: str
    accent_soft_strong: str
    accent_glow: str
    on_accent: str

    # 语义色
    ok: str
    ok_soft: str
    ok_border: str
    warn: str
    warn_soft: str
    warn_border: str
    error: str
    error_soft: str
    error_border: str

    # 组件专用
    ring_track: str
    log_bg: str
    input_bg: str
    input_bg_hover: str
    selection: str
    scrollbar: str
    scrollbar_hover: str
    shadow: str

    def tokens(self) -> dict[str, str]:
        """返回可渲染进 QSS 的 token 映射（跳过元数据字段）。"""
        return {
            f.name: getattr(self, f.name)
            for f in fields(self)
            if f.metadata.get("qss", True)
        }


#: 深色主题（默认，原型主场景）
DARK: Final[Palette] = Palette(
    name="dark",
    is_dark=True,
    bg_a="#070b14",
    bg_b="#0d1626",
    glow_accent="rgba(138, 180, 255, 90)",
    glow_iris="rgba(201, 166, 255, 82)",
    surface="rgba(255, 255, 255, 12)",
    surface_hover="rgba(255, 255, 255, 19)",
    surface_pressed="rgba(255, 255, 255, 28)",
    surface_solid="rgba(13, 20, 34, 235)",
    sidebar="rgba(8, 13, 24, 168)",
    sidebar_hover="rgba(255, 255, 255, 16)",
    sidebar_active="rgba(255, 255, 255, 12)",
    border="rgba(255, 255, 255, 22)",
    border_strong="rgba(255, 255, 255, 40)",
    text="#eaf0fb",
    text_muted="#8f9db6",
    text_disabled="rgba(143, 157, 182, 120)",
    placeholder="#6f7d94",
    accent="#8ab4ff",
    accent_2="#c9a6ff",
    accent_hover="#a6c6ff",
    accent_pressed="#79a4ef",
    accent_soft="rgba(138, 180, 255, 26)",
    accent_soft_strong="rgba(138, 180, 255, 56)",
    accent_glow="rgba(138, 180, 255, 90)",
    on_accent="#ffffff",
    ok="#5fd39a",
    ok_soft="rgba(95, 211, 154, 31)",
    ok_border="rgba(95, 211, 154, 82)",
    warn="#ffc76b",
    warn_soft="rgba(255, 199, 107, 31)",
    warn_border="rgba(255, 199, 107, 82)",
    error="#ff7b72",
    error_soft="rgba(255, 123, 114, 31)",
    error_border="rgba(255, 123, 114, 82)",
    ring_track="rgba(255, 255, 255, 20)",
    log_bg="rgba(6, 10, 18, 178)",
    input_bg="rgba(255, 255, 255, 10)",
    input_bg_hover="rgba(255, 255, 255, 16)",
    selection="rgba(138, 180, 255, 90)",
    scrollbar="rgba(140, 160, 190, 71)",
    scrollbar_hover="rgba(140, 160, 190, 110)",
    shadow="rgba(0, 0, 0, 107)",
)

#: 浅色主题
LIGHT: Final[Palette] = Palette(
    name="light",
    is_dark=False,
    bg_a="#eef3fa",
    bg_b="#dfe8f6",
    glow_accent="rgba(120, 164, 255, 97)",
    glow_iris="rgba(186, 150, 255, 82)",
    surface="rgba(255, 255, 255, 219)",
    surface_hover="rgba(255, 255, 255, 250)",
    surface_pressed="rgba(15, 23, 42, 18)",
    surface_solid="#ffffff",
    sidebar="rgba(255, 255, 255, 179)",
    sidebar_hover="rgba(255, 255, 255, 235)",
    sidebar_active="rgba(255, 255, 255, 250)",
    border="rgba(15, 23, 42, 23)",
    border_strong="rgba(15, 23, 42, 38)",
    text="#101a2c",
    text_muted="#5d6d85",
    text_disabled="rgba(93, 109, 133, 130)",
    placeholder="#8593aa",
    accent="#3f6fd8",
    accent_2="#8a5cd6",
    accent_hover="#5a86e6",
    accent_pressed="#345fc4",
    accent_soft="rgba(63, 111, 216, 26)",
    accent_soft_strong="rgba(63, 111, 216, 48)",
    accent_glow="rgba(63, 111, 216, 70)",
    on_accent="#ffffff",
    ok="#1f8a5b",
    ok_soft="rgba(31, 138, 91, 26)",
    ok_border="rgba(31, 138, 91, 70)",
    warn="#a86400",
    warn_soft="rgba(168, 100, 0, 26)",
    warn_border="rgba(168, 100, 0, 70)",
    error="#c4382f",
    error_soft="rgba(196, 56, 47, 26)",
    error_border="rgba(196, 56, 47, 70)",
    ring_track="rgba(15, 23, 42, 23)",
    log_bg="rgba(255, 255, 255, 235)",
    input_bg="rgba(255, 255, 255, 235)",
    input_bg_hover="#ffffff",
    selection="rgba(63, 111, 216, 70)",
    scrollbar="rgba(100, 120, 150, 80)",
    scrollbar_hover="rgba(100, 120, 150, 120)",
    shadow="rgba(23, 42, 74, 31)",
)

#: 主题名 -> 调色板
PALETTES: Final[dict[str, Palette]] = {"light": LIGHT, "dark": DARK}

#: 间距（4px 栅格）
GAP_XS: Final[int] = 4
GAP_SM: Final[int] = 8
GAP_MD: Final[int] = 12
GAP_LG: Final[int] = 16
GAP_XL: Final[int] = 24
GAP_XXL: Final[int] = 32

#: 圆角（原型：卡片 14 / 控件 7~10 / 徽章 999）
RADIUS_CARD: Final[int] = 14
RADIUS_CONTROL: Final[int] = 8
RADIUS_CONTROL_SM: Final[int] = 7
RADIUS_CONTROL_LG: Final[int] = 10
RADIUS_BADGE: Final[int] = 999

#: 字体（不随包分发字体，全部走系统字体）
FONT_FAMILY: Final[str] = (
    '"Segoe UI Variable Text", "Segoe UI", "Microsoft YaHei UI", "PingFang SC", sans-serif'
)
FONT_MONO: Final[str] = '"Cascadia Code", "JetBrains Mono", Consolas, monospace'

FONT_SIZE_XS: Final[int] = 11
FONT_SIZE_SM: Final[int] = 12
FONT_SIZE_BASE: Final[int] = 13
FONT_SIZE_MD: Final[int] = 14
FONT_SIZE_LG: Final[int] = 16
FONT_SIZE_XL: Final[int] = 20
FONT_SIZE_XXL: Final[int] = 25

#: 间距 / 圆角 / 字体 -> QSS 变量（不含颜色，颜色由 Palette.tokens() 提供）
#: 数值不带单位，QSS 模板自己写 px（例如 padding: {{gap_lg}}px）
SPACING_TOKENS: Final[dict[str, str]] = {
    "gap_xs": str(GAP_XS),
    "gap_sm": str(GAP_SM),
    "gap_md": str(GAP_MD),
    "gap_lg": str(GAP_LG),
    "gap_xl": str(GAP_XL),
    "gap_xxl": str(GAP_XXL),
}

RADIUS_TOKENS: Final[dict[str, str]] = {
    "radius_card": str(RADIUS_CARD),
    "radius_control": str(RADIUS_CONTROL),
    "radius_control_sm": str(RADIUS_CONTROL_SM),
    "radius_control_lg": str(RADIUS_CONTROL_LG),
    "radius_badge": str(RADIUS_BADGE),
}

FONT_TOKENS: Final[dict[str, str]] = {
    "font_family": FONT_FAMILY,
    "font_mono": FONT_MONO,
    "font_size_xs": str(FONT_SIZE_XS),
    "font_size_sm": str(FONT_SIZE_SM),
    "font_size_base": str(FONT_SIZE_BASE),
    "font_size_md": str(FONT_SIZE_MD),
    "font_size_lg": str(FONT_SIZE_LG),
    "font_size_xl": str(FONT_SIZE_XL),
    "font_size_xxl": str(FONT_SIZE_XXL),
}


def get_palette(theme: str | bool | Palette) -> Palette:
    """按主题名 / 布尔值（True = 深色）/ Palette 取调色板。"""
    if isinstance(theme, Palette):
        return theme
    if isinstance(theme, bool):
        return DARK if theme else LIGHT
    palette = PALETTES.get(theme.lower())
    if palette is None:
        raise ValueError(f"未知主题 {theme!r}，可选 {sorted(PALETTES)}")
    return palette
