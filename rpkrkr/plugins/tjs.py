"""TJS value types, conversions, and storage codecs available to Python plugins."""

from ..tjs.interp import (
    NULL, BoundMethod, GlobalProperty, NativeClass, NativeFunction, NativeObject, PropertyRef,
    TjsArray, TjsClass, TjsFunction, TjsObject, TjsRuntimeError, _utf16_units as utf16_units,
    strict_equal, to_bool, to_int, to_num, to_str,
)
from ..tjs.native_core import (
    _decode_tjs as decode_tjs, _file_storage_name as file_storage_name, _krkr_int32 as krkr_int32,
    _read_storage as read_storage, _to_plain as plain_tjs_value, _to_tjs_literal as format_tjs_literal,
)
from ..tjs.parser import TjsParseError
from ..tjs.structure import parse_text_structure

__all__ = [
    "NULL", "BoundMethod", "GlobalProperty", "NativeClass", "NativeFunction", "NativeObject", "PropertyRef",
    "TjsArray", "TjsClass", "TjsFunction", "TjsObject", "TjsParseError", "TjsRuntimeError",
    "strict_equal", "to_bool", "to_int", "to_num", "to_str", "utf16_units", "krkr_int32",
    "file_storage_name", "plain_tjs_value", "format_tjs_literal",
    "decode_tjs", "read_storage", "parse_text_structure",
    "is_array_index", "own_member_names", "is_hidden_member", "set_member_flags",
]


def is_array_index(value, key):
    """Check whether an Array interprets the key as a numeric index."""
    return isinstance(value, TjsArray) and value._index(key) is not None


def own_member_names(value, *, include_hidden=False):
    """Enumerate the value's own members using the TJS enumeration rules."""
    if isinstance(value, TjsClass):
        names = dict.fromkeys((*value.members, *value.methods, *value.properties))
        return [name for name in names if include_hidden or not is_hidden_member(value, name)]
    if value is NULL:
        raise TjsRuntimeError("Null object access")
    if isinstance(value, TjsObject):
        if value.invalid:
            raise TjsRuntimeError("Invalid object access")
        if isinstance(value, TjsArray) and not include_hidden:
            return []  # Array dispatch has no EnumMembers implementation.
        return value.keys() if include_hidden else value.visible_keys()
    if isinstance(value, NativeFunction) and value.members is not None:
        return list(value.members)
    return []


def is_hidden_member(value, key):
    """Return whether an object's own member is marked hidden."""
    return key in (value._hidden_members or ())


def set_member_flags(value, key, *, hidden, static=False):
    """Set EnumMembers visibility and, for class members, the static flag."""
    if isinstance(value, TjsObject):
        if hidden:
            value.hide_member(key)
        elif value._hidden_members is not None:
            value._hidden_members.discard(to_str(key))
    elif isinstance(value, TjsClass):
        key = to_str(key)
        for attribute, enabled in (("_hidden_members", hidden), ("_static_members", static)):
            names = getattr(value, attribute)
            if enabled:
                if names is None:
                    names = set()
                    setattr(value, attribute, names)
                names.add(key)
            elif names is not None:
                names.discard(key)
