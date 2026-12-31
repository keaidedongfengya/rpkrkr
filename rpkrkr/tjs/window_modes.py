"""Full-screen mode ranking from KRKRZ's WindowImpl."""

from math import gcd


def fullscreen_candidates(preferred, desktop, modes):
    width, height, bpp, mode, zoom_mode = preferred
    screen_w, screen_h, screen_bpp = desktop
    bpp = bpp or screen_bpp
    if mode == 0 and zoom_mode == 0:
        zoom_mode = 1

    def accepted(w, h, depth):
        if w > screen_w or h > screen_h or depth < 16:
            return False
        if mode in (3, 4):
            return (w, h) == (screen_w, screen_h)
        return ((mode == 2 or w * screen_h == h * screen_w) and
                (zoom_mode or w >= width and h >= height))

    candidates = []
    modes = sorted({entry for entry in modes if accepted(*entry)}, key=lambda m: (m[0] * m[1], m[2], m))
    for w, h, depth in modes or (desktop,):
        zoom = (1, 1)
        if zoom_mode:
            width_ratio = w / width if width else float("inf")
            height_ratio = h / height if height else float("inf")
            use_width = width_ratio < height_ratio if zoom_mode == 1 else width_ratio > height_ratio
            numerator, denominator = (w, width) if use_width else (h, height)
            ratio = numerator / denominator if denominator else float("inf")
            divisor = gcd(numerator, denominator) or 1
            if not 1 < ratio < 1.034:
                zoom = numerator // divisor, denominator // divisor
        beauty = int((w, h) != (screen_w, screen_h)) + 2 * int(zoom != (1, 1)) if mode == 0 else 0
        rank = (int(zoom[0] < zoom[1]), abs(bpp - depth) + 1000 * int(depth < bpp),
                beauty, abs(w * h - width * height))
        candidates.append((w, h, depth, *zoom, rank))
    return sorted(candidates, key=lambda item: item[-1])
