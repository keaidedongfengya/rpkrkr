"""Bounded preparation of immutable rows for nearest-neighbor RGBA stretches."""

from dataclasses import dataclass
from itertools import groupby
from operator import itemgetter
from struct import Struct

from .layer_pixels import _ALPHA_SCALE


_MAX_SIDE = 2048
_MAX_PIXELS = 1024 * 1024
_RGBA_BYTES = 4
_EMPTY, _MIXED, _VISIBLE, _NEAR_OPAQUE, _OPAQUE = range(5)
_SAME_AS_PREVIOUS = 8


def source_reservation(width, height):
    """Return a conservative byte charge for the snapshot and preparation."""
    if not (0 < width <= _MAX_SIDE and 0 < height <= _MAX_SIDE and width * height <= _MAX_PIXELS):
        return 0
    stride = width * _RGBA_BYTES
    # The mutable and immutable row flags coexist while publishing the result.
    return height * stride + 2 * height + 2 * stride + width + 1024


def prepare_source(width, height, rgba, *, cancel=None):
    """Classify immutable source rows off the render thread."""
    if type(rgba) is not bytes:
        return None
    steps = prepare_source_steps(width, height, rgba, cancel=cancel)
    try:
        while True:
            next(steps)
    except StopIteration as result:
        return result.value


def prepare_source_steps(width, height, rgba, *, cancel=None):
    """Classify bounded rows and yield between them for cooperative hosts."""
    if (not source_reservation(width, height) or type(rgba) not in (bytes, bytearray)
            or len(rgba) != width * height * 4):
        return

    stride = width * _RGBA_BYTES
    kinds = bytearray(height)
    previous = None
    for y, start in enumerate(range(0, len(rgba), stride)):
        if cancel is not None and cancel():
            return
        row = rgba[start:start + stride]
        if row == previous:
            kinds[y] = kinds[y - 1] | _SAME_AS_PREVIOUS
            yield
            continue
        previous = row
        alpha = row[3::_RGBA_BYTES]
        empty = alpha.count(0)
        if empty == width:
            kinds[y] = _EMPTY
        elif empty:
            kinds[y] = _MIXED
        else:
            opaque = alpha.count(255)
            if opaque == width:
                kinds[y] = _OPAQUE
            elif opaque + alpha.count(254) == width:
                kinds[y] = _NEAR_OPAQUE
            else:
                kinds[y] = _VISIBLE
        yield
    if cancel is not None and cancel():
        return
    return PreparedSource(width, height, rgba, bytes(kinds))


@dataclass(frozen=True, slots=True)
class PreparedSource:
    width: int
    height: int
    rgba: bytes
    kinds: bytes

    def copy_rows(self, layer, source_rect, dest_rect, bounds, opacity):
        """Apply an eligible clipped stretch with the layer's existing alpha operations."""
        sx, sy, sw, sh = source_rect
        dx, dy, dw, dh = dest_rect
        x, y, right, bottom = bounds
        columns = right - x
        if not 0 < columns <= _MAX_SIDE or dw > 2 * sw:
            return False

        first = sx + (x - dx) * sw // dw
        last = sx + (right - 1 - dx) * sw // dw
        if not 0 <= first <= last < self.width:
            return False

        length = columns * _RGBA_BYTES
        stride = self.width * _RGBA_BYTES
        offset = first * _RGBA_BYTES
        scale = _ALPHA_SCALE[opacity]
        uniform_alpha = bytes((opacity,)) * columns
        if opacity == 0:
            clear_pixels, clear_alpha = bytes(length), bytes(columns)
        layer.independ("data")
        last_y = -1
        plan = None
        for output_y in range(y, bottom):
            source_y = sy + (output_y - dy) * sh // dh
            if not 0 <= source_y < self.height:
                continue
            flags = self.kinds[source_y]
            kind = flags & ~_SAME_AS_PREVIOUS
            if kind == _EMPTY:
                continue
            target = (output_y * layer.width + x) * _RGBA_BYTES
            if opacity == 0 and kind >= _VISIBLE:
                # Every sampled source pixel participates in source-over at zero coverage.
                end = target + length
                transparent = layer.data[target + 3:end:4].count(0)
                if transparent == columns:
                    layer.data[target:end] = clear_pixels
                elif transparent:
                    layer._copy_over_row(clear_pixels, target, clear_alpha)
                continue
            if source_y != last_y:
                if last_y < 0 or source_y != last_y + 1 or not flags & _SAME_AS_PREVIOUS:
                    if plan is None:
                        plan = _gather_plan(sx, sw, dx, dw, x, right, first, last)
                    unpack, reorder = plan
                    fields = unpack(self.rgba, source_y * stride + offset)
                    scanline = b"".join(reorder(fields) if reorder else fields)
                    if kind >= _VISIBLE and (kind != _OPAQUE or opacity != 255):
                        if kind == _OPAQUE or (kind == _NEAR_OPAQUE and scale[254] == opacity):
                            alpha = uniform_alpha
                        else:
                            alpha = scanline[3::_RGBA_BYTES].translate(scale)
                        if opacity < 255:
                            scanline = bytearray(scanline)
                            scanline[3::_RGBA_BYTES] = alpha
                last_y = source_y
            if kind == _OPAQUE and opacity == 255:
                layer.data[target:target + length] = scanline
            elif kind >= _VISIBLE:
                layer._copy_over_row(scanline, target, alpha)
            else:
                layer._copy_alpha_row(scanline, target, opacity)

        layer._png = None
        return True


def _gather_plan(sx, sw, dx, dw, start, stop, first, last):
    """Gather contiguous source spans in C and reuse fields for repeated pixels."""
    uses = [0] * (last - first + 1)
    for column in range(start, stop):
        sampled = sx + (column - dx) * sw // dw
        uses[sampled - first] += 1

    fields = []
    order = []
    field = 0
    for count, pixels in groupby(uses):
        span = sum(1 for _ in pixels)
        if count == 0:
            fields.append(f"{span * _RGBA_BYTES}x")
        elif count == 1:
            fields.append(f"{span * _RGBA_BYTES}s")
            order.append(field)
            field += 1
        else:
            fields.append(f"{_RGBA_BYTES}s" * span)
            for index in range(field, field + span):
                order.extend((index,) * count)
            field += span
    unpack = Struct("".join(fields)).unpack_from
    return unpack, itemgetter(*order) if len(order) != field else None
