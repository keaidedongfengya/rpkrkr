"""Win32 file operations used by the fstat plugin on Windows desktops."""

import ctypes as c
import os
from ctypes import wintypes as w


def get_attributes(path):
    get = c.windll.kernel32.GetFileAttributesW
    get.argtypes = (w.LPCWSTR,)
    get.restype = w.DWORD
    return get(path)


def set_attributes(path, attributes):
    set_flags = c.windll.kernel32.SetFileAttributesW
    set_flags.argtypes = (w.LPCWSTR, w.DWORD)
    set_flags.restype = w.BOOL
    return bool(set_flags(path, attributes))


def disk_space(path):
    """Report the drive's capacity, total free space and caller-available space."""
    get_space = c.WinDLL("kernel32", use_last_error=True).GetDiskFreeSpaceExW
    get_space.argtypes = (w.LPCWSTR, *(c.POINTER(c.c_ulonglong),) * 3)
    get_space.restype = w.BOOL
    available, capacity, free = (c.c_ulonglong() for _ in range(3))
    # The Win32 call accepts a directory. Boost's Windows backend queries the
    # volume containing the supplied path even if the leaf is a file.
    if not os.path.isdir(path):
        path = os.path.dirname(path)
    if not get_space(path, c.byref(available), c.byref(capacity), c.byref(free)):
        raise c.WinError(c.get_last_error())
    return capacity.value, free.value, available.value


def set_file_times(path, times, epoch):
    kernel = c.windll.kernel32
    open_file = kernel.CreateFileW
    open_file.argtypes = (w.LPCWSTR, w.DWORD, w.DWORD, c.c_void_p, w.DWORD, w.DWORD, w.HANDLE)
    open_file.restype = w.HANDLE
    set_times = kernel.SetFileTime
    set_times.argtypes = (w.HANDLE, *(c.POINTER(w.FILETIME),) * 3)
    set_times.restype = w.BOOL
    close = kernel.CloseHandle
    close.argtypes = (w.HANDLE,)
    close.restype = w.BOOL

    values = []
    for key in ("ctime", "atime", "mtime"):
        if key not in times:
            values.append(None)
            continue
        ticks = times[key] // 100 + epoch
        if not 0 <= ticks <= 0xffffffffffffffff:
            return False
        values.append(w.FILETIME(ticks & 0xffffffff, ticks >> 32))

    # FILE_WRITE_ATTRIBUTES, share read/write/delete, OPEN_EXISTING, support directories.
    handle = open_file(path, 0x100, 7, None, 3, 0x02000000, None)
    if handle in (None, c.c_void_p(-1).value):
        return False
    try:
        return bool(set_times(handle, *(c.byref(value) if value is not None else None for value in values)))
    finally:
        close(handle)


def get_display_name(path):
    class ShellFileInfo(c.Structure):
        _fields_ = (("icon", w.HICON), ("icon_index", c.c_int), ("attributes", w.DWORD),
                    ("display_name", w.WCHAR * 260), ("type_name", w.WCHAR * 80))

    get_info = c.windll.shell32.SHGetFileInfoW
    get_info.argtypes = (w.LPCWSTR, w.DWORD, c.POINTER(ShellFileInfo), w.UINT, w.UINT)
    get_info.restype = c.c_size_t
    info = ShellFileInfo()
    if get_info(path, 0, c.byref(info), c.sizeof(info), 0x200):  # SHGFI_DISPLAYNAME
        return info.display_name
    return None


def select_folder(owner, initial, root, title):
    callback_type = c.WINFUNCTYPE(c.c_int, w.HWND, w.UINT, w.LPARAM, w.LPARAM)

    class BrowseInfo(c.Structure):
        _fields_ = (("owner", w.HWND), ("root", c.c_void_p), ("display_name", w.LPWSTR),
                    ("title", w.LPCWSTR), ("flags", w.UINT), ("callback", callback_type),
                    ("parameter", w.LPARAM), ("image", c.c_int))

    shell = c.windll.shell32
    parse_path = shell.SHParseDisplayName
    parse_path.argtypes = (w.LPCWSTR, c.c_void_p, c.POINTER(c.c_void_p), w.ULONG, c.POINTER(w.ULONG))
    parse_path.restype = c.c_long
    browse = shell.SHBrowseForFolderW
    browse.argtypes = (c.POINTER(BrowseInfo),)
    browse.restype = c.c_void_p
    get_path = shell.SHGetPathFromIDListW
    get_path.argtypes = (c.c_void_p, w.LPWSTR)
    get_path.restype = w.BOOL
    send = c.windll.user32.SendMessageW
    send.argtypes = (w.HWND, w.UINT, w.WPARAM, w.LPARAM)
    send.restype = w.LPARAM
    ole = c.windll.ole32
    initialize = ole.CoInitializeEx
    initialize.argtypes = (c.c_void_p, w.DWORD)
    initialize.restype = c.c_long
    free = ole.CoTaskMemFree
    free.argtypes = (c.c_void_p,)
    free.restype = None

    initial_buffer = c.create_unicode_buffer(initial or "")

    @callback_type
    def on_browse(hwnd, message, _path, _parameter):
        if message == 1 and initial:  # BFFM_INITIALIZED
            send(hwnd, 0x467, 1, c.addressof(initial_buffer))  # BFFM_SETSELECTIONW
        return 0

    initialized = initialize(None, 2) >= 0  # COINIT_APARTMENTTHREADED
    root_id = c.c_void_p()
    chosen_id = None
    try:
        if root and parse_path(root, None, c.byref(root_id), 0, None) < 0:
            return None
        display = c.create_unicode_buffer(260)
        flags = 0x41 if initialized else 1  # BIF_RETURNONLYFSDIRS, optionally BIF_NEWDIALOGSTYLE.
        options = BrowseInfo(owner, root_id, c.cast(display, w.LPWSTR), title, flags, on_browse, 0, 0)
        chosen_id = browse(c.byref(options))
        path = c.create_unicode_buffer(260)
        return path.value if chosen_id and get_path(chosen_id, path) else None
    finally:
        free(chosen_id)
        free(root_id)
        if initialized:
            ole.CoUninitialize()
