"""Appearance settings: accent / background colour, font size and panel transparency.

The app's CSS is written once with the default palette (accent ``#1E90FF``,
background ``#0B0E14`` / ``rgba(11,14,20,a)``, panels ``rgba(16,20,28,a)``);
:func:`themed_css` rewrites those values, scales every ``font-size: Npx`` and
adjusts the panels' opacity, so changing a setting just reloads one provider.
"""

from __future__ import annotations

import re

DEFAULT_ACCENT = "#1E90FF"
DEFAULT_BG = (11, 14, 20)
DEFAULT_PANEL = (16, 20, 28)

ACCENTS = (
    ("#1E90FF", "Blue"),
    ("#4F7CAC", "Slate blue (TiviMate)"),
    ("#14A3A3", "Teal"),
    ("#2EB872", "Green"),
    ("#8E6CEF", "Purple"),
    ("#F08A24", "Orange"),
    ("#E5484D", "Red"),
)
BACKGROUNDS = (
    ("midnight", "Midnight blue", (11, 14, 20), (16, 20, 28)),
    ("slate", "Dark slate (TiviMate)", (30, 36, 43), (37, 44, 52)),
    ("charcoal", "Charcoal", (18, 18, 18), (26, 26, 26)),
    ("oled", "Pure black (OLED)", (0, 0, 0), (10, 10, 10)),
)
FONT_SCALES = ((0.85, "Small"), (1.0, "Normal"), (1.15, "Large"), (1.3, "Extra large"))
TRANSPARENCY = (("less", "Less see-through"), ("normal", "Normal"), ("more", "More see-through"))
BANNER_TIMEOUTS = ((3, "3 seconds"), (5, "5 seconds"), (8, "8 seconds"), (12, "12 seconds"))

_RGBA_BG = re.compile(r"rgba\(\s*11\s*,\s*14\s*,\s*20\s*,\s*([0-9.]+)\s*\)")
_RGBA_PANEL = re.compile(r"rgba\(\s*16\s*,\s*20\s*,\s*28\s*,\s*([0-9.]+)\s*\)")
_FONT = re.compile(r"font-size:\s*(\d+(?:\.\d+)?)px")


def _hex(rgb) -> str:
    return "#%02X%02X%02X" % tuple(rgb)


def _alpha(a: float, mode: str) -> float:
    if mode == "less":
        a = a + (1 - a) * 0.7
    elif mode == "more":
        a = a * 0.78
    return round(min(1.0, max(0.3, a)), 3)


def background(key: str):
    for k, _name, bg, panel in BACKGROUNDS:
        if k == key:
            return bg, panel
    return DEFAULT_BG, DEFAULT_PANEL


def themed_css(css: str, accent: str = DEFAULT_ACCENT, bg_key: str = "midnight",
               font_scale: float = 1.0, transparency: str = "normal") -> str:
    bg, panel = background(bg_key)
    accent = accent if re.fullmatch(r"#[0-9A-Fa-f]{6}", accent or "") else DEFAULT_ACCENT
    out = css.replace(DEFAULT_ACCENT, accent).replace("#0B0E14", _hex(bg))
    out = _RGBA_BG.sub(lambda m: "rgba(%d, %d, %d, %s)" % (*bg, _alpha(float(m.group(1)), transparency)), out)
    out = _RGBA_PANEL.sub(lambda m: "rgba(%d, %d, %d, %s)" % (*panel, _alpha(float(m.group(1)), transparency)),
                          out)
    if font_scale != 1.0:
        out = _FONT.sub(lambda m: f"font-size: {round(float(m.group(1)) * font_scale)}px", out)
    # Tint libadwaita's own widgets (dialogs, switches, suggested buttons) too.
    out += (f"\n@define-color accent_bg_color {accent};\n@define-color accent_color {accent};\n"
            f":root {{ --accent-bg-color: {accent}; --accent-color: {accent}; }}\n")
    return out
