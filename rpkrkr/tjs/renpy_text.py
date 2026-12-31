"""Rasterize Ren'Py's shaped text to an alpha mask in virtual pixels."""

import math
import sys

from renpy import pygame
from renpy.display import pgrender
from renpy.text.text import DrawInfo, Layout

from .interp import TjsRuntimeError


class _GlyphLayout(Layout):
    def __init__(self, text):
        self.runs = []
        super().__init__(text, 4096, 4096, {}, size_only=True, drawable_res=False)

    def glyphs_paragraph(self, paragraph, direction):
        runs, rtl = super().glyphs_paragraph(paragraph, direction)
        self.runs.extend(runs)
        return runs, rtl


def rasterize_mask(text, angle, using_fallback, target_ascent=None):
    """Return (left, top, width, height, alpha) relative to drawText's origin."""
    text.update()
    layout = _GlyphLayout(text)
    bounds = (0, 0, *layout.size)
    for segment, glyphs in layout.runs:
        bounds = segment.bounds(glyphs, bounds, layout)

    left, top = map(math.floor, bounds[:2])
    right, bottom = map(math.ceil, bounds[2:])
    width, height = right - left, bottom - top
    if not width or not height:
        return 0, 0, 0, 0, b""
    if width * height > 16_777_216:
        raise TjsRuntimeError("Layer.drawText glyph mask is too large")

    surface = pgrender.surface((width, height), True)
    surface.fill((0, 0, 0, 0))
    info = DrawInfo()
    info.surface = surface
    info.outline = 0
    info.override_color = None
    info.displayable_blits = None
    for segment, glyphs in layout.runs:
        segment.draw(glyphs, info, -left, -top, layout)

    if target_ascent is not None:
        top += target_ascent - round(layout.baseline)
    elif using_fallback:
        # Keep a taller substitute font inside the game's requested text cell.
        top -= max(0, round(layout.baseline) - text.style.size)
    if angle:
        degrees = (angle % 3600) / 10
        surface = pygame.transform.rotate(surface, degrees)
        theta = math.radians(degrees)
        cx, cy = left + width / 2, top + height / 2
        left = round(cx * math.cos(theta) + cy * math.sin(theta) - surface.get_width() / 2)
        top = round(cy * math.cos(theta) - cx * math.sin(theta) - surface.get_height() / 2)

    ink = surface.get_bounding_rect()
    if not ink.width or not ink.height:
        return 0, 0, 0, 0, b""
    size = surface.get_bytesize()
    shift = surface.get_shifts()[3] // 8
    channel = shift if sys.byteorder == "little" else size - 1 - shift
    pitch = surface.get_pitch()
    first = ink.left * size + channel
    end = ink.right * size + channel
    with memoryview(surface) as data:
        alpha = b"".join(data[row + first:row + end:size].tobytes()
                         for row in range(ink.top * pitch, ink.bottom * pitch, pitch))
    return left + ink.x, top + ink.y, ink.width, ink.height, alpha
