"""主题自检：两套 token 完整、QSS 渲染非空且含关键色值。

刻意不创建 QApplication：这一层是纯数据 + 纯文本生成，跑得快也稳。
GUI 侧（apply_theme 真正套到窗口）由 ``uv run python -c`` 的 offscreen 冒烟覆盖。
"""

from __future__ import annotations

import pytest

from app.theme import (
    BRAND_ACCENT,
    BRAND_ACCENT_2,
    DARK,
    LIGHT,
    PALETTES,
    apply_theme,
    current_theme,
    is_dark,
    qss_files,
    render,
    render_theme,
    toggle_theme,
    token_map,
)

#: 每个主题目录都必须有的界面样式文件
REQUIRED_QSS_FILES = {
    "main_window.qss",
    "sidebar.qss",
    "cards.qss",
    "log_panel.qss",
    "controls.qss",
}

#: 调色板必须提供的颜色 token（页面/组件已按这批名字写 QSS）
REQUIRED_COLOR_TOKENS = {
    "bg_a",
    "bg_b",
    "surface",
    "surface_hover",
    "surface_solid",
    "sidebar",
    "border",
    "border_strong",
    "text",
    "text_muted",
    "accent",
    "accent_2",
    "on_accent",
    "ok",
    "warn",
    "error",
    "ring_track",
    "log_bg",
    "input_bg",
    "selection",
    "scrollbar",
}

THEMES = ("light", "dark")


def test_both_palettes_registered() -> None:
    assert set(PALETTES) == set(THEMES)
    assert PALETTES["light"] is LIGHT
    assert PALETTES["dark"] is DARK


@pytest.mark.parametrize("palette", [LIGHT, DARK], ids=list(THEMES))
def test_palette_tokens_complete(palette) -> None:
    tokens = palette.tokens()
    assert tokens, "调色板不能为空"
    assert REQUIRED_COLOR_TOKENS <= set(tokens)
    empty = [name for name, value in tokens.items() if not (isinstance(value, str) and value.strip())]
    assert not empty, f"{palette.name} 主题有空的颜色 token：{empty}"
    assert "{{" not in "".join(tokens.values())


def test_light_and_dark_have_same_fields() -> None:
    assert set(LIGHT.tokens()) == set(DARK.tokens())


def test_brand_colors_match_prototype() -> None:
    # 星光蓝 / 鸢尾紫（原型深色主题色值）
    assert BRAND_ACCENT == "#8ab4ff"
    assert BRAND_ACCENT_2 == "#c9a6ff"
    assert DARK.accent == "#8ab4ff"
    assert DARK.accent_2 == "#c9a6ff"
    # 浅色主题用同色系加深版本保证对比度（与原型 app.css 一致）
    assert LIGHT.accent == "#3f6fd8"
    assert LIGHT.accent_2 == "#8a5cd6"
    assert (DARK.ok, DARK.warn, DARK.error) == ("#5fd39a", "#ffc76b", "#ff7b72")
    assert (LIGHT.bg_a, LIGHT.bg_b) == ("#eef3fa", "#dfe8f6")
    assert (DARK.bg_a, DARK.bg_b) == ("#070b14", "#0d1626")


def test_layout_tokens_follow_4px_grid() -> None:
    values = token_map("dark")
    assert values["radius_card"] == "14"
    assert values["radius_badge"] == "999"
    assert values["radius_control_sm"] == "7"
    assert values["radius_control_lg"] == "10"
    for name in ("gap_xs", "gap_sm", "gap_md", "gap_lg", "gap_xl", "gap_xxl"):
        assert values[name].isdigit(), f"{name} 应为无单位数值（模板自己写 px）"
        assert int(values[name]) % 4 == 0
    assert "Segoe UI" in values["font_family"]
    assert "Consolas" in values["font_mono"]


@pytest.mark.parametrize("theme", THEMES)
def test_each_theme_has_all_qss_files(theme: str) -> None:
    names = {path.name for path in qss_files(theme)}
    assert REQUIRED_QSS_FILES <= names, f"{theme} 主题缺少：{sorted(REQUIRED_QSS_FILES - names)}"


@pytest.mark.parametrize("theme", THEMES)
def test_render_theme_is_non_empty_and_fully_substituted(theme: str) -> None:
    text = render_theme(theme)
    assert len(text) > 1000, "渲染结果太短，像是模板没读到"
    assert "{{" not in text and "}}" not in text, "仍有未替换的占位符"
    assert "QToolTip" in text
    assert "QPlainTextEdit#LogView" in text
    assert "pxpx" not in text, "模板把 px 写重了（token 已无单位）"
    assert "border-radius: 14px" in text


def test_rendered_qss_contains_key_colors() -> None:
    dark = render_theme("dark")
    assert "#8ab4ff" in dark  # 星光蓝
    assert "#c9a6ff" in dark  # 鸢尾紫
    assert "#5fd39a" in dark  # 成功
    assert "14px" in dark  # 卡片圆角
    light = render_theme("light")
    assert "#3f6fd8" in light
    assert "#eef3fa" in light
    assert "999px" in light  # 徽章圆角


def test_render_picks_theme_specific_values() -> None:
    dark_tokens, light_tokens = token_map("dark"), token_map("light")
    assert dark_tokens["bg_a"] != light_tokens["bg_a"]
    rendered = render("QFrame#Card { background-color: {{surface}}; }", "dark")
    assert dark_tokens["surface"] in rendered


def test_render_rejects_unknown_token() -> None:
    with pytest.raises(ValueError, match="未知 token"):
        render("QWidget#X { color: {{not_a_token}}; }", "dark")


def test_apply_and_toggle_theme_state() -> None:
    original = current_theme()
    try:
        dark_qss = apply_theme(None, dark=True)
        assert is_dark() and current_theme() == "dark"
        assert "#8ab4ff" in dark_qss

        light_qss = apply_theme(None, dark=False)
        assert not is_dark() and current_theme() == "light"
        assert "#3f6fd8" in light_qss

        toggle_theme(None)  # light -> dark
        assert is_dark()
    finally:
        apply_theme(None, dark=(original == "dark"))
    assert current_theme() == original
