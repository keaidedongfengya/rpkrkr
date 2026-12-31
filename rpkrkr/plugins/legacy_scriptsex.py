"""TJS object and structure helpers provided by scriptsEx.dll."""

from hashlib import md5

from . import PythonPlugin
from .legacy_parsers import require
from .tjs import (NULL, BoundMethod, GlobalProperty, NativeFunction, PropertyRef, TjsArray, TjsClass,
                  TjsFunction, TjsObject, TjsParseError, TjsRuntimeError, decode_tjs, krkr_int32,
                  is_array_index, is_hidden_member, own_member_names, parse_text_structure, read_storage,
                  set_member_flags, strict_equal, to_str, utf16_units)


_ENSURE = 0x200
_MUST_EXIST = 0x400
_IGNORE_PROPERTY = 0x800
_HIDDEN = 0x1000
_STATIC = 0x10000
_MISSING = object()


def _argument(args, index, default=None):
    return args[index] if len(args) > index else default


def _object(value):
    if isinstance(value, BoundMethod):
        value = value.func
    if not isinstance(value, (TjsObject, TjsClass, TjsFunction, NativeFunction, PropertyRef, GlobalProperty)):
        raise TjsRuntimeError("Object required")
    return value


def _context(value):
    obj = _object(value)
    if isinstance(value, BoundMethod):
        return value.this if value.this is not None else NULL
    if isinstance(obj, PropertyRef):
        return obj.instance if obj.instance is not None else NULL
    return obj if isinstance(obj, TjsObject) else NULL


def _fuzzy_search(args):
    text, pattern = (utf16_units(to_str(value)) for value in args[:2])
    errors = krkr_int32(args[2])
    bits = _argument(args, 3)
    bits = 7 if bits is None else krkr_int32(bits)
    length = len(pattern)
    if length >= 64 or errors < 0 or not 1 <= bits <= 16:
        raise TjsRuntimeError("Invalid Scripts.stringFuzzySearch parameters")
    if not text:
        return -3
    if not length:
        return 0
    if length > len(text):
        return -1
    if errors >= length:
        return 0
    char_mask = (1 << bits) - 1
    word_mask = (1 << (length + 1)) - 1
    masks = {}
    for index, unit in enumerate(pattern):
        key = ord(unit) & char_mask
        masks[key] = masks.get(key, word_mask) & ~(1 << index)
    states = [word_mask - 1] * (errors + 1)
    last = 1 << length
    for index, unit in enumerate(text):
        code = masks.get(ord(unit) & char_mask, word_mask)
        previous = states[0]
        states[0] = ((previous | code) << 1) & word_mask
        for distance in range(1, errors + 1):
            current = states[distance]
            states[distance] = ((previous & (current | code)) << 1) & word_mask
            previous = current
        if not states[-1] & last:
            return index + 1 - length
    return -1


def install(context):
    tjs = context.tjs
    storage = context.storage

    def member_error(key):
        message = tjs.message("TJSMemberNotFound", 'Member "%1" not found')
        return TjsRuntimeError(message.replace("%1", to_str(key), 1))

    def member_value(target, key, flags):
        obj = _object(target)
        if obj is NULL:
            raise TjsRuntimeError("Null object access")
        value = tjs.get_member(target, key, missing=_MISSING, ignore_property=bool(flags & _IGNORE_PROPERTY))
        if value is _MISSING:
            if flags & _MUST_EXIST or not isinstance(obj, (TjsObject, TjsArray)) or obj.cls is not None:
                raise member_error(key)
            return None
        return value

    def prop_get(this, args):
        return member_value(args[0], args[1], krkr_int32(_argument(args, 2, _MUST_EXIST)))

    def prop_set(this, args):
        target, key, value = args[:3]
        obj = _object(target)
        if obj is NULL:
            raise TjsRuntimeError("Null object access")
        flags = krkr_int32(_argument(args, 3, _ENSURE))
        indexed = is_array_index(obj, key)
        needs_member = bool(flags & _MUST_EXIST) if indexed else not flags & _ENSURE
        if needs_member and tjs.get_member(target, key, missing=_MISSING, ignore_property=True) is _MISSING:
            raise member_error(key)
        tjs.set_member(target, key, value, ignore_property=bool(flags & _IGNORE_PROPERTY))
        if indexed:
            return
        set_member_flags(obj, key, hidden=bool(flags & _HIDDEN), static=bool(flags & _STATIC))

    def same_structure(left, right, loose, seen):
        if isinstance(left, BoundMethod) or isinstance(right, BoundMethod):
            if getattr(left, "func", left) is getattr(right, "func", right):
                return True
        if strict_equal(left, right):
            return True
        if loose and isinstance(left, (int, float)) and isinstance(right, (int, float)):
            return float(left) == float(right)
        if left is NULL or right is NULL:
            return False
        pair = id(left), id(right)
        if pair in seen:
            return True
        if isinstance(left, TjsArray) and isinstance(right, TjsArray):
            tjs.require_valid(left)
            tjs.require_valid(right)
            seen.add(pair)
            return len(left.items) == len(right.items) and all(
                same_structure(a, b, loose, seen) for a, b in zip(left.items, right.items))
        if type(left) is TjsObject and type(right) is TjsObject and left.cls is None and right.cls is None:
            left_keys, right_keys = own_member_names(left), own_member_names(right)
            if loose:
                if len(left.props) != len(right.props):
                    return False
            elif set(left_keys) != set(right_keys):
                return False
            seen.add(pair)
            return all(same_structure(left.props[key], tjs.get_member(right, key), loose, seen)
                       for key in left_keys)
        return False

    def clone(value, parents):
        if isinstance(value, TjsArray) or type(value) is TjsObject and value is not NULL and value.cls is None:
            tjs.require_valid(value)
            if value in parents:
                return parents[value]
            result = TjsArray() if isinstance(value, TjsArray) else TjsObject()
            parents[value] = result
            try:
                if isinstance(value, TjsArray):
                    result.items.extend(clone(item, parents) for item in value.items)
                else:
                    for key in value.keys():
                        result.set(key, clone(value.props[key], parents))
                        if is_hidden_member(value, key):
                            result.hide_member(key)
            finally:
                del parents[value]
            return result
        # Custom methods that succeed report TJS_S_OK (0). The original only
        # takes their return value on TJS_S_TRUE (1), so ordinary methods run
        # for their side effects and the original object is returned.
        if value is not NULL and isinstance(value, (TjsObject, TjsClass, BoundMethod)):
            method = tjs.get_member(value, "clone")
            if hasattr(method, "call"):
                tjs.call_function(method, value, [])
        return value

    def foreach(this, args):
        value = _object(args[0])
        callback = args[1]
        if not hasattr(callback, "call"):
            raise TjsRuntimeError("Scripts.foreach requires a callable")
        keys = range(len(value.items)) if isinstance(value, TjsArray) else own_member_names(value)
        if isinstance(value, TjsArray):
            tjs.require_valid(value)
        for key in keys:
            item = tjs.get_member(value, key, ignore_property=True)
            result = tjs.call_function(callback, this, [key, item, *args[2:]])
            if result is not None:
                return result

    def hash_octet(this, args):
        if not isinstance(args[0], bytes):
            raise TjsRuntimeError("Scripts.getMD5HashString requires an octet")
        return md5(args[0], usedforsecurity=False).hexdigest()

    def eval_storage(this, args):
        name = to_str(args[0])
        if storage.host_storage_unavailable(name):
            return None
        try:
            raw = read_storage(storage, name, _argument(args, 1))
        except (OSError, KeyError) as error:
            raise TjsRuntimeError("Cannot find script storage " + name) from error
        try:
            scripts = tjs.get_global("Scripts")
            source = decode_tjs(raw, to_str(scripts.get("textEncoding")))
            array, _ = parse_text_structure("(const)[" + source + "\n]", name)
        except (UnicodeError, TjsParseError) as error:
            raise TjsRuntimeError(str(error)) from error
        return array.items[0] if array.items else None

    methods = {
        "getObjectKeys": (1, lambda this, args: TjsArray(sorted(own_member_names(_object(args[0])), key=utf16_units))),
        "getObjectCount": (1, lambda this, args: len(own_member_names(_object(args[0]), include_hidden=True))),
        "getObjectContext": (1, lambda this, args: _context(args[0])),
        "isNullContext": (1, lambda this, args: _context(args[0]) is NULL),
        "equalStruct": (2, lambda this, args: same_structure(args[0], args[1], False, set())),
        "equalStructNumericLoose": (2, lambda this, args: same_structure(args[0], args[1], True, set())),
        "foreach": (2, foreach),
        "getMD5HashString": (1, hash_octet),
        "clone": (1, lambda this, args: clone(args[0], {})),
        "propGet": (2, prop_get),
        "propSet": (3, prop_set),
        "safeEvalStorage": (1, eval_storage),
        "stringFuzzySearch": (3, lambda this, args: _fuzzy_search(args)),
        "rehash": (0, lambda this, args: None),  # Python's own dictionaries manage their tables.
    }

    def checked(name, minimum, method):
        def call(this, args):
            require(args, minimum, "Scripts." + name)
            return method(this, args)
        return call

    for name, (minimum, method) in methods.items():
        context.method("Scripts." + name, checked(name, minimum, method), static=True)

    for name, flag in (("MemberEnsure", _ENSURE), ("MemberMustExist", _MUST_EXIST), ("IgnoreProp", _IGNORE_PROPERTY),
                       ("HiddenMember", _HIDDEN), ("StaticMember", _STATIC)):
        context.constant("Scripts.pf" + name, flag)


PLUGINS = (PythonPlugin("scriptsex.dll", install),)
