"""Link names for functionality already supplied by the host or importer."""

from . import PythonPlugin


def install(context):
    return None


PLUGINS = (
    # The native GUI already provides MenuItem and Window.menu.
    PythonPlugin("menu.dll", install),
    # KiriKiri Z loads the KAG parser from a DLL. The host installs it at boot.
    PythonPlugin("kagparser.dll", install),
    # WaveSoundBuffer already plays Ogg Vorbis through Ren'Py.
    PythonPlugin("wuvorbis.dll", install),
    # The importer has already converted TLG graphics to PNG.
    PythonPlugin("tlg.dll", install),
)

