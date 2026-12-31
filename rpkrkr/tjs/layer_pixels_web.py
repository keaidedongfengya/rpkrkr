"""Synchronous WebAssembly transport for Ren'Py's browser runtime."""

from functools import lru_cache
from json import dumps, loads
from pathlib import Path
from tempfile import TemporaryDirectory


# Copying to the separate WebAssembly heap is worthwhile on whole regions.
# Bound the temporary working set independently of the source image limit.
MIN_PIXELS = 8 * 1024
MAX_BYTES = 32 * 1024 * 1024
_ready = False
_optional_operations = frozenset(("layer_alpha_over_fixed", "mapped_lerp", "alpha_box_u8", "png_unfilter", "bmp_dither",
                                  "extrans_spans", "extrans_ripple", "color_key", "diff_rgba", "fast_shrink", "lightness_rgb", "stretch_copy_aa", "perspective_spans", "shrink_copy", "modulate_rgba", "btoa_rect", "ooze_color", "draw_bitmap_rgba", "weighted_resample"))


@lru_cache(maxsize=1)
def _emscripten_module():
    try:
        import emscripten
    except ImportError:
        return None
    return emscripten


def _emscripten():
    global _ready
    module = _emscripten_module()
    if module is not None and not _ready:
        try:
            _ready = bool(module.run_script_int("typeof globalThis.rpkrkrLayerPixels === 'function' ? 1 : 0"))
        except RuntimeError:
            return None
    return module if _ready else None


def supports_optional(name):
    emscripten = _emscripten()
    if emscripten is None or name not in _optional_operations:
        return False
    try:
        capability = f"globalThis.rpkrkrLayerPixels?.optionalOperations?.has('{name}') === true ? 1 : 0"
        return emscripten.run_script_int(capability) == 1
    except RuntimeError:
        return False


def run(name, target, source, args, *, columns=None, rows=None, lookup=None, write_back=True):
    """Publish target bytes only after a complete, successful Wasm reply."""
    files = (("target", target), ("source", source), ("columns", columns), ("rows", rows))
    if lookup is not None:
        files += (("lookup", lookup),)
    sizes = [len(data) if data is not None else 0 for _, data in files]
    if sum(sizes) > MAX_BYTES:
        return False, None
    emscripten = _emscripten()
    if emscripten is None:
        return False, None
    try:
        if name in _optional_operations and not supports_optional(name):
            return False, None
        with TemporaryDirectory(prefix="rpkrkr-pixels-") as directory:
            root = Path(directory)
            for filename, data in files:
                if data is not None:
                    with (root / filename).open("wb") as file:
                        file.write(data)
            request = dumps((name, directory, sizes, args), allow_nan=False, separators=(",", ":"))
            reply = emscripten.run_script_string(
                "typeof globalThis.rpkrkrLayerPixels === 'function' ? "
                "globalThis.rpkrkrLayerPixels(FS, ..." + request + ") : 'null'")
            result = loads(reply)
            if not isinstance(result, list) or len(result) != 2 or result[0] is not True:
                return False, None
            changed = result[1]
            if changed is not None and (not isinstance(changed, list) or len(changed) != 4
                                        or any(type(value) is not int for value in changed)):
                return False, None
            if name == "diff_rgba":
                width, height, mode = args[:3]
                if mode == 1:
                    if changed is not None:
                        x, y, w, h = changed
                        if not (0 <= x < x + w <= width and 0 <= y < y + h <= height):
                            return False, None
                elif (changed is None or not 0 <= changed[0] <= width * height
                      or any(changed[1:])):
                    return False, None
            data = None
            if target is not None and write_back:
                with (root / "target").open("rb") as file:
                    data = file.read(sizes[0] + 1)
                if len(data) != sizes[0]:
                    return False, None
    except (OSError, MemoryError, TypeError, ValueError, RuntimeError):
        return False, None
    if data is not None:
        target[:] = data
    return True, tuple(changed) if changed is not None else None
