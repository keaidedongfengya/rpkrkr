# -*- coding: utf-8 -*-
"""Import XP3 archives and prepare their resources for a Ren'Py project.

The importer can discover related archives and patches, convert TLG images,
and update confirmed script references while preserving the original encoding.
"""

import os
import posixpath
import re
import shutil
import unicodedata
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import mkdtemp
from threading import Lock
from typing import Callable, List, Optional, Tuple

from .utils.config_tjs import ConfigInfo, find_config_in_archive
from .utils.script_fix import (
    TLG_EXTS,
    ImportScriptReport,
    png_storage_name,
)
from .utils.tlg import decode_tlg_to_png
from .utils.tpm_manifest import TPM_MANIFEST_FILENAME, TpmManifest, read_tpm_manifest
from .utils.xp3 import Xp3Archive, Xp3Error, loose_entry_path, normalize_archive_name
from .utils.xp3_layout import (
    ARCHIVE_LAYOUT_FILENAME,
    STARTUP_SCRIPTS,
    ArchiveLayout,
    archive_directory,
    canonical_archive_name,
    read_archive_layout,
)
from .utils.xp3_script_refs import STATE_FILENAME, linked_directory, stage_script_rewrites

__all__ = ["AmbiguousEmbeddedStartup", "ImportResult", "resolve_xp3_source", "read_xp3_config", "import_xp3"]


_PATCH_NAME = re.compile(r"patch([0-9]*)\.xp3", re.IGNORECASE)
_PUBLISH_LOCK = Lock()
_ARCHIVE_ERRORS = (OSError, EOFError, Xp3Error, ValueError)


class AmbiguousEmbeddedStartup(Xp3Error):
    def __init__(self, source, candidates):
        self.candidates = tuple(candidates)
        super().__init__("%s 附近有多个包含 startup.tjs 的 EXE，请选择游戏入口。\n%s"
                         % (source, "\n".join(map(str, candidates))))


class _ImportRollbackError(Xp3Error):
    """The project may be inconsistent and needs its saved backups."""


@dataclass(frozen=True)
class PatchImportWarning:
    archive: str
    detail: Optional[str] = None
    unreadable: bool = False

    def __str__(self) -> str:
        if self.detail is None:
            return "跳过 0 字节补丁 %s" % self.archive
        if self.unreadable:
            return "跳过补丁 %s：无法读取 XP3 资源：%s" % (self.archive, self.detail)
        return "跳过补丁 %s：%s" % (self.archive, self.detail)


@dataclass
class ImportResult:
    #: Launch settings read from the imported scripts.
    config: Optional[ConfigInfo] = None
    #: Destination for the extracted files.
    dest: str = ""
    #: Total archive entries.
    total_entries: int = 0
    #: Number of files written.
    written_files: int = 0
    #: Original and converted relative paths for successful TLG conversions.
    tlg_converted: List[Tuple[str, str]] = field(default_factory=list)
    #: Images retained unchanged after a failed TLG conversion.
    tlg_failed: List[str] = field(default_factory=list)
    #: Report for rewritten script references.
    script_report: Optional[ImportScriptReport] = None
    #: Discovered patch filenames in import order.
    patches: List[str] = field(default_factory=list)
    #: Names of the archives written by this import.
    archives: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    patch_warnings: List[PatchImportWarning] = field(default_factory=list)

    @property
    def title(self) -> str:
        return self.config.title if self.config else ""

    @property
    def width(self) -> int:
        return self.config.width if self.config else 640

    @property
    def height(self) -> int:
        return self.config.height if self.config else 480

    def summary(self) -> str:
        lines = []
        lines.append("导入完成：%s" % self.dest)
        lines.append("游戏标题：%s" % (self.title or "(未读到)"))
        lines.append("分辨率：%d x %d" % (self.width, self.height))
        lines.append("条目数：%d，写出文件：%d" % (self.total_entries, self.written_files))
        if self.archives:
            lines.append("已导入归档：%s" % "、".join(self.archives))
        if self.patches:
            lines.append("已导入补丁：%s" % " → ".join(self.patches))
        for warning in self.warnings:
            lines.append("警告：%s" % warning)

        if self.tlg_converted:
            lines.append("")
            lines.append("TLG 已转为 PNG：%d 个" % len(self.tlg_converted))

        if self.tlg_failed:
            lines.append("")
            lines.append("警告：%d 个 TLG 解码失败，已原样保留：" % len(self.tlg_failed))
            for name in self.tlg_failed[:10]:
                lines.append("  %s" % name)

        if self.script_report and (self.script_report.has_changes or self.script_report.skipped_files):
            lines.append("")
            lines.append(self.script_report.summary())

        return "\n".join(lines)


def _patch_paths(base: Path) -> list[Path]:
    patches = []
    for path in base.parent.iterdir():
        match = _PATCH_NAME.fullmatch(path.name)
        if match is None or path == base or not path.is_file():
            continue
        number = int(match[1]) if match[1] else -1
        patches.append((number, path.name.lower(), path.name, path))
    return [path for _, _, _, path in sorted(patches)]


def _renpy_path_key(path: str) -> str:
    return unicodedata.normalize("NFC", path.lower())


class _ImportArchive:
    """Validate the loose paths belonging to a single XP3."""

    def __init__(self, archive, source_name, is_patch):
        self.archive = archive
        self.source_name = source_name
        self.is_patch = is_patch
        self.entries_by_path = {}
        loose_names = {}
        for entry in archive.entries():
            try:
                loose_entry_path(entry.name)
                path = loose_entry_path(entry.path)
            except Xp3Error as error:
                raise Xp3Error("%s: %s" % (archive.path, error)) from error
            # Ren'Py indexes loose files using NFC and Unicode lowercase.
            loose_key = _renpy_path_key(path)
            previous = loose_names.setdefault(loose_key, path)
            if previous != path:
                raise Xp3Error("%s: 条目 %r 与 %r 在 Ren'Py 中使用同一资源名" % (archive.path, path, previous))
            self.entries_by_path.pop(path, None)
            self.entries_by_path[path] = entry

    @property
    def directory(self):
        return archive_directory(self.name)

    @property
    def has_startup(self):
        return any(path.lower() in self.entries_by_path for path in STARTUP_SCRIPTS)

    def read_entry(self, entry):
        try:
            return self.archive.read_entry(entry)
        except (OSError, EOFError, Xp3Error) as error:
            raise Xp3Error("无法读取 %s 中的 %s: %s" % (self.archive.path, entry.path, error)) from error


class _ConfigArchiveView:
    """Keep the existing configuration preview priority across data and patches."""

    def __init__(self, archives, startup=None):
        self._entries = {}
        for archive in archives:
            for path, entry in archive.entries_by_path.items():
                self._entries.pop(path, None)
                self._entries[path] = (entry, archive)
        if startup is not None:
            for name in STARTUP_SCRIPTS:
                path = normalize_archive_name(name)
                if path in startup.entries_by_path:
                    self._entries[path] = (startup.entries_by_path[path], startup)
                    break

    def entries(self):
        return [entry for entry, _ in self._entries.values()]

    def read_entry(self, entry):
        archive = self._entries[posixpath.normpath(entry.path)][1]
        return archive.read_entry(entry)


def _archive_files(directory, suffix):
    return sorted((path for path in directory.iterdir() if path.suffix.lower() == suffix
                   and not linked_directory(path) and path.is_file()),
                  key=lambda path: (normalize_archive_name(path.name), path.name))


def _has_embedded_startup(path):
    try:
        with Xp3Archive.open(path) as archive:
            if not archive.view.bytes_equal(0, b"MZ"):
                return False
            entry = archive.find("startup.tjs")
            return entry is not None and not entry.is_encrypted and bool(archive.read_entry(entry))
    except (OSError, EOFError, Xp3Error):
        return False


def resolve_xp3_source(path):
    """Find an EXE with embedded startup beside the XP3, except for explicit patches."""
    source = Path(os.path.abspath(path))
    if (source.suffix.lower() != ".xp3" or _PATCH_NAME.fullmatch(source.name)
            or linked_directory(source) or not source.is_file()):
        return source
    # The parent can be a collection of unrelated games. Choose a parent EXE explicitly.
    try:
        executables = _archive_files(source.parent, ".exe")
    except OSError as error:
        raise Xp3Error("无法查找 %s 的游戏入口: %s" % (source, error)) from error
    candidates = [executable for executable in executables if _has_embedded_startup(executable)]
    if len(candidates) > 1:
        raise AmbiguousEmbeddedStartup(source, candidates)
    return candidates[0] if candidates else source


def _exe_companion_paths(base):
    root = base.parent
    directories = sorted((path for path in root.iterdir() if not path.name.startswith(".")
                          and not linked_directory(path) and path.is_dir()),
                         key=lambda path: (normalize_archive_name(path.name), path.name))
    packages, patches = [], []
    for directory in (root, *directories):
        paths = _archive_files(directory, ".xp3")
        has_data = any(path.name.lower() == "data.xp3" for path in paths)
        # A child with its own launcher and main archive may be a separate game.
        if directory != root and has_data and _archive_files(directory, ".exe"):
            continue
        for path in paths:
            if (directory == root or has_data) and _PATCH_NAME.fullmatch(path.name):
                patches.append(path)
            else:
                packages.append(path)
    return packages, sorted(patches, key=lambda path: (
        _patch_number(path.name), normalize_archive_name(path.relative_to(root).as_posix())))


@contextmanager
def _open_import_archives(path, *, associate_exe, include_patches=True):
    base = resolve_xp3_source(path) if associate_exe else Path(os.path.abspath(path))
    is_exe = base.suffix.lower() == ".exe"
    try:
        if is_exe:
            packages, patches = _exe_companion_paths(base)
        else:
            packages = []
            patches = _patch_paths(base) if include_patches and base.name.lower() == "data.xp3" else []
    except OSError as error:
        raise Xp3Error("无法查找 %s 的关联封包: %s" % (base.name, error)) from error

    with ExitStack() as stack:
        seen_paths = set()
        warnings = []

        def open_archive(source, *, optional=False):
            original = source.relative_to(base.parent).as_posix()
            key = normalize_archive_name(original)
            try:
                canonical_archive_name(source.name)
                loose_entry_path(original)
                if key in seen_paths:
                    raise Xp3Error("归档路径冲突: %s" % source)
                if optional and source.stat().st_size == 0:
                    warnings.append(PatchImportWarning(original))
                    return None
                with ExitStack() as candidate:
                    archive = candidate.enter_context(Xp3Archive.open(source))
                    if source == base and is_exe and not archive.view.bytes_equal(0, b"MZ"):
                        raise Xp3Error("文件没有有效的 EXE 头")
                    is_patch = optional or (source == base and bool(_PATCH_NAME.fullmatch(source.name)))
                    validated = _ImportArchive(archive, original, is_patch)
                    stack.enter_context(candidate.pop_all())
                seen_paths.add(key)
                return validated
            except _ARCHIVE_ERRORS as error:
                if optional:
                    warnings.append(PatchImportWarning(original, str(error), unreadable=True))
                    return None
                raise Xp3Error("无法读取 %s 的 XP3 资源: %s" % (source, error)) from error

        required = [open_archive(source) for source in (base, *packages)]
        supplemental = []
        if include_patches:
            for path in patches:
                archive = open_archive(path, optional=True)
                if archive is not None:
                    supplemental.append(archive)
        yield base, required, supplemental, warnings


def _preferred_startup(archives, is_exe):
    first = archives[0]
    if not is_exe:
        basename = posixpath.basename(first.source_name).lower()
        return first if basename == "data.xp3" or (not _PATCH_NAME.fullmatch(basename) and first.has_startup) else None
    if "startup.tjs" in first.entries_by_path:
        return first
    external = [archive for archive in archives[1:] if not _PATCH_NAME.fullmatch(
        posixpath.basename(archive.source_name))]
    external.sort(key=lambda archive: posixpath.basename(archive.source_name).lower() != "data.xp3")
    return next((archive for archive in external if archive.has_startup), first if first.has_startup else None)


def _import_config(archives, is_exe, encoding):
    preferred = _preferred_startup(archives, is_exe)
    if is_exe and preferred is not None:
        # The startup archive's configuration wins over other ordinary
        # packages, with the existing numbered patch overrides applied last.
        archives = ([archive for archive in archives if archive is not preferred and not archive.is_patch]
                    + [preferred] + [archive for archive in archives if archive.is_patch])
    return find_config_in_archive(_ConfigArchiveView(archives, preferred), encoding=encoding)


def read_xp3_config(xp3_path: str, *, encoding: str = "auto", associate_exe: bool = True,
                    include_patches: bool = True) -> Optional[ConfigInfo]:
    """Preview configuration without extracting resource entries."""
    with _open_import_archives(xp3_path, associate_exe=associate_exe,
                               include_patches=include_patches) as (base, required, patches, _warnings):
        return _import_config(required + patches, base.suffix.lower() == ".exe", encoding)


def _patch_number(name: str) -> int:
    match = _PATCH_NAME.fullmatch(name)
    return int(match[1]) if match and match[1] else -1


def _assign_archive_names(archives, previous, is_exe):
    old_names = previous.archives if previous is not None else ()
    paths = dict(previous.paths) if previous is not None else {}
    by_path = {normalize_archive_name(paths.get(name, name)): name for name in old_names}
    occupied = {_renpy_path_key(archive_directory(name)) for name in old_names}
    preferred = [canonical_archive_name(posixpath.basename(archive.source_name)) for archive in archives]
    reserved = {_renpy_path_key(archive_directory(name)) for name in preferred}
    for archive, basename in zip(archives, preferred):
        source_path = normalize_archive_name(archive.source_name)
        name = by_path.get(source_path)
        if name is None:
            name = basename
            stem, extension = posixpath.splitext(basename)
            number = 1
            while _renpy_path_key(archive_directory(name)) in occupied or (
                    name != basename and _renpy_path_key(archive_directory(name)) in reserved):
                number += 1
                name = f"{stem}__{number}{extension}"
            occupied.add(_renpy_path_key(archive_directory(name)))
        if archive_directory(name) == TPM_MANIFEST_FILENAME:
            raise ValueError("XP3 归档目录与 TPM 插件清单冲突: %s" % archive.source_name)
        archive.name = name
        if source_path != name or (is_exe and archive.source_name != name):
            paths[name] = archive.source_name
        elif is_exe:
            paths.pop(name, None)
    return paths


def _record_companion_paths(source, archives, previous):
    # A supplemental XP3 can replace the matching archive from a prior EXE
    # import when the selected file is still beside that project's original EXE.
    executables = [previous.archive_path(name) for name in previous.archives if name.endswith(".exe")]
    roots = [root for root in dict.fromkeys((source.parent, source.parent.parent))
             if any((root / executable).is_file() for executable in executables)]
    if len(roots) == 1:
        for archive in archives:
            archive.source_name = Path(archive.archive.path).relative_to(roots[0]).as_posix()


def _prepare_layout(dest, source, archives, primary):
    manifest = dest / ARCHIVE_LAYOUT_FILENAME
    if linked_directory(dest) or manifest.is_symlink():
        raise Xp3Error("无法写入导入路径: %s" % dest)
    if dest.exists() and not dest.is_dir():
        raise NotADirectoryError(str(dest))
    try:
        is_exe = source.suffix.lower() == ".exe"
        previous = read_archive_layout(dest)
        if previous is not None and not is_exe:
            _record_companion_paths(source, archives, previous)
        paths = _assign_archive_names(archives, previous, is_exe)
        names = tuple(archive.name for archive in archives)
        old_names = previous.archives if previous is not None else ()
        old_patches = previous.patches if previous is not None else ()
        chosen = previous.primary if previous is not None else None
        preferred = _preferred_startup(archives, is_exe)
        if primary is True:
            chosen = (preferred or archives[0]).name
        elif primary is None and preferred is not None:
            is_data = posixpath.basename(preferred.source_name).lower() == "data.xp3"
            if is_exe or chosen is None or (is_data and not chosen.endswith(".exe")):
                chosen = preferred.name
        archive_names = tuple(dict.fromkeys((*old_names, *names)))
        patches = set(old_patches).union(archive.name for archive in archives if archive.is_patch)

        def patch_order(name):
            path = normalize_archive_name(paths.get(name, name))
            return _patch_number(posixpath.basename(path)), path

        return previous, ArchiveLayout(archive_names, tuple(sorted(patches, key=patch_order)), chosen, paths.items())
    except (OSError, ValueError) as error:
        raise Xp3Error("无法读取或更新 XP3 归档清单 %s: %s" % (manifest, error)) from error


def _loose_tpm_paths(source, dest, archive_dirs):
    source, dest = source.resolve(), dest.resolve()

    def scan(root, *, only_plugin_children=False):
        for directory, dirs, names in os.walk(root):
            base = Path(directory)
            if only_plugin_children and base == root:
                dirs[:] = [name for name in dirs if name.casefold() == "plugin"]
            dirs[:] = [name for name in dirs
                       if not name.startswith(".xp3-import-")
                       and base / name != dest and not linked_directory(base / name)
                       and not (base == root == dest and name in archive_dirs)
                       and not (only_plugin_children and base / name == source)]
            for name in names:
                if len(name) > 4 and name.casefold().endswith(".tpm"):
                    path = base / name
                    if path.is_file():
                        yield path.relative_to(root).as_posix()

    loose = tuple(scan(source))
    parent_loose = tuple(scan(source.parent, only_plugin_children=True)) if source.parent != source else ()
    return loose, parent_loose


def _stage_tpm_manifest(staging, dest, source, layout, archives):
    target = dest / TPM_MANIFEST_FILENAME
    if linked_directory(target) or (target.exists() and not target.is_file()):
        raise Xp3Error("无法写入 TPM 插件清单: %s" % target)
    try:
        previous = read_tpm_manifest(dest)
        by_archive = dict(previous.archives)
        loose = previous.loose
        parent_loose = previous.parent_loose
        # Supplemental archives can come from another folder. The main import
        # owns the scan of the original loose game files.
        if any(not archive.is_patch and archive.name == (layout.primary or layout.archives[0])
               for archive in archives):
            archive_dirs = {archive_directory(name) for name in layout.archives}
            loose, parent_loose = _loose_tpm_paths(source, dest, archive_dirs)
        for archive in archives:
            by_archive[archive.name] = tuple(loose_entry_path(entry.name)
                                             for entry in archive.entries_by_path.values()
                                             if entry.ext == "tpm" and len(posixpath.basename(entry.path)) > 4)
        manifest = TpmManifest(loose, by_archive, parent_loose=parent_loose)
        if not (manifest.loose or manifest.parent_loose or manifest.archives):
            return None
        staged = staging / TPM_MANIFEST_FILENAME
        staged.write_bytes(manifest.to_bytes())
        return staged
    except (OSError, ValueError) as error:
        raise Xp3Error("无法读取或更新 TPM 插件清单 %s: %s" % (target, error)) from error


def _publish_import(staging, dest, source_root, archives, previous, layout, converted, report, encoding):
    # The extracted directories use the identifiers reserved in this layout.
    # Another import into the same project must not change them mid-extraction.
    if read_archive_layout(dest) != previous:
        raise Xp3Error("解包期间项目的 XP3 清单已更改，请重新导入: %s" % dest)
    manifest = staging / ARCHIVE_LAYOUT_FILENAME
    manifest.write_bytes(layout.to_bytes())

    root = dest.resolve()
    owned = {archive_directory(name) for name in previous.archives} if previous else set()
    existing_names = {}
    if dest.exists():
        for path in dest.iterdir():
            existing_names.setdefault(_renpy_path_key(path.name), set()).add(path.name)
    for name in (manifest.name, STATE_FILENAME, TPM_MANIFEST_FILENAME):
        if existing_names.get(_renpy_path_key(name), set()) - {name}:
            raise Xp3Error("XP3 导入清单与已有资源冲突: %s" % (dest / name))
    moves = []
    for archive in archives:
        directory = archive.directory
        source = staging / directory
        target = dest / directory
        if (existing_names.get(_renpy_path_key(directory), set()) - {directory}
                or linked_directory(target) or target.resolve() != root / directory
                or (target.exists() and (directory not in owned or not target.is_dir()))):
            raise Xp3Error("XP3 归档目录与已有资源冲突: %s" % target)
        moves.append((source, target))

    try:
        moves.extend(stage_script_rewrites(staging, dest, layout, converted, report, encoding=encoding))
    except (OSError, ValueError) as error:
        raise Xp3Error("无法更新 XP3 脚本引用: %s" % error) from error
    tpm_manifest = _stage_tpm_manifest(staging, dest, source_root, layout, archives)
    if not dest.exists():
        staging.replace(dest)
        return
    moves.append((staging / STATE_FILENAME, dest / STATE_FILENAME))
    tpm_target = dest / TPM_MANIFEST_FILENAME
    if tpm_manifest is not None or tpm_target.exists():
        moves.append((tpm_manifest, tpm_target))

    backups = staging.parent / "previous"
    backups.mkdir()
    replaced = []
    published = []
    try:
        for index, (source, target) in enumerate(moves):
            if target.exists():
                backup = backups / str(index)
                target.replace(backup)
                replaced.append((backup, target))
            if source is not None:
                source.replace(target)
                published.append((target, source))
        manifest.replace(dest / ARCHIVE_LAYOUT_FILENAME)
    except BaseException as error:
        try:
            for target, source in reversed(published):
                target.replace(source)
            for backup, target in reversed(replaced):
                backup.replace(target)
        except OSError as rollback_error:
            raise _ImportRollbackError(
                "XP3 导入失败且无法完全回滚。已停止导入，备份保留在 %s。写入错误：%s。回滚错误：%s"
                % (backups, error, rollback_error)
            ) from rollback_error
        raise


def _extract_archive(archive, staging, result, progress):
    stem = archive.directory
    target_root = staging / stem
    target_root.mkdir()
    entries = archive.entries_by_path.values()
    converted = []
    for entry in entries:
        raw = archive.read_entry(entry)
        rel = entry.path
        if entry.ext in TLG_EXTS:
            png = decode_tlg_to_png(raw)
            if png is None:
                result.tlg_failed.append(f"{stem}/{rel}")
            else:
                converted.append(rel)
                rel = png_storage_name(rel)
                raw = png
                result.tlg_converted.append((f"{stem}/{entry.path}", f"{stem}/{rel}"))

        target = target_root / loose_entry_path(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        result.written_files += 1

        if progress is not None:
            message = f"{archive.source_name} / {entry.path}"
            progress(result.written_files, result.total_entries, message)

    return converted


def _import_batch(source, dest, archives, progress, *, encoding, primary, supports_archive_paths):
    previous, layout = _prepare_layout(dest, source, archives, primary)
    if layout.paths and not supports_archive_paths:
        raise Xp3Error("此项目的兼容层无法读取原始归档路径。请先将兼容层更新到当前模板版本，再导入游戏资源。")
    result = ImportResult(
        total_entries=sum(len(archive.entries_by_path) for archive in archives),
        archives=[archive.source_name for archive in archives],
        patches=[archive.source_name for archive in archives if archive.is_patch],
        script_report=ImportScriptReport(),
    )

    temp = Path(mkdtemp(prefix=".xp3-import-", dir=dest.parent))
    keep_backups = False
    try:
        staging = temp / "resources"
        staging.mkdir()
        converted = {archive.name: _extract_archive(archive, staging, result, progress)
                     for archive in archives}
        with _PUBLISH_LOCK:
            _publish_import(staging, dest, source.parent, archives, previous, layout, converted,
                            result.script_report, encoding)
    except _ImportRollbackError:
        keep_backups = True
        raise
    finally:
        if not keep_backups:
            shutil.rmtree(temp, ignore_errors=True)
    return result


def _merge_import_result(result, batch):
    result.total_entries += batch.total_entries
    result.written_files += batch.written_files
    for name in ("archives", "patches", "tlg_converted", "tlg_failed"):
        getattr(result, name).extend(getattr(batch, name))
    report, other = result.script_report, batch.script_report
    report.changed_scripts.extend(other.changed_scripts)
    report.restored_scripts.extend(other.restored_scripts)
    report.skipped_files.extend(other.skipped_files)
    report.renamed.update(other.renamed)
    report.total_replacements += other.total_replacements
    report.tlg_refs_updated |= other.tlg_refs_updated
    report.video_changed_scripts.extend(other.video_changed_scripts)
    report.video_restored_scripts.extend(other.video_restored_scripts)


def import_xp3(xp3_path: str, dest_dir: str,
               progress: Optional[Callable] = None, *, encoding: str = "auto",
               primary: Optional[bool] = None, associate_exe: bool = True,
               supports_archive_paths: bool = True) -> ImportResult:
    """Extract each XP3 into its own directory and process its resources.

    Pass progress(done, total, message) to report extraction progress.
    Use primary=False for an additional archive in a legacy flat project.
    With associate_exe=False, keep the selected XP3 and its patches.
    Selecting an EXE imports embedded and associated archives.
    Automatic patches are committed separately, with failures reported as warnings.
    Use supports_archive_paths=False to avoid writing a manifest for older runtimes.
    """
    dest = Path(os.path.abspath(dest_dir))
    with _open_import_archives(xp3_path, associate_exe=associate_exe) as (source, required, patches, warnings):
        is_exe = source.suffix.lower() == ".exe"
        result = ImportResult(
            dest=str(dest),
            config=_import_config(required, is_exe, encoding),
            warnings=list(map(str, warnings)),
            patch_warnings=warnings,
            script_report=ImportScriptReport(),
        )
        pending_entries = sum(len(archive.entries_by_path) for archive in required + patches)
        processed = 0
        callback_error = None

        def batch_progress(done, _total, message):
            nonlocal callback_error
            try:
                progress(processed + done, pending_entries, message)
            except _ARCHIVE_ERRORS as error:
                callback_error = error
                raise

        notify = batch_progress if progress is not None else None
        dest.parent.mkdir(parents=True, exist_ok=True)
        batch = _import_batch(source, dest, required, notify, encoding=encoding,
                              primary=False if required[0].is_patch else primary,
                              supports_archive_paths=supports_archive_paths)
        _merge_import_result(result, batch)
        processed = batch.total_entries
        committed = list(required)
        for archive in patches:
            try:
                config = _import_config([*committed, archive], is_exe, encoding)
                batch = _import_batch(source, dest, [archive], notify, encoding=encoding, primary=False,
                                      supports_archive_paths=supports_archive_paths)
            except _ARCHIVE_ERRORS as error:
                if isinstance(error, _ImportRollbackError) or error is callback_error:
                    raise
                warning = PatchImportWarning(archive.source_name, str(error))
                result.patch_warnings.append(warning)
                result.warnings.append(str(warning))
                if notify is not None:
                    notify(len(archive.entries_by_path), pending_entries, str(warning))
            else:
                committed.append(archive)
                result.config = config
                _merge_import_result(result, batch)
            processed += len(archive.entries_by_path)
        result.script_report.skipped_files = list(dict.fromkeys(result.script_report.skipped_files))
    return result
