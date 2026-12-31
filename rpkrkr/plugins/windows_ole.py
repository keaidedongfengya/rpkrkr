"""Windows COM automation and ActiveX plugin registration."""

from contextlib import contextmanager
from threading import get_ident
from weakref import WeakSet

from .legacy_parsers import require
from .tjs import NULL, NativeClass, NativeFunction, TjsObject, TjsRuntimeError, to_bool, to_str
from .windows_com import (DISP_E_BADPARAMCOUNT, DISP_E_MEMBERNOTFOUND, DISP_E_PARAMNOTOPTIONAL, DISP_E_UNKNOWNNAME,
                          GET, IID_DISPATCH, METHOD, PUT, PUTREF, Apartment, Automation, ComError, add_ref, owned, release)
from .windows_typelib import connect_event, load_constants


class OleState:
    def __init__(self, pointer=None):
        self.pointer = pointer
        self.thread = get_ident()
        self.events = []

    def close(self):
        pointer, self.pointer = self.pointer, None
        events, self.events = self.events, []
        for event in events:
            event.close()
        release(pointer)

    def dispose(self):
        self.close()

    def __del__(self):
        if self.thread == get_ident():
            self.dispose()


class OleBindings:
    def __init__(self, automation):
        self.automation = automation
        self.tjs = automation.tjs
        self.instances = WeakSet()
        self.depth = 0
        self.ole = NativeClass("WIN32OLE")
        self.ole.methods.update(
            invoke=NativeFunction("invoke", lambda this, args: self._named(this, args, METHOD | GET)),
            get=NativeFunction("get", lambda this, args: self._named(this, args, GET)),
            set=NativeFunction("set", lambda this, args: self._named(this, args, PUT)),
            missing=NativeFunction("missing", self._missing),
            addEvent=NativeFunction("addEvent", self._add_event),
            getConstant=NativeFunction("getConstant", self._constants),
        )
        automation.wrap_dispatch = self.wrap
        automation.get_dispatch = self.get_pointer

    def bind(self, instance, state):
        self.instances.add(state)
        instance.set("_ole_state", state)
        self.tjs.enable_missing_member_calls(instance)
        self.tjs.on_invalidate(instance, lambda this: state.dispose())
        return instance

    def wrap(self, pointer):
        return self.bind(TjsObject(self.ole), OleState(pointer))

    @staticmethod
    def get_pointer(value):
        state = value.props.get("_ole_state") if isinstance(value, TjsObject) else None
        return state.pointer if isinstance(state, OleState) else None

    @contextmanager
    def active(self):
        self.depth += 1
        try:
            yield
        finally:
            self.depth -= 1

    def close(self):
        for state in tuple(self.instances):
            state.dispose()

    def _invoke(self, this, name, flags, args):
        pointer = self.get_pointer(this)
        if not pointer:
            raise ComError(DISP_E_MEMBERNOTFOUND, "COM object has no active dispatch")
        add_ref(pointer)
        with self.active(), owned(pointer):
            try:
                return self.automation.invoke(pointer, name, flags, args)
            except ComError as error:
                if flags == PUT and args and self.get_pointer(args[-1]) and error.code == DISP_E_MEMBERNOTFOUND:
                    return self.automation.invoke(pointer, name, PUTREF, args)
                raise

    def _named(self, this, args, flags):
        require(args, 2 if flags == PUT else 1, "WIN32OLE")
        if not isinstance(args[0], str):
            raise TjsRuntimeError("A COM member name must be a string")
        return self._invoke(this, args[0], flags, args[1:])

    def _missing(self, this, args):
        require(args, 3, "WIN32OLE.missing")
        write, name, slot = to_bool(args[0]), to_str(args[1]), args[2]
        if not self.get_pointer(this):
            return 0
        try:
            value = self.tjs.read_property_ref(slot, this) if write else None
            value = self._invoke(this, name, PUT if write else METHOD | GET, [value] if write else [])
        except ComError as error:
            if not write and error.code in (DISP_E_BADPARAMCOUNT, DISP_E_PARAMNOTOPTIONAL):
                value = NativeFunction(name, lambda target, params: self._invoke(this, name, METHOD | GET, params))
            elif error.code in (DISP_E_MEMBERNOTFOUND, DISP_E_UNKNOWNNAME):
                return 0
            else:
                raise
        if not write:
            self.tjs.write_property_ref(slot, value, this)
        return 1

    def _add_event(self, this, args):
        require(args, 1, "WIN32OLE.addEvent")
        name, target = to_str(args[0]), args[1] if len(args) > 1 else this
        pointer = self.get_pointer(this)
        if not pointer or not isinstance(target, TjsObject) or target is NULL:
            return
        connection = None
        with self.active():
            try:
                connection = connect_event(self.automation, pointer, name, target)
            except ComError as error:
                self.automation.log(str(error))
            if connection is not None:
                this.get("_ole_state").events.append(connection)
            else:
                self.automation.log("Cannot subscribe to COM event " + name)

    def _constants(self, this, args):
        target = args[0] if args else this
        pointer = self.get_pointer(this)
        if pointer and isinstance(target, TjsObject) and target is not NULL:
            with self.active():
                load_constants(self.automation, pointer, target)


def install(context):
    automation = Automation(context.tjs, context.storage.log)
    bindings = OleBindings(automation)
    apartment = None
    installed = True

    def get_apartment():
        nonlocal apartment
        if not installed:
            raise TjsRuntimeError("win32ole.dll is unloaded")
        if apartment is None:
            apartment = Apartment()
        return apartment

    def construct(this, args):
        require(args, 1, "WIN32OLE")
        name = to_str(args[0])
        pointer = None
        with bindings.active():
            try:
                host = get_apartment()
                pointer = host.create(host.class_id(name), IID_DISPATCH, 5)  # In-process or local server.
            except ComError as error:
                automation.log(str(error))
            bindings.bind(this, OleState(pointer))

    from .windows_activex import active_x_class

    bindings.ole.methods["WIN32OLE"] = NativeFunction("WIN32OLE", construct)
    context.export("WIN32OLE", bindings.ole)
    active_x = active_x_class(context, bindings, get_apartment)
    context.export("ActiveX", active_x)

    def uninstall():
        nonlocal apartment, installed
        if bindings.depth:
            return False
        with bindings.active():
            installed = False
            bindings.close()
            if apartment is not None:
                apartment.close()
                apartment = None
        return True

    return uninstall
