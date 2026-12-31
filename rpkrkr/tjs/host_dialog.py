"""Request data and host implementations for synchronous TJS dialogs."""

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class FileDialog:
    name: str
    directory: str
    title: str
    extension: str
    filters: tuple
    filter_index: int
    save: bool


@dataclass(frozen=True)
class TextInputDialog:
    caption: str
    prompt: str
    initial: str


@dataclass(frozen=True)
class FontSelectDialog:
    caption: str
    prompt: str
    sample: str
    face: str
    flags: int
    face_is_file: bool = False


def windows_select_file(options, hwnd=0):
    import ctypes as c
    from ctypes import wintypes as w

    class OpenFileName(c.Structure):
        _fields_ = (
            ("size", w.DWORD), ("owner", w.HWND), ("instance", w.HINSTANCE),
            ("filter", w.LPCWSTR), ("custom_filter", w.LPWSTR), ("custom_size", w.DWORD),
            ("filter_index", w.DWORD), ("file", w.LPWSTR), ("file_size", w.DWORD),
            ("file_title", w.LPWSTR), ("title_size", w.DWORD), ("directory", w.LPCWSTR),
            ("title", w.LPCWSTR), ("flags", w.DWORD), ("file_offset", w.WORD),
            ("extension_offset", w.WORD), ("extension", w.LPCWSTR), ("custom", w.LPARAM),
            ("hook", c.c_void_p), ("template", w.LPCWSTR), ("reserved", c.c_void_p),
            ("reserved_size", w.DWORD), ("extended_flags", w.DWORD),
        )

    name = c.create_unicode_buffer(32768)
    name.value = options.name[:len(name) - 1]
    request = OpenFileName()
    request.size = c.sizeof(request)
    request.owner = hwnd
    request.file = c.cast(name, w.LPWSTR)
    request.file_size = len(name)
    filters = [part for entry in options.filters for part in entry]
    if filters:
        request.filter = "\0".join(filters) + "\0\0"
    request.filter_index = options.filter_index
    request.directory = options.directory or None
    request.title = options.title or None
    request.extension = options.extension or None
    # Explorer, sizing, path must exist, no CWD change, hide read-only.
    request.flags = 0x80000 | 0x800000 | 0x800 | 0x8 | 0x4
    request.flags |= 0x2 if options.save else 0x1000
    comdlg = c.windll.comdlg32
    select = comdlg.GetSaveFileNameW if options.save else comdlg.GetOpenFileNameW
    select.argtypes = (c.POINTER(OpenFileName),)
    select.restype = w.BOOL
    if select(c.byref(request)):
        return name.value, request.filter_index
    return None


def sdl_select_file(options, sdl, window):
    import ctypes as c
    from threading import Event

    class Filter(c.Structure):
        _fields_ = (("name", c.c_char_p), ("pattern", c.c_char_p))

    callback_type = c.CFUNCTYPE(None, c.c_void_p, c.POINTER(c.c_char_p), c.c_int)
    completed = Event()
    result = None

    @callback_type
    def on_selection(_userdata, paths, index):
        nonlocal result
        try:
            if paths and paths[0]:
                result = os.fsdecode(paths[0]), index + 1
        finally:
            completed.set()

    create = sdl.SDL_CreateProperties
    create.restype = c.c_uint32
    destroy = sdl.SDL_DestroyProperties
    destroy.argtypes = (c.c_uint32,)
    pointers = sdl.SDL_SetPointerProperty
    pointers.argtypes = (c.c_uint32, c.c_char_p, c.c_void_p)
    pointers.restype = c.c_bool
    numbers = sdl.SDL_SetNumberProperty
    numbers.argtypes = (c.c_uint32, c.c_char_p, c.c_int64)
    numbers.restype = c.c_bool
    strings = sdl.SDL_SetStringProperty
    strings.argtypes = (c.c_uint32, c.c_char_p, c.c_char_p)
    strings.restype = c.c_bool
    show = sdl.SDL_ShowFileDialogWithProperties
    show.argtypes = (c.c_int, callback_type, c.c_void_p, c.c_uint32)
    show.restype = None
    pump = sdl.SDL_PumpEvents
    pump.restype = None

    def sdl_pattern(wildcards):
        return ";".join("*" if pattern in ("*", "*.*") else pattern.removeprefix("*.")
                        for pattern in wildcards.split(";"))

    entries = options.filters
    if 1 < options.filter_index <= len(entries):
        first = options.filter_index - 1
        order = (first, *range(first), *range(first + 1, len(entries)))
    else:
        order = tuple(range(len(entries)))
    filters = (Filter * len(entries))(*(Filter(entries[i][0].encode(), sdl_pattern(entries[i][1]).encode())
                                        for i in order))
    props = create()
    if not props:
        return None
    try:
        if window:
            pointers(props, b"SDL.filedialog.window", window)
        if entries:
            pointers(props, b"SDL.filedialog.filters", c.cast(filters, c.c_void_p))
            numbers(props, b"SDL.filedialog.nfilters", len(entries))
        location = options.name or options.directory
        if location:
            strings(props, b"SDL.filedialog.location", os.fsencode(location))
        if options.title:
            strings(props, b"SDL.filedialog.title", options.title.encode())
        show(int(options.save), on_selection, None, props)
        while not completed.wait(0.01):
            pump()
    finally:
        destroy(props)
    if result is None:
        return None
    path, index = result
    return path, order[index - 1] + 1 if 1 <= index <= len(order) else options.filter_index
