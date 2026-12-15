"""Cairo + Pango card renderer."""

from __future__ import annotations

import math

import cairo
import gi

gi.require_version("Pango", "1.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Pango, PangoCairo

SURFACE = (820, 120)
CARD = (10, 6, 780, 100)
RADIUS = 24
SLOT_1, SLOT_2 = 18, 54


def hex_to_rgb(hex_str: str) -> tuple[float, float, float]:
    s = hex_str.lstrip("#")
    if len(s) == 6:
        try:
            return tuple(int(s[i : i + 2], 16) / 255.0 for i in (0, 2, 4))  # type: ignore[return-value]
        except ValueError:
            pass
    return (1.0, 1.0, 1.0)


def rounded_rect(cr, x: float, y: float, w: float, h: float, r: float) -> None:
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


def captions(view):
    label = f"{view.artist} — {view.title}" if view.title else "Listening..."
    if view.phase == "loading":
        return (("Searching lyrics...", "Medium", 17, 0.75, SLOT_1), (label, "Regular", 14, 0.45, SLOT_2))
    if view.phase != "synced" or not view.lines:
        return (("♪  No synced lyrics available", "Medium", 17, 0.85, SLOT_1), (label, "Regular", 14, 0.45, SLOT_2))
    if view.active < 0:
        return (("♪  Intro", "Medium", 17, 0.70, SLOT_1), (view.lines[0]["text"] or label, "Regular", 14, 0.45, SLOT_2))

    current = view.lines[view.active]["text"] or "♪  Instrumental"
    following = view.lines[view.active + 1]["text"] if view.active + 1 < len(view.lines) else ""
    previous = view.lines[view.previous]["text"] if 0 <= view.previous < len(view.lines) else ""
    size_1 = 17 if len(current) > 52 else 19
    size_2 = 13 if len(following) > 52 else 14
    tau = view.transition
    if tau < 1.0 and previous and previous != current:
        return (
            (previous, "Bold", size_1, 1.0 - tau, SLOT_1 - tau * 12),
            (current, "Bold", size_1, 0.45 + tau * 0.53, SLOT_2 - tau * (SLOT_2 - SLOT_1)),
            (following, "Medium", size_2, tau * 0.45, SLOT_2 + (1.0 - tau) * 10),
        )
    return ((current, "Bold", size_1, 0.98, SLOT_1), (following, "Medium", size_2, 0.45, SLOT_2))


def draw(cr, view) -> None:
    alpha = view.master_alpha
    if alpha <= 0.001:
        return
    x, y, w, h = CARD
    cr.set_operator(cairo.OPERATOR_SOURCE)
    cr.set_source_rgba(0.0, 0.0, 0.0, 0.0)
    cr.paint()
    cr.set_operator(cairo.OPERATOR_OVER)

    for spread, sh_alpha in ((4, 0.28), (12, 0.18)):
        cr.save()
        rounded_rect(cr, x, y + spread, w, h, RADIUS)
        cr.set_source_rgba(0.0, 0.0, 0.0, alpha * sh_alpha)
        cr.fill()
        cr.restore()

    cr.save()
    rounded_rect(cr, x, y, w, h, RADIUS)
    glass = cairo.LinearGradient(x, y, x, y + h)
    glass.add_color_stop_rgba(0.0, 0.09, 0.08, 0.09, alpha * 0.72)
    glass.add_color_stop_rgba(1.0, 0.04, 0.03, 0.04, alpha * 0.82)
    cr.set_source(glass)
    cr.fill()
    cr.restore()

    accent = view.accent
    cr.save()
    rounded_rect(cr, x, y, w, h, RADIUS)
    rim = cairo.LinearGradient(x, y, x, y + h)
    rim.add_color_stop_rgba(0.0, 1.0, 1.0, 1.0, alpha * 0.28)
    rim.add_color_stop_rgba(0.5, accent[0], accent[1], accent[2], alpha * 0.20)
    rim.add_color_stop_rgba(1.0, 1.0, 1.0, 1.0, alpha * 0.08)
    cr.set_source(rim)
    cr.set_line_width(1.2)
    cr.stroke()
    cr.restore()

    pill_x, pill_y, pill_w, pill_h = x + 22, y + 24, 4, h - 48
    rounded_rect(cr, pill_x, pill_y, pill_w, pill_h, 2)
    cr.set_source_rgba(accent[0], accent[1], accent[2], alpha * 0.95)
    cr.fill()
    for g in (2, 4):
        cr.save()
        rounded_rect(cr, pill_x - g, pill_y - g, pill_w + 2 * g, pill_h + 2 * g, 2 + g)
        cr.set_source_rgba(accent[0], accent[1], accent[2], alpha * 0.12)
        cr.fill()
        cr.restore()

    text_x = pill_x + pill_w + 18
    text_w = w - (text_x - x) - 24
    cr.save()
    rounded_rect(cr, text_x - 4, y + 8, text_w + 8, h - 16, 12)
    cr.clip()
    layout = PangoCairo.create_layout(cr)
    layout.set_width(int(text_w * Pango.SCALE))
    layout.set_alignment(Pango.Alignment.LEFT)
    layout.set_ellipsize(Pango.EllipsizeMode.END)
    layout.set_wrap(Pango.WrapMode.WORD_CHAR)
    for text, weight, size, opacity, offset in captions(view):
        if not text or opacity <= 0.01:
            continue
        layout.set_font_description(Pango.FontDescription(f"{view.font_family} {weight} {size}"))
        layout.set_text(text, -1)
        y_pos = y + offset
        cr.save()
        cr.set_source_rgba(0.0, 0.0, 0.0, alpha * opacity * 0.45)
        cr.move_to(text_x, y_pos + 1.2)
        PangoCairo.show_layout(cr, layout)
        cr.restore()
        cr.save()
        cr.set_source_rgba(1.0, 1.0, 1.0, alpha * opacity)
        cr.move_to(text_x, y_pos)
        PangoCairo.show_layout(cr, layout)
        cr.restore()
    cr.restore()
