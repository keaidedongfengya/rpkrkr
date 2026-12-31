"""Octet-backed var:// storage provided by varfile.dll."""

import re
from contextlib import contextmanager
from io import BytesIO

from . import PythonPlugin
from .tjs import NULL, BoundMethod, TjsArray, TjsClass, TjsObject, to_int


class VariantStorage:
    def __init__(self, tjs):
        self.tjs = tjs

    @staticmethod
    def _object(value):
        return value is not NULL and isinstance(value, (TjsObject, TjsClass, BoundMethod))

    def _parent(self, name):
        path = name.replace("\\", "/").partition("://")[2]
        domain, separator, rest = path.partition("/")
        if not separator:
            raise OSError("invalid path:" + path)
        if domain != ".":
            raise OSError("no such domain:" + domain)
        parts = []
        for component in rest.split("/"):
            if component and all(character == "." for character in component):
                depth = len(component) - 1
                if depth > len(parts):
                    raise OSError("invalid path:" + path)
                if depth:
                    del parts[-depth:]
            elif component:
                parts.append(component)
        if not parts or not rest.rsplit("/", 1)[-1].strip("."):
            parts.append("")
        *folders, key = parts
        parent = self.tjs.global_object
        for folder in folders:
            if not self._object(parent):
                raise FileNotFoundError(name)
            if isinstance(parent, TjsArray):
                number = re.match(r"[+-]?[0-9]+", folder)
                item = self.tjs.get_member(parent, to_int(number[0]) if number else 0)
                if item is not None:
                    parent = item
                    continue
            parent = self.tjs.get_member(parent, folder)
        if not self._object(parent):
            raise FileNotFoundError(name)
        return parent, key

    def _get(self, name):
        parent, key = self._parent(name)
        return self.tjs.get_member(parent, key) if key else parent

    def exists(self, name):
        try:
            return isinstance(self._get(name), bytes)
        except FileNotFoundError:
            return False

    def open(self, name):
        value = self._get(name)
        if not isinstance(value, bytes):
            raise FileNotFoundError("cannot open memfile:" + name)
        return BytesIO(value)

    @contextmanager
    def output(self, name):
        parent, key = self._parent(name)
        if not key:
            raise FileNotFoundError("cannot open memfile:" + name)
        with BytesIO() as stream:
            yield stream
            self.tjs.set_member(parent, key, stream.getvalue())

    @contextmanager
    def update(self, name, offset):
        parent, key = self._parent(name)
        if not key:
            raise FileNotFoundError("cannot open memfile:" + name)
        value = self.tjs.get_member(parent, key)
        with BytesIO(value if isinstance(value, bytes) else b"") as stream:
            stream.seek(offset)
            yield stream
            self.tjs.set_member(parent, key, stream.getvalue())

    def directory(self, name):
        parent = self._get(name)
        if not self._object(parent):
            raise FileNotFoundError(name)
        if isinstance(parent, TjsArray):
            return []  # TJS Array dispatch does not support EnumMembers.
        keys = parent.visible_keys() if isinstance(parent, TjsObject) else ()
        return [key for key in keys if isinstance(self.tjs.get_member(parent, key, ignore_property=True), bytes)]


def install(context):
    context.storage_media("var", VariantStorage(context.tjs))


PLUGINS = (PythonPlugin("varfile.dll", install),)
