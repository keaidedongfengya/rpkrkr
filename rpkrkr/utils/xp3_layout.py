"""Manifest shared by the XP3 importer and the game storage backend."""

import json
import posixpath
import unicodedata
from collections import Counter
from dataclasses import dataclass
from functools import cached_property

from .xp3 import Xp3Error, loose_entry_path, normalize_archive_name


ARCHIVE_LAYOUT_FILENAME = "_rpkrkr_xp3_layout.json"
ARCHIVE_PATHS_VERSION = 2
STARTUP_SCRIPTS = ("startup.tjs", "Initialize.tjs", "system/Initialize.tjs")


def canonical_archive_name(name: str) -> str:
    """Validate an XP3 or embedded XP3 filename and apply ASCII case folding."""
    if not isinstance(name, str) or "/" in name or "\\" in name:
        raise ValueError(f"Invalid XP3 filename: {name!r}")
    try:
        loose_entry_path(name)
        normalized = normalize_archive_name(name)
        if not normalized.endswith((".xp3", ".exe")) or normalized.startswith("."):
            raise ValueError(f"Invalid XP3 filename: {name!r}")
        directory = loose_entry_path(normalized[:-4])
    except Xp3Error as error:
        raise ValueError(f"Invalid XP3 filename: {name!r}") from error
    if directory == ARCHIVE_LAYOUT_FILENAME:
        raise ValueError(f"XP3 filename conflicts with the import manifest: {name!r}")
    return normalized


def archive_directory(name: str) -> str:
    return canonical_archive_name(name)[:-4]


def _original_archive_path(path: str) -> str:
    if not isinstance(path, str):
        raise ValueError(f"Invalid XP3 path: {path!r}")
    try:
        path = loose_entry_path(path)
    except Xp3Error as error:
        raise ValueError(f"Invalid XP3 path: {path!r}") from error
    canonical_archive_name(posixpath.basename(path))
    return path


@dataclass(frozen=True)
class ArchiveLayout:
    archives: tuple[str, ...]
    patches: tuple[str, ...] = ()
    primary: str | None = None
    # Storage identifiers name the unpacked directories. The optional paths
    # record where those archives were located relative to the original game.
    paths: tuple[tuple[str, str], ...] = ()

    def __post_init__(self):
        archives = tuple(canonical_archive_name(name) for name in self.archives)
        patches = tuple(canonical_archive_name(name) for name in self.patches)
        primary = canonical_archive_name(self.primary) if self.primary is not None else None
        keys = {unicodedata.normalize("NFC", name[:-4].lower()) for name in archives}
        if len(keys) != len(archives):
            raise ValueError("XP3 filenames collide in the Ren'Py resource index")
        if len(set(patches)) != len(patches) or not set(patches).issubset(archives):
            raise ValueError("Invalid automatic patches in XP3 manifest")
        if primary is not None and (primary not in archives or primary in patches):
            raise ValueError("Invalid primary archive in XP3 manifest")
        paths = {}
        for name, path in self.paths:
            name = canonical_archive_name(name)
            path = _original_archive_path(path)
            if name not in archives or name in paths or not path.lower().endswith(name[-4:]):
                raise ValueError(f"Invalid source path for XP3 archive: {name!r}")
            paths[name] = path
        if len({normalize_archive_name(paths.get(name, name)) for name in archives}) != len(archives):
            raise ValueError("Original XP3 paths collide in the import manifest")
        object.__setattr__(self, "archives", archives)
        object.__setattr__(self, "patches", patches)
        object.__setattr__(self, "primary", primary)
        object.__setattr__(self, "paths", tuple((name, paths[name]) for name in archives if name in paths))

    @cached_property
    def _paths(self):
        return dict(self.paths)

    def archive_path(self, name: str) -> str:
        return self._paths.get(name, name)

    @cached_property
    def _lookup(self):
        paths = {normalize_archive_name(self.archive_path(name)): name for name in self.archives}
        basenames = Counter(posixpath.basename(path) for path in paths)
        aliases = {posixpath.basename(path): name for path, name in paths.items()
                   if basenames[posixpath.basename(path)] == 1}
        aliases.update(paths)
        return aliases

    def resolve_archive(self, path: str | None) -> str | None:
        if not path or path[-4:].lower() not in (".xp3", ".exe") or "\0" in path:
            return None
        path = posixpath.normpath(path.replace("\\", "/"))
        if path.startswith(("/", "../")):
            return None
        return self._lookup.get(normalize_archive_name(path))

    def to_bytes(self) -> bytes:
        data = {"version": 1, "archives": self.archives, "patches": self.patches, "primary": self.primary}
        if self.paths:
            data.update(version=ARCHIVE_PATHS_VERSION, paths=dict(self.paths))
        return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    @classmethod
    def from_bytes(cls, raw: bytes) -> "ArchiveLayout":
        data = json.loads(raw)
        if not (isinstance(data, dict) and type(data.get("version")) is int
                and data["version"] in (1, ARCHIVE_PATHS_VERSION)
                and isinstance(data.get("archives"), list) and isinstance(data.get("patches"), list)
                and "primary" in data
                and (data["version"] == 1 or isinstance(data.get("paths"), dict))):
            raise ValueError("Invalid or unsupported XP3 import manifest")
        paths = data["paths"].items() if data["version"] == ARCHIVE_PATHS_VERSION else ()
        return cls(data["archives"], data["patches"], data["primary"], paths)


def read_archive_layout(root):
    """Read a project's unpacked manifest in the SDK importer."""
    try:
        raw = (root / ARCHIVE_LAYOUT_FILENAME).read_bytes()
    except FileNotFoundError:
        return None
    return ArchiveLayout.from_bytes(raw)


def load_archive_layout(renpy, asset_root):
    """Read the manifest from loose resources, an RPA, or other Ren'Py assets."""
    path = "/".join(part for part in (asset_root.strip("/"), ARCHIVE_LAYOUT_FILENAME) if part)
    if not renpy.loadable(path):
        return None
    open_file = getattr(renpy, "notl_file", None) or renpy.file
    with open_file(path) as stream:
        return ArchiveLayout.from_bytes(stream.read())


def find_startup_asset(renpy, asset_root):
    """Find the startup script in the selected project storage before auto paths exist."""
    layout = load_archive_layout(renpy, asset_root)
    parts = [asset_root.strip("/")] if asset_root.strip("/") else []
    if layout is not None and layout.primary is not None:
        parts.append(archive_directory(layout.primary))
    for script in STARTUP_SCRIPTS:
        path = "/".join((*parts, script))
        if renpy.loadable(path):
            return script, path
    return None
