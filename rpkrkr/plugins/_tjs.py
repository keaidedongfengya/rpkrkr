"""The supported interpreter operations used by Python plugins."""

from ..tjs.interp import NULL, TjsObject


class PluginTjs:
    """Keep interpreter dispatch and value handling on the host side."""

    def __init__(self, interpreter, activity):
        self._interpreter = interpreter
        self._activity = activity

    @property
    def global_object(self):
        return self._interpreter.globals

    def get_global(self, name):
        return self._interpreter.get_global(name)

    def get_member(self, obj, name, *, missing=None, ignore_property=False):
        return self._interpreter.get_member(obj, name, missing=missing, ignore_property=ignore_property)

    def set_member(self, obj, name, value, *, ignore_property=False):
        return self._interpreter.set_member(obj, name, value, ignore_property=ignore_property)

    def class_instance_names(self, obj):
        return self._interpreter.class_instance_names(obj)

    def is_instance(self, obj, name):
        return (isinstance(obj, TjsObject) and obj is not NULL and not obj.invalid
                and name in self.class_instance_names(obj))

    def require_valid(self, obj):
        self._interpreter._check_object(obj)

    def message(self, key, default=None):
        return self._interpreter.messages.get(key, default)

    def construct(self, cls, args, *, resolve_name=True):
        if resolve_name and isinstance(cls, str):
            cls = self.get_global(cls)
        with self._activity():
            return self._interpreter.construct(cls, args)

    def call_function(self, func, this, args, *, result_required=True):
        with self._activity():
            return self._interpreter.call_function(func, this, args, result_required=result_required)

    def invoke(self, func, this, args):
        """Call the supplied closure directly with its existing result semantics."""
        with self._activity():
            return func.call(self._interpreter, this, args)

    def call_class_method(self, cls, name, this, args, *, resolve_name=True):
        """Call a defined native instance method, bypassing instance overrides."""
        if resolve_name and isinstance(cls, str):
            cls = self.get_global(cls)
        return self.invoke(cls.methods[name], this, args)

    def set_class_property(self, cls, name, this, value, *, resolve_name=True):
        """Use a defined native property's setter, bypassing instance overrides."""
        if resolve_name and isinstance(cls, str):
            cls = self.get_global(cls)
        return self.invoke(cls.properties[name][1], this, [value])

    def read_property_ref(self, value, context=None):
        return self._interpreter.read_property_ref(value, context)

    def write_property_ref(self, ref, value, context=None):
        return self._interpreter.write_property_ref(ref, value, context)

    def on_invalidate(self, obj, handler):
        """Give a plugin-owned TJS object a native cleanup handler."""
        obj._native_invalidate = handler

    def enable_missing_member_calls(self, obj):
        """Allow the object to handle calls to members supplied by its missing hook."""
        obj._call_missing = True
