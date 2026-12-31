# -*- coding: utf-8 -*-
"""Read launch settings from KAG configuration and TJS source without executing scripts.

Standard KAG configuration can express a title as
;System.title = "Example Game";
and set the window size with scWidth and scHeight.
"""

import os
import re
from dataclasses import dataclass
from typing import Optional

from .text import decode_text as _decode_text
from .xp3 import Xp3Error

__all__ = [
    "ConfigInfo",
    "decode_text",
    "parse_config_tjs",
    "parse_config_text",
    "find_config_in_archive",
    "read_launch_settings",
]

# Default KAG3 window dimensions.
DEFAULT_WIDTH = 640
DEFAULT_HEIGHT = 480

_LAUNCH_SETTING = re.compile(r"^\s*;?\s*(System\.title|scWidth|scHeight)\s*=\s*(.+)$")
_CONFIG_PART = re.compile(r"""//|/\*|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'""")
_COMMENT_PART = re.compile(r"/\*|\*/")


def _config_lines(source):
    depth = 0
    for line in (source or "").splitlines():
        parts = []
        i = 0
        while i < len(line):
            if depth:
                match = _COMMENT_PART.search(line, i)
                if match is None:
                    break
                depth += 1 if match[0] == "/*" else -1
            else:
                match = _CONFIG_PART.search(line, i)
                if match is None:
                    parts.append(line[i:])
                    break
                parts.append(line[i:match.start()])
                if match[0] == "//":
                    break
                if match[0] == "/*":
                    depth = 1
                    parts.append(" ")
                else:
                    parts.append(match[0])
            i = match.end()
        yield "".join(parts)


def _literal_launch_values(source):
    from ..tjs.lexer import TjsLexError, tokenize

    values = {}
    for line in _config_lines(source):
        match = _LAUNCH_SETTING.match(line)
        if not match:
            continue
        key, expression = match.groups()
        try:
            tokens = tokenize(expression)
        except TjsLexError:
            values.pop(key, None)
            continue
        if (tokens[0].kind == "T_CONSTVAL" and
                (len(tokens) == 2 or (len(tokens) == 3 and tokens[1].value == ";"))):
            values[key] = tokens[0].value
        else:
            values.pop(key, None)
    return values


def _is_dimension(value):
    return type(value) is int and 0 < value <= 0x7fffffff


def _is_title(value):
    return isinstance(value, str) and bool(value.strip()) and "\0" not in value


def _script_contents(scripts):
    for path, raw in scripts:
        try:
            raw = raw() if callable(raw) else raw
        except (OSError, EOFError, Xp3Error):
            continue
        yield path, raw


def read_launch_settings(source, fallback_title=None, fallback_size=None, *, override=None,
                         scripts=None, encoding="auto"):
    """Read literal settings and infer missing values from readable game scripts."""
    values = _literal_launch_values(source)
    for key, value in _literal_launch_values(override).items():
        if (_is_title if key == "System.title" else _is_dimension)(value):
            values[key] = value
    title = values.get("System.title")
    width, height = values.get("scWidth"), values.get("scHeight")
    size = (width, height) if _is_dimension(width) and _is_dimension(height) else None
    if scripts is not None and (not _is_title(title) or size is None):
        title_info, window = _scan_launch_scripts(scripts, not _is_title(title), size is None, encoding)
        if title_info is not None:
            title = title_info[0]
        if window is not None:
            size = (window.width, window.height)
    return title if _is_title(title) else fallback_title, size or fallback_size or (DEFAULT_WIDTH, DEFAULT_HEIGHT)


def _scan_launch_scripts(scripts, need_title, need_size, encoding):
    title = size = None
    if need_title:
        from .script_title import find_script_title

        if need_size:
            scripts = list(scripts)
        title = find_script_title(scripts, encoding=encoding)
    if need_size:
        from .window_size import find_script_window_size

        size = find_script_window_size(_script_contents(scripts), encoding=encoding)
    return title, size

# ;key = value;
_RE_CONFIG_LINE = re.compile(
    r"^\s*;\s*([A-Za-z_][A-Za-z0-9_.]*)\s*=\s*(.*?)\s*;\s*$"
)

_RE_STRING = re.compile(r'^"(.*)"$|^\'(.*)\'$', re.S)


# ============================================================================
# Text decoding.
# ============================================================================


def decode_text(data: bytes, encoding: str = "auto"):
    """Return the decoded text and the codec used in ConfigInfo."""
    text, codec, bom = _decode_text(data, encoding)
    return text, "utf-8-sig" if codec == "utf-8" and bom else codec


# ============================================================================
# Parsed settings.
# ============================================================================


@dataclass
class ConfigInfo:
    title: str = ""
    width: int = DEFAULT_WIDTH
    height: int = DEFAULT_HEIGHT
    encoding: str = ""
    source: str = ""
    #: Raw configuration values for additional lookups.
    values: dict = None
    resolution_source: str = ""

    def __post_init__(self):
        if self.values is None:
            self.values = {}

    @property
    def resolution(self):
        return (self.width, self.height)

    def is_fallback(self) -> bool:
        """Return whether the configured window dimensions were unavailable."""
        return not self.resolution_source


# ============================================================================
# Configuration parsing.
# ============================================================================


def _parse_scalar(raw: str):
    """Convert supported scalar literals to Python values and preserve other text."""
    raw = raw.strip()

    m = _RE_STRING.match(raw)
    if m:
        return m.group(1) if m.group(1) is not None else m.group(2)

    low = raw.lower()
    if low == "true":
        return True
    if low == "false":
        return False

    if re.fullmatch(r"[+-]?\d+", raw):
        try:
            return int(raw)
        except ValueError:
            pass

    if re.fullmatch(r"0[xX][0-9a-fA-F]+", raw):
        try:
            return int(raw, 16)
        except ValueError:
            pass

    if re.fullmatch(r"[+-]?\d+\.\d*", raw):
        try:
            return float(raw)
        except ValueError:
            pass

    return raw


def parse_config_text(text: str, source: str = "", encoding: str = "") -> ConfigInfo:
    """Parse KAG configuration declarations, with later entries overriding earlier ones."""
    values = {}

    for line in _config_lines(text):
        m = _RE_CONFIG_LINE.match(line)
        if not m:
            continue

        key = m.group(1)
        val = _parse_scalar(m.group(2))
        values[key] = val
    # Accept plain TJS assignments and apply the same literal rules as launch.
    for key in ("System.title", "scWidth", "scHeight"):
        values.pop(key, None)
    values.update(_literal_launch_values(text))

    info = ConfigInfo(source=source, encoding=encoding, values=values)

    title = values.get("System.title")
    if _is_title(title):
        info.title = title

    w = values.get("scWidth")
    h = values.get("scHeight")
    if _is_dimension(w):
        info.width = w
    if _is_dimension(h):
        info.height = h
    if _is_dimension(w) and _is_dimension(h):
        info.resolution_source = source or "Config.tjs"

    return info


def parse_config_tjs(data: bytes, source: str = "", *, encoding: str = "auto") -> ConfigInfo:
    text, detected = decode_text(data, encoding)
    return parse_config_text(text, source=source, encoding=detected)


def find_config_in_archive(archive, *, encoding: str = "auto") -> Optional[ConfigInfo]:
    """Combine standard launch settings with values found in readable scripts.
    UpdateConfig.tjs overrides matching values from Config.tjs.
    """
    from .window_size import SCRIPT_EXTENSIONS

    entries = archive.entries()
    candidates = []
    for entry in entries:
        low = entry.path.lower()
        if low.endswith("/config.tjs") or low == "config.tjs":
            candidates.append((0, entry))       # Base configuration.
        elif low.endswith("/updateconfig.tjs") or low == "updateconfig.tjs":
            candidates.append((1, entry))       # Override configuration.

    candidates.sort(key=lambda x: x[0])

    merged = ConfigInfo()
    found = False
    axes = set()

    for _prio, entry in candidates:
        try:
            data = archive.read_entry(entry)
        except Exception:
            continue

        try:
            info = parse_config_tjs(data, source=entry.path, encoding=encoding)
        except UnicodeError:
            continue
        found = True

        # Later entries take precedence.
        if info.title:
            merged.title = info.title
        if _is_dimension(info.values.get("scWidth")):
            merged.width = info.values["scWidth"]
            axes.add("scWidth")
            merged.resolution_source = info.source
        if _is_dimension(info.values.get("scHeight")):
            merged.height = info.values["scHeight"]
            axes.add("scHeight")
            merged.resolution_source = info.source

        merged.encoding = info.encoding
        merged.source = info.source
        merged.values.update(info.values)

    need_size = len(axes) != 2
    if merged.title and not need_size:
        return merged
    if need_size:
        merged.resolution_source = ""

    def scripts():
        for entry in entries:
            # NoCrypt archives can carry nonzero info flags on plaintext.
            # Let the static scanner check the bytes returned by the normal reader.
            if entry.path.lower().endswith(SCRIPT_EXTENSIONS):
                yield entry.path, lambda entry=entry: archive.read_entry(entry)

    title, size = _scan_launch_scripts(scripts(), not merged.title, need_size, encoding)
    if title is not None:
        merged.title, source = title
        merged.values["System.title"] = merged.title
        if not merged.source:
            merged.source = source
    if size is not None:
        merged.width, merged.height, merged.resolution_source = size
        if not merged.source:
            merged.source = size.source
    return merged if found or title is not None or size is not None else None


def project_window_scripts(renpy, asset_root, *, lazy=False):
    """Read project scripts, or yield effective storage names and lazy readers."""
    from .window_size import SCRIPT_EXTENSIONS
    from .xp3 import normalize_archive_name
    from .xp3_layout import STARTUP_SCRIPTS, archive_directory, load_archive_layout

    prefix = asset_root.strip("/") + "/"
    layout = load_archive_layout(renpy, asset_root)
    order = {}
    if layout is not None:
        packs = [name for name in layout.archives if name != layout.primary and name not in layout.patches]
        if layout.primary is not None:
            packs.append(layout.primary)
        packs.extend(layout.patches)
        order = {archive_directory(name): i for i, name in enumerate(packs)}

    visible = {}
    for file in renpy.list_files():
        if not file.startswith(prefix) or not file.lower().endswith(SCRIPT_EXTENSIONS):
            continue
        relative = normalize_archive_name(file[len(prefix):])
        directory, _, member = relative.partition("/")
        if directory in order and member:
            priority, key = order[directory], member
        else:
            priority, key = len(order), relative
        current = visible.get(key)
        if current is None or priority > current[0]:
            visible[key] = priority, file

    if layout is not None and layout.primary is not None:
        primary = prefix + archive_directory(layout.primary) + "/"
        for name in STARTUP_SCRIPTS:
            path = primary + name
            if renpy.loadable(path):
                visible[normalize_archive_name(name)] = len(order), path
                break

    open_file = getattr(renpy, "notl_file", None) or renpy.file

    def read(file):
        with open_file(file) as handle:
            return handle.read()

    if lazy:
        for key, (_, file) in visible.items():
            yield key, lambda file=file: read(file)
    else:
        yield from _script_contents((file, lambda file=file: read(file)) for _, file in visible.values())


# ============================================================================
# Project name sanitization.
# ============================================================================


_INVALID_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe_project_name(title: str, fallback: str = "krkr_game", max_len: int = 40) -> str:
    """Sanitize a title for use as a project directory name and provide a fallback."""
    name = _INVALID_NAME.sub("", title or "")
    name = name.strip(" .\t\r\n")
    if len(name) > max_len:
        name = name[:max_len].rstrip(" .")
    return name or fallback
