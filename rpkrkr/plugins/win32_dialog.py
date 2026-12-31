"""KiriKiri WIN32Dialog support with native and portable dialog hosts."""

from itertools import count
from struct import Struct, calcsize, pack, unpack_from
from weakref import WeakKeyDictionary, WeakValueDictionary

from . import PythonPlugin
from ._win32_dialog_constants import NATIVE_CONSTANTS
from .tjs import NULL, NativeClass, NativeFunction, TjsArray, TjsObject, TjsRuntimeError, to_bool, to_int, to_num, to_str
from ..tjs.host_dialog import TextInputDialog
from ..tjs.portable_dialog import PortableColorDialog, PortableDialog, PortablePropertySheet, class_name as _classname
from ..tjs.win32_dialog_host import (
    WindowsDialog, choose_color, common_controls, dialog_template, load_dialog_resource,
    message_box, property_sheet, pump_windows_messages,
)


_COMMON = dict(helpID=0, exStyle=0, style=0, x=0, y=0, cx=0, cy=0, windowClass=0, title="")
_HEADER = dict(_COMMON, menu=0, dlgItems=0, pointSize=9, weight=400, italic=0, charset=1, typeFace="")
_ITEM = dict(_COMMON, id=-1)
_MESSAGES = dict(
    BM_GETCHECK=0xf0, BM_SETCHECK=0xf1, BM_GETSTATE=0xf2,
    BM_CLICK=0xf5, LB_ADDSTRING=0x180, LB_INSERTSTRING=0x181, LB_DELETESTRING=0x182, LB_RESETCONTENT=0x184,
    LB_SETSEL=0x185, LB_GETSEL=0x187, LB_GETCURSEL=0x188, LB_GETCOUNT=0x18b,
    LB_GETTOPINDEX=0x18e, LB_SETTOPINDEX=0x197, LB_SETCURSEL=0x186, LB_SETITEMHEIGHT=0x1a0,
    LB_GETITEMDATA=0x199, LB_SETITEMDATA=0x19a, LB_GETITEMHEIGHT=0x1a1,
    CB_ADDSTRING=0x143, CB_DELETESTRING=0x144, CB_RESETCONTENT=0x14b, CB_GETCOUNT=0x146, CB_GETCURSEL=0x147,
    CB_SETCURSEL=0x14e, EM_SETSEL=0xb1, EM_SCROLLCARET=0xb7, EM_SETREADONLY=0xcf,
    TBM_GETPOS=0x400, TBM_SETPOS=0x405, TBM_SETRANGEMIN=0x407, TBM_SETRANGEMAX=0x408,
    TBM_SETTICFREQ=0x414, SBM_GETPOS=0xe1, LVM_DELETEALLITEMS=0x1009, LVM_DELETECOLUMN=0x101c,
    LVM_GETITEMCOUNT=0x1004, LVM_DELETEITEM=0x1008, LVM_GETNEXTITEM=0x100c,
    LVM_GETCOLUMNWIDTH=0x101d, LVM_SETCOLUMNWIDTH=0x101e, LVM_GETITEMSTATE=0x102c,
    LVM_GETSELECTEDCOUNT=0x1032,
    CBEM_DELETEITEM=0x144, CBEM_INSERTITEMW=0x40b, CBEM_SETITEMW=0x40c, CBEM_GETITEMW=0x40d,
    PBM_SETPOS=0x402, PBM_DELTAPOS=0x403, PBM_SETSTEP=0x404, PBM_STEPIT=0x405,
    PBM_SETRANGE32=0x406, PBM_GETPOS=0x408,
    TCM_GETITEMCOUNT=0x1304, TCM_DELETEITEM=0x1308, TCM_DELETEALLITEMS=0x1309,
    TCM_GETCURSEL=0x130b, TCM_SETCURSEL=0x130c, TCM_GETCURFOCUS=0x132f, TCM_SETCURFOCUS=0x1330,
)
_CONSTANTS = dict(
    _MESSAGES, IDOK=1, IDCANCEL=2, IDABORT=3, IDRETRY=4, IDIGNORE=5, IDYES=6,
    IDNO=7, IDCLOSE=8, IDHELP=9, WM_INITDIALOG=0x110, WM_COMMAND=0x111, WM_CLOSE=0x10,
    WM_SIZE=5, WM_HSCROLL=0x114, WM_VSCROLL=0x115, WM_NOTIFY=0x4e, GWL_STYLE=-16,
    GWL_EXSTYLE=-20, FW_NORMAL=400, FW_BOLD=700, DS_MODALFRAME=0x80, DS_SETFONT=0x40,
    DS_SHELLFONT=0x48, DS_CENTER=0x800, WS_OVERLAPPEDWINDOW=0xcf0000,
    WS_POPUP=0x80000000, WS_CHILD=0x40000000, WS_VISIBLE=0x10000000, WS_DISABLED=0x08000000,
    WS_CAPTION=0xc00000, WS_BORDER=0x800000, WS_DLGFRAME=0x400000, WS_VSCROLL=0x200000,
    WS_HSCROLL=0x100000, WS_SYSMENU=0x80000, WS_THICKFRAME=0x40000, WS_GROUP=0x20000,
    WS_TABSTOP=0x10000, WS_MINIMIZEBOX=0x20000, WS_MAXIMIZEBOX=0x10000,
    WS_EX_DLGMODALFRAME=1, WS_EX_ACCEPTFILES=0x10, WS_EX_TOOLWINDOW=0x80,
    WS_EX_WINDOWEDGE=0x100, WS_EX_CLIENTEDGE=0x200, WS_EX_APPWINDOW=0x40000,
    BS_PUSHBUTTON=0, BS_DEFPUSHBUTTON=1, BS_CHECKBOX=2, BS_AUTOCHECKBOX=3,
    BS_RADIOBUTTON=4, BS_GROUPBOX=7, BS_AUTORADIOBUTTON=9, BS_FLAT=0x8000,
    BN_CLICKED=0, ES_LEFT=0, ES_MULTILINE=4, ES_AUTOVSCROLL=0x40, ES_AUTOHSCROLL=0x80,
    ES_NOHIDESEL=0x100, ES_READONLY=0x800, ES_WANTRETURN=0x1000,
    SS_LEFT=0, SS_CENTER=1, SS_RIGHT=2, SS_ICON=3, SS_BITMAP=0xe,
    SS_CENTERIMAGE=0x200, SS_SUNKEN=0x1000, LBS_NOTIFY=1, LBS_MULTIPLESEL=8,
    LBS_OWNERDRAWFIXED=0x10, LBS_OWNERDRAWVARIABLE=0x20, LBS_HASSTRINGS=0x40, CBS_DROPDOWN=2, CBS_DROPDOWNLIST=3,
    TBS_HORZ=0, TBS_AUTOTICKS=1, ICC_LISTVIEW_CLASSES=1, ICC_USEREX_CLASSES=0x200, CBEIF_TEXT=1,
    BUTTON=0x80, EDIT=0x81, STATIC=0x82, LISTBOX=0x83,
    SCROLLBAR=0x84, COMBOBOX=0x85, TRACKBAR="msctls_trackbar32",
    HEADER="SysHeader32", LINK="SysLink", LISTVIEW="SysListView32", TREEVIEW="SysTreeView32",
    TABCONTROL="SysTabControl32", IPADDRESS="SysIPAddress32", PAGESCROLLER="SysPager",
    ANIMATE="SysAnimate32", MONTHCAL="SysMonthCal32", DATETIMEPICK="SysDateTimePick32",
    COMBOBOXEX="ComboBoxEx32", NATIVEFONTCTL="NativeFontCtl", TOOLBAR="ToolbarWindow32",
    REBAR="ReBarWindow32", TOOLTIPS="tooltips_class32", STATUS="msctls_statusbar32",
    UPDOWN="msctls_updown32", PROGRESS="msctls_progress32", HOTKEY="msctls_hotkey32",
    TCM_GETITEM=0x133c, TCM_SETITEM=0x133d, TCM_INSERTITEM=0x133e, LVM_INSERTCOLUMNW=0x1061, SIZEOF_TC_ITEMHEADER=24,
    SIZEOF_TC_ITEM=28, TCIF_TEXT=1, TCIF_IMAGE=2, TCIF_RTLREADING=4, TCIF_PARAM=8, TCIF_STATE=16,
    SB_HORZ=0, SB_VERT=1, SB_CTL=2, SB_BOTH=3, WM_DRAWITEM=0x2b, WM_SETREDRAW=0xb,
    WM_CTLCOLORBTN=0x135, WM_CTLCOLOREDIT=0x133, WM_CTLCOLORSTATIC=0x138,
    ODS_SELECTED=1, ODS_GRAYED=2, ODS_DISABLED=4, ODS_CHECKED=8, ODS_FOCUS=16,
    ODA_DRAWENTIRE=1, ODA_SELECT=2, ODA_FOCUS=4, BS_OWNERDRAW=11,
    WHITE_BRUSH=0, LTGRAY_BRUSH=1, GRAY_BRUSH=2, DKGRAY_BRUSH=3, BLACK_BRUSH=4, NULL_BRUSH=5,
    ICC_TAB_CLASSES=8, ICC_PROGRESS_CLASS=32, ICC_STANDARD_CLASSES=0x4000, EN_CHANGE=0x300,
    MB_OK=0, MB_OKCANCEL=1, MB_ABORTRETRYIGNORE=2, MB_YESNOCANCEL=3, MB_YESNO=4, MB_RETRYCANCEL=5,
    MB_ICONERROR=0x10, MB_ICONQUESTION=0x20, MB_ICONWARNING=0x30, MB_ICONINFORMATION=0x40,
)
_SHEET_MESSAGES = {name: 0x400 + value for name, value in (
    ("SETCURSEL", 101), ("CHANGED", 104), ("CANCELTOCLOSE", 107), ("QUERYSIBLINGS", 108),
    ("UNCHANGED", 109), ("APPLY", 110), ("SETWIZBUTTONS", 112), ("PRESSBUTTON", 113),
    ("SETCURSELID", 114), ("GETTABCONTROL", 116), ("GETCURRENTPAGEHWND", 118),
    ("SETTITLE", 120), ("SETFINISHTEXT", 121), ("SETHEADERTITLE", 126), ("SETHEADERSUBTITLE", 128),
    ("HWNDTOINDEX", 129), ("INDEXTOHWND", 130), ("PAGETOINDEX", 131), ("INDEXTOPAGE", 132),
    ("IDTOINDEX", 133), ("INDEXTOID", 134), ("GETRESULT", 135), ("RECALCPAGESIZES", 136),
)}
_CONSTANTS.update({"PSM_" + name: value for name, value in _SHEET_MESSAGES.items()})
_CONSTANTS.update({"PSN_" + name: (-200 - offset) & 0xffffffff for name, offset in (
    ("SETACTIVE", 0), ("KILLACTIVE", 1), ("APPLY", 2), ("RESET", 3), ("HELP", 5),
    ("WIZBACK", 6), ("WIZNEXT", 7), ("WIZFINISH", 8), ("QUERYCANCEL", 9), ("GETOBJECT", 10),
    ("TRANSLATEACCELERATOR", 12), ("QUERYINITIALFOCUS", 13),
)})
_CONSTANTS.update(PSNRET_NOERROR=0, PSNRET_INVALID=1, PSNRET_INVALID_NOCHANGEPAGE=2,
                  PSNRET_MESSAGEHANDLED=3, PSBTN_BACK=0, PSBTN_NEXT=1, PSBTN_FINISH=2,
                  PSBTN_OK=3, PSBTN_APPLYNOW=4, PSBTN_CANCEL=5, PSBTN_HELP=6,
                  PSWIZB_BACK=1, PSWIZB_NEXT=2, PSWIZB_FINISH=4, PSWIZB_DISABLEDFINISH=8,
                  TCN_SELCHANGE=(-551) & 0xffffffff, TCN_SELCHANGING=(-552) & 0xffffffff)
_SHEET_NAMES = {value: name for name, value in _SHEET_MESSAGES.items()}
_CONTROL_MESSAGES = {
    "button": {value for key, value in _MESSAGES.items() if key.startswith("BM_")},
    "listbox": {value for key, value in _MESSAGES.items() if key.startswith("LB_")},
    "combobox": {value for key, value in _MESSAGES.items() if key.startswith("CB_")},
    "comboboxex32": {value for key, value in _MESSAGES.items() if key.startswith(("CB_", "CBEM_"))},
    "edit": {value for key, value in _MESSAGES.items() if key.startswith("EM_")},
    "scrollbar": {value for key, value in _MESSAGES.items() if key.startswith("SBM_")},
    "systabcontrol32": {value for key, value in _MESSAGES.items() if key.startswith("TCM_")},
    "syslistview32": {value for key, value in _MESSAGES.items() if key.startswith("LVM_")},
    "msctls_trackbar32": {value for key, value in _MESSAGES.items() if key.startswith("TBM_")},
    "msctls_progress32": {value for key, value in _MESSAGES.items() if key.startswith("PBM_")},
}
_NAMES = ("onInit", "onCommand", "onSize", "onHScroll", "onVScroll", "onNotify", "onClose",
          "onDrawItem", "onCtrlColorButton", "onCtrlColorEdit", "onCtrlColorStatic")
_LVITEM = Struct("<IiiIIIiiii")
_LVCOLUMN = Struct("<IiiIiiii")
_LVITEM_MESSAGES = {0x104b, 0x104c, 0x104d, 0x1073, 0x1074, 0x102b}
_LVCOLUMN_MESSAGES = {0x105f, 0x1060, 0x1061}


class _Address:
    def __init__(self, value):
        self.value = value
        self.data = value.encode("utf-16-le", "surrogatepass") + b"\0\0" if isinstance(value, str) else value


def _args(args, count, name):
    if len(args) < count:
        raise TjsRuntimeError("WIN32Dialog." + name + " requires " + str(count) + " argument(s)")
    return args


def _dict(**values):
    result = TjsObject()
    for k, v in values.items():
        result.set(k, v)
    return result


def not_open():
    raise TjsRuntimeError("Dialog not opened.")


class _Dialog:
    def __init__(self, owner):
        self.owner = owner
        self.template = None
        self.header = self.items = None
        self.modeless = False
        self.native = None
        self.portable = None
        self.progress = None
        self.icon = (None, None, None)
        self.sheet_session = None
        self.sheet_index = None

    @property
    def opened(self):
        return self.native is not None or self.portable is not None or self.sheet_session is not None

    def close(self, result, *, quiet=False):
        if self.native is not None:
            self.native.close(result, quiet=quiet)
        if isinstance(self.sheet_session, PortablePropertySheet):
            if quiet:
                self.sheet_session.result = result
            else:
                self.sheet_session.cancel()
        elif self.portable is not None:
            self.portable.result = result


def install(context):
    tjs = context.tjs
    storage = context.storage
    windows = storage.supports_windows_host()
    dialogs = WeakKeyDictionary()
    active = set()
    cls = NativeClass("WIN32Dialog")
    bitmaps = WeakKeyDictionary()
    blobs = WeakKeyDictionary()
    handles = WeakValueDictionary()
    addresses = {}
    live_addresses = WeakValueDictionary()
    next_handle = count(0x20000000)
    # Managed tokens fit into the 32-bit fields used by imported scripts.
    # The host builds a separate pointer-sized structure before a native call.
    pointer_size = 4
    next_address = 0x40000000
    sheets = {}

    def method(name, callback, static=False):
        (cls.static_methods if static else cls.methods)[name] = NativeFunction(name, context.callback(callback))

    def state(this):
        result = dialogs.get(this)
        if result is None:
            raise TjsRuntimeError("WIN32Dialog constructor has not been called")
        return result

    def construct(this, args):
        if this in dialogs and state(this).opened:
            raise TjsRuntimeError("WIN32Dialog is already open")
        dialogs[this] = _Dialog(args[0] if args and args[0] is not None and args[0] is not NULL else None)
        tjs.on_invalidate(this, lambda obj: state(obj).close(-1, quiet=True))

    def fire(this, name, *args):
        owner = state(this).owner or this
        callback = tjs.get_member(owner, name, missing=None)
        if hasattr(callback, "call"):
            return tjs.call_function(callback, owner, list(args))

    def template_class(name, defaults):
        sub = NativeClass(name)
        sub.fields.update(defaults)

        def store(this, args):
            source = _args(args, 1, "store")[0]
            if not isinstance(source, TjsObject) or source is NULL or source.invalid:
                raise TjsRuntimeError("WIN32Dialog." + name + ".store requires a Dictionary")
            for key, default in defaults.items():
                value = tjs.get_member(source, key, missing=None)
                if value is None:
                    continue
                if key in ("windowClass", "menu", "title"):
                    value = value if type(value) is int else to_str(value)
                else:
                    value = to_str(value) if isinstance(default, str) else to_int(value)
                tjs.set_member(this, key, value)

        sub.methods["store"] = NativeFunction("store", context.callback(store))
        cls.members[name] = sub

    template_class("Header", _HEADER)
    template_class("Items", _ITEM)

    bitmap = NativeClass("Bitmap")

    def make_bitmap(this, args):
        source = _args(args, 1, "Bitmap")[0]
        context.layer_snapshot(source)
        bitmaps[this] = source
        tjs.on_invalidate(this, lambda obj: bitmaps.pop(obj, None))

    bitmap.methods["Bitmap"] = NativeFunction("Bitmap", context.callback(make_bitmap))
    cls.members["Bitmap"] = bitmap

    brushes = WeakKeyDictionary()
    brush = NativeClass("SolidBrush")

    def delete_brush(handle):
        if handle:
            from ctypes import windll, wintypes as W
            from ..tjs.window_host import _bind
            _bind(windll.gdi32, "DeleteObject", W.BOOL, W.HANDLE)(handle)

    def make_brush(this, args):
        from weakref import finalize

        color = to_int(_args(args, 1, "SolidBrush")[0])
        handle = 0
        if windows:
            from ctypes import windll, wintypes as W
            from ..tjs.window_host import _bind
            rgb = ((color & 255) << 16) | (color & 0xff00) | ((color >> 16) & 255)
            handle = _bind(windll.gdi32, "CreateSolidBrush", W.HANDLE, W.DWORD)(rgb)
            if not handle:
                raise TjsRuntimeError("WIN32Dialog could not create a solid brush")
        brushes[this] = (handle, finalize(this, delete_brush, handle))

        def dispose(obj):
            entry = brushes.pop(obj, None)
            if entry is not None:
                entry[1]()

        tjs.on_invalidate(this, dispose)

    brush.methods["SolidBrush"] = NativeFunction("SolidBrush", context.callback(make_brush))
    cls.members["SolidBrush"] = brush

    def event_class(name, fields):
        event = NativeClass(name)
        event.fields.update(fields)
        cls.members[name] = event
        return event

    draw_class = event_class("DrawItem", dict.fromkeys(
        ("ctrlType", "ctrlID", "itemID", "itemAction", "itemState", "itemData", "itemRect", "hwndItem"), 0))
    notify_class = event_class("Notify", dict(hwndFrom=0, idFrom=0, code=0))
    notification_bytes = WeakKeyDictionary()
    drawing = {}

    def notify_object(event, values):
        obj = TjsObject(event)
        for name, value in values.items():
            obj.set(name, value)
        return obj

    def read_notification(this, args, size):
        data = notification_bytes.get(this, b"")
        offset = to_int(_args(args, 1, "Notify")[0])
        if not 0 <= offset <= len(data) - size:
            raise TjsRuntimeError("WIN32Dialog Notify offset out of range")
        return int.from_bytes(data[offset:offset + size], "little")

    for label, size in (("Byte", 1), ("Word", 2), ("DWord", 4)):
        name = "get" + label
        notify_class.methods[name] = NativeFunction(name, context.callback(
            lambda this, args, size=size: read_notification(this, args, size)))

    def draw(this, args):
        _args(args, 3, "DrawItem.draw")
        target = drawing.get(this)
        if target is None:
            raise TjsRuntimeError("WIN32Dialog DrawItem is only available inside its callback")
        bitmap = args[0]
        source = bitmaps.get(bitmap) if isinstance(bitmap, TjsObject) else None
        if source is None:
            raise TjsRuntimeError("WIN32Dialog.DrawItem.draw requires a live Bitmap")
        target(context.layer_snapshot(source), to_int(args[1]), to_int(args[2]))

    draw_class.methods["draw"] = NativeFunction("draw", context.callback(draw))

    def paint_portable(this, control, index, x, y, w, h, focused):
        button = control["kind"] == "button"
        selected = index >= 0 and (index in control["selected"] if control["style"] & 0x808
                                   else index == control["selection"])
        state_bits = (1 if selected and not button else 0) | (0 if control["enabled"] else 4) | (16 if focused else 0)
        state_bits |= 8 if button and control["check"] else 0
        event = notify_object(draw_class, dict(
            ctrlType=4 if button else 2, ctrlID=control["id"], itemID=0 if button else index & 0xffffffff,
            itemAction=1, itemState=state_bits, itemData=0 if button or index < 0 else control["item_data"][index],
            itemRect=_dict(x=x, y=y, w=w, h=h), hwndItem=control["handle"]))
        operations = []
        drawing[event] = lambda image, dx, dy: operations.append((image, dx - x, dy - y))
        try:
            handled = to_bool(fire(this, "onDrawItem", control["id"], event))
            return handled, tuple(operations)
        except Exception as error:
            context.log("WIN32Dialog callback failed: " + str(error))
            return False, ()
        finally:
            drawing.pop(event, None)

    blob = NativeClass("Blob")

    def reserve_address(size):
        nonlocal next_address
        base = next_address
        # Leave an unmapped gap so that the one-past-end address cannot
        # resolve to a new allocation.
        next_address = (base + max(1, size) + 31) & ~15
        if next_address > 0x100000000:
            raise TjsRuntimeError("WIN32Dialog managed address space exhausted")
        return base

    def make_blob(this, args):
        size = to_int(_args(args, 1, "Blob")[0])
        if not 0 <= size <= 64 * 1024 * 1024:
            raise TjsRuntimeError("WIN32Dialog Blob size out of range")
        token = reserve_address(size) if size else 0
        if token:
            handles[token] = this
        blobs[this] = token
        blob_buffers[this] = bytearray(size), {}

        def dispose(obj):
            blobs.pop(obj, None)
            blob_buffers.pop(obj, None)
            handles.pop(token, None)

        tjs.on_invalidate(this, dispose)

    blob_buffers = WeakKeyDictionary()

    def resolve_address(token):
        owner = handles.get(token)
        if owner is not None:
            data, strings = blob_buffers[owner]
            return data, strings, 0
        entry = live_addresses.get(token)
        if entry is not None:
            return entry.data, {}, 0
        for base, owner in handles.items():
            if base < token:
                data, strings = blob_buffers[owner]
                if token - base < len(data):
                    return data, strings, token - base
        for base, entry in live_addresses.items():
            if 0 < token - base < len(entry.data):
                return entry.data, {}, token - base
        raise TjsRuntimeError("WIN32Dialog.Blob requires a live managed pointer")

    def blob_data(token):
        data, strings, base = resolve_address(token)
        if base:
            raise TjsRuntimeError("WIN32Dialog control descriptor requires an allocation start address")
        return data, strings

    def blob_access(this, args, size, write=False, text=False):
        _args(args, 2 if write else 1, "Blob")
        token = blobs[this]
        data, strings, base = resolve_address(token) if token else (b"", {}, 0)
        offset = to_int(args[0])
        if not 0 <= offset <= len(data) - base - size:
            raise TjsRuntimeError("WIN32Dialog Blob offset out of range")
        offset += base
        if write and not isinstance(data, bytearray):
            raise TjsRuntimeError("WIN32Dialog Blob address is read-only")
        if text:
            if write:
                value = to_str(args[1])
                address = remember_address(value)
            else:
                address = int.from_bytes(data[offset:offset + size], "little")
                if address == 0:
                    return ""
                return read_address_string(address)
        elif not write:
            return int.from_bytes(data[offset:offset + size], "little", signed=size == 8)
        else:
            address = to_int(args[1])
        for ptr in tuple(strings):
            if ptr < offset + size and offset < ptr + pointer_size:
                del strings[ptr]
        data[offset:offset + size] = (address & ((1 << (size * 8)) - 1)).to_bytes(size, "little")
        if text:
            strings[offset] = live_addresses[address]

    blob.methods["Blob"] = NativeFunction("Blob", context.callback(make_blob))
    blob.properties["pointer"] = (NativeFunction("(getter)", context.callback(
        lambda this, args: blobs[this])), None)
    for label, size in (("Byte", 1), ("Word", 2), ("DWord", 4), ("DWordLong", 8), ("Text", pointer_size)):
        for prefix in ("get", "set"):
            name = prefix + label
            blob.methods[name] = NativeFunction(name, context.callback(
                lambda this, args, size=size, write=prefix == "set", text=label == "Text":
                blob_access(this, args, size, write, text)))

    def refer_pointer(this, args):
        token = to_int(_args(args, 1, "Blob.ReferPointer")[0])
        if token:
            resolve_address(token)
        view = TjsObject(blob)
        blobs[view] = token
        return view

    blob.static_methods["ReferPointer"] = NativeFunction("ReferPointer", context.callback(refer_pointer))
    cls.members["Blob"] = blob

    def get_address(this, args, octet):
        value = _args(args, 1, "getOctetAddress" if octet else "getStringAddress")[0]
        return remember_address(value) if isinstance(value, bytes if octet else str) else 0

    def remember_address(value):
        if len(value) > 1024 * 1024:
            raise TjsRuntimeError("WIN32Dialog address value too large")
        for token, existing in reversed(addresses.items()):
            if existing.value == value:
                return token
        if len(addresses) >= 256:
            addresses.pop(next(iter(addresses)))
        entry = _Address(value)
        token = reserve_address(len(entry.data))
        addresses[token] = live_addresses[token] = entry
        return token

    def address_value(token):
        entry = live_addresses.get(token)
        return entry.value if entry is not None else None

    def read_address_string(token):
        value = address_value(token)
        if isinstance(value, str) and "\0" not in value:
            return value
        try:
            data, _, base = resolve_address(token)
        except TjsRuntimeError as error:
            raise TjsRuntimeError("WIN32Dialog requires a live string address") from error
        end = next((i for i in range(base, min(len(data) - 1, base + 131072), 2)
                    if data[i] == data[i + 1] == 0), -1)
        if end < 0:
            raise TjsRuntimeError("WIN32Dialog managed UTF-16 string must be terminated")
        return data[base:end].decode("utf-16-le", "surrogatepass")

    def get_string_from_address(this, args):
        return read_address_string(to_int(_args(args, 1, "getStringFromAddress")[0]))

    def make_template(this, args):
        s = state(this)
        if s.opened:
            raise TjsRuntimeError("WIN32Dialog cannot change an open dialog's template")
        header = _args(args, 1, "makeTemplate")[0]
        if not tjs.is_instance(header, "Header") or any(not tjs.is_instance(i, "Items") for i in args[1:]):
            raise TjsRuntimeError("WIN32Dialog.makeTemplate requires a Header followed by Items")
        head = {key: tjs.get_member(header, key) for key in _HEADER}
        items = [{key: tjs.get_member(item, key) for key in _ITEM} for item in args[1:]]
        if head["dlgItems"] != len(items):
            raise TjsRuntimeError("WIN32Dialog dialog item count does not match the template")
        s.template = dialog_template(head, items)
        s.header, s.items = head, items

    def load_resource(this, args):
        _args(args, 2, "loadResource")
        s = state(this)
        if not windows or s.opened:
            raise TjsRuntimeError("WIN32Dialog cannot load this dialog resource on the current host")
        resource = args[1] if type(args[1]) is int else to_str(args[1])
        s.template = load_dialog_resource(to_str(args[0]), resource)
        s.header = s.items = None

    def open_portable(this, s):
        if s.items is None:
            raise TjsRuntimeError("WIN32Dialog resource dialogs require Windows")
        if s.modeless and not storage.supports_portable_modeless():
            raise TjsRuntimeError("WIN32Dialog modeless dialogs require Windows or the portable window screen")
        full = storage.supports_portable_dialog()

        def notify(name, msg, wp, lp):
            # The older one-field prompt had no live edit notifications.
            if not full and name == "onCommand" and wp >> 16:
                return
            handled = fire(this, name, msg, signed_command(wp), lp)
            if not to_bool(handled) and dialog.result is None:
                if msg == 0x10 or (msg == 0x111 and wp in (1, 2) and not dialog.modeless):
                    dialog.result = 2 if msg == 0x10 else wp

        dialog = PortableDialog(s.header, s.items, next_handle, context.callback(notify))
        dialog.paint = context.callback(lambda *args: paint_portable(this, *args))
        dialog.modeless = s.modeless
        if s.modeless:
            dialog.window = next(next_handle)
            dialog.header["handle"] = dialog.window
            dialog.visible = bool(s.header["style"] & 0x10000000)
            if s.header["x"] or s.header["y"]:
                dialog.position = (s.header["x"], s.header["y"])
        editable = [control for control in dialog.items if control["kind"] == "edit"]
        if not full and (len(editable) != 1 or editable[0]["style"] & 4
                         or any(c["kind"] not in ("static", "edit", "button")
                                or c["kind"] == "button" and c["id"] not in (1, 2)
                                for c in dialog.items)):
            raise TjsRuntimeError("WIN32Dialog requires the portable dialog screen")
        s.portable = dialog
        active.add(s)
        keep = False

        def finish():
            if s.portable is dialog:
                s.portable = None
            active.discard(s)
            storage.remove_portable_dialog(dialog)

        if dialog.modeless:
            dialog.finished = finish
            dialog.changed_window = storage.portable_dialog_changed
            dialog.activate = lambda: storage.raise_portable_dialog(dialog) if dialog in storage.portable_dialog_windows else None
        try:
            focus = dialog.focus_handle or 0
            fire(this, "onInit", 0x0110, focus if full else 0, 0)
            if dialog.modeless:
                if dialog.result is None:
                    storage.raise_portable_dialog(dialog)
                    keep = True
                return 0
            if dialog.result is None:
                if full:
                    storage.show_portable_dialog(dialog)
                else:
                    edit = editable[0]
                    prompt = "\n".join(to_str(c["title"]) for c in dialog.items if c["kind"] == "static")
                    value = storage.input_string(TextInputDialog(to_str(dialog.header["title"]), prompt, to_str(edit["title"])))
                    if value is not None:
                        edit["title"] = value
                    dialog.command(1 if value is not None else 2)
            return dialog.result if dialog.result is not None else 2
        finally:
            if not keep:
                dialog.finished = None
                finish()

    def owner_handle(parent):
        if tjs.is_instance(parent, "WIN32Dialog"):
            owner = state(parent).native
            return owner.handle if owner is not None else None
        if parent in (None, NULL) or tjs.is_instance(parent, "Window"):
            get_handle = getattr(storage, "get_window_hwnd", None)
            return get_handle() if get_handle is not None else None
        raise TjsRuntimeError("WIN32Dialog requires a Window or WIN32Dialog owner")

    def set_dialog_icon(this, args):
        s = state(this)
        source = _args(args, 1, "icon")[0]
        kind, payload = None, None
        if source is NULL:
            kind = "default"
        elif isinstance(source, str) and source and windows:
            try:
                with storage.storage_open(source) as stream:
                    raw = stream.read(16 * 1024 * 1024 + 1)
            except (OSError, TjsRuntimeError):
                raw = b""
            if 6 <= len(raw) <= 16 * 1024 * 1024 and raw[:4] == b"\0\0\1\0":
                count = min(unpack_from("<H", raw, 4)[0], (len(raw) - 6) // 16)
                choices = []
                for index in range(count):
                    w, h, _, _, _, depth, size, offset = unpack_from("<BBBBHHII", raw, 6 + index * 16)
                    if offset >= 6 + count * 16 and size and offset + size <= len(raw):
                        choices.append((abs((w or 256) - 16) + abs((h or 256) - 16), -depth, offset, size))
                if choices:
                    _, _, offset, size = min(choices)
                    kind, payload = "ico", raw[offset:offset + size]
        elif isinstance(source, TjsObject) and source in bitmaps:
            kind, payload = "rgba", context.layer_snapshot(bitmaps[source])
        if s.native and s.native.handle and not s.native.property_page:
            if not s.native.set_icon(kind, payload):
                s.native.set_icon(None, None)
                kind = payload = None
        s.icon = (source if kind else None, kind, payload)

    def prepare_native(this, page=False):
        s = state(this)
        def event(msg, wp, lp):
            if msg == 0x110 and not page and s.icon[1]:
                native.set_icon(*s.icon[1:])
            if msg == 0x4e:
                notification = native.notification(lp)
                if notification is not None:
                    values, data = notification
                    obj = notify_object(notify_class, values)
                    notification_bytes[obj] = data
                    handled = fire(this, "onNotify", signed_command(wp), obj)
                    return int(to_bool(handled))
            if msg == 0x2b:
                entry = native.draw_item(lp)
                if entry is not None:
                    dc, values = entry
                    values["itemRect"] = _dict(**dict(zip(("x", "y", "w", "h"), values["itemRect"])))
                    obj = notify_object(draw_class, values)
                    drawing[obj] = lambda image, x, y: native.draw_rgba(dc, image, x, y)
                    try:
                        return int(to_bool(fire(this, "onDrawItem", signed_command(wp), obj)))
                    finally:
                        drawing.pop(obj, None)
            color_event = {0x135: "onCtrlColorButton", 0x133: "onCtrlColorEdit", 0x138: "onCtrlColorStatic"}.get(msg)
            if color_event and lp:
                value = fire(this, color_event, native.item_id(lp))
                if isinstance(value, TjsObject) and value is not NULL:
                    fg, bg, br = (tjs.get_member(value, key, missing=None) for key in ("fgcolor", "bgcolor", "bgbrush"))
                    native.control_colors(wp, None if fg is None else to_int(fg), None if bg is None else to_int(bg))
                    if isinstance(br, TjsObject) and br in brushes:
                        return brushes[br][0]
                    if type(br) is int and 0 <= br <= 5:
                        return native.bind(native.C.windll.gdi32, "GetStockObject", native.W.HANDLE, native.C.c_int)(br)
            name = {0x110: "onInit", 0x111: "onCommand", 0x05: "onSize",
                    0x114: "onHScroll", 0x115: "onVScroll", 0x10: "onClose"}.get(msg)
            if name is not None:
                result = fire(this, name, msg, signed_command(wp), lp)
                if msg == 0x110:
                    return int(to_bool(result))
                if to_bool(result):
                    return 1
                if msg == 0x10 or (msg == 0x111 and wp in (1, 2) and not s.modeless):
                    if not page:
                        s.close(2 if msg == 0x10 else wp)
                        return 1

        def destroyed():
            active.discard(s)
            s.native = None

        native = WindowsDialog(s.modeless, event, destroyed,
                               lambda error: context.log("WIN32Dialog callback failed: " + str(error)))
        native.property_page = page
        s.native = native
        active.add(s)
        return native

    def signed_command(wp):
        return ((wp + 0x80000000) & 0xffffffff) - 0x80000000

    def open_dialog(this, args):
        s = state(this)
        if s.opened or s.progress is not None or s.template is None:
            raise TjsRuntimeError("WIN32Dialog needs a template and must be closed before opening")
        if not windows:
            return open_portable(this, s)
        hwnd = owner_handle(args[0] if args else None)
        native = prepare_native(this)
        try:
            result = native.open(s.template, hwnd)
            return 0 if s.modeless else result
        finally:
            if not native.handle:
                active.discard(s)
                s.native = None

    def item(this, args, count=1):
        s = state(this)
        if not s.opened:
            not_open()
        identifier = to_int(_args(args, count, "item")[0])
        if s.native is not None:
            return s, s.native.item(identifier)
        return s, s.portable.by_id.get(identifier) if s.portable is not None else None

    def get_item(this, args):
        s, handle = item(this, args)
        return (handle or 0) if s.native else (handle or {}).get("handle", 0)

    def item_text(this, args):
        s, handle = item(this, args)
        return s.native.text(handle) if handle and s.native else to_str(handle["title"]) if handle else ""

    def item_classname(this, args):
        s, handle = item(this, args)
        return s.native.classname(handle) if handle and s.native else _classname(handle["windowClass"]) if handle else ""

    def set_bitmap(this, args):
        s, handle = item(this, args, 2)
        if handle:
            value = args[1]
            image = None
            if value not in (None, NULL):
                source = bitmaps.get(value) if isinstance(value, TjsObject) else None
                if source is None:
                    raise TjsRuntimeError("WIN32Dialog.setItemBitmap requires a live Bitmap or null")
                image = context.layer_snapshot(source)
            if s.native:
                s.native.set_item_bitmap(handle, image)
            else:
                if handle.get("kind") not in ("static", "button"):
                    raise TjsRuntimeError("WIN32Dialog bitmap controls must be Static or Button")
                handle["bitmap"] = image
                s.portable.refresh()

    def set_text(this, args):
        s, handle = item(this, args, 2)
        if handle and s.native:
            W = s.native.W
            return int(bool(s.native.fn("SetWindowTextW", W.BOOL, W.HWND, W.LPCWSTR)(handle, to_str(args[1]))))
        if handle:
            s.portable.set_text(handle, to_str(args[1]))
        return int(bool(handle))

    def enabled(this, args, setting=False):
        s, handle = item(this, args, 2 if setting else 1)
        if handle and s.native:
            W = s.native.W
            if setting:
                s.native.fn("EnableWindow", W.BOOL, W.HWND, W.BOOL)(handle, to_bool(args[1]))
                return None
            return int(bool(s.native.fn("IsWindowEnabled", W.BOOL, W.HWND)(handle)))
        if handle and setting:
            s.portable.enable(handle, to_bool(args[1]))
        return None if setting else int(bool(handle and handle["enabled"]))

    def item_long(this, args, setting=False):
        s, handle = item(this, args, 3 if setting else 2)
        field = {-16: "style", -20: "exStyle"}.get(to_int(args[1]))
        if field is None:
            raise TjsRuntimeError("WIN32Dialog only supports the style and extended style item indices")
        if handle and s.native:
            C, W = s.native.C, s.native.W
            if setting:
                return s.native.fn("SetWindowLongW", W.LONG, W.HWND, C.c_int, W.LONG)(
                    handle, to_int(args[1]), to_int(args[2]))
            return s.native.fn("GetWindowLongW", W.LONG, W.HWND, C.c_int)(handle, to_int(args[1]))
        if handle:
            old = handle[field]
            if setting:
                value = to_int(args[2])
                if field == "style":
                    if handle.get("kind") == "edit" and value & 0x20:
                        raise TjsRuntimeError("WIN32Dialog portable host does not support password controls")
                    s.portable.set_style(handle, value)
                else:
                    handle[field] = value
            return old
        return 0

    def send_item(this, args):
        s, handle = item(this, args, 2)
        message = to_int(args[1])
        if handle and s.native:
            kind = s.native.classname(handle).casefold()
            wp = to_int(args[2]) if len(args) > 2 else 0
            lp = args[3] if len(args) > 3 else None
            if kind == "systabcontrol32" and message in (0x133c, 0x133d, 0x133e):
                return send_tab_record(s.native, handle, message, wp, to_int(lp))
            if kind == "syslistview32" and message in (_LVITEM_MESSAGES | _LVCOLUMN_MESSAGES):
                return send_listview_record(s.native, handle, message, wp, to_int(lp))
            if kind == "comboboxex32" and message in (0x40b, 0x40c, 0x40d):
                return send_combo_record(s.native.combo_record, handle, message, to_int(lp))
            if message not in _CONTROL_MESSAGES.get(kind, set()):
                raise TjsRuntimeError("WIN32Dialog unsupported control message " + hex(message))
            text = kind in ("combobox", "comboboxex32") and message == _MESSAGES["CB_ADDSTRING"]
            if kind == "listbox" and message in (0x180, 0x181):
                C, W = s.native.C, s.native.W
                style = s.native.fn("GetWindowLongW", W.LONG, W.HWND, C.c_int)(handle, -16)
                text = not style & 0x30 or bool(style & 0x40)
            return s.native.send(handle, message, wp, to_str(lp) if text else to_int(lp))
        if handle and handle.get("kind"):
            wp = to_int(args[2]) if len(args) > 2 else 0
            lp = args[3] if len(args) > 3 else None
            if handle["kind"] == "comboboxex32" and message in (0x40b, 0x40c, 0x40d):
                return send_combo_record(s.portable.combo_record, handle, message, to_int(lp))
            result = s.portable.send(handle, message, wp, lp)
            if message not in (0xf0, 0xf2, 0x187, 0x188, 0x18b, 0x18e, 0x199, 0x1a1, 0x146, 0x147):
                s.portable.refresh()
            return result
        return 0

    def send_combo_record(send, handle, message, token):
        data, strings, base = resolve_address(token)
        available = len(data) - base
        wide = base + 8 not in strings and (base + 16 in strings or available == 56)
        layout = Struct("<I4xqQiiiii4xq" if wide else "<IiIiiiiii")
        offsets = (0, 8, 16, 24, 28, 32, 36, 40, 48) if wide else tuple(range(0, 36, 4))
        widths = (4, 8, 8, 4, 4, 4, 4, 4, 8) if wide else (4,) * 9
        present = min(layout.size, available)
        if available < offsets[1] + widths[1]:
            raise TjsRuntimeError("WIN32Dialog requires a complete ComboBoxEx descriptor")
        fields = list(layout.unpack(bytes(data[base:base + present]).ljust(layout.size, b"\0")))
        mask, index, pointer, length = fields[:4]
        reading = message == 0x40d
        # CBEIF_* masks in order of the corresponding text, image, selected
        # image, overlay, indent and application-data fields.
        flags = ((2, 1), (4, 2), (5, 4), (6, 8), (7, 16), (8, 32))
        last = max((offsets[i] + widths[i] for i, flag in flags if mask & flag), default=0)
        if (mask & ~0x3f or available < last or reading and (not isinstance(data, bytearray)
                or mask & 1 and available < offsets[3] + widths[3])):
            raise TjsRuntimeError("WIN32Dialog invalid ComboBoxEx fields or read-only descriptor")
        value = record_text(data, pointer, length, reading) if mask & 1 else ""
        result, output, title = send(handle, message, fields, value)
        if reading and result:
            for i, flag in flags:
                if not mask & flag:
                    continue
                offset, size = base + offsets[i], widths[i]
                field = store_record_text(pointer, title, strings, offset, size) if i == 2 else output[i]
                data[offset:offset + size] = (field & ((1 << (8 * size)) - 1)).to_bytes(size, "little")
        return result

    def writable_text_buffer(pointer):
        if pointer:
            try:
                data, strings, offset = resolve_address(pointer)
            except TjsRuntimeError:
                pass
            else:
                if isinstance(data, bytearray):
                    return data, strings, offset
        return None

    def record_text(data, pointer, length, reading):
        if not reading:
            return read_address_string(pointer)
        if not 1 <= length <= 65536:
            raise TjsRuntimeError("WIN32Dialog requires a valid control text capacity")
        target = writable_text_buffer(pointer)
        if target is not None:
            buffer, _, offset = target
            if len(buffer) - offset < length * 2 or buffer is data:
                raise TjsRuntimeError("WIN32Dialog control text buffer is too small or overlaps the descriptor")
        elif pointer and not isinstance(address_value(pointer), str):
            raise TjsRuntimeError("WIN32Dialog control text requires a managed string or writable Blob")
        return ""

    def store_record_text(pointer, text, strings, offset, field_size=4):
        target = writable_text_buffer(pointer)
        for field in tuple(strings):
            if field < offset + field_size and offset < field + pointer_size:
                del strings[field]
        if target is not None:
            buffer, refs, start = target
            contents = text.encode("utf-16-le", "surrogatepass") + b"\0\0"
            if len(buffer) - start < len(contents):
                raise TjsRuntimeError("WIN32Dialog control text buffer is too small")
            end = start + len(contents)
            buffer[start:end] = contents
            for field in tuple(refs):
                if field < end and start < field + pointer_size:
                    del refs[field]
        else:
            pointer = remember_address(text)
            strings[offset] = live_addresses[pointer]
        return pointer

    def send_listview_record(native, handle, message, index, token):
        data, strings = blob_data(token)
        column = message in _LVCOLUMN_MESSAGES
        layout = _LVCOLUMN if column else _LVITEM
        # Old LVCOLUMNW descriptors stopped at iImage. Old LVITEMW descriptors ended at lParam.
        if len(data) < layout.size - 4:
            raise TjsRuntimeError("WIN32Dialog requires a complete list-view descriptor")
        present = min(layout.size, len(data) & ~3)
        fields = list(layout.unpack(bytes(data[:present]).ljust(layout.size, b"\0")))
        text_offset, length_offset, text_flag = (3, 4, 4) if column else (5, 6, 1)
        mask = fields[0]
        if message in (0x1073, 0x1074):
            mask = 1  # LVM_*ITEMTEXT uses subitem and text fields independently of mask.
        elif message == 0x102b:
            mask = 8  # LVM_SETITEMSTATE uses only state and stateMask.
        limit = (0x3f if len(data) >= layout.size else 0x1f) if column else (0x1f if len(data) >= layout.size else 0x0f)
        reading = message in (0x104b, 0x105f, 0x1073)
        if mask & ~limit or (reading and not isinstance(data, bytearray)):
            raise TjsRuntimeError("WIN32Dialog invalid list-view fields or read-only descriptor")
        has_text = bool(mask & text_flag)
        pointer, length = fields[text_offset], fields[length_offset]
        value = record_text(data, pointer, length, reading) if has_text else ""
        original_mask = fields[0]
        fields[0] = mask
        # TJS descriptors retain 32-bit fields. The Windows host owns all native pointers.
        result, output, title = native.listview_record(handle, message, index, column, fields, value, reading)
        if result and reading:
            output[0] = original_mask
            output[length_offset] = length
            if has_text:
                output[text_offset] = store_record_text(pointer, title, strings, text_offset * 4)
            else:
                output[text_offset] = pointer
            if not column:
                output[8] = signed_command(output[8])
            data[:present] = layout.pack(*output)[:present]
        elif reading and message == 0x1073:
            # Zero is a valid copied length when the selected item's text is empty.
            output_pointer = store_record_text(pointer, "", strings, text_offset * 4)
            data[text_offset * 4:text_offset * 4 + 4] = output_pointer.to_bytes(4, "little")
        return result

    def send_tab_record(native, handle, message, index, token):
        import struct

        data, strings = blob_data(token)
        layout32 = len(data) < 40 or (12 in strings and 16 not in strings)
        layout = "<IIIIiii" if layout32 else "<III4xQiiq"
        if len(data) < struct.calcsize(layout):
            raise TjsRuntimeError("WIN32Dialog tab message requires a complete TCITEM descriptor")
        mask, status, state_mask, pointer, length, image, param = struct.unpack_from(layout, data)
        if mask & ~0x1f:
            raise TjsRuntimeError("WIN32Dialog tab descriptor specifies unsupported fields")
        reading = message == 0x133c
        pointer_offset = 12 if layout32 else 16
        if reading and not isinstance(data, bytearray):
            raise TjsRuntimeError("WIN32Dialog tab read requires a writable descriptor")
        value = record_text(data, pointer, length, reading) if mask & 1 else ""
        result, status, title, image, param = native.tab_record(
            handle, message, index, mask, status, state_mask, value or "", length, image, param)
        if reading and result:
            if mask & 1:
                pointer = store_record_text(pointer, title, strings, pointer_offset)
            if layout32:
                param = signed_command(param)
            struct.pack_into(layout, data, 0, mask, status, state_mask, pointer, length, image, param)
        return result

    def item_bounds(this, identifier, client=False):
        if not state(this).opened:
            return 0, 0, 0, 0
        s, handle = item(this, [identifier])
        if handle and s.native:
            return s.native.bounds(handle, client)
        return tuple(handle[key] for key in ("x", "y", "cx", "cy")) if handle else (0, 0, 0, 0)

    def position(this, args, resizing):
        s, handle = item(this, args, 3)
        a, b = map(to_int, args[1:3])
        if handle and s.native:
            C, W = s.native.C, s.native.W
            flags = 0x14 | (0x2 if resizing else 0x1)  # NOACTIVATE | NOZORDER
            x, y, w, h = (0, 0, a, b) if resizing else (a, b, 0, 0)
            s.native.fn("SetWindowPos", W.BOOL, W.HWND, W.HWND, *([C.c_int] * 4), W.UINT)(
                handle, None, x, y, w, h, flags)
        elif handle:
            first, second = ("cx", "cy") if resizing else ("x", "y")
            handle[first], handle[second] = a, b
            if handle is s.portable.header and s.portable.modeless and not resizing:
                s.portable.move(a, b)
            else:
                s.portable.refresh()

    def get_rect(this, client):
        if not state(this).opened:
            return None
        x, y, w, h = item_bounds(this, 0, client)
        return _dict(left=x, top=y, right=x + w, bottom=y + h, x=x, y=y, w=w, h=h)

    def set_modeless(this, args):
        s = state(this)
        if s.opened:
            raise TjsRuntimeError("WIN32Dialog cannot change the mode of an open dialog")
        s.modeless = to_bool(args[0])

    def init_controls(this, args):
        flags = to_int(_args(args, 1, "initCommonControlsEx")[0])
        return common_controls(flags) if windows else 0

    def invalidate_all(this, args):
        s = state(this)
        if s.native and s.native.handle:
            C, W = s.native.C, s.native.W
            redraw = s.native.fn("RedrawWindow", W.BOOL, W.HWND, C.c_void_p, W.HRGN, W.UINT)
            redraw(s.native.handle, None, None, 0x185 | (0x400 if args and to_bool(args[0]) else 0))
        elif s.portable:
            s.portable.refresh()

    def focus(this, args):
        s, handle = item(this, args)
        if handle and s.native:
            W = s.native.W
            s.native.fn("SetFocus", W.HWND, W.HWND)(handle)
        elif handle:
            s.portable.focus = handle.get("handle")
            s.portable.refresh()

    def base_units(this, args):
        if windows:
            import ctypes as C
            from ctypes import wintypes as W
            from ..tjs.window_host import _bind
            packed = _bind(C.windll.user32, "GetDialogBaseUnits", W.LONG)()
            return _dict(h=packed & 0xffff, v=(packed >> 16) & 0xffff)
        return _dict(h=8, v=16)

    def show(this, args):
        s = state(this)
        command = to_int(_args(args, 1, "show")[0])
        if not s.opened:
            raise TjsRuntimeError("Dialog is not opened.")
        if s.native:
            s.native.show(command)
        elif s.portable:
            dialog = s.sheet_session or s.portable
            dialog.visible = bool(command)
            if dialog.visible:
                dialog.activate_window()
            dialog.refresh()

    def raise_window(this, activate=False):
        s = state(this)
        if s.native:
            (s.native.activate if activate else s.native.bring_to_front)()
        elif s.portable:
            (s.sheet_session or s.portable).activate_window()

    def rect_args(value):
        if not isinstance(value, TjsObject) or value is NULL:
            raise TjsRuntimeError("WIN32Dialog requires a rectangle Dictionary")
        return tuple(to_int(tjs.get_member(value, key, missing=None)) for key in ("left", "top", "right", "bottom"))

    def map_rect(this, args):
        s = state(this)
        coords = rect_args(_args(args, 1, "mapRect")[0])
        if s.native and s.native.handle:
            result = s.native.map_rect(coords)
        elif s.portable is not None:
            result = tuple(value * 2 for value in coords)
        else:
            raise TjsRuntimeError("Dialog not opened.")
        return _dict(**dict(zip(("left", "top", "right", "bottom"), result))) if result else None

    def invalidate_rect(this, args):
        s = state(this)
        coords = rect_args(_args(args, 1, "invalidateRect")[0])
        if s.native and s.native.handle:
            s.native.invalidate_rect(coords, to_bool(args[1]) if len(args) > 1 else True)
        elif s.portable is None:
            raise TjsRuntimeError("Dialog not opened.")
        else:
            s.portable.refresh()

    def open_item(this, args, minimum, name):
        _args(args, minimum, name)
        if not state(this).opened:
            raise TjsRuntimeError("Dialog not opened.")
        return item(this, args)

    def redraw_item(this, args, enable):
        s, handle = open_item(this, args, 1, "unlockItemUpdate" if enable else "lockItemUpdate")
        if s.native and handle:
            s.native.send(handle, 0xb, int(enable), 0)
            if enable:
                s.native.redraw(handle)
        elif handle and enable:
            s.portable.refresh()

    def set_message_result(this, args):
        s = state(this)
        result = to_int(_args(args, 1, "setMessageResult")[0])
        if s.native and s.native.handle:
            s.native.set_message_result(result)
        elif s.portable:
            s.portable.command_result = result

    def scroll(this, args, write):
        s, handle = open_item(this, args, 1, "setScrollInfo" if write else "getScrollInfo")
        attrs = None
        if write:
            pos, low, high, page = (list(args[1:5]) + [None] * 4)[:4]
            attrs = {}
            if pos is not None:
                attrs["pos"] = to_int(pos)
            if low is not None and high is not None:
                attrs["min"], attrs["max"] = to_int(low), to_int(high)
            if page is not None:
                attrs["page"] = to_int(page)
        result = s.native.scroll_info(handle, 2, attrs) if handle and s.native else None
        return None if write else _dict(**(result or dict(pos=0, min=0, max=0, page=0, trackpos=0)))

    def tab(this, args, message, minimum, name):
        _args(args, minimum, name)
        if name == "insertTab" and not isinstance(args[2], str):
            return -1003  # TJS_E_INVALIDPARAM
        s, handle = open_item(this, args, minimum, name)
        if not handle or not s.native or s.native.classname(handle).casefold() != "systabcontrol32":
            return -1 if name in ("getCurSel", "setCurSel") else 0
        if name == "insertTab":
            s.native.tab_item(handle, message, to_int(args[1]), args[2])
            return 0
        result = s.native.send(handle, message, to_int(args[1]) if minimum == 2 else 0, 0)
        return result if name in ("getCurSel", "setCurSel") else 0

    def select_tab(this, args):
        s, handle = open_item(this, args, 2, "selectTab")
        child = args[1]
        if not tjs.is_instance(child, "WIN32Dialog"):
            raise TjsRuntimeError("WIN32Dialog.selectTab requires a dialog")
        page = state(child).native
        if not s.native or not page or not page.handle or not handle:
            return not_open()
        if page is s.native or s.native.classname(handle).casefold() != "systabcontrol32":
            raise TjsRuntimeError("WIN32Dialog.selectTab requires a tab control and a separate dialog")
        s.native.show_tab_page(handle, page)
        return 0

    def pick_color(this, args):
        values = _args(args, 1, "chooseColor")[0]
        if not isinstance(values, TjsObject) or values is NULL:
            raise TjsRuntimeError("WIN32Dialog.chooseColor requires a Dictionary")
        initial = to_int(tjs.get_member(values, "color", missing=None))
        supplied = tjs.get_member(values, "palette", missing=None)
        colors = [to_int(c) for c in supplied.items[:16]] if isinstance(supplied, TjsArray) else []
        colors.extend([0xffffff] * (16 - len(colors)))
        flags = (2 if to_bool(tjs.get_member(values, "openCustomColor", missing=None)) else 0)
        flags |= (4 if to_bool(tjs.get_member(values, "disableCustomColor", missing=None)) else 0)
        owner = getattr(storage, "get_window_hwnd", lambda: None)()
        if windows:
            result = choose_color(owner, initial, colors, flags)
        elif storage.supports_portable_dialog():
            dialog = PortableColorDialog("", initial, colors, flags, next_handle)
            storage.show_portable_dialog(dialog)
            result = (dialog.rgb, dialog.palette) if dialog.result == 1 else None
        else:
            result = None
        if result is None:
            return 0
        color, palette = result
        tjs.set_member(values, "color", color)
        tjs.set_member(values, "palette", TjsArray(palette))
        return 1

    def show_message(this, args):
        args = _args(args, 1, "messageBox")
        parent = None
        if args[0] is NULL or tjs.is_instance(args[0], "Window") or tjs.is_instance(args[0], "WIN32Dialog"):
            parent, *args = args
            _args(args, 1, "messageBox")
        elif len(args) > 3:
            parent = args[3]
        text = to_str(args[0])
        caption = to_str(args[1]) if len(args) > 1 else ""
        flags = to_int(args[2]) if len(args) > 2 else 0
        if not windows:
            if not storage.supports_portable_dialog():
                raise TjsRuntimeError("WIN32Dialog.messageBox requires the portable dialog screen")
            groups = ((1,), (1, 2), (3, 4, 5), (6, 7, 2), (6, 7), (4, 2), (2, 10, 11))
            kind = flags & 15
            if kind >= len(groups):
                return 0
            buttons = groups[kind]

            def notify(name, msg, wp, lp):
                dialog.result = dialog.cancel_id if msg == 0x10 else wp

            dialog = PortableDialog(dict(title=caption, cx=210, cy=0), (), next_handle, notify)
            dialog.message = text
            dialog.buttons = buttons
            dialog.cancel_id = 1 if kind == 0 else 2 if 2 in buttons else None
            default = (flags >> 8) & 3
            dialog.default_id = buttons[default] if default < len(buttons) else buttons[0]
            storage.show_portable_dialog(dialog)
            return dialog.result if dialog.result is not None else 0
        return message_box(owner_handle(parent), text, caption, flags)

    def start_progress(this, args, *, generated=False):
        _args(args, 1, "openProgress")
        s = state(this)
        if s.opened or s.progress is not None:
            raise TjsRuntimeError("Dialog is opened.")
        disable_app, breathe, activate = False, True, True
        if generated:
            identifier, maximum = 100, to_int(args[0])
            if not 0 < maximum <= 0x7fffffff:
                raise TjsRuntimeError("WIN32Dialog progress maximum out of range")
            title = to_str(args[1]) if len(args) > 1 else "Progress"
            template = dialog_template(
                dict(_HEADER, title=title, style=0x80c80040 | 0x800, cx=210, cy=50, dlgItems=2),
                [dict(_ITEM, id=100, windowClass="msctls_progress32", style=0x50000000, x=8, y=9, cx=194, cy=12),
                 dict(_ITEM, id=2, title="Cancel", windowClass=0x80, style=0x50010000, x=147, y=30, cx=55, cy=14)])
            parent = owner_handle(args[2] if len(args) > 2 else None)
        else:
            identifier, maximum = to_int(args[0]), 10000
            if s.template is None:
                return 0
            template = s.template
            parent_arg = args[1] if len(args) > 1 else None
            parent = owner_handle(parent_arg)
            explicit_parent = isinstance(parent_arg, TjsObject)
            values = (not explicit_parent, explicit_parent, True)
            disable_app, breathe, activate = [
                to_bool(args[i]) if len(args) > i and args[i] is not None else value
                for i, value in enumerate(values, 2)]
        s.progress = dict(max=maximum, identifier=identifier, generated=generated, value=0,
                          canceled=0, breathe=breathe)
        if not windows:
            if not generated:
                fire(this, "onInit", 0x110, 0, 0)
            return 1
        common_controls(32)
        restore_app = None

        def event(msg, wp, lp):
            if msg == 0x110:
                bar = native.item(identifier)
                if bar:
                    native.send(bar, 0x406, 0, maximum)
                if s.icon[1]:
                    native.set_icon(*s.icon[1:])
                if not generated:
                    fire(this, "onInit", msg, 0, 0)
                return 1
            if msg == 0x10 or (msg == 0x111 and wp & 0xffffffff == 2):
                progress_value(this, [1], "canceled", True, pump=False)
                if msg == 0x10 or generated:
                    native.close(2)
                return 1

        def destroyed():
            active.discard(s)
            s.native = None
            if restore_app:
                restore_app()

        native = WindowsDialog(True, event, destroyed, lambda error: context.log("WIN32Dialog: " + str(error)))
        s.native = native
        active.add(s)
        try:
            app = owner_handle(None)
            if disable_app and app:
                W = native.W
                if native.fn("IsWindowEnabled", W.BOOL, W.HWND)(app):
                    enable = native.fn("EnableWindow", W.BOOL, W.HWND, W.BOOL)
                    enable(app, False)
                    restore_app = lambda: enable(app, True)
            native.open(template, parent, activate=activate)
        except Exception:
            if not native.handle:
                destroyed()
            s.progress = None
            raise
        return 1

    def new_progress(this, args):
        obj = TjsObject(cls)
        construct(obj, [NULL])
        start_progress(obj, args, generated=True)
        return obj

    def progress_value(this, args, field, setting=False, *, pump=True):
        s = state(this)
        if s.progress is None:
            raise TjsRuntimeError("dialog is not progress mode.")
        options = s.progress
        if setting:
            native = s.native
            if field == "canceled":
                options[field] = int(to_bool(args[0]))
                if native and native.item(2):
                    native.fn("EnableWindow", native.W.BOOL, native.W.HWND, native.W.BOOL)(
                        native.item(2), not options[field])
            else:
                previous = options[field]
                value = to_int(args[0]) if options["generated"] else to_num(args[0])
                if options["generated"]:
                    value = max(0, min(options["max"], value))
                options[field] = value
                bar = native.item(options["identifier"]) if native else 0
                if bar:
                    from ..tjs.window_host import window_style_flag

                    if (value < 0) != (previous < 0):
                        window_style_flag(bar, 8, value < 0)  # PBS_MARQUEE
                        if value >= 0:
                            native.send(bar, 0x40a, 0, 0)
                    if value < 0:
                        ms = min(0x7fffffff, int(-value))
                        native.send(bar, 0x40a, int(bool(ms)), ms)
                    else:
                        native.send(bar, 0x402, value if options["generated"] else int(min(100, value) * 100), 0)
        if pump and windows and s.native and options["breathe"]:
            pump_windows_messages()
        return options[field]

    def end_progress(this, args):
        s = state(this)
        if s.progress is not None:
            s.close(2, quiet=True)
            s.progress = None

    def sheet_message(this, args):
        s = state(this)
        parent = s.native.parent() if s.native and s.sheet_session is not None else 0
        message = to_int(_args(args, 1, "propSheetMessage")[0])
        portable = isinstance(s.sheet_session, PortablePropertySheet)
        if not parent and not portable:
            return -1
        name = _SHEET_NAMES.get(message)
        if name is None:
            raise TjsRuntimeError("WIN32Dialog unsupported property sheet message " + hex(message))
        wp = to_int(args[1]) if len(args) > 1 else 0
        lp = args[2] if len(args) > 2 else None
        if portable:
            return s.sheet_session.message_for(s.sheet_index, name, wp, lp)
        if name in ("SETTITLE", "SETFINISHTEXT", "SETHEADERTITLE", "SETHEADERSUBTITLE"):
            return s.native.send(parent, message, wp, to_str(lp))
        if name in ("CHANGED", "UNCHANGED", "HWNDTOINDEX"):
            wp = wp or s.native.handle
        lp = to_int(lp)
        if lp and name in ("SETCURSEL", "PAGETOINDEX"):
            count = len(s.sheet_session)
            valid = any(s.native.send(parent, _SHEET_MESSAGES["INDEXTOPAGE"], i, 0) == lp
                        for i in range(count))
            if not valid:
                raise TjsRuntimeError("WIN32Dialog requires a property sheet page handle from this sheet")
        if name in ("SETCURSELID", "IDTOINDEX") and not 0 <= lp <= 0xffff:
            raise TjsRuntimeError("WIN32Dialog property sheet resource identifier out of range")
        return s.native.send(parent, message, wp, lp)

    def open_portable_sheet(objects, titles, caption, initial, modeless):
        if (not storage.supports_portable_dialog() or modeless and not storage.supports_portable_modeless()
                or any(state(obj).items is None for obj in objects)):
            raise TjsRuntimeError("WIN32Dialog portable property sheets require templates and the dialog screen")
        pages = []
        for obj in objects:
            s = state(obj)

            def command(name, msg, wp, lp, obj=obj):
                fire(obj, name, msg, signed_command(wp), lp)

            page = PortableDialog(s.header, s.items, next_handle, context.callback(command))
            page.paint = context.callback(lambda *args, obj=obj: paint_portable(obj, *args))
            pages.append(page)

        def initialize(index):
            obj, page = objects[index], pages[index]
            state(obj).portable = page
            fire(obj, "onInit", 0x110, page.focus_handle or 0, 0)

        def notify_page(index, code, lp):
            obj, page = objects[index], pages[index]
            values = dict(hwndFrom=sheet.window, idFrom=0, code=code & 0xffffffff)
            event = notify_object(notify_class, values)
            layout = "<QQI4xq" if calcsize("P") == 8 else "<IIIi"
            notification_bytes[event] = pack(layout, sheet.window, 0, values["code"], lp)
            page.command_result = 0
            handled = fire(obj, "onNotify", 0, event)
            return page.command_result if to_bool(handled) else 0

        labels = [title or to_str(page.header["title"]) for title, page in zip(titles, pages)]
        sheet = PortablePropertySheet(caption, pages, labels, next_handle, initialize, notify_page)

        def finish():
            storage.remove_portable_dialog(sheet)
            for obj in objects:
                s = state(obj)
                s.sheet_session = s.sheet_index = s.portable = None
                active.discard(s)

        if modeless:
            sheet.modeless = True
            sheet.finished = finish
            sheet.changed_window = storage.portable_dialog_changed
            sheet.activate = lambda: storage.raise_portable_dialog(sheet) if sheet in storage.portable_dialog_windows else None
            for page in pages:
                page.modeless = True
                page.activate = sheet.activate
                page.changed_window = sheet.changed_window
        for index, obj in enumerate(objects):
            s = state(obj)
            s.sheet_session, s.sheet_index = sheet, index
            active.add(s)
        keep = False
        try:
            if not sheet.select(initial):
                if sheet.result is not None:
                    return sheet.result
                return -1
            if modeless:
                storage.raise_portable_dialog(sheet)
                keep = True
                return sheet.window
            storage.show_portable_dialog(sheet)
            return sheet.result if sheet.result is not None else 0
        finally:
            if not keep and (not modeless or sheet.finished is not None):
                sheet.finished = None
                finish()

    def open_sheet(this, args):
        parent, entries, options = _args(args, 3, "openPropertySheet")[:3]
        if not isinstance(entries, TjsArray):
            raise TjsRuntimeError("invalid property sheet pages.")
        if options is None or options is NULL:
            options = TjsObject()
        if not isinstance(options, TjsObject):
            raise TjsRuntimeError("invalid property sheet options.")
        caption = to_str(tjs.get_member(options, "caption", missing=None))
        initial = to_int(tjs.get_member(options, "page", missing=None))
        modeless = to_bool(tjs.get_member(options, "modeless", missing=None))
        objects, titles = [], []
        for entry in entries.items:
            obj = entry
            title = ""
            if isinstance(entry, TjsObject) and not tjs.is_instance(entry, "WIN32Dialog"):
                obj = tjs.get_member(entry, "page", missing=None)
                title = to_str(tjs.get_member(entry, "caption", missing=None))
            if not tjs.is_instance(obj, "WIN32Dialog") or obj in objects:
                raise TjsRuntimeError("invalid property sheet pages.")
            s = state(obj)
            if s.opened or s.template is None:
                raise TjsRuntimeError("Dialog is already opened by property sheet.")
            objects.append(obj)
            titles.append(title)
        if not objects or len(objects) > 99:
            raise TjsRuntimeError("invalid property sheet pages.")
        if not 0 <= initial < len(objects):
            initial = 0
        if not windows:
            return open_portable_sheet(objects, titles, caption, initial, modeless)
        owner = owner_handle(parent)
        session = tuple(objects)
        keep = False
        for obj in objects:
            state(obj).sheet_session = session
        pages = []

        def release_pages():
            for obj in objects:
                entry = state(obj)
                entry.sheet_session = entry.native = None
                active.discard(entry)

        try:
            for obj, title in zip(objects, titles):
                native = prepare_native(obj, page=True)
                native.sheet_modeless = modeless
                template = bytearray(state(obj).template)
                if template[:4] == b"\1\0\xff\xff":
                    import struct
                    style = struct.unpack_from("<I", template, 12)[0]
                    struct.pack_into("<I", template, 12, (style | 0x40000400) & ~0x80c80000)
                pages.append((native, bytes(template), title))
            result, resources = property_sheet(pages, owner, caption, initial, modeless)
            for native, _, _ in pages:
                native._opening = False
                if native._error:
                    if modeless and result:
                        native.fn("DestroyWindow", native.W.BOOL, native.W.HWND)(result)
                    raise native._error
            if modeless and result:
                from ..tjs.window_host import set_window_message_dispatch

                def on_destroy():
                    sheets.pop(result, None)
                    release_pages()

                if set_window_message_dispatch(result, lambda *args: None, on_destroy) is None:
                    native.fn("DestroyWindow", native.W.BOOL, native.W.HWND)(result)
                    raise TjsRuntimeError("WIN32Dialog could not track the property sheet")
                sheets[result] = (pages, resources)
                keep = True
            return result
        finally:
            if not keep:
                release_pages()

    method("WIN32Dialog", construct)
    method("makeTemplate", make_template)
    method("loadResource", load_resource)
    method("open", open_dialog)
    method("close", lambda this, args: state(this).close(to_int(args[0]) if args else 2))
    method("finalize", lambda this, args: state(this).close(-1, quiet=True))
    method("show", show)
    method("getItem", get_item)
    method("isExistentItem", lambda this, args: int(bool(item(this, args)[1])))
    method("getItemText", item_text)
    method("getItemClassName", item_classname)
    method("setItemBitmap", set_bitmap)
    method("setItemText", set_text)
    method("getItemInt", lambda this, args: to_int(item_text(this, args)))
    method("setItemInt", lambda this, args: set_text(this, [
        _args(args, 2, "setItemInt")[0], to_int(args[1])]))
    method("getItemEnabled", enabled)
    method("setItemEnabled", lambda this, args: enabled(this, args, True))
    method("getItemLong", item_long)
    method("setItemLong", lambda this, args: item_long(this, args, True))
    method("setItemFocus", focus)
    method("sendItemMessage", send_item)
    method("getBaseUnits", base_units)
    method("getBaseUnits", base_units, True)
    method("getWindowRect", lambda this, args: get_rect(this, False))
    method("getClientRect", lambda this, args: get_rect(this, True))
    method("setPos", lambda this, args: position(this, [0, *args], False))
    method("setSize", lambda this, args: position(this, [0, *args], True))
    method("setItemPos", lambda this, args: position(this, args, False))
    method("setItemSize", lambda this, args: position(this, args, True))
    method("setActive", lambda this, args: raise_window(this, True))
    method("invalidateAll", invalidate_all)
    def get_item_id(this, args):
        handle = to_int(_args(args, 1, "getItemID")[0])
        s = state(this)
        if s.native:
            return s.native.item_id(handle)
        if s.portable:
            return s.portable.by_handle.get(handle, {}).get("id", 0)
        return not_open()

    method("getItemID", get_item_id)
    method("mapRect", map_rect)
    method("invalidateRect", invalidate_rect)
    method("getScrollInfo", lambda this, args: scroll(this, args, False))
    method("setScrollInfo", lambda this, args: scroll(this, args, True))
    method("chooseColor", pick_color, True)
    method("messageBox", show_message, True)
    for name, message, minimum in (
        ("insertTab", 0x133e, 3), ("deleteTab", 0x1308, 2), ("deleteAllTab", 0x1309, 1),
        ("getCurSel", 0x130b, 1), ("setCurSel", 0x130c, 2),
        ("lockItemUpdate", 0x000b, 1), ("unlockItemUpdate", 0x000b, 1),
    ):
        if message != 0xb:
            method(name, lambda this, args, message=message, minimum=minimum, name=name:
                   tab(this, args, message, minimum, name))
        else:
            method(name, lambda this, args, enable=name == "unlockItemUpdate":
                   redraw_item(this, args, enable))
    method("bringToFront", lambda this, args: raise_window(this))
    method("selectTab", select_tab)
    method("setMessageResult", lambda this, args: set_message_result(this, args))
    method("openPropertySheet", open_sheet, True)
    method("getStringAddress", lambda this, args: get_address(this, args, False), True)
    method("getOctetAddress", lambda this, args: get_address(this, args, True), True)
    method("getStringFromAddress", get_string_from_address, True)
    method("propSheetMessage", sheet_message)
    method("openProgress", start_progress)
    method("openProgress", new_progress, True)
    method("closeProgress", end_progress)
    method("initCommonControlsEx", init_controls, True)
    method("initCommonControls", lambda this, args: common_controls(0xff) if windows else 0, True)
    for i, name in enumerate(("left", "top", "width", "height")):
        cls.properties[name] = (NativeFunction("(getter)", context.callback(
            lambda this, args, i=i: item_bounds(this, 0)[i])), None)
        method("getItem" + name.title(), lambda this, args, i=i: item_bounds(this, _args(args, 1, "bounds")[0])[i])
    for name, getter, setter in (
        ("modeless", lambda this, args: int(state(this).modeless), set_modeless),
        ("icon", lambda this, args: state(this).icon[0], set_dialog_icon),
        ("isValid", lambda this, args: int(state(this).opened), None),
        ("HWND", lambda this, args: state(this).native.handle if state(this).native else
         state(this).sheet_session.window_ids[state(this).sheet_index]
         if isinstance(state(this).sheet_session, PortablePropertySheet) and state(this).portable
         else state(this).portable.window if state(this).portable else 0, None),
        ("propsheet", lambda this, args: int(state(this).sheet_session is not None), None),
        ("progress", lambda this, args: int(state(this).progress is not None), None),
        ("progressValue", lambda this, args: progress_value(this, args, "value"),
         lambda this, args: progress_value(this, args, "value", True)),
        ("progressCanceled", lambda this, args: progress_value(this, args, "canceled"),
         lambda this, args: progress_value(this, args, "canceled", True)),
    ):
        cls.properties[name] = (NativeFunction("(getter)", context.callback(getter)),
                                NativeFunction("(setter)", context.callback(setter)) if setter else None)
    for name in _NAMES:
        method(name, lambda this, args: None)
    cls.members.update(_CONSTANTS)
    cls.members.update(NATIVE_CONSTANTS)
    for name in _CONSTANTS:
        if tjs.get_global(name) is None:
            context.export(name, cls.members[name])
    context.export("WIN32Dialog", cls)

    def release():
        for handle, (pages, _) in tuple(sheets.items()):
            native = pages[0][0]
            native.fn("DestroyWindow", native.W.BOOL, native.W.HWND)(handle)
        for dialog in tuple(active):
            dialog.close(-1, quiet=True)
        for _, cleanup in tuple(brushes.values()):
            cleanup()
        brushes.clear()
        addresses.clear()
        live_addresses.clear()
        handles.clear()
        blob_buffers.clear()

    context.defer(release)


PLUGINS = (PythonPlugin("win32dialog.dll", install),)
