"""Built-in adapter for the krmovie.dll entry point."""

from . import PythonPlugin


def install(context):
    context.export("VideoOverlay", context.tjs.get_global("VideoOverlay"))


PLUGINS = (PythonPlugin("krmovie.dll", install),)
