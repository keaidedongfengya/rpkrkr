# -*- coding: utf-8 -*-
"""Update resource references in imported KAG and TJS scripts.

Preserve the original encoding and byte-order mark. Files that cannot
be decoded or written using that encoding are reported as skipped.
"""

import os
import posixpath
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .text import decode_text

__all__ = [
    "TLG_EXTS",
    "png_storage_name",
    "VIDEO_UNSUPPORTED_EXTS",
    "build_rename_map",
    "replace_refs",
    "fix_scripts_in_dir",
    "read_text_file",
    "write_text_file",
    "FixReport",
]

#: Extensions recognized as TLG resources.
TLG_EXTS = frozenset(("tlg", "tlg5", "tlg6"))


def png_storage_name(name, *, tlg_only=False):
    stem, extension = posixpath.splitext(name.replace("\\", "/").replace(">", "/"))
    if tlg_only and extension[1:].lower() not in TLG_EXTS:
        return name
    return name[:len(stem)] + ".png"

#: Extensions considered when normalizing script video references.
#: Rewriting a reference does not transcode or rename the video itself.
VIDEO_UNSUPPORTED_EXTS = frozenset((
    "mp4", "m4v", "mov", "avi", "wmv", "asf", "flv", "f4v",
    "rm", "rmvb", "mkv", "ts", "m2ts", "mts", "3gp", "3g2",
    "mpg", "mpeg", "mpv", "m1v", "vob", "ogv", "webm",
))

#: Script extensions eligible for rewriting.
SCRIPT_EXTS = frozenset(("ks", "tjs"))


# ============================================================================
# Rewrite results.
# ============================================================================


@dataclass
class FixReport:
    #: Map from original to rewritten resource names.
    renamed: Dict[str, str] = field(default_factory=dict)
    #: Relative script paths and replacement counts.
    changed_scripts: List[Tuple[str, int]] = field(default_factory=list)
    #: Scripts skipped because their encoding could not be preserved.
    skipped_files: List[str] = field(default_factory=list)
    total_replacements: int = 0
    #: Relative script paths and counts of restored extensions.
    restored_scripts: List[Tuple[str, int]] = field(default_factory=list)

    @property
    def has_changes(self) -> bool:
        return bool(self.changed_scripts or self.restored_scripts)

    def summary(self) -> str:
        return self._summary("引用")

    def _summary(self, reference_label: str) -> str:
        lines = []
        if self.changed_scripts:
            lines.append("在 %d 个脚本文件中自动替换了 %d 处%s。" % (
                len(self.changed_scripts), self.total_replacements, reference_label))
            for old, new in sorted(self.renamed.items())[:20]:
                lines.append("  %s → %s" % (old, new))
            if len(self.renamed) > 20:
                lines.append("  另有 %d 种替换。" % (len(self.renamed) - 20))
            lines.extend("  %s（%d 处）" % (path, n) for path, n in sorted(self.changed_scripts)[:20])
            if len(self.changed_scripts) > 20:
                lines.append("  另有 %d 个脚本文件。" % (len(self.changed_scripts) - 20))
        if self.restored_scripts:
            lines.append("在 %d 个脚本文件中恢复了 %d 处%s的原扩展名。" % (
                len(self.restored_scripts), sum(count for _, count in self.restored_scripts), reference_label))
        if self.skipped_files:
            lines.append("跳过 %d 个无法按原格式改写的脚本文件。" % len(self.skipped_files))
        if not lines:
            lines.append("没有需要替换的脚本引用。")
        return "\n".join(lines)


@dataclass
class ImportScriptReport(FixReport):
    """Keep all edits available to callers and show only video details to the user."""

    tlg_refs_updated: bool = False
    video_changed_scripts: List[Tuple[str, int]] = field(default_factory=list)
    video_restored_scripts: List[Tuple[str, int]] = field(default_factory=list)

    def record_edits(self, script, applied, restored, names):
        if applied:
            self.changed_scripts.append((script, len(applied)))
            self.total_replacements += len(applied)
            self.renamed.update(names[edit] for edit in applied)
        if restored:
            self.restored_scripts.append((script, len(restored)))

        video_applied = sum(new == ".webm" for _, _, new in applied)
        video_restored = sum(new == ".webm" for _, _, new in restored)
        if video_applied:
            self.video_changed_scripts.append((script, video_applied))
        if video_restored:
            self.video_restored_scripts.append((script, video_restored))
        if video_applied < len(applied) or video_restored < len(restored):
            self.tlg_refs_updated = True

    def summary(self) -> str:
        lines = ["导入时已更新脚本中的 TLG 图片引用。"] if self.tlg_refs_updated else []
        video = FixReport(
            renamed={old: new for old, new in self.renamed.items() if new.endswith(".webm")},
            changed_scripts=self.video_changed_scripts,
            skipped_files=self.skipped_files,
            total_replacements=sum(count for _, count in self.video_changed_scripts),
            restored_scripts=self.video_restored_scripts,
        )
        if video.has_changes or video.skipped_files or not lines:
            lines.append(video._summary("视频引用"))
        return "\n".join(lines)


# ============================================================================
# Resource name mapping.
# ============================================================================


def build_rename_map(entries) -> Dict[str, str]:
    """Build a mapping of proposed script reference changes from XP3 entries.
    The mapping does not rename files on disk.
    """
    mapping: Dict[str, str] = {}

    for entry in entries:
        ext = (entry.ext or "").lower().lstrip(".")
        path = entry.path
        if not path:
            continue

        base = path.rsplit(".", 1)[0] if "." in path else path

        if ext in TLG_EXTS:
            mapping[path] = png_storage_name(path)
        elif ext in VIDEO_UNSUPPORTED_EXTS:
            mapping[path] = base + ".webm"

    return mapping


# ============================================================================
# Text replacement.
# ============================================================================


def _path_pattern(old: str) -> re.Pattern:
    """Match a relative path case-insensitively with either slash direction."""
    escaped = re.escape(old)
    # Normalize escaped and unescaped path separators to one character class.
    escaped = escaped.replace(r"\\", r"[\\/]").replace("/", r"[\\/]")
    # Exclude filename continuations such as .bak.
    return re.compile(escaped + r"(?![\w.])", re.IGNORECASE)


def _basename_pattern(old: str) -> re.Pattern:
    base = old.rsplit("/", 1)[-1]
    escaped = re.escape(base)
    return re.compile(escaped + r"(?![\w.])", re.IGNORECASE)


def replace_refs(text: str, rename_map: Dict[str, str]) -> Tuple[str, int]:
    """Replace full paths before bare filenames and return the new text and match count."""
    if not rename_map:
        return text, 0

    count = 0

    # Replace longer relative paths first.
    path_items = sorted(rename_map.items(), key=lambda kv: -len(kv[0]))
    for old, new in path_items:
        if "/" not in old and "\\" not in old:
            continue
        text, n = _path_pattern(old).subn(new, text)
        count += n

    # Replace only bare filenames that actually change.
    base_map = {}
    for old, new in rename_map.items():
        old_base = old.rsplit("/", 1)[-1]
        new_base = new.rsplit("/", 1)[-1]
        if old_base.lower() != new_base.lower():
            base_map[old_base] = new_base

    for old_base, new_base in sorted(base_map.items(), key=lambda kv: -len(kv[0])):
        text, n = _basename_pattern(old_base).subn(new_base, text)
        count += n

    return text, count


# ============================================================================
# Text encoding.
# ============================================================================


def read_text_file(path: str, *, encoding: str = "auto") -> Tuple[Optional[str], Optional[str], bytes]:
    """Read script text, encoding, and byte-order mark. Return no text if decoding fails."""
    with open(path, "rb") as f:
        data = f.read()

    if data.startswith((b"TJS2", b"\xfe\xfe")):
        return None, None, b""

    try:
        decoded = decode_text(data, encoding)
        if decoded.bom + decoded.text.encode(decoded.encoding) == data:
            return decoded
    except UnicodeError:
        pass
    return None, None, b""


def write_text_file(path: str, text: str, encoding: str, bom: bytes) -> None:
    data = bom + text.encode(encoding)
    with open(path, "wb") as f:
        f.write(data)


# ============================================================================
# Project scan.
# ============================================================================


def fix_scripts_in_dir(root: str, rename_map: Dict[str, str],
                       progress=None, *, encoding: str = "auto") -> FixReport:
    """Rewrite references in .ks and .tjs files below root."""
    report = FixReport(renamed=dict(rename_map))

    if not rename_map:
        return report

    root = os.path.abspath(root)
    scripts = []

    for dirpath, _dirnames, filenames in os.walk(root):
        for fn in filenames:
            ext = fn.rsplit(".", 1)[-1].lower() if "." in fn else ""
            if ext in SCRIPT_EXTS:
                scripts.append(os.path.join(dirpath, fn))

    scripts.sort()
    total = len(scripts)

    for i, full in enumerate(scripts):
        rel = os.path.relpath(full, root).replace("\\", "/")

        text, codec, bom = read_text_file(full, encoding=encoding)
        if text is None:
            report.skipped_files.append(rel)
            if progress:
                progress(i + 1, total, rel)
            continue

        new_text, count = replace_refs(text, rename_map)

        if count > 0 and new_text != text:
            try:
                write_text_file(full, new_text, codec, bom)
            except UnicodeEncodeError:
                report.skipped_files.append(rel)
            else:
                report.changed_scripts.append((rel, count))
                report.total_replacements += count

        if progress:
            progress(i + 1, total, rel)

    return report
