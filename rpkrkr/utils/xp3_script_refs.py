"""Import-time resource reference edits across independently unpacked XP3s."""

import codecs
import hashlib
import json
import os
import posixpath
import re
import unicodedata
from collections import defaultdict
from pathlib import Path

from .script_fix import SCRIPT_EXTS, TLG_EXTS, VIDEO_UNSUPPORTED_EXTS
from .text import decode_text
from .xp3 import normalize_archive_name
from .xp3_layout import archive_directory


STATE_FILENAME = ".rpkrkr-xp3-script-refs.json"
_VIDEO_SOURCE_EXTS = VIDEO_UNSUPPORTED_EXTS - {"webm"}
_OLD_EXTS = TLG_EXTS | _VIDEO_SOURCE_EXTS
_IMAGE_EXTS = TLG_EXTS | {"png"}
_RESOURCE_EXTS = _IMAGE_EXTS | VIDEO_UNSUPPORTED_EXTS
_IMPORT_EXTS = _RESOURCE_EXTS | SCRIPT_EXTS
_ARCHIVE_REF = re.compile(r"([^>#]+\.(?:xp3|exe))[>#](.+)", re.IGNORECASE)
_MEDIA_SUFFIX = re.compile(rb"\.(?:" + b"|".join(ext.encode("ascii") for ext in sorted(_OLD_EXTS))
                           + rb")\b", re.IGNORECASE)

_TJS_STRING = r"""(?:"(?:\\[\s\S]|[^"\\])*"|'(?:\\[\s\S]|[^'\\])*')"""
_KAG_STRING = r"""(?:"(?:`[^\r\n]|[^"`\r\n])*"|'(?:`[^\r\n]|[^'`\r\n])*')"""
_TJS_TOKENS = re.compile(r"/\*|//[^\r\n]*|(?P<value>" + _TJS_STRING + r")|\w+|\S")
_TJS_COMMENT_MARK = re.compile(r"/\*|\*/")
_TJS_REGEX = re.compile(r"/(?:\\[^\r\n]|\[(?:\\[^\r\n]|[^\\\]\r\n])*\]|[^/\\\[\r\n])+/[a-z]*")
_TJS_REGEX_AFTER = frozenset("=+-*/%&|^<>?~!([{,;:") | {
    "", "return", "case", "throw", "if", "else", "while", "do", "for", "switch",
    "in", "incontextof", "new", "delete", "typeof", "instanceof", "isvalid", "void",
}
_WHITESPACE = re.compile(r"\s*")
_KAG_SECTIONS = re.compile(
    r"(?m)^[ \t]*[;*][^\r\n]*"
    r"|^[ \t]*(?:\[iscript\]\\?|@iscript)[ \t]*\r?\n"
    r"(?P<script>[\s\S]*?)(?=^[ \t]*(?:\[endscript\]\\?|@endscript)[ \t]*(?:\r?$)|\Z)"
    r"|(?P<command>^[ \t]*@(?!@)[^\r\n]*|\[(?=[^\[\]\r\n])"
    r"(?:" + _KAG_STRING + r"""|[^"'\]\r\n])*\])|\[\["""
)
_KAG_ARGUMENTS = re.compile(
    r"(?P<attr>[^\s\[\]@=\"']+)[ \t]*=[ \t]*(?P<prefix>[&%])?"
    r"(?P<arg>" + _KAG_STRING + r"""|(?:`[^\r\n]|[^\s\[\]"'`])+)|(?P<pos>""" + _KAG_STRING + ")"
)


def linked_directory(path):
    return path.is_symlink() or getattr(path, "is_junction", lambda: False)()


def _storage_key(name):
    name = name.replace("\\", "/")
    if not name or name.startswith("/") or any(c in name for c in "\0:<>?*|"):
        return None
    name = posixpath.normpath(normalize_archive_name(name))
    return None if name in (".", "..") or name.startswith("../") else name


def _files(root, excluded=()):
    if not root.is_dir() or linked_directory(root):
        return
    for directory, dirs, names in os.walk(root):
        base = Path(directory)
        dirs[:] = sorted(name for name in dirs if not name.startswith(".")
                         and (base != root or name not in excluded)
                         and not linked_directory(base / name))
        for name in sorted(names):
            if name.startswith(".") or name.rpartition(".")[2].lower() not in _IMPORT_EXTS:
                continue
            path = base / name
            if not path.is_symlink():
                yield path.relative_to(root).as_posix(), path


class _Catalog:
    """Track image conversion by path and imported video formats by archive."""

    def __init__(self, layout):
        self.layout = layout
        self.media = {}
        self.by_basename = defaultdict(set)
        self.video_formats = set()
        self.archive_video_formats = defaultdict(set)

    def add(self, pack, member, target=None):
        member = _index_key(member)
        self.media[pack, member] = target
        self.by_basename[posixpath.basename(member)].add((pack, member))

    def add_video(self, pack, extension):
        self.video_formats.add(extension)
        self.archive_video_formats[pack].add(extension)

    def video_replacement(self, literal, extension):
        normalized = literal.replace("\\", "/")
        qualified = _ARCHIVE_REF.fullmatch(re.sub(r"^(?:\./)+", "", normalized))
        if qualified:
            pack, member = qualified.groups()
            archive = self.layout.resolve_archive(_storage_key(pack))
            if archive is None:
                return None
            formats = self.archive_video_formats.get(archive, ())
        else:
            member = normalized
            formats = self.video_formats
        if ("#" not in member and _storage_key(member) is not None
                and (extension in formats or "webm" in formats)):
            return ".webm"
        return None

    def image_replacement(self, literal):
        normalized = literal.replace("\\", "/")
        qualified = _ARCHIVE_REF.fullmatch(re.sub(r"^(?:\./)+", "", normalized))
        if qualified:
            pack, name = qualified.groups()
            archive = self.layout.resolve_archive(_storage_key(pack))
            if archive is not None and (member := _storage_key(name)):
                return self.media.get((archive, _index_key(member)))
            return None

        member = _storage_key(normalized)
        if member is None or "#" in member:
            return None
        member = _index_key(member)
        base, extension = posixpath.splitext(member)
        if extension[1:] not in TLG_EXTS:
            return None
        target = ".png"
        new_member = base + target
        old_names = self.by_basename.get(posixpath.basename(member), ())
        if not old_names:
            return None

        # Exact primary/loose resources precede automatic search. Require a
        # matching target at that exact location to ignore other candidates.
        primary = self.layout.primary
        exact_packs = (primary, None) if primary is not None else (None,)
        exact_old = None
        for pack in exact_packs:
            old = (pack, member)
            new = (pack, new_member)
            if old in self.media:
                if self.media[old] != target:
                    return None
                if new in self.media:
                    return target
                exact_old = old
                break
            if new in self.media:
                return None

        # TJS may register any of the imported paths. Do not turn a failed
        # conversion into a different asset or select an unrelated target.
        if any(self.media[key] != target for key in old_names):
            return None
        new_names = self.by_basename.get(posixpath.basename(new_member), ())
        if new_names:
            if exact_old is not None:
                return None
            counterparts = {(pack, posixpath.splitext(candidate)[0] + extension)
                            for pack, candidate in new_names}
            if counterparts != old_names:
                return None
        return target


def _index_key(name):
    return unicodedata.normalize("NFC", name.lower())


def _tjs_values(text):
    """Yield the end and content of static strings without evaluating TJS."""
    position = 0
    previous = ""
    while token := _TJS_TOKENS.search(text, position):
        value = token[0]
        position = token.end()
        if value.startswith("//"):
            continue
        if value == "/*":
            depth = 1
            for mark in _TJS_COMMENT_MARK.finditer(text, position):
                depth += 1 if mark[0] == "/*" else -1
                if not depth:
                    position = mark.end()
                    break
            else:
                return
            continue
        if value == "/" and previous in _TJS_REGEX_AFTER:
            pattern = _TJS_REGEX.match(text, token.start())
            if pattern is not None:
                position = pattern.end()
                previous = "literal"
                continue
        if token["value"] is not None:
            start = position
            quote = value[0]
            while True:
                following = _WHITESPACE.match(text, position).end()
                if text[following:following + 1] != quote:
                    break
                continuation = _TJS_TOKENS.match(text, following)
                if continuation is None or continuation["value"] is None:
                    break
                position = continuation.end()
            if position == start and previous != "@":
                # Double backslashes are static separators. Other escapes
                # can generate characters whose source positions differ.
                name = value[1:-1].replace("\\\\", "/")
                if not any(char in name for char in "\\\r\n"):
                    yield position - 1, name
            previous = "literal"
        else:
            previous = value


def _kag_values(command):
    for token in _KAG_ARGUMENTS.finditer(command):
        group = "arg" if token["arg"] is not None else "pos"
        start, end = token.span(group)
        value = token[group]
        if value[0] in "'\"":
            start += 1
            end -= 1
            value = value[1:-1]
        attr = token["attr"] or ""
        prefix = token["prefix"]
        if prefix is None and value.startswith(("&", "%")):
            prefix = value[0]
            start += 1
            value = value[1:]
        if prefix == "%" and "|" not in value:
            continue
        if prefix == "%":
            _, _, value = value.partition("|")
            start = end - len(value)
        escaped = "`" in value
        if prefix == "&" or (prefix is None and attr.lower() in {"exp", "cond"}):
            positions = [i for i, char in enumerate(value) if char != "`"] if escaped else None
            for offset, literal in _tjs_values(value.replace("`", "") if escaped else value):
                yield start + (positions[offset - 1] + 1 if escaped and offset else offset), literal
        else:
            yield end, value.replace("`", "") if escaped else value


def _script_values(text, is_kag):
    if not is_kag:
        yield from _tjs_values(text)
        return
    for section in _KAG_SECTIONS.finditer(text):
        if section["script"] is not None:
            start = section.start("script")
            for end, name in _tjs_values(section["script"]):
                yield start + end, name
        elif section["command"] is not None:
            start = section.start("command")
            for end, name in _kag_values(section["command"]):
                yield start + end, name


def _edits(text, is_kag, catalog):
    changes = []
    names = {}
    for end, name in _script_values(text, is_kag):
        # A standalone suffix, such as the right operand of name + '.wmv',
        # is a string literal too. splitext treats it as an extensionless name.
        _, dot, suffix = name.rpartition(".")
        extension = dot + suffix
        kind = suffix.lower()
        start = end - len(extension)
        if not dot or kind not in _OLD_EXTS or text[start:end] != extension:
            continue
        if kind in _VIDEO_SOURCE_EXTS:
            target = catalog.video_replacement(name, kind)
        else:
            target = catalog.image_replacement(name)
        if target is not None:
            key = (start, extension, target)
            changes.append(key)
            names[key] = (name, name[:-len(extension)] + target)
    return tuple(changes), names


def _edit_spans(text, edits, reverse=False):
    cursor = delta = 0
    for start, old, new in edits:
        if reverse:
            start += delta
            delta += len(new) - len(old)
            old, new = new, old
        if start < cursor or text[start:start + len(old)] != old:
            raise ValueError("Invalid saved XP3 script edit")
        cursor = start + len(old)
        yield start, cursor, new


def _apply(text, edits, reverse=False):
    pieces = []
    cursor = 0
    for start, end, new in _edit_spans(text, edits, reverse):
        pieces.extend((text[cursor:start], new))
        cursor = end
    return "".join((*pieces, text[cursor:]))


def _apply_cp932(data, text, edits, *, reverse=False):
    """Splice only the ASCII suffixes into an already decoded CP932 script."""
    if not edits:
        return data

    spans = tuple(_edit_spans(text, edits, reverse))
    positions = {offset for start, end, _ in spans for offset in (start, end)}
    offsets = {0: 0}
    decoder = codecs.getincrementaldecoder("cp932")()
    chars = 0
    last = spans[-1][1]
    for byte_index in range(len(data)):
        chars += len(decoder.decode(data[byte_index:byte_index + 1]))
        if chars in positions and chars not in offsets:
            offsets[chars] = byte_index + 1
        if chars == last:
            break

    output = bytearray()
    cursor = 0
    for start, end, new in spans:
        first, final = offsets.get(start), offsets.get(end)
        if first is None or final is None or data[first:final] != text[start:end].encode("ascii"):
            raise UnicodeError("Could not locate an XP3 extension in the original CP932 bytes")
        output.extend(data[cursor:first])
        output.extend(new.encode("ascii"))
        cursor = final
    output.extend(data[cursor:])
    return bytes(output)


def _read_state(dest):
    path = dest / STATE_FILENAME
    if linked_directory(path):
        raise ValueError("Invalid XP3 script editing state path")
    try:
        saved = json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}, {}, {}
    if (not isinstance(saved, dict) or saved.get("version") != 1
            or not isinstance(saved.get("images"), dict) or not isinstance(saved.get("scripts"), dict)
            or not isinstance(saved.get("encodings", {}), dict)):
        raise ValueError("Invalid XP3 script editing state")
    return saved["images"], saved["scripts"], saved.get("encodings", {})


def _script_source(data, saved, encoding):
    if data.startswith((b"TJS2", b"\xfe\xfe")):
        return None, (), False
    old_edits = ()
    if isinstance(saved, dict) and saved.get("digest") == hashlib.sha256(data).hexdigest():
        encoding = saved["encoding"]
        old_edits = tuple(tuple(edit) for edit in saved["edits"])
    try:
        decoded = decode_text(data, encoding)
        if decoded.bom + decoded.text.encode(decoded.encoding) == data:
            return decoded, old_edits, False
        if decoded.encoding == "cp932" and not decoded.bom:
            return decoded, old_edits, True
    except UnicodeError:
        pass
    return None, (), False


def stage_script_rewrites(staging, dest, layout, converted, report, *, encoding):
    """Stage project-wide script edits without touching published files."""
    prior_images, prior_scripts, prior_encodings = _read_state(dest)
    images = {}
    scripts = {}
    encodings = {pack: (encoding if pack in converted else prior_encodings.get(pack, "auto"))
                 for pack in layout.archives}
    catalog = _Catalog(layout)
    candidates = []
    directories = {archive_directory(pack) for pack in layout.archives}

    for pack in (*layout.archives, None):
        directory = archive_directory(pack) if pack is not None else ""
        new = pack in converted
        root = (staging if new else dest) / directory
        records = _files(root, directories if pack is None else ())
        for member, path in records:
            key = normalize_archive_name(member)
            extension = posixpath.splitext(key)[1][1:]
            if extension in SCRIPT_EXTS:
                if pack is not None or layout.primary is None:
                    candidates.append((pack, new, (directory + "/" if directory else "") + member, path))
            elif extension in VIDEO_UNSUPPORTED_EXTS:
                catalog.add_video(pack, extension)
            elif extension in _IMAGE_EXTS:
                catalog.add(pack, key)
        if pack is not None:
            for old in converted[pack] if new else prior_images.get(pack, ()):
                key = normalize_archive_name(old)
                target = posixpath.splitext(key)[0] + ".png"
                if (pack, _index_key(target)) in catalog.media and (pack, _index_key(key)) not in catalog.media:
                    catalog.add(pack, key, ".png")
                    images.setdefault(pack, []).append(key)

    moves = []
    has_targets = bool(catalog.video_formats) or any(catalog.media.values())
    for pack, new, member, path in candidates:
        saved = None if new else prior_scripts.get(member)
        if not has_targets and saved is None:
            continue
        data = path.read_bytes()
        if saved is None and not (b"\0" in data or _MEDIA_SUFFIX.search(data)):
            if data.startswith((b"TJS2", b"\xfe\xfe")):
                report.skipped_files.append(member)
            continue
        decoded, old_edits, cp932 = _script_source(data, saved, encodings.get(pack, "auto"))
        if decoded is None:
            report.skipped_files.append(member)
            continue
        text = _apply(decoded.text, old_edits, reverse=True) if old_edits else decoded.text
        edits, names = _edits(text, path.suffix.lower() == ".ks", catalog) if has_targets else ((), {})
        if edits == old_edits:
            output = data
        elif cp932:
            try:
                original = _apply_cp932(data, decoded.text, old_edits, reverse=True)
                output = _apply_cp932(original, text, edits)
            except UnicodeError:
                report.skipped_files.append(member)
                if saved is not None and old_edits:
                    scripts[member] = saved
                continue
        else:
            output = decoded.bom + _apply(text, edits).encode(decoded.encoding)
        if edits:
            scripts[member] = {"digest": hashlib.sha256(output).hexdigest(),
                               "encoding": decoded.encoding, "edits": edits}
        if output == data:
            continue

        if new:
            path.write_bytes(output)
        else:
            staged = staging.parent / "script-edits" / member
            staged.parent.mkdir(parents=True, exist_ok=True)
            staged.write_bytes(output)
            moves.append((staged, path))
        applied = set(edits) - set(old_edits)
        restored = set(old_edits) - set(edits)
        report.record_edits(member, applied, restored, names)

    state = {"version": 1, "images": images, "scripts": scripts, "encodings": encodings}
    (staging / STATE_FILENAME).write_bytes(json.dumps(state, ensure_ascii=False).encode("utf-8"))
    return moves
