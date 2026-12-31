"""Anti-Grain Geometry subpixel clipping and nonzero scan conversion."""


# Liang–Barsky polygon clipping follows Anti-Grain Geometry 2.3.
# Copyright (C) 2002-2005 Maxim Shemanarev (http://www.antigrain.com)
# Permission to copy, use, modify, sell and distribute this software is granted
# provided this copyright notice appears in all copies. This software is
# provided "as is" without express or implied warranty, and with no claim as to
# its suitability for any purpose.
def _clip_edge(first, second, width, height):
    x, y = first
    dx, dy = second[0] - x, second[1] - y
    # A parallel edge follows the same boundary and corner rules as a sloped one.
    dx = dx or (-1e-30 if x > 0 else 1e-30)
    dy = dy or (-1e-30 if y > 0 else 1e-30)
    near_x, far_x = (0, width) if dx > 0 else (width, 0)
    near_y, far_y = (0, height) if dy > 0 else (height, 0)
    enter_x, enter_y = (near_x - x) / dx, (near_y - y) / dy
    near, enter = sorted((enter_x, enter_y))
    if near > 1:
        return
    if near > 0:
        yield near_x, near_y
    if enter > 1:
        return

    exit_x, exit_y = (far_x - x) / dx, (far_y - y) / dy
    leave = min(exit_x, exit_y)
    if enter <= 0 and leave <= 0:
        return
    if enter > leave:
        yield (near_x, far_y) if enter_x > enter_y else (far_x, near_y)
        return

    if enter > 0:
        if enter_x > enter_y:
            yield near_x, int(y + enter * dy)
        else:
            yield int(x + enter * dx), near_y
    if leave >= 1:
        yield second
    elif exit_x < exit_y:
        yield far_x, int(y + leave * dy)
    else:
        yield int(x + leave * dx), far_y


def _clip_polygon(vertices, width, height):
    def outcode(x, y):
        return (x > width) | ((y > height) << 1) | ((x < 0) << 2) | ((y < 0) << 3)

    codes = [outcode(*vertex) for vertex in vertices]
    if not any(codes):
        return vertices
    first, code = vertices[0], codes[0]
    clipped = [first] if code == 0 else []
    for second, next_code in zip(vertices[1:] + vertices[:1], codes[1:] + codes[:1]):
        if code != next_code:
            clipped.extend(_clip_edge(first, second, width, height))
        elif code == 0:
            clipped.append(second)
        first, code = second, next_code
    return clipped


def _subpixel(value):
    return int(value * 256)


def _grid_splits(a, b):
    if b > a:
        return range((a // 256 + 1) * 256, b, 256)
    return range(((a - 1) // 256) * 256, b, -256)


def _coverage_spans(polygon, *other_contours, even_odd=False):
    """Accumulate signed cover and area for edges in 8-bit subpixel cells."""
    cells = {}
    for contour in (polygon, *other_contours):
        for (x1, y1), (x2, y2) in zip(contour, contour[1:] + contour[:1]):
            if y1 == y2:
                continue
            x, y = x1, y1
            horizontal_splits = _grid_splits(y1, y2)
            for next_y in (*horizontal_splits, y2):
                next_x = x1 + (next_y - y1) * (x2 - x1) // (y2 - y1)
                row = cells.setdefault(min(y, next_y) // 256, {})
                cell_x, cell_y = x, y
                vertical_splits = _grid_splits(x, next_x)
                for edge_x in (*vertical_splits, next_x):
                    edge_y = next_y if edge_x == next_x else y + (edge_x - x) * (next_y - y) // (next_x - x)
                    column = min(cell_x, edge_x) // 256
                    cover = edge_y - cell_y
                    area = (cell_x + edge_x - column * 512) * cover
                    if cover:
                        previous_cover, previous_area = row.get(column, (0, 0))
                        row[column] = previous_cover + cover, previous_area + area
                    cell_x, cell_y = edge_x, edge_y
                x, y = next_x, next_y
    def opacity(value):
        value = abs(value)
        if even_odd:
            value &= 511
            value = min(value, 512 - value)
        return min(255, value)

    for y, row in cells.items():
        spans = []
        cover = 0
        end = None
        for x, (delta, area) in sorted(row.items()):
            if cover and end is not None and x > end:
                spans.append((end, x, opacity(cover)))
            cover += delta
            alpha = opacity(((cover << 9) - area) >> 9)
            if alpha:
                spans.append((x, x + 1, alpha))
            end = x + 1
        if spans:
            yield y, spans


def _scanlines(polygon, *other_contours):
    for y, spans in _coverage_spans(polygon, *other_contours):
        yield y, {x: alpha for first, end, alpha in spans for x in range(first, end)}
