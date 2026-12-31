"""TJS entry points for Windows-only plugin functionality on other platforms."""

from . import PythonPlugin
from .legacy_parsers import require
from .tjs import NULL, NativeClass, NativeFunction, TjsObject, TjsRuntimeError


def _ignore(this, args):
    return None


def _off(this, args):
    return 0


def install_ole(context):
    if context.storage.supports_windows_host():
        from .windows_ole import install
        return install(context)

    def construct(this, args):
        require(args, 1, "OLE constructor")

    ole = NativeClass("WIN32OLE")
    control = NativeClass("ActiveX")
    control.bases.append(ole)
    for cls in (ole, control):
        cls.methods[cls.name] = NativeFunction(cls.name, construct)
    for name in ("invoke", "set", "get", "addEvent", "getConstant"):
        ole.methods[name] = NativeFunction(name, _ignore)
    ole.methods["missing"] = NativeFunction("missing", _off)
    for name in ("setPos", "setSize", "setExternalUI"):
        control.methods[name] = NativeFunction(name, _ignore)
    disabled = NativeFunction("(getter)", _off)
    ignore = NativeFunction("(setter)", _ignore)
    control.properties["isValidWindow"] = (disabled, None)
    for name in ("left", "top", "width", "height", "visible"):
        control.properties[name] = (disabled, ignore)
    context.export("WIN32OLE", ole)
    context.export("ActiveX", control)


def install_messenger(context):
    if context.storage.supports_windows_host():
        from .windows_messenger import install
        return install(context)
    context.property("Window.messageEnable", _off, _ignore)
    context.property("Window.storeHWND", lambda this, args: "", _ignore)
    context.method("Window.registerUserMessageReceiver", _off)
    context.method("Window.sendUserMessage", _ignore)
    context.method("Window.sendMessage", _ignore)


def install_clipboard(context):
    if context.storage.supports_windows_host():
        from .windows_clipboard import install
        return install(context)
    context.export("cbfBitmap", 2)
    context.export("cbfTJS", 3)
    context.property("Clipboard.asTJS", _ignore, _ignore, static=True)
    context.property("Window.clipboardWatchEnabled", _off, _ignore)
    context.method("Clipboard.getAsBitmap", _off, static=True)
    context.method("Clipboard.setAsBitmap", _ignore, static=True)

    def set_multiple(this, args):
        require(args, 1, "Clipboard.setMultipleData")
        data = args[0]
        if not isinstance(data, TjsObject) or data is NULL:
            raise TjsRuntimeError("Clipboard.setMultipleData requires a dictionary")
        if data.has("text"):
            clipboard = context.tjs.get_global("Clipboard")
            context.tjs.set_member(clipboard, "asText", data.get("text"))

    context.method("Clipboard.setMultipleData", set_multiple, static=True)


PLUGINS = (
    PythonPlugin("win32ole.dll", install_ole),
    PythonPlugin("messenger.dll", install_messenger),
    PythonPlugin("clipboardex.dll", install_clipboard),
)
