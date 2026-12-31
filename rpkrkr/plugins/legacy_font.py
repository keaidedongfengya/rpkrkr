"""Private font registration using the imported font's SFNT names."""

import struct

from . import PythonPlugin
from .legacy_parsers import read_storage, require
from .tjs import TjsRuntimeError, to_str


def _font_faces(data, *, family_names=False):
    collection = data.startswith(b"ttcf")
    if collection:
        count = struct.unpack_from(">I", data, 8)[0]
        if not 1 <= count <= (len(data) - 12) // 4:
            raise ValueError("Invalid font collection")
        offsets = struct.unpack_from(">%dI" % count, data, 12)
    else:
        offsets = (0,)
    faces = []
    for face in offsets:
        if data[face:face + 4] not in (b"\0\1\0\0", b"OTTO", b"true", b"typ1"):
            raise ValueError("Invalid SFNT signature")
        tables = struct.unpack_from(">H", data, face + 4)[0]
        names = set()
        for table in range(face + 12, face + 12 + 16 * tables, 16):
            tag, _, offset, size = struct.unpack_from(">4sIII", data, table)
            if tag != b"name":
                continue
            if offset + size > len(data) or size < 6:
                raise ValueError("Invalid SFNT name table")
            _, count, strings = struct.unpack_from(">3H", data, offset)
            if 6 + count * 12 > size or strings > size:
                raise ValueError("Invalid SFNT name records")
            for record in range(offset + 6, offset + 6 + count * 12, 12):
                platform, encoding, _, kind, length, start = struct.unpack_from(">6H", data, record)
                codec = "utf-16-be" if platform in (0, 3) else "mac_roman" if (platform, encoding) == (1, 0) else None
                kinds = (1, 16) if family_names else (1, 4, 6, 16)
                if codec and kind in kinds and strings + start + length <= size:
                    first = offset + strings + start
                    name = data[first:first + length].decode(codec, "ignore").strip("\0 ")
                    if name:
                        names.add(name if family_names else name.casefold())
            break
        faces.append(names)
    return collection, faces


def install(context):
    def add_font(this, args):
        require(args, 1, "System.addFont")
        name = to_str(args[0])
        if not name or context.storage.find_storage(name) is None:
            return None
        try:
            collection, faces = _font_faces(read_storage(context, name))
        except TjsRuntimeError:
            return None
        except (ValueError, struct.error):
            return 0
        path = context.font_asset(name)
        if not path or not any(faces):
            return 0
        # Within a collection, an unqualified family resolves to its first face.
        selected = {}
        for index, aliases in enumerate(faces):
            variant = "%d@%s" % (index, path) if collection else path
            for alias in aliases:
                selected.setdefault(alias, variant)
        context.register_font_faces(selected)
        return len(faces)

    context.method("System.addFont", add_font)


PLUGINS = (PythonPlugin("addfont.dll", install),)
