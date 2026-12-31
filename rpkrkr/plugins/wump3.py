"""Adapter for the legacy wump3.dll wave unpacker."""

from . import PythonPlugin


def install(context):
    # The unpacker adds an MP3 decoder, with no TJS exports. WaveSoundBuffer
    # already uses Ren'Py's decoder, so linking only needs the plugin lifecycle.
    return None


PLUGINS = (PythonPlugin("wump3.dll", install),)
