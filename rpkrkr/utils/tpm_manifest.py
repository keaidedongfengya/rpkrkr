"""Startup plugin metadata written by the XP3 importer."""

import json
from dataclasses import dataclass, field
from itertools import chain
from posixpath import basename

from .xp3 import Xp3Error, loose_entry_path
from .xp3_layout import canonical_archive_name


TPM_MANIFEST_FILENAME = "_rpkrkr_tpm_plugins.json"


def _tpm_paths(paths):
    if not isinstance(paths, (list, tuple)):
        raise ValueError("Expected a list of TPM paths")
    result = set()
    for path in paths:
        if not isinstance(path, str) or not path.casefold().endswith(".tpm"):
            raise ValueError(f"Invalid TPM path: {path!r}")
        try:
            normalized = loose_entry_path(path)
        except Xp3Error as error:
            raise ValueError(f"Invalid TPM path: {path!r}") from error
        if len(basename(normalized)) <= 4:
            raise ValueError(f"Invalid TPM path: {path!r}")
        result.add(normalized)
    return tuple(sorted(result))


@dataclass(frozen=True)
class TpmManifest:
    loose: tuple[str, ...] = ()
    archives: dict[str, tuple[str, ...]] = field(default_factory=dict)
    parent_loose: tuple[str, ...] = ()

    def __post_init__(self):
        object.__setattr__(self, "loose", _tpm_paths(self.loose))
        object.__setattr__(self, "parent_loose", _tpm_paths(self.parent_loose))
        archives = {}
        for name, paths in self.archives.items():
            entries = _tpm_paths(paths)
            if entries:
                archives[canonical_archive_name(name)] = entries
        object.__setattr__(self, "archives", archives)

    def plugin_names(self):
        paths = chain(self.loose, self.parent_loose, *self.archives.values())
        names = {}
        for name in sorted(map(basename, paths)):
            names.setdefault(name.casefold(), name)
        return tuple(names.values())

    def to_bytes(self):
        data = {"version": 1, "loose": self.loose, "archives": self.archives}
        if self.parent_loose:
            data["parent_loose"] = self.parent_loose
        return (json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")

    @classmethod
    def from_bytes(cls, raw):
        data = json.loads(raw)
        if not (isinstance(data, dict) and type(data.get("version")) is int and data["version"] == 1
                and isinstance(data.get("loose"), list) and isinstance(data.get("archives"), dict)):
            raise ValueError("Invalid or unsupported TPM plugin manifest")
        return cls(data["loose"], data["archives"], parent_loose=data.get("parent_loose", ()))


def read_tpm_manifest(root):
    try:
        return TpmManifest.from_bytes((root / TPM_MANIFEST_FILENAME).read_bytes())
    except FileNotFoundError:
        return TpmManifest()


def load_tpm_plugins(renpy, asset_root):
    path = "/".join(part for part in (asset_root.strip("/"), TPM_MANIFEST_FILENAME) if part)
    if not renpy.loadable(path):
        return ()
    open_file = getattr(renpy, "notl_file", None) or renpy.file
    with open_file(path) as stream:
        return TpmManifest.from_bytes(stream.read()).plugin_names()
