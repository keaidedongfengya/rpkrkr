"""Compatibility for calls to the Windows Script Host on unsupported hosts."""

from . import PythonPlugin
from .legacy_parsers import require


def install(context):
    if context.storage.supports_windows_host():
        from .windows_wsh import install as install_windows
        return install_windows(context)

    def skip_script(this, args):
        require(args, 2, "Scripts.execWSH")

    def skip_storage(this, args):
        require(args, 1, "Scripts.execStorageWSH")

    def skip_registration(this, args):
        require(args, 2, "Scripts.addProgId")

    context.method("Scripts.addProgId", skip_registration)
    context.method("Scripts.execWSH", skip_script)
    context.method("Scripts.execStorageWSH", skip_storage)


PLUGINS = (PythonPlugin("wsh.dll", install),)
