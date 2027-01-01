# -*- coding: utf-8 -*-
"""Bind KiriKiri's native layers, windows, timing, graphics, and media services.

Host backends provide rendering, input, scheduling, and audio. KAG scripts
use the native TJS classes on top of those services.
"""

import math
import os
import posixpath
import re
import struct
import sys
import time
import wave
from collections import OrderedDict, deque
from contextlib import contextmanager
from dataclasses import replace
from functools import cached_property, lru_cache
from itertools import count
from threading import Event
from weakref import WeakKeyDictionary, WeakSet, WeakValueDictionary, ref

from .interp import (
    CallArguments, GlobalProperty, Interpreter, NativeClass, NativeFunction, NativeObject,
    TjsArray, TjsClass, TjsFunction, TjsObject, TjsRuntimeError, NULL, to_bool, to_int, to_num, to_str,
)
from .bitmap_layer_tree import (active_layer_cursor, bitmap_layer_tree, make_bitmap_layer_tree_owner_class,
                                primary_layer_offset)
from .compressed_pcm import CompressedPCM, open_compressed_pcm
from .geometry import layer_clip, make_rect_class
from .constants import KRKRZ_CONSTANTS
from .host_fonts import FONT_SUFFIXES, HostFonts, font_key
from .image_header import read_bitmap_metadata, read_image_header
from .layer_composite import complete_bitmap, has_special_blend
from .layer_pixels import (BLEND_MODES, LayerPixels, bitmap_pitch, blend_bitmap_pixel, blur_alpha_mask, clear_rgb_key,
                           blur_bitmap_glyph, decode_province)
from .menu import make_menu_item_class
from .midi_audio import MAX_FILE_BYTES, MAX_INIT_BYTES, MIDI_SUFFIXES, render_midi
from .pointer_velocity import PointerVelocity
from .prerendered_font import PrerenderedFont
from .touch import TOUCH_EVENTS, TouchState
from .wave_loop import wave_flag_edit
from .wave_pcm import WaveFileSamples, WavePCM, WavePreparationCancelled, prepare_wave_pcm, write_pcm_samples
from .wave_playback import LinkedWavePlayback
from .window_modes import fullscreen_candidates
from ..plugin_cache import plugin_cache_activity, plugin_cache_allowed, preserve_plugin_cache_activity
from ..utils.media import (
    AudioFormat,
    MovieFormat, WaveLoop, read_audio_format, read_mpeg_movie_format, read_wave_loop,
    read_webm_movie_format,
)
from ..utils.script_fix import png_storage_name
from ..utils.tlg import decode_tlg

__all__ = [
    "GuiBackend", "MockGuiBackend", "RenpyGuiBackend",
    "install_gui_native", "KRKR_IMAGES",
]

#: Shared lookup from layer identity or name to image storage.
KRKR_IMAGES = {}

#: Skip video when testing the runtime.
KRKR_SKIP_VIDEO = False
_MAX_GRAPHIC_CACHE_BYTES = 512 * 1024 * 1024
_DRAW_FACE_AUTO = 128


def _fn(name, cb):
    return NativeFunction(name, cb)


def _arg(args, i, default=None):
    return args[i] if i < len(args) else default


def _input_action(interp, owner, target, name, fields, args):
    if len(args) < len(fields):
        raise TjsRuntimeError("%s requires %s" % (name, ", ".join(fields)))
    action = interp.get_member(owner, "action")
    if hasattr(action, "call"):
        event = TjsObject()
        event.props.update({"type": name, "target": target})
        event.props.update(zip(fields, args))
        return action.call(interp, owner, [event])


def _write_pointer_velocity(args, start, tracker):
    velocity = tracker.estimate() if tracker is not None else None
    for index, value in enumerate(velocity if velocity is not None else (0.0, 0.0, 0.0), start):
        if isinstance(args, CallArguments):
            args.write(index, value)
        else:
            args[index] = value
    return int(velocity is not None)


def _touch_number(value, convert):
    if value is not None and not isinstance(value, (int, float, str)):
        raise TjsRuntimeError("Touch input requires a numeric value")
    return convert(value)


def _frame_millis(frame, frame_duration):
    return (frame * frame_duration + 999_999) // 1_000_000


def _image_extension(name):
    return posixpath.splitext(name.replace("\\", "/").rsplit(">", 1)[-1])[1].lower()


def _province_pixels(layer):
    return layer.get("_pixels") or layer.get("_deferred_pixels") or layer.get("_province_only")


def _province_pixel(pixels, x, y):
    if (pixels is not None and pixels.province is not None
            and 0 <= x < pixels.width and 0 <= y < pixels.height):
        return pixels.get(x, y, "province")
    return 0


def _uses_script_province_actions(layer):
    return hasattr(layer.get("processProvince"), "call")


def _window_primary_layer(window):
    if not isinstance(window, TjsObject) or window is NULL:
        return None
    tree = bitmap_layer_tree(window)
    if tree is not None:
        return None if window.invalid else tree.primary
    root = window.get("_primary_layer")
    if root is None or root.invalid:
        return None
    # KAG page exchanges also change the active root in the renderer.
    fore = window.get("fore")
    front = fore.get("base") if isinstance(fore, TjsObject) and fore is not NULL else None
    if isinstance(front, TjsObject) and front is not NULL and not front.invalid and front.get("window") is window:
        return front
    return root


def _layer_in_subtree(layer, root):
    if root in (None, NULL) or root.invalid:
        return False
    seen = set()
    while layer not in (None, NULL) and not layer.invalid and layer not in seen:
        if layer is root:
            return True
        seen.add(layer)
        layer = layer.get("parent")
    return False


def exchange_layer_subtrees(window, first, second):
    """Exchange Layer tree slots while keeping each Layer's own descendants."""
    if (first in (None, NULL) or second in (None, NULL) or first is second
            or first.invalid or second.invalid
            or first.get("window") is not window or second.get("window") is not window):
        return False

    def children(parent):
        return getattr(parent.get("children"), "items", ()) if parent not in (None, NULL) else ()

    def slot(layer):
        parent = layer.get("parent")
        siblings = children(parent)
        if parent not in (None, NULL) and layer not in siblings:
            return None
        return (parent, siblings.index(layer) if siblings else 0,
                bool(parent not in (None, NULL) and parent.get("_absolute_order_mode")),
                layer.get("_absolute_order_index"))

    def branch(ancestor, node):
        while node not in (None, NULL):
            parent = node.get("parent")
            if parent is ancestor:
                return node
            node = parent
        return None

    first_slot, second_slot = slot(first), slot(second)
    if first_slot is None or second_slot is None:
        return False
    tree = bitmap_layer_tree(window)
    # A KAG page can be nested beneath a separate window root. Only exchange
    # the actual window root when it occupies one of the exchanged slots.
    primary = tree.primary if tree is not None else window.get("_primary_layer")
    first_branch, second_branch = branch(first, second), branch(second, first)
    for layer in (first, second, first_branch, second_branch):
        if layer in (None, NULL):
            continue
        siblings = children(layer.get("parent"))
        if layer in siblings:
            siblings.remove(layer)

    def attach(layer, parent, order, absolute, absolute_index, *, append=False):
        layer.set("parent", parent if parent is not None else NULL)
        if parent in (None, NULL):
            return
        siblings = children(parent)
        new_absolute = bool(parent.get("_absolute_order_mode"))
        if append or new_absolute != absolute:
            siblings.append(layer)
            if new_absolute:
                last = max((to_int(item.get("_absolute_order_index")) for item in siblings[:-1]), default=-1)
                layer.set("_absolute_order_index", last + 1)
        else:
            siblings.insert(order, layer)
            if new_absolute:
                layer.set("_absolute_order_index", absolute_index)

    new_first_parent = second if first_branch is second else second_slot[0]
    new_second_parent = first if second_branch is first else first_slot[0]
    positions = ((first, new_first_parent, *second_slot[1:]),
                 (second, new_second_parent, *first_slot[1:]))
    for position in sorted(positions, key=lambda item: item[2]):
        attach(*position)
    if first_branch is not None and first_branch is not second:
        attach(first_branch, second, 0, False, None, append=True)
    if second_branch is not None and second_branch is not first:
        attach(second_branch, first, 0, False, None, append=True)
    if primary is first or primary is second:
        replacement = second if primary is first else first
        if tree is None:
            window.set("_primary_layer", replacement)
        else:
            tree.roots[0] = replacement
        primary.set("_primary", False)
        replacement.set("_primary", True)
    for name in ("left", "top", "visible"):
        previous = first.get(name)
        first.set(name, second.get(name))
        second.set(name, previous)
    return True


def _input_integer(value):
    if value is not None and not isinstance(value, (int, float, str)):
        raise TjsRuntimeError("Cannot convert the value to an Integer")
    return ((to_int(value) + 0x80000000) & 0xffffffff) - 0x80000000


def _native_bool(value):
    return int(isinstance(value, bytes) or to_bool(value))


def _pixel_buffer(pixels, access, plane="data"):
    if pixels is None or getattr(pixels, plane) is None:
        return 0
    if access == "pitch":
        return -bitmap_pitch(pixels.width, plane)
    return pixels.native_address(plane, write=access == "write")


def window_has_draw_device(window):
    device = window.get("_draw_device")
    if window.invalid or not isinstance(device, TjsObject) or device.invalid:
        return False
    owner = device.get("_window_ref")
    return owner is not None and owner() is window


_DRAWER_TYPES = {"dtNone": 0, "dtDrawDib": 1, "dtDBGDI": 2, "dtDBDD": 3, "dtDBD3D": 4}


def legacy_drawer_ready(window, *, zoomed=False):
    """Record the available equivalent drawer once a window has a frame."""
    if not window_has_draw_device(window):
        return
    device = window.get("_draw_device")
    if device.get("_drawer_zoomed") == zoomed:
        return
    preference = device.get("_preferred_drawer")
    selected = "dtDBGDI" if zoomed or preference == _DRAWER_TYPES["dtDBGDI"] else "dtDrawDib"
    device.set("_drawer", _DRAWER_TYPES[selected])
    device.set("_drawer_zoomed", zoomed)


def _set_sound_status(interp, backend, buffer, status):
    if buffer.get("status") == status:
        return
    if status == "stop" and isinstance(buffer.get("_wave_vis_pcm"), CompressedPCM):
        _clear_wave_vis_pcm(buffer)
    buffer.set("status", status)
    callback = buffer.get("onStatusChanged")
    if interp is not None and hasattr(callback, "call"):
        try:
            callback.call(interp, buffer, [status])
        except Exception as exc:
            backend.log("onStatusChanged: %r" % (exc,))


def _clear_wave_vis_pcm(buffer):
    pcm = buffer.get("_wave_vis_pcm")
    buffer.set("_wave_vis_pcm", None)
    if isinstance(pcm, CompressedPCM):
        pcm.close()


def _media_action(interp, this, args, owner, name, fields):
    if owner is None or owner is NULL:
        return
    if len(args) < len(fields):
        raise TjsRuntimeError("%s requires %d event arguments" % (name, len(fields)))
    action = interp.get_member(owner, "action")
    if hasattr(action, "call"):
        event = TjsObject()
        event.props.update(type=name, target=this)
        event.props.update(zip(fields, args))
        return action.call(interp, owner, [event])


def _single_real(value):
    if value is not None and not isinstance(value, (int, float, str)):
        raise TjsRuntimeError("Cannot convert the value to a Real coordinate")
    number = float(to_num(value))
    try:
        return struct.unpack("=f", struct.pack("=f", number))[0]
    except OverflowError:
        return math.copysign(math.inf, number)


def _media_int(value):
    if value is not None and not isinstance(value, (int, float, str)):
        raise TjsRuntimeError("Cannot convert the value to a media integer")
    return (to_int(value) + 0x80000000) % 0x100000000 - 0x80000000


def _movie_attenuation(steps):
    return int(math.log10(steps / 100) * 3322) if steps else -10000


def _movie_gain(attenuation):
    return 0.0 if attenuation <= -10000 else 10 ** (attenuation / 3322)


# ============================================================================
# GUI backends.
# ============================================================================


class GuiBackend:
    def __init__(self):
        self.prerendered_fonts = {}
        self.prerendered_font_files = WeakValueDictionary()
        self.plugin_font_faces = {}
        self._last_linear_reduction = None
        self.runtime_pixel_cache = None
        self.runtime_dynamic_images = None
        self.callback_image_prediction = None
        self.runtime_plugin_cache = None
        self.main_window = None
        self.windows = WeakSet()
        self._window_serial = 0
        self._cursor_ids = {}
        self.window_message_callbacks = {}
        self._layer_order_changed = False
        self.special_blend_layers = WeakSet()
        self.font_rasterizer = 1
        self._bitmap_cache = OrderedDict()
        self._bitmap_cache_bytes = 0
        self.graphic_cache_limit = 0
        self._bitmap_queue = deque()
        self._bitmap_loading = False
        self.input_roots = WeakValueDictionary()
        self.pointer_event = None
        self.audio_buffers = {}
        self.midi_initialization = b""
        self._wave_pcm_buffers = {}
        self._wave_pcm_handles = count(-1, -1)
        self.wave_global_volume = 100000
        self.wave_focus_mode = KRKRZ_CONSTANTS["sgfmNeverMute"]
        self._wave_muted = False

    def sound_gain(self, buffer, volume=None):
        volume = buffer.get("_volume") if volume is None else volume
        gain = volume * buffer.get("_volume2") / 100000 ** 2
        if not buffer.get("_native_wave"):
            return gain
        return 0.0 if self._wave_muted else gain * self.wave_global_volume / 100000

    @contextmanager
    def scoped_pcm_buffer(self, destination):
        """Expose a plugin-owned writable buffer to getVisBuffer for this call."""
        with memoryview(destination) as output:
            if output.readonly or not output.c_contiguous:
                raise ValueError("The PCM buffer must be writable and contiguous")
            handle = next(self._wave_pcm_handles)
            self._wave_pcm_buffers[handle] = output
            try:
                yield handle
            finally:
                del self._wave_pcm_buffers[handle]

    def wave_focus_muted(self):
        return False

    def refresh_wave_gain(self, changed=False):
        muted = self.wave_focus_muted()
        if not changed and muted == self._wave_muted:
            return
        self._wave_muted = muted
        now = time.monotonic()
        for channel, buffer in self.audio_buffers.items():
            if not buffer.get("_native_wave"):
                continue
            fade = buffer.get("_fade_ramp") if buffer.get("_fade_token") is not None else None
            if fade is None:
                self.set_audio_volume(channel, self.sound_gain(buffer))
                continue
            start, deadline, origin, target = fade
            duration = deadline - start
            left = max(0.0, deadline - now)
            current = target + (origin - target) * (left / duration) if duration else target
            self.set_audio_volume(channel, self.sound_gain(buffer, current))
            if left:
                self.set_audio_volume(channel, self.sound_gain(buffer, target), left)

    def record_mouse_movement(self, window, tick, x, y):
        position = (x, y)
        if window.get("mouseCursorState") == 1 and window.get("_cursor_hidden_at") != position:
            self.set_window_cursor_state(window, 0)
        window.set("_last_mouse_movement", position)
        tracker = window.get("_mouse_velocity")
        if tracker is None:
            tracker = PointerVelocity()
            window.set("_mouse_velocity", tracker)
        tracker.add(tick, x, y)

    def apply_window_cursor_state(self, window, *, active=True):
        if window is self.main_window:
            set_visible = getattr(getattr(self, "storage", None), "set_mouse_cursor_visible", None)
            if set_visible is not None:
                set_visible(not active or (window.get("mouseCursorState") == 0 and window.get("mouseCursor") != -1))

    def apply_layer_cursor(self, window, layer):
        cursor = active_layer_cursor(layer)
        window.set("mouseCursor", cursor)
        self.apply_window_cursor_state(window)
        host = getattr(self, "storage", None)
        operation = getattr(host, "set_layer_cursor", None)
        if operation is not None:
            operation(cursor)

    def load_layer_cursor(self, storage):
        host = getattr(self, "storage", None)
        path = host.find_storage(storage) if host is not None else None
        if path in self._cursor_ids:
            return self._cursor_ids[path]
        if not path or host is None:
            raise TjsRuntimeError("Cannot load cursor: " + storage)
        cursor = len(self._cursor_ids) + 2
        load = getattr(host, "load_layer_cursor", None)
        try:
            data = host.storage_read(storage)
            if not (data.startswith((b"\0\0\2\0", b"\0\0\1\0")) or
                    (data[:4] == b"RIFF" and data[8:12] == b"ACON")):
                raise ValueError("Invalid cursor image")
            if load is not None:
                load(cursor, data)
        except (OSError, TjsRuntimeError, ValueError) as exc:
            raise TjsRuntimeError("Cannot load cursor: " + storage) from exc
        self._cursor_ids[path] = cursor
        return cursor

    def key_target(self, window, event):
        target = max((candidate for candidate in self.windows
                      if not candidate.invalid and candidate.get("visible") and candidate.get("_trapKey")),
                     key=lambda candidate: candidate.get("_window_serial"), default=None)
        if target is None:
            return window
        ready = target.get("_trapped_keys_ready") or event == "onKeyDown"
        if ready or event == "onKeyUp":
            target.set("_trapped_keys_ready", True)
        return target if ready else None

    def set_window_cursor_state(self, window, value):
        if value == 1 and window.get("mouseCursorState") != 1:
            window.set("_cursor_hidden_at", window.get("_last_mouse_movement"))
        window.set("mouseCursorState", value)
        self.apply_window_cursor_state(window)

    def reset_mouse_velocity(self, window):
        tracker = window.get("_mouse_velocity")
        if tracker is not None:
            tracker.clear()

    @staticmethod
    def node_enabled(layer):
        seen = set()
        while isinstance(layer, TjsObject) and layer is not NULL:
            if layer.invalid or layer in seen or not to_bool(layer.get("enabled")):
                return False
            seen.add(layer)
            layer = layer.get("parent")
        return True

    def node_focusable(self, layer):
        if not isinstance(layer, TjsObject) or layer is NULL or not to_bool(layer.get("focusable")):
            return False
        if not self.node_enabled(layer):
            return False
        while isinstance(layer, TjsObject) and layer is not NULL:
            if not to_bool(layer.get("visible")):
                return False
            layer = layer.get("parent")
        return True

    def _snapshot_node_enabled(self, layer, states):
        if type(layer) is not TjsObject or type(self).node_enabled is not GuiBackend.node_enabled:
            return self.node_enabled(layer)
        if layer.invalid or not to_bool(layer.get("enabled")):
            return False
        parent = layer.get("parent")
        if type(parent) is TjsObject and parent in states:
            return states[parent]
        return self.node_enabled(parent)

    def _focus_nodes(self, window):
        root = _window_primary_layer(window)
        if root is None:
            return []
        is_primary = self._focus_page_filter(window)
        nodes, pending, seen = [], [root], set()
        while pending:
            node = pending.pop()
            if node.invalid or node in seen or not is_primary(node):
                continue
            seen.add(node)
            nodes.append(node)
            pending.extend(reversed(getattr(node.get("children"), "items", ())))
        return nodes

    def _focus_page_filter(self, window):
        return self.is_primary

    def focus_neighbor(self, layer, forward):
        nodes = self._focus_nodes(layer.get("window"))
        candidate = NULL
        if len(nodes) > 1 and layer in nodes:
            if not forward:
                nodes.reverse()
            index = nodes.index(layer) + 1
            candidate = next((node for node in nodes[index:] + nodes[:index]
                              if self.node_focusable(node) and to_bool(node.get("joinFocusChain"))), NULL)
        event = "onSearchNextFocusable" if forward else "onSearchPrevFocusable"
        layer.set("_focus_candidate", candidate)
        try:
            self.interp.get_member(layer, event).call(self.interp, layer, [candidate])
            return layer.get("_focus_candidate")
        finally:
            layer.delete("_focus_candidate")

    def move_focus(self, window, forward):
        if _window_primary_layer(window) is None:
            return NULL
        current = window.get("focusedLayer")
        if current is NULL or current is None or current.invalid:
            candidate = next((node for node in self._focus_nodes(window)
                              if self.node_focusable(node) and to_bool(node.get("joinFocusChain"))), NULL)
        else:
            candidate = self.focus_neighbor(current, forward)
        if candidate is not NULL:
            self.focus_layer(candidate, forward, window=window)
        return candidate

    def focus_layer(self, layer, forward=True, *, window=None):
        if window is None and layer is not NULL:
            window = layer.get("window")
        if _window_primary_layer(window) is None:
            return False
        previous = window.get("focusedLayer")
        if layer is not NULL:
            if layer.get("window") is not window or not self.node_focusable(layer):
                return False
            layer.set("_focus_candidate", layer)
            try:
                self.interp.get_member(layer, "onBeforeFocus").call(self.interp, layer, [layer, previous, forward])
                candidate = layer.get("_focus_candidate")
            finally:
                layer.delete("_focus_candidate")
            layer = candidate
            if layer is not NULL and (layer.get("window") is not window or not self.node_focusable(layer)):
                return False
        if previous is layer:
            return False
        if window.get("_focus_changing"):
            raise TjsRuntimeError("Cannot change focus while processing a focus event")
        window.set("_focus_changing", True)
        window.set("focusedLayer", layer)
        try:
            if previous is not NULL and previous is not None and not previous.invalid:
                self.interp.get_member(previous, "onBlur").call(self.interp, previous, [layer])
            if layer is not NULL and not layer.invalid:
                self.interp.get_member(layer, "onFocus").call(self.interp, layer, [previous, forward])
        finally:
            window.delete("_focus_changing")
        tree = bitmap_layer_tree(window)
        if tree is not None:
            tree.ime_changed()
            tree.attention_changed()
        elif any(node is not None and node is not NULL and node.get("imeMode")
                 for node in (previous, layer)):
            self.redraw_window(window)
        return True

    def text_input_rect(self, window):
        if window is None or not window.get("visible") or window.get("_closed"):
            return None
        focused = window.get("focusedLayer")
        if focused is None or focused is NULL or focused.invalid or not focused.get("imeMode"):
            return None
        font = focused.get("font")
        height = max(1, to_int(font.get("height"))) if font is not None else 1
        target = focused
        while target is not None and target is not NULL:
            if target.get("useAttention"):
                left, top = primary_layer_offset(target)
                return left + target.get("attentionLeft"), top + target.get("attentionTop"), 1, height
            target = target.get("parent")
        return 0, 0, 1, height

    def layer_hover_hint(self, window, layer):
        if layer is None:
            self.set_window_hint(window, None, "")
        elif not layer.get("ignoreHintSensing"):
            source = layer
            while source.get("showParentHint"):
                parent = source.get("parent")
                if parent is None or parent is NULL:
                    break
                source = parent
            self.set_window_hint(window, layer, source.get("hint"))

    def set_window_hint(self, window, sender, text):
        if window is None or window.invalid or window.get("_closed"):
            return
        previous_sender, previous_text, _ = window.get("_layer_hint") or (None, "", None)
        if sender is previous_sender and text == previous_text:
            return
        token = object()
        window.set("_layer_hint", (sender, text, token))

        def deliver(message):
            system = self.interp.get_global("System")
            if (window.invalid or window.get("_closed") or not window.get("visible")
                    or (system is not None and to_bool(system.get("eventDisabled")))):
                return
            callback = self.interp.get_member(window, "onHintChanged")
            if hasattr(callback, "call"):
                x, y = self.hint_pointer_position()
                callback.call(self.interp, window, [message, int(x), int(y), int(bool(message))])

        if not text or text != previous_text:
            self.schedule(0, lambda: deliver(""))
        delay = window.props.get("hintDelay", 500)
        if text and delay >= 0:
            def show():
                active = window.get("_layer_hint")
                if active is not None and active[2] is token:
                    deliver(text)
            self.schedule(delay, show)

    def hint_pointer_position(self):
        return 0, 0

    def check_focus_after_layer_change(self, layer):
        window = layer.get("window")
        if window is None or window is NULL:
            return
        focused = window.get("focusedLayer")
        if focused is not None and focused is not NULL and not self.node_focusable(focused):
            candidate = self.focus_neighbor(layer, True)
            if candidate is focused:
                candidate = NULL
            self.focus_layer(candidate, window=window)

    def release_mouse_capture(self, window):
        tree = bitmap_layer_tree(window)
        if tree is not None:
            tree.release_capture()
            return
        root = self.input_roots.get(window)
        if root is not None:
            root.release_mouse_capture()

    def redraw_window(self, window):
        self.redraw_layers()

    def schedule(self, ms, callback):
        pass

    def run_in_background(self, work):
        """Start a worker when the platform can execute it independently."""
        return False

    def trigger(self, callback, mode=0):
        pass

    def play_sound(self, name, loop=False):
        pass

    def stop_sound(self, name):
        pass

    def play_movie(self, name, left=0, top=0, width=0, height=0, *, mode=0):
        pass

    def set_movie_audio(self, channel, volume, pan):
        pass

    def load_image(self, layer, storage):
        pass

    def draw_text(self, layer, x, y, text, color, paint=()):
        pass

    def text_mask(self, layer, text, antialias):
        return None

    def font_mask(self, face, size, text, style, antialias, *, face_is_file_name=False):
        return None

    def native_text_glyphs(self, face, size, text, style, antialias, *, face_is_file_name=False):
        return None

    def measure_text_width(self, face, size, text, **properties):
        return None

    def font_ascent(self, face, size, bold=False, italic=False, *, face_is_file_name=False):
        return size

    def clear_font_cache(self):
        if self.runtime_pixel_cache is not None:
            self.runtime_pixel_cache.clear()

    def list_fonts(self):
        return []

    def clear_text(self, layer):
        pass

    def draw_rect(self, layer, x, y, w, h, color):
        pass

    def read_layer_pixels(self, storage):
        if png_storage_name(storage, tlg_only=True) != storage:
            path = self.bitmap_path(storage)
            if path is None:
                raise FileNotFoundError(storage)
            return self.read_bitmap(path)[0]
        return LayerPixels.from_png(self.storage.storage_read(storage))

    def bitmap_path(self, name):
        return self.storage.find_storage(name)

    def province_companion_path(self, name):
        storage = getattr(self, "storage", None)
        if storage is None:
            return None
        stem = posixpath.splitext(name.replace("\\", "/"))[0] + "_p"
        for extension in (".png", ".bmp"):
            placed = storage.find_storage(stem + extension)
            if placed is not None:
                return placed
        return None

    def cached_bitmap(self, path):
        record = self._bitmap_cache.get(path)
        if record is None:
            return None
        self._bitmap_cache.move_to_end(path)
        width, height, rgba, metadata = record
        return LayerPixels(width, height, rgba), metadata

    def _cache_bitmap(self, path, pixels, metadata):
        size = len(pixels.data)
        if size > self.graphic_cache_limit:
            return
        previous = self._bitmap_cache.pop(path, None)
        if previous is not None:
            self._bitmap_cache_bytes -= len(previous[2])
        self._bitmap_cache[path] = (pixels.width, pixels.height, bytes(pixels.data), metadata)
        self._bitmap_cache_bytes += size
        self._trim_bitmap_cache()

    def _trim_bitmap_cache(self):
        while self._bitmap_cache_bytes > self.graphic_cache_limit:
            _, (_, _, rgba, _) = self._bitmap_cache.popitem(last=False)
            self._bitmap_cache_bytes -= len(rgba)

    def set_graphic_cache_limit(self, value):
        limit = to_int(value) & ((1 << 32) - 1)
        self.graphic_cache_limit = min(_MAX_GRAPHIC_CACHE_BYTES, limit)
        self._trim_bitmap_cache()

    def clear_graphic_cache(self):
        self._bitmap_cache.clear()
        self._bitmap_cache_bytes = 0
        if self.runtime_pixel_cache is not None:
            self.runtime_pixel_cache.clear()
        if self.runtime_dynamic_images is not None:
            self.runtime_dynamic_images.reset()
        if self.callback_image_prediction is not None:
            self.callback_image_prediction.reset()
        if self.runtime_plugin_cache is not None:
            self.runtime_plugin_cache.reset()

    def compact_graphics(self, level):
        if level >= KRKRZ_CONSTANTS["clDeactivate"]:
            self._last_linear_reduction = None
        if level >= KRKRZ_CONSTANTS["clMinimize"]:
            self.clear_graphic_cache()
        elif level >= KRKRZ_CONSTANTS["clDeactivate"]:
            if self.runtime_pixel_cache is not None:
                self.runtime_pixel_cache.clear()
            if self.runtime_dynamic_images is not None:
                self.runtime_dynamic_images.reset()
            if self.callback_image_prediction is not None:
                self.callback_image_prediction.reset()
            if self.runtime_plugin_cache is not None:
                self.runtime_plugin_cache.reset()

    def touch_images(self, names, limit, timeout):
        capacity = self.graphic_cache_limit
        budget = capacity + limit if limit < 0 else min(limit or capacity, capacity)
        if budget <= 0:
            return
        deadline = time.monotonic() + timeout / 1000 if timeout else None
        paths = []
        loaded_bytes = 0
        for name in names:
            if loaded_bytes >= budget or (deadline is not None and time.monotonic() >= deadline):
                break
            try:
                path = self.bitmap_path(name)
                if path is None and not _image_extension(name):
                    path = next((path for ext in (".png", ".jpg", ".jpeg", ".bmp", ".tlg", ".tlg5", ".tlg6", ".webp")
                                 if (path := self.bitmap_path(name + ext)) is not None), None)
                if path is not None:
                    loaded_bytes += self._touch_bitmap(path)
                    paths.append(path)
            except Exception:
                # A missing or unreadable image does not abort the preload list.
                continue
        for path in reversed(paths):
            if path in self._bitmap_cache:
                self._bitmap_cache.move_to_end(path)

    def _touch_bitmap(self, path):
        record = self._bitmap_cache.get(path)
        if record is not None:
            self._bitmap_cache.move_to_end(path)
            return len(record[2])
        pixels, _ = self.read_bitmap(path)
        return len(pixels.data)

    def _decode_bitmap_pixels(self, stream, path, extension):
        raw = stream.read()
        if extension in (".tlg", ".tlg5", ".tlg6"):
            decoded = decode_tlg(raw)
            if decoded is None:
                raise ValueError("Invalid TLG image")
            width, height, rgba = decoded
            return LayerPixels(width, height, rgba)
        return LayerPixels.from_png(raw)

    def _decode_bitmap(self, stream, path):
        extension = _image_extension(path)
        metadata = read_bitmap_metadata(stream, extension)
        if extension == ".png":
            stream.seek(0)
        return self._decode_bitmap_pixels(stream, path, extension), metadata

    def read_bitmap(self, path):
        cached = self.cached_bitmap(path)
        if cached is not None:
            return cached
        with self.storage.storage_open(path) as stream:
            pixels, metadata = self._decode_bitmap(stream, path)
        self._cache_bitmap(path, pixels, metadata)
        return pixels, metadata

    def _bitmap_request_version(self, path):
        return None

    def queue_bitmap(self, path, callback):
        self._bitmap_queue.append((path, callback))
        self._next_bitmap()

    def _next_bitmap(self):
        if self._bitmap_loading or not self._bitmap_queue:
            return
        self._bitmap_loading = True
        path, callback = self._bitmap_queue.popleft()
        source_version = self._bitmap_request_version(path)

        def complete(pixels, metadata, message):
            try:
                if pixels is not None and source_version == self._bitmap_request_version(path):
                    self._cache_bitmap(path, pixels, metadata)
                callback(pixels, metadata, message)
            finally:
                self._bitmap_loading = False
                self._next_bitmap()

        self._dispatch_bitmap(path, complete)

    def _dispatch_bitmap(self, path, complete):
        def load():
            try:
                with self.storage.storage_open(path) as stream:
                    pixels, metadata = self._decode_bitmap(stream, path)
            except Exception as exc:
                complete(None, {}, str(exc) or "Image load failed")
            else:
                complete(pixels, metadata, "")

        self.schedule(0, load)

    def image_size(self, storage):
        return None

    def window_fullscreen(self, window):
        if window is None or window is NULL:
            return False
        if window is self.main_window:
            storage = getattr(self, "storage", None)
            fullscreen = getattr(storage, "is_fullscreen", None)
            if fullscreen is not None:
                return fullscreen()
        return to_bool(window.get("_fullscreen"))

    def window_viewport(self, window, width, height):
        if window is None or window is NULL:
            return 1.0, 1.0, 0.0, 0.0
        fullscreen = self.window_fullscreen(window)
        client = window.get("_client_view_size") if not fullscreen else None
        unit_x, unit_y = (max(1, width) / client[0], max(1, height) / client[1]) if client else (1.0, 1.0)
        numerator, denominator = window.get("zoomNumer"), window.get("zoomDenom")
        if fullscreen or numerator is None or denominator is None:
            zoom_x = zoom_y = 1.0
        elif numerator * denominator > 0:
            zoom_x = zoom_y = numerator / denominator
        else:
            # The Win32 draw device clamps a degenerate destination to one pixel.
            fore = window.get("fore")
            base = fore.get("base") if fore is not None and fore is not NULL else None
            source_w = to_int(base.get("width")) if base is not None and base is not NULL else width
            source_h = to_int(base.get("height")) if base is not None and base is not NULL else height
            zoom_x = 1 / max(1, source_w)
            zoom_y = 1 / max(1, source_h)
        left = to_int(window.get("layerLeft"))
        top = to_int(window.get("layerTop"))
        return zoom_x * unit_x, zoom_y * unit_y, left * unit_x, top * unit_y

    def window_scrollbars(self, window, width, height):
        if window is None or window is NULL or not window.get("_show_scroll_bars") or self.window_fullscreen(window):
            return None
        source = _window_primary_layer(window)
        if source is None:
            fore = window.get("fore")
            source = fore.get("base") if isinstance(fore, TjsObject) and fore is not NULL else None
        if source is None or source is NULL:
            return None
        sx, sy, left, top = self.window_viewport(window, width, height)
        content_width = math.ceil(to_int(source.get("width")) * sx + max(0, left))
        content_height = math.ceil(to_int(source.get("height")) * sy + max(0, top))
        from .legacy_windows import WindowScrollbars

        return WindowScrollbars.for_extent(width, height, content_width, content_height)

    def _copy_image_pixels(self, target, source, src, dest, *, face, clip, linear):
        preparation = self.runtime_dynamic_images
        if (preparation is not None and not linear and face == 0 and clip is None and target is not source
                and dest == (0, 0, target.width, target.height) and src[2:] == dest[2:]
                and src[2:] != (source.width, source.height)
                and type(target.data) is bytearray and len(target.data) == target.width * target.height * 4):
            frame = preparation.copy_atlas(source, src)
            if frame is not None:
                target.writable_data()[:] = frame
                return
        # A repeated frame can reuse its thumbnail. Compare the actual pixels.
        if (not plugin_cache_allowed() or not linear or face != 0 or clip is not None
                or src != (0, 0, source.width, source.height)
                or dest != (0, 0, target.width, target.height)
                or target.width > source.width or target.height > source.height
                or not 0 < len(target.data) <= 262_144
                or not 4 * len(target.data) <= len(source.data) <= 8 * 1024 * 1024):
            target.copy(source, src, dest, clip=clip, face=face, linear=linear)
            return
        sizes = (source.width, source.height, target.width, target.height)
        previous = self._last_linear_reduction
        if previous is not None and previous[0] == sizes and previous[1] == source.data:
            target.replace_data(previous[2])
            return
        target.copy(source, src, dest, linear=True)
        self._last_linear_reduction = (sizes, bytes(source.data), bytes(target.data))

    def publish_layer_pixels(self, layer, pixels):
        pass

    def assign_layer_image(self, dst, src, pixels):
        pass

    def layer_order_changed(self, layer):
        if bitmap_layer_tree(layer.get("window")) is not None:
            return
        seen = {id(layer)}
        while isinstance(parent := layer.get("parent"), TjsObject) and parent is not NULL:
            if id(parent) in seen:
                return
            seen.add(id(parent))
            layer = parent
        layer.set("_explicit_child_order", True)
        self._layer_order_changed = True
        self.redraw_layers()

    def layer_parent_changed(self, layer):
        if bitmap_layer_tree(layer.get("window")) is None:
            self.redraw_layers()

    def release_layer(self, layer):
        self.special_blend_layers.discard(layer)

    def layer_mask_hit(self, layer, x, y):
        threshold = to_int(layer.get("hitThreshold"))
        if threshold >= 256:
            return False
        if layer.get("_without_image"):
            return threshold <= 0
        x -= to_int(layer.get("imageLeft"))
        y -= to_int(layer.get("imageTop"))
        pixels = layer.get("_pixels")
        width = pixels.width if pixels is not None else to_int(layer.get("imageWidth"))
        height = pixels.height if pixels is not None else to_int(layer.get("imageHeight"))
        if width and height and not (0 <= x < width and 0 <= y < height):
            return False
        if threshold <= 0:
            return True
        if pixels is None:
            entry = getattr(self, "loaded", {}).get(id(layer), {})
            if not (layer._rpkrkr_image_storage or layer.get("_deferred_pixels") is not None
                    or entry.get("storage") or entry.get("rect")):
                return False
        pixels = self.layer_main_pixels(layer)
        return 0 <= x < pixels.width and 0 <= y < pixels.height and pixels.get(x, y, "mask") >= threshold

    def order_layers(self, entries, get_layer):
        """Apply script-requested sibling order to each connected layer tree."""
        if not self._layer_order_changed:
            return entries
        entries = list(entries)
        groups = {}
        children_by_parent = {}
        for position, entry in enumerate(entries):
            layer = get_layer(entry)
            if not isinstance(layer, TjsObject) or layer is NULL:
                continue
            order = []
            seen = {id(layer)}
            while isinstance(parent := layer.get("parent"), TjsObject) and parent is not NULL:
                if id(parent) in seen:
                    break
                if parent not in children_by_parent:
                    children_by_parent[parent] = {id(child): index for index, child in enumerate(
                        getattr(parent.get("children"), "items", ()))}
                index = children_by_parent[parent].get(id(layer))
                if index is None:
                    break
                order.append(index)
                seen.add(id(parent))
                layer = parent
            else:
                if layer.get("_explicit_child_order"):
                    groups.setdefault(layer, []).append((position, tuple(reversed(order))))
        ordered = entries.copy()
        for group in groups.values():
            for (target, _), (source, _) in zip(group, sorted(group, key=lambda item: item[1])):
                ordered[target] = entries[source]
        return ordered

    def redraw_layers(self):
        pass

    def commit_texts(self, src_layer, dst_layer, dx, dy):
        pass


class MockGuiBackend(GuiBackend):
    def is_primary(self, layer):
        return True

    def __init__(self):
        super().__init__()
        self.scheduled = []
        self.triggered = []
        self.sounds = []
        self.movies = []

    def schedule(self, ms, callback):
        self.scheduled.append((ms, preserve_plugin_cache_activity(callback)))

    def trigger(self, callback, mode=0):
        self.triggered.append((mode, preserve_plugin_cache_activity(callback)))

    def play_sound(self, name, loop=False):
        self.sounds.append((name, loop))

    def stop_sound(self, name):
        self.sounds = [s for s in self.sounds if s[0] != name]

    def play_movie(self, name, left=0, top=0, width=0, height=0, *, mode=0):
        self.movies.append(name)

    def load_image(self, layer, storage):
        self.images = getattr(self, "images", [])
        self.images.append((layer.get("name") or "", storage))

    def draw_text(self, layer, x, y, text, color, paint=()):
        self.texts = getattr(self, "texts", [])
        self.texts.append((layer.get("name") or "", x, y, text, color))

    def clear_text(self, layer):
        pass

    def draw_rect(self, layer, x, y, w, h, color):
        self.rects = getattr(self, "rects", [])
        self.rects.append((layer.get("name") or "", x, y, w, h, color))


class RenpyGuiBackend(GuiBackend):
    """Provide rendering and media services for the Ren'Py runtime."""

    def __init__(self):
        super().__init__()
        #: Image storage keyed by layer identity.
        self.images = {}
        self._img_tail = {}
        #: Root displayable for the active KAG window.
        self.root = None
        #: KAG Layer -> [(x, y, text, color)]
        self.texts = {}
        #: KAG Layer -> (x, y, w, h, color)
        self.rects = {}
        #: Province masks keyed by storage name.
        self.masks = {}
        self.mask_paths = {}
        #: Scheduled callbacks ordered by deadline.
        self.pending = []
        #: Ren'Py channels assigned to individual audio buffers.
        self.audio_channels = {"se": 0, "bgm": 0}
        self._linked_audio = {}
        #: Active video playback state.
        self.video = None
        self.layer_movies = {}
        self._movie_audio = (0, 0)
        #: Interpreter used to deliver script callbacks.
        self.interp = None
        #: Most recent audio error.
        self.audio_error = None
        #: Live layer records keyed by identity.
        self.loaded = {}
        #: Pending transition request.
        self.transition_request = None
        #: Layer that receives the transition completion callback.
        self.transition_layer = None
        #: Source layer for the transition, typically on KAG's back page.
        self.transition_src = None
        self.transition_rule = ""
        self.transition_vague = 0
        self._image_sizes = {}
        self._decoded_images = OrderedDict()
        self._decoded_metadata = {}
        self._decoded_image_bytes = 0
        self._image_source_versions = OrderedDict()
        self._missing_image_source = object()
        self.runtime_prefetch = None
        self.runtime_image_factory = None
        self.runtime_learning = None
        self.runtime_parser = None

    def is_primary(self, layer):
        """Return whether this layer belongs to the displayed KAG page."""
        window = layer.get("window") if layer is not None else None
        if window is None or window is NULL:
            return True
        # Drawing records can outlive a layer's attachment. The original draws
        # from the root, so a detached subtree must not be drawn or hit-tested.
        if window.get("_window_serial") and not _layer_in_subtree(layer, window.get("_primary_layer")):
            return False
        fore, back = window.get("fore"), window.get("back")
        if back is None or back is NULL:
            return True
        front_base = fore.get("base") if fore is not None else None
        back_base = back.get("base")
        # KAG creates back.base as a child of fore.base. Stop at the nearest
        # page boundary, even after scripts swap pages or reparent a child.
        seen = set()
        while layer is not None and layer is not NULL and id(layer) not in seen:
            if layer is front_base:
                return True
            if layer is back_base:
                return False
            for group in ("layers", "messages"):
                if layer in getattr(back.get(group), "items", ()):
                    return False
                if fore is not None and layer in getattr(fore.get(group), "items", ()):
                    return True
            seen.add(id(layer))
            layer = layer.get("parent")
        return True

    def _focus_page_filter(self, window):
        if type(window) is not TjsObject or type(self).is_primary is not RenpyGuiBackend.is_primary:
            return self.is_primary
        fore, back = window.get("fore"), window.get("back")
        if type(fore) is not TjsObject or type(back) is not TjsObject:
            return self.is_primary

        # Check the same page boundaries as is_primary, in their original order.
        primary = {id(fore.get("base")): True}
        primary.setdefault(id(back.get("base")), False)
        for group in ("layers", "messages"):
            for page, on_front in ((back, False), (fore, True)):
                members = page.get(group)
                if members is None:
                    continue
                if type(members) is not TjsArray:
                    return self.is_primary
                for member in members.items:
                    if type(member) is not TjsObject and member is not None and member is not NULL:
                        return self.is_primary
                    primary.setdefault(id(member), on_front)

        def is_primary(node):
            if type(node) is not TjsObject or node.get("window") is not window:
                return self.is_primary(node)
            path = set()
            layer = node
            on_front = True
            while layer is not None and layer is not NULL:
                if type(layer) is not TjsObject:
                    return self.is_primary(node)
                key = id(layer)
                if key in primary:
                    on_front = primary[key]
                    break
                if key in path:
                    break
                path.add(key)
                layer = layer.get("parent")
            for key in path:
                primary[key] = on_front
            return on_front

        return is_primary

    def commit_texts(self, src_layer, dst_layer, dx, dy):
        """Merge finalized line text into the KAG message layer."""
        src = self.loaded.get(id(src_layer))
        dst = self.loaded.get(id(dst_layer))
        if src is None or dst is None:
            return
        stexts = src.get("texts")
        if not isinstance(stexts, dict):
            return
        dtexts = dst.get("texts")
        if not isinstance(dtexts, dict):
            dtexts = {}
            dst["texts"] = dtexts
        ddx = to_int(dx)
        ddy = to_int(dy)
        for (x, y), v in list(stexts.items()):
            nx = ddx + to_int(x)
            ny = ddy + to_int(y)
            # KAG can copy a line with several small offsets for pixel effects.
            # The text renderer keeps one glyph entry for nearby duplicate copies.
            _dup = False
            for (_ex, _ey), _ev in dtexts.items():
                try:
                    if (_ev[2] == v[2] and abs(_ex - nx) <= 2
                            and abs(_ey - ny) <= 2):
                        _dup = True
                        break
                except Exception:
                    continue
            if _dup:
                continue
            dtexts[(nx, ny)] = (nx, ny, *v[2:])
        # Mark the image dirty so MessageLayer.clearLayer can redraw its frame.
        try:
            dst_layer.set("imageModified", True)
        except Exception:
            pass

    def schedule(self, ms, callback):
        import time
        self.pending.append((time.time() + ms / 1000.0, preserve_plugin_cache_activity(callback)))

    def run_in_background(self, work):
        from renpy import exports as renpy

        if renpy.emscripten:
            return False
        renpy.invoke_in_thread(preserve_plugin_cache_activity(work))
        return True

    def run_pending(self):
        """Run callbacks that are due on the current Ren'Py tick."""
        import time
        from renpy.game import CONTROL_EXCEPTIONS
        now = time.time()
        due = [entry for entry in self.pending if entry[0] <= now]
        if due:
            self.pending = [entry for entry in self.pending if entry[0] > now]
            for _, callback in due:
                try:
                    callback()
                except CONTROL_EXCEPTIONS:
                    raise
                except Exception:
                    pass
        self.poll_audio()
        self.poll_video()
        self.poll_layer_movies()
        self.storage.poll_window_message_hook()
        return bool(due)

    # Audio.

    def log(self, msg):
        try:
            import renpy

            logdir = os.environ.get("RENPY_LOG_BASE", renpy.config.logdir)
            path = os.path.join(logdir or renpy.config.basedir, "_krkr_backend.log")
            with open(path, "a", encoding="utf-8") as f:
                first_write = not f.tell()
                f.write("%s  %s\n" % (time.strftime("%H:%M:%S"), msg))
            if first_write:
                renpy.util.expose_file(path)
        except Exception:
            pass

    def alloc_audio_channel(self, pool):
        """Allocate a separate Ren'Py channel for one KAG audio buffer."""
        from renpy.exports import music as rmusic

        n = self.audio_channels.get(pool, 0)
        ch = "krkr%s%d" % (pool, n)
        mixer = "sfx" if pool == "se" else "music"
        if not rmusic.channel_defined(ch):
            # TJS can create buffers after Ren'Py has left its init phase.
            rmusic.register_channel(ch, mixer=mixer, loop=False, stop_on_mute=False, force=True)
        self.audio_channels[pool] = n + 1
        return ch

    def retain_modal_audio(self, game_context, modal_context):
        # TJS keeps running during showModal, so its channel changes must
        # survive returning to the outer Ren'Py interaction.
        music = game_context.music.copy()
        for pool, count in self.audio_channels.items():
            for index in range(count):
                channel = f"krkr{pool}{index}"
                if channel in modal_context.music:
                    music[channel] = modal_context.music[channel]
        game_context.music = music

    def resolve_storage(self, storage):
        extensions = (".wav", ".ogg", ".mp3", ".tcw", *MIDI_SUFFIXES)
        if self.storage.is_zip_storage(storage):
            candidates = (storage,) if posixpath.splitext(storage)[1] else (storage, *(storage + ext for ext in extensions))
            return next((name for name in candidates if self.storage.mounted_zip_entry(name) is not None), None)
        return self.storage.asset_path(storage, extensions, include_game_files=True)

    def _audio_decoder(self, path):
        plugins = self.interp.plugins if self.interp is not None else None
        return plugins.audio_decoders.get(posixpath.splitext(path)[1].casefold()) if plugins else None

    def _mounted_audio(self, path):
        if path.casefold().startswith("zip://"):
            return self.storage.mounted_zip_entry(path)

    @staticmethod
    def _open_resolved_audio(path, mounted=None):
        from renpy.exports import open_file

        return mounted[0].open(mounted[1]) if mounted is not None else open_file(path, encoding=False)

    @lru_cache(maxsize=4)
    def _decoded_audio(self, path, decoder, mounted=None):
        with self._open_resolved_audio(path, mounted) as stream:
            return decoder(stream)

    @lru_cache(maxsize=128)
    def _audio_description(self, path, decoder=None, mounted=None):
        from renpy import exports as renpy

        if not hasattr(renpy, "open_file"):
            return None, None
        try:
            pcm = self._decoded_audio(path, decoder, mounted) if decoder is not None else None
            if pcm is None:
                with self._open_resolved_audio(path, mounted) as stream:
                    info = read_audio_format(stream)
            else:
                info = AudioFormat(pcm.rate, pcm.channels, 16, pcm.frames)
        except (OSError, EOFError, ValueError):
            return None, None
        try:
            metadata = read_wave_loop(self.storage.storage_read(path + ".sli"))
        except (AttributeError, FileNotFoundError, KeyError):
            metadata = WaveLoop()
        if info is None and (metadata.links or metadata.labels):
            # For MP3 with a sidecar, get the sample clock from the installed PCM decoder.
            try:
                source = open_compressed_pcm(self._open_resolved_audio(path, mounted))
                if source is not None:
                    try:
                        info = AudioFormat(source.rate, source.channels, 16, max(0, source.frames))
                    finally:
                        source.close()
            except (OSError, EOFError, ValueError):
                pass
        if info is None or not info.rate:
            if metadata.needs_link_player:
                self.log("SLI links unavailable for %s: no seekable PCM decoder" % path)
            return None, None
        return info, metadata

    def audio_format(self, name):
        path = self.resolve_storage(name)
        return self._audio_description(path, self._audio_decoder(path), self._mounted_audio(path))[0] if path else None

    def wave_loop(self, name):
        path = self.resolve_storage(name)
        return self._audio_description(path, self._audio_decoder(path), self._mounted_audio(path))[1] if path else None

    def open_audio_pcm(self, storage):
        path = self.resolve_storage(storage)
        if path is None:
            raise FileNotFoundError(storage)
        decoder = self._audio_decoder(path)
        mounted = self._mounted_audio(path)
        if decoder is not None:
            from io import BytesIO

            pcm = self._decoded_audio(path, decoder, mounted)
            if pcm is not None:
                return BytesIO(pcm.wav())
        return self._open_resolved_audio(path, mounted)

    def open_audio_samples(self, storage):
        path = self.resolve_storage(storage)
        if path is None:
            raise FileNotFoundError(storage)
        mounted = self._mounted_audio(path)
        decoder = self._audio_decoder(path)
        if decoder is not None:
            pcm = self._decoded_audio(path, decoder, mounted)
            if pcm is not None:
                return pcm
        try:
            with self._open_resolved_audio(path, mounted) as stream:
                return WavePCM.read(stream)
        except (EOFError, wave.Error):
            return open_compressed_pcm(self._open_resolved_audio(path, mounted))

    def prepare_wave_audio(self, storage, filters, cancel, ready):
        import renpy

        try:
            stream = self.open_audio_pcm(storage)
        except (OSError, ValueError) as error:
            ready(None, error)
            return

        def prepare():
            try:
                with stream:
                    result = prepare_wave_pcm(stream, filters, cancel)
            except WavePreparationCancelled:
                return
            except Exception as error:
                result = None, error
            else:
                result = result, None
            if not cancel.is_set():
                if renpy.emscripten:
                    ready(*result)
                else:
                    renpy.exports.invoke_in_main_thread(ready, *result)

        if renpy.emscripten:
            prepare()
        else:
            renpy.exports.invoke_in_thread(prepare)

    def _open_linked_wave_samples(self, path):
        decoder = self._audio_decoder(path)
        mounted = self._mounted_audio(path)
        if decoder is not None:
            if (pcm := self._decoded_audio(path, decoder, mounted)) is not None:
                return pcm, False
        stream = self._open_resolved_audio(path, mounted)
        try:
            try:
                return WaveFileSamples(stream), True
            except (EOFError, wave.Error):
                stream.seek(0)
                return open_compressed_pcm(stream), True
        except BaseException:
            stream.close()
            raise

    def _close_linked_audio(self, channel):
        playback = self._linked_audio.pop(channel, None)
        if playback is not None:
            playback.close()

    def play_linked_audio(self, channel, buffer, prepared=None):
        from renpy.exports import music

        self._close_linked_audio(channel)
        name = buffer.get("_name")
        try:
            if prepared is not None:
                pcm, owned = prepared.pcm, False
            else:
                path = self.resolve_storage(name)
                pcm, owned = self._open_linked_wave_samples(path) if path else (None, False)
        except (OSError, EOFError, ValueError) as error:
            self.log("SLI audio source %s: %r" % (name, error))
            return None
        if pcm is None:
            self.log("SLI links unavailable for %s: no seekable PCM decoder" % name)
            return None

        playback = LinkedWavePlayback(pcm, buffer.get("_wave_loop"),
                                      scale=_wave_time_scale(buffer), owns_pcm=owned)
        sample = round((buffer.get("_seek_position") or 0) * playback.rate * _wave_time_scale(buffer) / 1000)
        try:
            if not playback.start(music, channel, sample, buffer.get("_wave_flags").snapshot(),
                                  to_bool(buffer.get("looping"))):
                playback.close()
                return False
        except (OSError, EOFError, ValueError) as error:
            playback.close()
            self.log("SLI audio playback %s: %r" % (name, error))
            return False
        self._linked_audio[channel] = playback
        buffer.set("_seek_position", None)
        self.set_audio_volume(channel, self.sound_gain(buffer))
        self.audio_error = None
        return True

    def play_audio(self, channel, storage, loop=False, volume=1.0, *, prepared=None):
        self._close_linked_audio(channel)
        try:
            from renpy.exports import music as rmusic
        except Exception as e:
            self.audio_error = repr(e)
            return False
        rel = self.resolve_storage(storage)
        if rel is None:
            self.audio_error = "not found: %r" % (storage,)
            self.log("audio not found: %r" % (storage,))
            return False
        try:
            if not rmusic.channel_defined(channel):
                raise RuntimeError("Unknown Ren'Py channel: %s" % channel)
            decoder = self._audio_decoder(rel)
            mounted = self._mounted_audio(rel)
            play = rel
            is_midi = posixpath.splitext(rel)[1].lower() in MIDI_SUFFIXES
            scale = prepared.scale if prepared is not None else 1.0
            wav = prepared.wav if prepared is not None else None
            if is_midi and decoder is None:
                with self._open_resolved_audio(rel, mounted) as stream:
                    midi = stream.read(MAX_FILE_BYTES + 1)
                wav = render_midi(midi, self.midi_initialization)
                metadata = None
            else:
                info, metadata = self._audio_description(rel, decoder, mounted)
                if wav is None and decoder is not None:
                    pcm = self._decoded_audio(rel, decoder, mounted)
                    if pcm is not None:
                        wav = pcm.wav()
            if wav is not None:
                play = rel + ".wav" if is_midi else "krkr-filtered.wav"
            elif mounted is not None:
                wav = mounted[0].read(mounted[1])
                play = posixpath.basename(rel)
            if metadata is not None and metadata.loop is not None:
                start, end = (point * scale / info.rate for point in metadata.loop)
                play = "<loop %.9f to %.9f>%s" % (start, end, play)
                loop = True
            if wav is not None:
                from renpy.audio.audio import AudioData

                play = AudioData(wav, play)
            rmusic.play(play, channel=channel, loop=bool(loop), fadeout=0, synchro_start=False)
            rmusic.set_volume(
                max(0.0, min(1.0, float(volume))), channel=channel)
            self.audio_error = None
            self.log("audio play %s -> %s loop=%r vol=%r" % (
                channel, rel, loop, volume))
            return True
        except Exception as e:
            self.audio_error = repr(e)
            self.log("audio fail %s %r: %r" % (channel, rel, e))
            return False

    def stop_audio(self, channel):
        self.audio_buffers.pop(channel, None)
        self._close_linked_audio(channel)
        try:
            from renpy.exports import music as rmusic
        except Exception:
            return
        try:
            rmusic.stop(channel=channel, fadeout=0)
        except Exception:
            pass

    def set_audio_volume(self, channel, volume, delay=0.0):
        try:
            from renpy.exports import music as rmusic
        except Exception:
            return
        try:
            rmusic.set_volume(
                max(0.0, min(1.0, float(volume))),
                delay=max(0.0, float(delay)), channel=channel)
        except Exception:
            pass

    def set_audio_pan(self, channel, pan):
        from renpy.exports import music
        music.set_pan(max(-1.0, min(1.0, pan)), 0, channel=channel)

    def set_audio_pause(self, channel, paused):
        from renpy.exports import music
        music.set_pause(paused, channel=channel)

    def wave_focus_muted(self):
        import renpy

        interface = getattr(getattr(renpy, "display", None), "interface", None)
        minimized = getattr(interface, "window_minimized", False)
        if self.wave_focus_mode == KRKRZ_CONSTANTS["sgfmMuteOnMinimize"]:
            return minimized
        if self.wave_focus_mode == KRKRZ_CONSTANTS["sgfmMuteOnDeactivate"]:
            return minimized or not getattr(interface, "keyboard_focused", True)
        return False

    def audio_time(self, channel, total=False):
        return int(self.audio_seconds(channel, total) * 1000)

    def audio_seconds(self, channel, total=False):
        from renpy.exports import music

        playback = self._linked_audio.get(channel)
        if playback is not None:
            if total:
                return max(0, playback.pcm.frames) / playback.rate
            playing, position = self._linked_audio_clock(music, channel)
            return playback.source_position(playing, position) / playback.rate
        seconds = music.get_duration(channel) if total else music.get_pos(channel)
        return max(0.0, seconds or 0.0)

    @staticmethod
    def _linked_audio_clock(music, channel):
        playing = music.get_playing(channel)
        position = music.get_pos(channel)
        current = music.get_playing(channel)
        if current != playing:
            return current, music.get_pos(channel)
        return playing, position

    def linked_wave_vis_samples(self, channel, ahead, count, channels):
        from renpy.exports import music

        playback = self._linked_audio[channel]
        playing, position = self._linked_audio_clock(music, channel)
        return playback.vis_samples(playing, position, ahead, count, channels)

    def seek_media(self, channel, position):
        from renpy.exports import music

        # The channel name is available before Ren'Py starts its decoder.
        # Keep a seek pending until the decoder can accept it.
        if music.get_state(channel) not in ("playing", "paused", "ended"):
            return False
        music.seek(position / 1000.0, channel=channel)
        return True

    def seek_sound_buffer(self, buffer, position):
        channel = buffer.get("_channel")
        playback = self._linked_audio.get(channel)
        if playback is not None and self.audio_buffers.get(channel) is buffer:
            from renpy.exports import music

            _reset_wave_cursor(buffer, position)
            sample = round(position * playback.rate * _wave_time_scale(buffer) / 1000)
            buffer.set("_seek_position", None)
            try:
                playing = playback.start(music, channel, sample, buffer.get("_wave_flags").snapshot(),
                                         to_bool(buffer.get("looping")))
            except (OSError, EOFError, ValueError) as error:
                self.log("SLI audio seek: %r" % (error,))
                playing = False
            if playing:
                buffer.set("_start_deadline", time.monotonic() + 2.0)
                self.set_audio_pause(channel, to_bool(buffer.get("_paused")))
            else:
                self.stop_audio(channel)
                _set_sound_status(self.interp, self, buffer, "stop")
            return
        if (channel and self.audio_buffers.get(channel) is buffer and buffer.get("_started")
                and self.seek_media(channel, position * _wave_time_scale(buffer))):
            buffer.set("_seek_position", None)
            _reset_wave_cursor(buffer, position)
        else:
            buffer.set("_seek_position", position)

    def audio_playing(self, channel):
        try:
            from renpy.exports import music as rmusic
        except Exception:
            return False
        try:
            return rmusic.get_playing(channel) is not None
        except Exception:
            return False

    def poll_audio(self):
        """Deliver playback completion to the TJS buffer that owns the channel."""
        if self.wave_focus_mode != KRKRZ_CONSTANTS["sgfmNeverMute"]:
            self.refresh_wave_gain()
        now = time.monotonic()
        for channel, buffer in list(self.audio_buffers.items()):
            if self.audio_buffers.get(channel) is not buffer:
                continue
            if buffer.get("_wave_preparation") is not None:
                continue
            playback = self._linked_audio.get(channel)
            if playback is not None:
                self._poll_linked_wave(channel, buffer, playback, now)
                continue
            if self.audio_playing(channel):
                buffer.set("_started", True)
                position = buffer.get("_seek_position")
                if position is not None:
                    if self.seek_media(channel, position * _wave_time_scale(buffer)):
                        buffer.set("_seek_position", None)
                        _reset_wave_cursor(buffer, position)
                else:
                    self._poll_wave_labels(channel, buffer)
                continue
            if not buffer.get("_started") and now < buffer.get("_start_deadline"):
                continue
            token = buffer.get("_wave_token")
            if buffer.get("_started"):
                self._poll_wave_labels(channel, buffer, ended=True)
            if self.audio_buffers.get(channel) is buffer and buffer.get("_wave_token") is token:
                self.audio_buffers.pop(channel, None)
                _set_sound_status(self.interp, self, buffer, "stop")

    def _poll_linked_wave(self, channel, buffer, playback, now):
        from renpy.exports import music

        if buffer.get("_paused"):
            return
        token = buffer.get("_wave_token")
        playing, position = self._linked_audio_clock(music, channel)
        try:
            if playing is not None:
                labels = playback.advance(playing, position)
            elif playback.started or music.get_state(channel) == "ended":
                labels = playback.advance(None, None, ended=True)
            elif now < buffer.get("_start_deadline"):
                return
            else:
                self.stop_audio(channel)
                _set_sound_status(self.interp, self, buffer, "stop")
                return

            self._deliver_wave_labels(buffer, labels)
            if (self._linked_audio.get(channel) is not playback or buffer.get("_wave_token") is not token
                    or buffer.get("_paused")):
                return
            if playing is None and playback.cursor.ended:
                self.audio_buffers.pop(channel, None)
                self._close_linked_audio(channel)
                _set_sound_status(self.interp, self, buffer, "stop")
            else:
                playback.refill(music, channel, buffer.get("_wave_flags").snapshot(), to_bool(buffer.get("looping")))
        except (OSError, EOFError, ValueError) as error:
            self.log("SLI audio queue %s: %r" % (channel, error))
            if self._linked_audio.get(channel) is playback and buffer.get("_wave_token") is token:
                self.stop_audio(channel)
                _set_sound_status(self.interp, self, buffer, "stop")

    def _poll_wave_labels(self, channel, buffer, *, ended=False):
        meta = buffer.get("_wave_loop")
        if meta is None or not meta.labels or buffer.get("_paused"):
            return
        cursor = buffer.get("_wave_cursor")
        last = buffer.get("_wave_samples")
        if ended:
            labels = meta.labels_between(cursor, last) if last else ()
        else:
            from renpy.exports import music

            position = music.get_pos(channel)
            if position is None:
                return
            sample = round(position * buffer.get("_source_rate") / _wave_time_scale(buffer))
            if sample < cursor - 1:
                start, end = meta.loop if meta.loop is not None else (0, last)
                labels = (meta.labels_between(cursor, end) + meta.labels_between(start, sample + 1))
            else:
                labels = meta.labels_between(cursor, sample + 1)
            buffer.set("_wave_cursor", sample + 1)
        self._deliver_wave_labels(buffer, (label for _, label in labels))

    def _deliver_wave_labels(self, buffer, labels):
        token = buffer.get("_wave_token")
        flags = buffer.get("_wave_flags")
        for label in labels:
            if buffer.invalid or buffer.get("_wave_token") is not token:
                break
            _apply_wave_flag_label(flags, label)
            cb = buffer.get("onLabel")
            if hasattr(cb, "call"):
                try:
                    cb.call(self.interp, buffer, [label])
                except Exception as error:
                    self.log("WaveSoundBuffer.onLabel: %r" % (error,))

    def has_mouse_button_handler(self, target, window):
        if target is None or target.invalid or self.interp is None:
            return False
        native_methods = self.interp.get_global("Window" if target is window else "Layer").methods
        for event in ("onMouseDown", "onMouseUp"):
            handler = target.get(event)
            if hasattr(handler, "call"):
                if getattr(handler, "func", handler) is not native_methods.get(event):
                    return True
                if hasattr(self.interp.get_member(window, "action"), "call"):
                    return True
        return False

    def dispatch_input(self, target, event, args):
        if target is None or target.invalid or self.interp is None:
            return False
        handler = target.get(event)
        if not hasattr(handler, "call"):
            return False
        func = getattr(handler, "func", handler)
        native_window = func is self.interp.get_global("Window").methods.get(event)
        native_layer = func is self.interp.get_global("Layer").methods.get(event)
        try:
            handler.call(self.interp, target, args)
            return not (native_window or native_layer)
        except Exception as exc:
            # System.exit() terminates Ren'Py via a control-flow exception.
            if isinstance(exc, getattr(sys.modules.get("renpy.game"), "QuitException", ())):
                raise
            self.log("Input %s failed: %r" % (event, exc))
            return False

    def dispatch_display_rotation(self, window):
        metrics = self.storage.get_display_metrics()
        rotation = metrics[:2]
        if window.get("_display_rotation") == rotation:
            return
        window.set("_display_rotation", rotation)
        system = self.interp.get_global("System")
        if not window.get("_closed") and (system is None or not to_bool(system.get("eventDisabled"))):
            self.dispatch_input(window, "onDisplayRotate", list(metrics))

    def hint_pointer_position(self):
        import pygame_sdl2 as pygame
        return pygame.mouse.get_pos()

    def dispatch_touch(self, window, event, source, x, y, tick):
        state = window.get("_touch_state")
        if state is None:
            return False
        state.available = True
        if not state.enabled:
            return False
        system = self.interp.get_global("System")
        events = state.update(event, source, float(x), float(y), tick)
        for name, args in events:
            if not state.enabled or window.invalid or not to_bool(window.get("visible")):
                break
            if system is not None and to_bool(system.get("eventDisabled")):
                continue
            self.dispatch_input(window, name, args)
            if not state.enabled or window.invalid or not to_bool(window.get("visible")):
                break
            if name in ("onTouchDown", "onTouchMove", "onTouchUp"):
                tx, ty, cx, cy, touch_id = args
                layer = state.captures.get(touch_id)
                if not self.input_visible(layer):
                    layer = self.pointer_layer(window, int(tx), int(ty))
                if self.input_visible(layer):
                    if name == "onTouchDown":
                        state.captures[touch_id] = layer
                    lx, ly = self.local_pointer(layer, tx, ty)
                    self.dispatch_input(layer, name, [lx, ly, cx, cy, touch_id])
            else:
                layer = window.get("focusedLayer")
                if layer is not NULL and self.input_visible(layer):
                    self.dispatch_input(layer, name, args)
        if events and event == "onTouchUp":
            state.captures.pop(events[0][1][-1], None)
        return True

    @staticmethod
    def local_pointer(layer, x, y):
        parent = layer
        seen = set()
        while parent is not None and id(parent) not in seen:
            seen.add(id(parent))
            x -= to_int(parent.get("left"))
            y -= to_int(parent.get("top"))
            parent = parent.get("parent")
        return x, y

    def _input_layer_visible(self, layer):
        if layer in (None, NULL) or not self.is_primary(layer):
            return False
        seen = set()
        while layer is not None and layer is not NULL and id(layer) not in seen:
            if layer.invalid or not layer.get("visible") or layer.get("enabled") is False:
                return False
            seen.add(id(layer))
            layer = layer.get("parent")
        return True

    def modal_layer(self, window):
        if window in (None, NULL):
            return None
        for layer in reversed(window.get("_modal_layers") or ()):
            if self._input_layer_visible(layer):
                return layer
        return None

    def input_visible(self, layer):
        if not self._input_layer_visible(layer):
            return False
        modal = self.modal_layer(layer.get("window"))
        return modal is None or _layer_in_subtree(layer, modal)

    def _pointer_in_bounds(self, layer, x, y):
        local_x, local_y = self.local_pointer(layer, x, y)
        left, top, right, bottom = layer_clip(layer, (x - local_x, y - local_y))
        if left <= x < right and top <= y < bottom:
            return local_x, local_y
        return None

    def pointer_layer(self, window, x, y):
        modal = self.modal_layer(window)
        if modal is not None:
            roots = [modal]
        else:
            fore = window.get("fore")
            if isinstance(fore, TjsObject) and fore is not NULL:
                roots = [fore.get("base")]
                for group in ("layers", "messages"):
                    roots.extend(getattr(fore.get(group), "items", ()))
            else:
                roots = [_window_primary_layer(window)]
            roots.extend(getattr(window.get("children"), "items", ()))
            roots.extend(entry["layer"] for entry in self.loaded.values() if entry["layer"].get("window") is window)
        ordered = []
        seen = set()

        def add(layer):
            if (layer is None or id(layer) in seen
                    or not self.interp.binop("T_INSTANCEOF", layer, self.interp.get_global("Layer"))
                    or not self._input_layer_visible(layer)):
                return
            seen.add(id(layer))
            ordered.append(layer)
            for child in getattr(layer.get("children"), "items", ()):
                add(child)

        for layer in roots:
            add(layer)
        for layer in reversed(self.order_layers(ordered, lambda layer: layer)):
            if layer is window or layer.get("hitThreshold") == 256:
                continue
            local = self._pointer_in_bounds(layer, x, y)
            if local is None:
                continue
            lx, ly = local
            entry = self.loaded.get(id(layer), {})
            if layer.get("hitType") == 1:
                pixels = _province_pixels(layer)
                px = lx - to_int(layer.get("imageLeft"))
                py = ly - to_int(layer.get("imageTop"))
                if not _province_pixel(pixels, px, py):
                    if (_uses_script_province_actions(layer) or entry.get("map_disabled")
                            or (pixels is not None and pixels.province is not None)):
                        continue
                    image = entry.get("storage")
                    mask = self.load_mask(image) if image else None
                    if not (mask and 0 <= px < mask[0] and 0 <= py < mask[1]
                            and any(mask[2][py * mask[0] + px][:3])):
                        continue
            elif not self.layer_mask_hit(layer, lx, ly):
                continue
            layer.set("_hit_test_result", True)
            self.dispatch_input(layer, "onHitTest", [lx, ly, True])
            if not layer.invalid and layer.get("_hit_test_result"):
                return layer
        return None

    def trigger(self, callback, mode=0):
        """Schedule an AsyncTrigger callback for a subsequent runtime tick."""
        try:
            self.schedule(0, callback)
        except Exception:
            try:
                callback()
            except Exception:
                pass

    def show_modal_window(self, window):
        from renpy import exports as renpy

        renpy.store.krkr_show_modal_window(window, self)

    def request_window_close(self, window):
        if window.invalid or self.interp is None:
            return
        close = self.interp.get_global("Window").methods["close"]
        try:
            close.call(self.interp, window, [])
        except Exception as error:
            self.log("Window close query: %r" % (error,))

    def play_sound(self, name, loop=False):
        try:
            from renpy import exports as renpy
            name = to_str(name)
            renpy.sound.play(self.resolve_storage(name) or name, loop=loop)
        except Exception:
            pass

    def stop_sound(self, name):
        try:
            from renpy import exports as renpy
            renpy.sound.stop()
        except Exception:
            pass

    def _resolve_movie(self, name):
        return self.storage.asset_path(name, (".webm", ".avi", ".mp4", ".mpg",
                                              ".mpeg", ".wmv", ".mkv", ".ogv", ".mpv", ".m1v"),
                                       include_game_files=True)

    def movie_format(self, name):
        path = self._resolve_movie(name)
        return self.movie_path_format(path)

    def movie_path_format(self, path):
        if path and path.lower().endswith((".webm", ".mkv", ".mpg", ".mpeg", ".mpv", ".m1v", ".dat")):
            from renpy import exports as renpy

            if not getattr(renpy, "emscripten", False):
                return self._movie_format(path)

            from renpy.webloader import DownloadNeeded

            try:
                return self._movie_format(path)
            except DownloadNeeded as exc:
                if exc.rtype != "video":
                    raise
                # The Web decoder can open the remote URL and report the frame size.
                return None

    @lru_cache(maxsize=64)
    def _movie_format(self, path):
        from renpy import exports as renpy

        if not hasattr(renpy, "open_file"):
            return None
        if path.lower().endswith((".webm", ".mkv")):
            read_format = read_webm_movie_format
        else:
            read_format = read_mpeg_movie_format
        try:
            with renpy.open_file(path, encoding=False) as stream:
                return read_format(stream)
        except (OSError, EOFError, ValueError, StopIteration):
            return None

    def play_movie(self, name, left=0, top=0, width=0, height=0, *, mode=0):
        """Start a Ren'Py movie without blocking the KAG conductor."""
        browser_path = None
        try:
            from renpy import exports as renpy
            rel = self._resolve_movie(name)
            if rel is None:
                self.audio_error = "movie not found: %r" % (name,)
                self.log(self.audio_error)
                return False
            if KRKR_SKIP_VIDEO:
                self.log("movie skipped (KRKR_SKIP_VIDEO): %r" % (rel,))
                return True

            self.stop_movie()
            storage = getattr(self, "storage", None)
            play = storage.movie_play_path(rel) if storage is not None else rel
            browser_path = play if play != rel else None
            size = (width, height) if width > 0 and height > 0 else None
            layered = mode == KRKRZ_CONSTANTS["vomLayer"]
            channel = "krkrmovielayer" if layered else "krkrmovie"
            movie = displayable = None
            if layered:
                self._play_movie_frames(renpy.music, play, channel, stop_on_mute=True)
            else:
                movie = renpy.store.Movie(play=play, channel=channel, size=size,
                                          loop=False, keep_last_frame=True,
                                          oversample=1 if browser_path is not None else None)
                displayable = renpy.store.Transform(movie)
                displayable.state.xpos, displayable.state.ypos = left, top
            renpy.music.set_pause(False, channel=channel)
            self.video = {
                "displayable": displayable,
                "movie": movie,
                "mode": mode,
                "channel": channel,
                "browser_path": browser_path,
                "startup_deadline": time.monotonic() + 5.0,
                "started": False,
            }
            self.log("movie queued %r" % (rel,))
            renpy.restart_interaction()
            return "overlay"
        except Exception as exc:
            if browser_path is not None:
                storage.release_movie_play_path(browser_path)
            self.audio_error = "movie: %r" % (exc,)
            self.log(self.audio_error)
            return False

    def stop_movie(self):
        video = self.video
        if video is None:
            return
        self.video = None
        from renpy import exports as renpy
        if renpy.music.channel_defined(video["channel"]):
            renpy.music.stop(channel=video["channel"], fadeout=0)
        if path := video.get("browser_path"):
            self.storage.release_movie_play_path(path)
        renpy.restart_interaction()

    @staticmethod
    def _play_movie_frames(music, path, channel, *, loop=False, stop_on_mute=False, if_changed=False):
        if not music.channel_defined(channel):
            music.register_channel(channel, mixer="sfx", loop=False, movie=True, force=True,
                                   stop_on_mute=stop_on_mute)
        music.play(path, channel=channel, loop=loop, fadeout=0, if_changed=if_changed,
                   relative_volume=1.0)

    def play_layer_movie(self, layer, path, loop, on_frame, on_stop):
        from renpy import exports as renpy

        if KRKR_SKIP_VIDEO:
            return False
        current = self.layer_movies.get(layer)
        if current is not None:
            if current["loop"] != loop:
                self._play_movie_frames(renpy.music, current["path"], current["channel"],
                                        loop=loop, silent=True, if_changed=True)
                current["loop"] = loop
            return True
        channels = {video["channel"] for video in self.layer_movies.values()}
        names = (f"krkrlayerexmovie{index}" for index in range(len(channels) + 1))
        channel = next(name for name in names if name not in channels)
        play = self.storage.movie_play_path(path)
        try:
            self._play_movie_frames(renpy.music, play, channel, loop=loop)
        except Exception as error:
            self.storage.release_movie_play_path(play)
            self.log("Layer.openMovie %s: %r" % (path, error))
            return False
        self.layer_movies[layer] = {"channel": channel, "path": play, "loop": loop,
                                   "started": False, "deadline": time.monotonic() + 5.0,
                                   "on_frame": on_frame, "on_stop": on_stop}
        return True

    def stop_layer_movie(self, layer):
        video = self.layer_movies.pop(layer, None)
        if video is None:
            return False
        from renpy import exports as renpy

        try:
            renpy.music.stop(channel=video["channel"], fadeout=0)
        finally:
            self.storage.release_movie_play_path(video["path"])
        return True

    def poll_layer_movies(self):
        if not self.layer_movies:
            return
        from renpy import exports as renpy

        for layer, video in tuple(self.layer_movies.items()):
            if self.layer_movies.get(layer) is not video:
                continue
            channel = video["channel"]
            try:
                state = renpy.music.get_state(channel)
                if state in ("playing", "paused", "ended"):
                    if state != "ended":
                        video["started"] = True
                    if state != "paused":
                        frame = self._read_movie_frame(renpy, channel)
                        if frame is not None:
                            video["started"] = True
                            video["on_frame"](layer, frame)
                    if state != "ended":
                        continue
                if not video["started"] and time.monotonic() < video["deadline"]:
                    continue
            except TjsRuntimeError:
                if self.layer_movies.get(layer) is video:
                    self.stop_layer_movie(layer)
                    video["on_stop"](layer)
                raise
            except Exception as error:
                self.log("Layer movie decode: %r" % (error,))
            if self.layer_movies.get(layer) is video:
                self.stop_layer_movie(layer)
                video["on_stop"](layer)

    def set_movie_audio(self, channel, volume, pan):
        old_volume, old_pan = self._movie_audio
        if volume != old_volume:
            self.set_audio_volume(channel, _movie_gain(volume))
        if pan != old_pan:
            balance = 1 - _movie_gain(-abs(pan))
            self.set_audio_pan(channel, math.copysign(balance, pan))
        self._movie_audio = volume, pan

    def update_movie_mixer(self, owner):
        video = self.video
        if video is None or video.get("owner") is not owner:
            return
        if video["mode"] != KRKRZ_CONSTANTS["vomMixer"]:
            return
        from renpy import exports as renpy
        from renpy.display.im import Data

        movie = video["movie"]
        info = owner.get("_movie_format")
        width = to_int(owner.get("width")) or info.width or to_int(owner.get("imageWidth"))
        height = to_int(owner.get("height")) or info.height or to_int(owner.get("imageHeight"))
        if min(width, height) <= 0:
            return
        frame = renpy.store.Fixed(xysize=(width, height))
        color = owner.get("_mixing_bg_color")
        rgb = (color & 255, (color >> 8) & 255, (color >> 16) & 255)
        frame.add(renpy.store.Solid(rgb))
        frame.add(renpy.store.Transform(movie, xysize=(width, height)))
        layer = owner.get("_mixing_layer_snapshot")
        if layer is not None:
            png, x, y, opacity = layer
            image = Data(png, "krkr-mixing-layer.png")
            frame.add(renpy.store.Transform(image, xpos=x, ypos=y, alpha=opacity))
        video["displayable"] = renpy.store.Transform(
            frame, crop=(0, 0, width, height),
            xpos=to_int(owner.get("left")), ypos=to_int(owner.get("top")),
            alpha=float(to_bool(owner.get("visible"))),
        )
        video.pop("presentation", None)
        renpy.restart_interaction()

    @staticmethod
    def _read_movie_frame(renpy, channel):
        surface = renpy.music.get_channel(channel).read_video()
        if surface is None:
            return None
        if not hasattr(surface, "get_bytesize"):
            from renpy.display.render import Render

            # The web decoder exposes a texture instead of an SDL surface.
            frame = Render(*surface.get_size())
            frame.blit(surface, (0, 0))
            surface = renpy.render_to_surface(frame, resize=True)
        pixels = LayerPixels.from_surface(surface)
        if pixels is None:
            import pygame_sdl2 as pygame

            pixels = LayerPixels(*surface.get_size(), pygame.image.tostring(surface, "RGBA"))
        return pixels

    def _poll_video_layer(self, video):
        from renpy import exports as renpy

        owner = video["owner"]
        channel = video["channel"]
        pixels = self._read_movie_frame(renpy, channel)
        if pixels is None:
            return False
        # The Win32 layer decoder writes RGB32, with zero in the unused byte.
        pixels.writable_data()[3::4] = bytes(pixels.width * pixels.height)
        for layer in dict.fromkeys((owner.get("_layer1"), owner.get("_layer2"))):
            if not layer.invalid:
                self._assign_video_frame(layer, pixels)
        step = owner.get("_frame_duration")
        frame = self.audio_time(channel) * 1_000_000 // step if step and not video.get("preparing") else 0
        self._video_event(video, "onFrameUpdate", frame)
        if self.video is not video:
            return True
        if not video.pop("preparing", False):
            return False
        self._video_event(video, "onPeriod", 2)  # perPrepare
        if self.video is video:
            self.set_audio_pause(channel, True)
            self.seek_media(channel, 0)
            video["paused"] = True
            self._video_event(video, "onStatusChanged", "pause")
        return True

    def poll_video(self):
        video = self.video
        if video is None:
            return
        from renpy import exports as renpy

        channel = video["channel"]
        owner = video.get("owner")
        displayable = video["displayable"]
        if owner is not None and displayable is not None:
            geometry = tuple(to_int(owner.get(key)) for key in ("left", "top", "width", "height"))
            visible = to_bool(owner.get("visible"))
            window = owner.get("_window") or self.main_window
            frame_size = getattr(self, "viewport_size", None)
            transform = self.window_viewport(window, *frame_size) if frame_size else (1.0, 1.0, 0, 0)
            presentation = (geometry, visible, transform)
            if video.get("presentation") != presentation:
                video["presentation"] = presentation
                x, y, width, height = geometry
                sx, sy, left, top = transform
                displayable.state.xpos = round(x * sx + left)
                displayable.state.ypos = round(y * sy + top)
                if width > 0 and height > 0:
                    displayable.state.xysize = (max(1, round(width * sx)), max(1, round(height * sy)))
                    displayable.state.xzoom = displayable.state.yzoom = 1.0
                else:
                    displayable.state.xysize = (None, None)
                    displayable.state.xzoom, displayable.state.yzoom = sx, sy
                displayable.state.alpha = 1.0 if visible else 0.0
                renpy.redraw(displayable, 0)
        state = renpy.music.get_state(channel)
        if state in ("playing", "paused"):
            video["started"] = True
            position = video.get("seek_position")
            if position is not None and self.seek_media(channel, position):
                video.pop("seek_position", None)
                video.pop("repeat_deadline", None)
            elif state == "playing":
                if (owner is not None and video["mode"] == KRKRZ_CONSTANTS["vomLayer"]
                        and self._poll_video_layer(video)):
                    return
                if owner is not None:
                    step = owner.get("_frame_duration")
                    frame = owner.get("periodEventFrame")
                    if step and frame >= 0:
                        reached = self.audio_time(channel) >= _frame_millis(frame, step)
                        if reached and not owner.get("_period_reached"):
                            owner.set("_period_reached", True)
                            self._video_event(video, "onPeriod", 1)
                            if self.video is not video:
                                return
                        elif not reached:
                            owner.set("_period_reached", False)
                self._poll_video_repeat(video, state)
            return
        if state == "ended" and self._poll_video_repeat(video, state):
            return
        if state != "ended" and not video["started"]:
            if time.monotonic() < video["startup_deadline"]:
                return
            self.log("movie decoder did not start")
        self.stop_movie()
        self.log("movie finished (%s)" % (state,))
        self._video_event(video, "onStatusChanged", "stop")

    def _video_event(self, video, name, value):
        owner = video.get("owner")
        callback = owner.get(name) if owner is not None else None
        if self.interp is not None and hasattr(callback, "call"):
            try:
                callback.call(self.interp, owner, [value])
            except Exception as exc:
                self.log("movie %s callback failed: %r" % (name, exc))

    def _poll_video_repeat(self, video, state):
        owner = video.get("owner")
        if owner is None:
            return False
        step = owner.get("_frame_duration")
        start, end = owner.get("_segment") or (-1, -1)
        segment = step and 0 <= start < end
        channel = video["channel"]
        past_end = segment and self.audio_time(channel) >= _frame_millis(end, step)
        rewind = past_end or (state == "ended" and (segment or to_bool(owner.get("loop"))))
        if not rewind:
            video.pop("repeat_deadline", None)
            return False
        now = time.monotonic()
        deadline = video.get("repeat_deadline")
        if deadline is not None:
            return now < deadline
        target = _frame_millis(start, step) if segment else 0
        if not self.seek_media(channel, target):
            return False
        video["repeat_deadline"] = now + 1.0
        self._video_event(video, "onPeriod", 3 if segment else 0)
        return True

    def load_image(self, layer, storage):
        """Register a layer image and request a redraw."""
        storage = to_str(storage)
        if not storage:
            return
        if self.runtime_learning is not None and self.runtime_parser is not None:
            try:
                self.runtime_learning.observe(self.runtime_parser(), storage)
            except Exception:
                pass
        layer.set("_pixels", None)
        self.images[id(layer)] = storage
        KRKR_IMAGES[id(layer)] = storage
        # Remember the last image for the logical layer name so saves can
        # capture it even when the two pages are partway through a transition.
        try:
            import time as _ti
            _nm = str(layer.get("_name") or "")
            if _nm and layer.get("window") is self.main_window:
                _tail = _nm[1:] if _nm[:1] in ("表", "裏") else _nm
                self._img_tail[_tail] = (_ti.time(), storage)
        except Exception:
            pass
        try:
            entry = self.loaded.get(id(layer))
            if entry is None:
                entry = {"layer": layer, "storage": "", "rect": None, "texts": {}}
                self.loaded[id(layer)] = entry
            entry["storage"] = storage
            entry["rect"] = None
            entry.pop("pixels", None)
            entry.pop("map_disabled", None)
        except Exception:
            pass
        try:
            import renpy
            store_imgs = getattr(renpy.store, "krkr_images", None)
            if store_imgs is None:
                store_imgs = {}
                renpy.store.krkr_images = store_imgs
            store_imgs[id(layer)] = storage
        except Exception:
            store_imgs = None
        # Expose the shared layer lookup to Ren'Py screens.
        try:
            import renpy
            import renpy.exports
            imgs = getattr(renpy.exports, "_krkr_images", None)
            if imgs is None:
                imgs = {}
                renpy.exports._krkr_images = imgs
            imgs[id(layer)] = storage
            nm = layer.get("_name")
            if nm:
                imgs[nm] = storage
        except Exception:
            pass
        name = layer.get("_name") or layer.get("name")
        if name:
            self.images[name] = storage
            KRKR_IMAGES[name] = storage
            if store_imgs is not None:
                store_imgs[name] = storage
        root = self.root
        if root is not None:
            try:
                from renpy import exports as renpy
                renpy.redraw(root, 0)
            except Exception:
                pass

    def resolve_text_font(self, face, face_is_file_name=False):
        from renpy import exports as renpy

        # KAG prepends @ for vertical text. Ren'Py expects the resource path
        # itself when loading the font.
        name = to_str(face).removeprefix("@").replace("\\", "/")
        for family in name.split(","):
            options = self.plugin_font_faces.get(family.strip().casefold())
            if options:
                return options[-1], False
        if name and (face_is_file_name or name.lower().endswith(FONT_SUFFIXES)):
            storage = getattr(self, "storage", None)
            path = storage.asset_path(name, include_game_files=True) if storage is not None else None
            if path:
                return path, False
            if renpy.loadable(name, directory="fonts"):
                return name, False
        if name and not face_is_file_name:
            families = (name, *name.split(",")) if "," in name else (name,)
            for family in families:
                if host_face := self._host_fonts.lookup(family):
                    return self._host_fonts.render_path(host_face, renpy.config), False
        default = getattr(renpy.store.gui, "text_font", None)
        if default and renpy.loadable(default, directory="fonts"):
            return default, True
        return "DejaVuSans.ttf", True

    @cached_property
    def _host_fonts(self):
        return HostFonts(self.storage.get_os_name() if self.storage is not None else "")

    def _resource_fonts(self):
        from renpy import exports as renpy

        asset_root = self.storage.asset_root
        root = asset_root + "/" if asset_root else ""
        fonts = [name[len(root):] for name in renpy.list_files()
                 if name.startswith(root) and name.lower().endswith(FONT_SUFFIXES)]
        default, _ = self.resolve_text_font("")
        return [default, *fonts]

    def _font_choices(self, include_host=True):
        resources = {font_key(name): name for name in self._resource_fonts()}
        host_names = {name for name in self._host_fonts.names() if font_key(name) not in resources
                      and font_key(name) not in self.plugin_font_faces} if include_host else set()
        names = sorted((*resources.values(), *host_names), key=str.casefold)
        return names, host_names

    def list_fonts(self):
        return self._font_choices()[0]

    def select_user_font(self, options):
        from .font_metrics import resource_font_choices, system_font_choices

        if self.storage.supports_windows_host() and not options.face_is_file:
            fonts = system_font_choices(options.face, options.flags)
        else:
            from renpy import exports as renpy

            def open_font(name):
                path, using_fallback = self.resolve_text_font(name, face_is_file_name=True)
                if using_fallback and path != name:
                    raise FileNotFoundError(name)
                return renpy.open_file(path, encoding=False, directory="fonts")

            choices, host_names = self._font_choices(include_host=not options.face_is_file)
            current = options.face
            if host_names and (host_face := self._host_fonts.lookup(current.removeprefix("@"))):
                if host_face.names[0] in host_names:
                    current = host_face.names[0]
                    options = replace(options, face=current)

            def host_info(name):
                if name in host_names:
                    return self._host_fonts.lookup(name).info

            fonts = resource_font_choices(choices, current, options.flags, open_font, host_info=host_info)
            if not fonts:
                # Keep the dialog usable when legacy filters exclude every bundled font.
                default, _ = self.resolve_text_font("")
                if renpy.loadable(default, directory="fonts"):
                    fonts = (default,)
        return self.storage.select_font(options, fonts)

    @staticmethod
    def text_displayable(text, font, size, **properties):
        """Draw TJS strings literally through Ren'Py's text renderer."""
        from renpy.text.text import TEXT, Text

        return Text([(TEXT, text)], tokenized=True, slow=False, font=font, size=size,
                    shaper="freetype", hinting="bytecode", layout="nobreak", **properties)

    @staticmethod
    @lru_cache(maxsize=4096)
    def _measure_font(font, size, text, bold=False, italic=False):
        return round(RenpyGuiBackend.text_displayable(
            text, font, size, bold=bold, italic=italic).size()[0])

    def measure_text_width(self, face, size, text, *, face_is_file_name=False, **properties):
        font, using_fallback = self.resolve_text_font(face, face_is_file_name)
        family = self._gdi_family(face, face_is_file_name, using_fallback)
        if family:
            from .font_metrics import system_text_width

            width = system_text_width(family, size, text, properties.get("bold", False),
                                      properties.get("italic", False))
            if width is not None:
                return width
        return self._measure_font(font, size, text, **properties)

    def _gdi_family(self, face, face_is_file_name, using_fallback):
        if (self.font_rasterizer == 1 and using_fallback and face and not face_is_file_name
                and self.storage is not None and self.storage.supports_windows_host()):
            from .font_metrics import system_font_family

            return system_font_family(face)
        return None

    @staticmethod
    @lru_cache(maxsize=128)
    def _font_ascent(font, size, bold, italic):
        from renpy.text.text import Layout

        probe = RenpyGuiBackend.text_displayable("Mg", font, size, bold=bold, italic=italic)
        probe.update()
        layout = Layout(probe, 4096, 4096, {}, size_only=True, drawable_res=False)
        return round(layout.baseline)

    @staticmethod
    @lru_cache(maxsize=128)
    def _font_typographic_metrics(font):
        from .font_metrics import resource_font_typographic_ascent

        index, separator, path = font.partition("@")
        try:
            from renpy import exports as renpy

            with renpy.open_file(path if separator else font, directory="fonts") as stream:
                return resource_font_typographic_ascent(stream, int(index) if separator else 0)
        except (ImportError, OSError, ValueError, struct.error):
            return None

    def _resource_ascent(self, font, size, using_fallback):
        if self.font_rasterizer != 1 or using_fallback:
            return None
        metrics = self._font_typographic_metrics(font)
        if metrics is None:
            return None
        ascent, em = metrics
        return (ascent * size + em // 2) // em

    def font_ascent(self, face, size, bold=False, italic=False, *, face_is_file_name=False):
        font, using_fallback = self.resolve_text_font(face, face_is_file_name)
        family = self._gdi_family(face, face_is_file_name, using_fallback)
        if family:
            from .font_metrics import system_font_ascent

            ascent = system_font_ascent(family, size, bold, italic)
            if ascent is not None:
                return ascent
        ascent = self._resource_ascent(font, size, using_fallback)
        if ascent is not None:
            return ascent
        ascent = self._font_ascent(font, size, bold, italic)
        return min(ascent, size) if using_fallback else ascent

    @staticmethod
    def _text_style(layer):
        font = layer.get("font")
        size = to_int(layer.get("fontSize"))
        if font is None:
            return None, size if size > 0 else 24, (False, False, False, False, 0), False
        face, height, angle, *styles, face_is_file_name = _font_key(font)
        return face or None, abs(height) or 24, (*styles, angle), face_is_file_name

    @staticmethod
    def _rasterize_text(font, size, text, style, antialias, using_fallback, target_ascent):
        from .renpy_text import rasterize_mask

        bold, italic, underline, strikeout, angle = style
        sample = RenpyGuiBackend.text_displayable(text, font, size, bold=bold, italic=italic,
                                                 underline=underline, strikethrough=strikeout,
                                                 antialias=antialias, color="#fff")
        return rasterize_mask(sample, angle, using_fallback, target_ascent)

    _cached_text_mask = staticmethod(lru_cache(maxsize=2048)(_rasterize_text.__func__))

    def font_mask(self, face, size, text, style, antialias, *, face_is_file_name=False):
        try:
            from . import renpy_text
        except ImportError:
            return None
        font, using_fallback = self.resolve_text_font(face, face_is_file_name)
        rasterize = self._cached_text_mask if len(text) <= 16 else self._rasterize_text
        ascent = self._resource_ascent(font, size, using_fallback)
        return rasterize(font, size, text, style, bool(antialias), using_fallback, ascent)

    def _native_font_family(self, face, face_is_file_name):
        family = self._gdi_family(face, face_is_file_name, True)
        if family and self.resolve_text_font(face, face_is_file_name)[1]:
            return family
        return None

    def native_text_glyphs(self, face, size, text, style, antialias, *, face_is_file_name=False):
        family = self._native_font_family(face, face_is_file_name)
        if family:
            from .font_metrics import cached_system_font_glyphs, system_font_glyphs

            cacheable = len(text) <= 16 and len(text) * size * size <= 16_384
            rasterize = cached_system_font_glyphs if cacheable else system_font_glyphs
            return rasterize(family, size, text, style, bool(antialias))
        return None

    def text_mask(self, layer, text, antialias):
        face, size, style, face_is_file_name = self._text_style(layer)
        return self.font_mask(face, size, text, style, antialias, **_font_file_options(face_is_file_name))

    def clear_font_cache(self):
        super().clear_font_cache()
        self._measure_font.cache_clear()
        self._font_ascent.cache_clear()
        self._font_typographic_metrics.cache_clear()
        self._cached_text_mask.cache_clear()

    def draw_text(self, layer, x, y, text, color, paint=()):
        """Register text drawn on a layer and request a redraw."""
        if not text:
            return
        entry = self.loaded.get(id(layer))
        if entry is None:
            entry = {"layer": layer, "storage": "", "rect": None, "texts": {}}
            self.loaded[id(layer)] = entry
        texts = entry.get("texts")
        if not isinstance(texts, dict):
            texts = {}
            entry["texts"] = texts
        # Update glyphs by their coordinates to keep repeated draws from accumulating.
        # Keep the line font with each glyph when it is moved to the message layer.
        face, fsize, style, face_is_file_name = self._text_style(layer)
        record = (to_int(x), to_int(y), to_str(text), to_int(color), fsize, face, style, paint)
        texts[record[:2]] = (*record, True) if face_is_file_name else record
        root = self.root
        if root is not None:
            try:
                from renpy import exports as renpy
                renpy.redraw(root, 0)
            except Exception:
                pass

    def clear_text(self, layer):
        self.texts.pop(id(layer), None)
        entry = self.loaded.get(id(layer))
        if entry is not None:
            entry["texts"] = {}

    # Province hit testing.

    def _mask_path(self, storage):
        import posixpath

        if storage not in self.mask_paths:
            name = posixpath.splitext(to_str(storage).replace("\\", "/"))[0] + "_p.png"
            self.mask_paths[storage] = self.storage.asset_path(name, include_game_files=True)
        return self.mask_paths[storage]

    def _load_mask(self, path):
        from ..utils.png import decode_png

        if path not in self.masks:
            try:
                self.masks[path] = decode_png(self.storage.storage_read(path), palette_index=True)
            except (FileNotFoundError, ValueError):
                self.masks[path] = None
        return self.masks[path]

    def load_mask(self, storage):
        """Load the palette-indexed mask for the given image."""
        path = self._mask_path(storage)
        return self._load_mask(path) if path else None

    def disable_layer_map(self, layer):
        entry = self.loaded.get(id(layer))
        if entry is not None:
            entry["map_disabled"] = True

    def hit_test(self, x, y):
        """Find the front layer owning the hotspot and its mask index."""
        entries = self.order_layers(self.loaded.values(), lambda entry: entry["layer"])
        for entry in reversed(entries):
            layer = entry["layer"]
            storage = entry.get("storage")
            if (not storage or entry.get("map_disabled") or layer is None or layer.invalid
                    or layer is getattr(self, "kag", None)
                    or layer.get("hitThreshold") == 256 or _uses_script_province_actions(layer)
                    or not self.input_visible(layer)):
                continue
            local = self._pointer_in_bounds(layer, x, y)
            if local is None:
                continue
            path = self._mask_path(storage)
            mask = self._load_mask(path) if path else None
            if mask is None:
                continue
            w, h, pixels = mask
            local_x = local[0] - to_int(layer.get("imageLeft"))
            local_y = local[1] - to_int(layer.get("imageTop"))
            if 0 <= local_x < w and 0 <= local_y < h:
                r, g, b, a = pixels[local_y * w + local_x]
                if a > 0 and (r or g or b):
                    return layer, path, r, g, b
        return None

    def draw_rect(self, layer, x, y, w, h, color):
        if w <= 0 or h <= 0:
            return
        # A fill replaces text records for the layer.
        self.clear_text(layer)
        entry = self.loaded.get(id(layer))
        if entry is None:
            entry = {"layer": layer, "storage": "", "rect": None, "texts": {}}
            self.loaded[id(layer)] = entry
        entry["rect"] = (to_int(x), to_int(y), to_int(w), to_int(h),
                         to_int(color))
        entry["texts"] = {}
        root = self.root
        if root is not None:
            try:
                from renpy import exports as renpy
                renpy.redraw(root, 0)
            except Exception:
                pass

    def read_layer_pixels(self, storage, *, observed_layer=None):
        from io import BytesIO
        from renpy import exports as renpy

        prediction = self.callback_image_prediction if observed_layer is not None else None
        if png_storage_name(storage, tlg_only=True) != storage:
            if prediction is not None:
                prediction.observe(observed_layer, storage, None)
            path = self.bitmap_path(storage)
            if path is None:
                raise FileNotFoundError(storage)
            return self._read_bitmap_path(path)
        path = self._resolve_current_image(storage)
        if path is None:
            path = self.bitmap_path(storage)
            if path is None:
                if prediction is not None:
                    prediction.observe(observed_layer, storage, None)
                raise FileNotFoundError(storage)
            self._bitmap_request_version(path)
        if prediction is None:
            return self._decoded_pixels(path)
        prediction.observe(observed_layer, storage, path, source_hint=self._image_source_versions.get(path))
        try:
            return self._decoded_pixels(path)
        finally:
            prediction.finish_observation()

    def _remember_decoded(self, path, pixels, metadata=None):
        if metadata is not None:
            self._decoded_metadata[path] = metadata
        if len(pixels.data) > 16 * 1024 * 1024:
            return
        previous = self._decoded_images.pop(path, None)
        if previous is not None:
            self._decoded_image_bytes -= len(previous[2])
        while self._decoded_images and (self._decoded_image_bytes + len(pixels.data) > 16 * 1024 * 1024
                                        or len(self._decoded_images) >= 128):
            evicted_path, (_, _, evicted) = self._decoded_images.popitem(last=False)
            self._decoded_metadata.pop(evicted_path, None)
            self._decoded_image_bytes -= len(evicted)
        self._decoded_images[path] = (pixels.width, pixels.height, bytes(pixels.data))
        self._decoded_image_bytes += len(pixels.data)

    def _decoded_pixels(self, path):
        from io import BytesIO
        from renpy import exports as renpy

        cached = self._decoded_images.get(path)
        if cached is not None:
            self._decoded_images.move_to_end(path)
            return LayerPixels(*cached)
        factory = self.runtime_image_factory or renpy.display.im.Image
        surface = renpy.display.im.cache.get(factory(path))
        pixels = LayerPixels.from_surface(surface)
        if pixels is None:
            png = BytesIO()
            renpy.display.module.save_png(surface, png, 0)
            pixels = LayerPixels.from_png(png.getvalue())
        self._remember_image_size(path, (pixels.width, pixels.height))
        if not renpy.emscripten:
            self._remember_decoded(path, pixels)
        return pixels

    def _read_bitmap_path(self, path):
        self._bitmap_request_version(path)
        extension = _image_extension(path)
        if extension not in (".tlg", ".tlg5", ".tlg6"):
            return self._decoded_pixels(path)
        cached = self._decoded_images.get(path)
        if cached is not None:
            self._decoded_images.move_to_end(path)
            return LayerPixels(*cached)
        pixels, metadata = super().read_bitmap(path)
        self._remember_image_size(path, (pixels.width, pixels.height))
        self._remember_decoded(path, pixels, metadata)
        return pixels

    def _discard_image_cache_entries(self, path):
        bitmap = self._bitmap_cache.pop(path, None)
        if bitmap is not None:
            self._bitmap_cache_bytes -= len(bitmap[2])
        decoded = self._decoded_images.pop(path, None)
        if decoded is not None:
            self._decoded_image_bytes -= len(decoded[2])
        self._decoded_metadata.pop(path, None)
        self._image_sizes.pop(path, None)

        from renpy import exports as renpy

        cache = renpy.display.im.cache
        with cache.lock:
            entries = [entry for image, entry in cache.cache.items()
                       if getattr(image, "filename", None) == path]
        for entry in entries:
            cache.kill(entry)

    def _bitmap_request_version(self, path):
        if not isinstance(path, str) or not path.startswith("krkr/") or not self.storage.supports_desktop_host():
            return None

        from renpy import exports as renpy

        from .image_source import image_source

        try:
            source = image_source(renpy, path, absent=self._missing_image_source)
        except OSError:
            source = None
        previous = self._image_source_versions.get(path, source)
        if previous != source:
            self._discard_image_cache_entries(path)
        self._image_source_versions[path] = source
        self._image_source_versions.move_to_end(path)
        if len(self._image_source_versions) > 1024:
            evicted, _ = self._image_source_versions.popitem(last=False)
            self._discard_image_cache_entries(evicted)
        return source

    def _resolve_current_image(self, storage):
        path = self.resolve_image(storage)
        if path is None:
            path = self.resolve_image(storage, live_image=True)
        if path is not None and self._bitmap_request_version(path) is self._missing_image_source:
            from renpy import exports as renpy

            self.storage._refresh_image_loadability(renpy, path)
            updated = self.resolve_image(storage, live_image=True)
            if updated == path:
                return None
            path = updated
            if path is not None:
                self._bitmap_request_version(path)
        return path

    def bitmap_path(self, name):
        image = self._resolve_current_image(name)
        if image is not None and self.storage.is_game_media_path(image):
            return image
        return super().bitmap_path(name) or image

    def cached_bitmap(self, path):
        self._bitmap_request_version(path)
        return super().cached_bitmap(path)

    def read_bitmap(self, path):
        cached = self.cached_bitmap(path)
        if cached is not None:
            return cached
        extension = _image_extension(path)
        if extension in (".tlg", ".tlg5", ".tlg6"):
            pixels, metadata = super().read_bitmap(path)
            self._remember_image_size(path, (pixels.width, pixels.height))
            self._remember_decoded(path, pixels, metadata)
            return pixels, metadata
        pixels = self._decoded_pixels(path)
        metadata = self._decoded_metadata.get(path)
        if metadata is None:
            try:
                with self.storage.storage_open(path) as stream:
                    metadata = read_bitmap_metadata(stream, extension)
            except (OSError, ValueError):
                metadata = {}
            self._decoded_metadata[path] = metadata
        self._cache_bitmap(path, pixels, metadata)
        return pixels, metadata

    def _touch_bitmap(self, path):
        self._bitmap_request_version(path)
        size = super()._touch_bitmap(path)
        if self.resolve_image(path) != path or _image_extension(path) in (".tlg", ".tlg5", ".tlg6"):
            return size

        from renpy import exports as renpy

        if renpy.display.draw is not None:
            image = renpy.display.im.Image(path).get_oversampled_image()
            renpy.load_image(image)
        return size

    def clear_graphic_cache(self):
        super().clear_graphic_cache()
        self._decoded_images.clear()
        self._decoded_metadata.clear()
        self._decoded_image_bytes = 0
        self._image_sizes.clear()
        if self.runtime_prefetch is not None:
            self.runtime_prefetch.reset()
        if self.runtime_learning is not None:
            self.runtime_learning.reset()

    def _decode_bitmap_pixels(self, stream, path, extension):
        from renpy import exports as renpy

        if extension in (".tlg", ".tlg5", ".tlg6"):
            return super()._decode_bitmap_pixels(stream, path, extension)
        iostream = getattr(renpy.pygame, "iostream", None)
        if iostream is None:
            surface = renpy.display.pgrender.load_image(stream, path)
        else:
            # SDL3 needs a Ren'Py stream. open_file wraps those in a Python buffer.
            with iostream.IOBuffer(stream.read(), name=path) as image_stream:
                surface = renpy.display.pgrender.load_image(image_stream, path)
        pixels = LayerPixels.from_surface(surface)
        if pixels is not None:
            return pixels
        from io import BytesIO

        png = BytesIO()
        renpy.display.module.save_png(surface, png, 0)
        return LayerPixels.from_png(png.getvalue())

    def _dispatch_bitmap(self, path, complete):
        from renpy import exports as renpy

        if renpy.emscripten:
            super()._dispatch_bitmap(path, complete)
            return
        try:
            stream = self.storage.storage_open(path)
        except Exception as exc:
            self.schedule(0, lambda message=str(exc): complete(None, {}, message or "Image load failed"))
            return

        def load():
            try:
                with stream:
                    pixels, metadata = self._decode_bitmap(stream, path)
            except Exception as exc:
                renpy.invoke_in_main_thread(complete, None, {}, str(exc) or "Image load failed")
            else:
                renpy.invoke_in_main_thread(complete, pixels, metadata, "")

        try:
            renpy.invoke_in_thread(load)
        except Exception as exc:
            stream.close()
            self.schedule(0, lambda message=str(exc): complete(None, {}, message or "Image load failed"))

    def resolve_image(self, storage, *, live_image=False):
        if not storage:
            return None
        png = png_storage_name(storage, tlg_only=True)
        if png != storage:
            path = self.storage.asset_path(png, include_game_files=True, live_image=live_image)
            if path is not None:
                return path
        return self.storage.asset_path(storage, (".png", ".bmp", ".jpg", ".jpeg", ".webp"),
                                       include_game_files=True, live_image=live_image)

    def image_size(self, storage):
        from renpy import exports as renpy

        path = self._resolve_current_image(storage)
        if path is None:
            path = self.bitmap_path(storage)
            if path is None:
                return None
            self._bitmap_request_version(path)
        size = self._image_sizes.get(path)
        if size is None:
            cached = self._decoded_images.get(path)
            if cached is not None:
                size = cached[0], cached[1]
            else:
                try:
                    with self.storage.storage_open(path) as stream:
                        fields = read_image_header(stream, _image_extension(path))
                    size = abs(int(fields["width"])), abs(int(fields["height"]))
                except (OSError, KeyError, ValueError):
                    # Header-only readers intentionally cover only formats with
                    # reliable dimensions. Decode through Ren'Py for the rest.
                    size = renpy.display.im.cache.get(renpy.display.im.Image(path)).get_size()
                self._remember_image_size(path, size)
        return size

    def _remember_image_size(self, path, size):
        if len(self._image_sizes) >= 1024:
            self._image_sizes.clear()
        self._image_sizes[path] = size

    def publish_layer_pixels(self, layer, pixels):
        entry = self.loaded.setdefault(id(layer), {"layer": layer, "storage": "", "texts": {}})
        if pixels is None:
            entry.pop("pixels", None)
        else:
            entry["pixels"] = pixels
            entry["rect"] = None
        self.redraw_layers()

    def redraw_layers(self):
        root = self.root
        if root is not None:
            queue = getattr(root, "queue_layer_redraw", None)
            if queue is not None:
                queue()
                return
            from renpy import exports as renpy
            renpy.redraw(root, 0)

    def redraw_window(self, window):
        root = self.input_roots.get(window)
        if root is not None:
            from renpy import exports as renpy
            renpy.redraw(root, 0)

    def assign_layer_image(self, dst, src, pixels):
        source = self.loaded.get(id(src), {})
        entry = self.loaded.setdefault(id(dst), {"layer": dst})
        storage = source.get("storage") or ""
        entry["storage"] = storage
        entry["rect"] = source.get("rect")
        entry["texts"] = dict(source.get("texts") or {})
        entry["map_disabled"] = bool(source.get("map_disabled"))
        if source.get("pixels") is None:
            entry.pop("pixels", None)
        else:
            entry["pixels"] = pixels
        if storage:
            self.images[id(dst)] = storage
        else:
            self.images.pop(id(dst), None)
        if self.root is not None:
            from renpy import exports as renpy
            renpy.redraw(self.root, 0)

    def release_layer(self, layer):
        super().release_layer(layer)
        self.stop_layer_movie(layer)
        key = id(layer)
        for table in (self.loaded, self.images, self.texts, self.rects, KRKR_IMAGES):
            table.pop(key, None)
        self.redraw_window(layer.get("window"))


# ============================================================================
# VideoOverlay replacement for krmovie.dll.
# ============================================================================


def make_video_overlay_class(interp, backend):
    cls = NativeClass("VideoOverlay", strict_member_reads=True)
    cache_disabled_overlays = WeakSet()

    def ctor(this, args):
        window = _arg(args, 0)
        if isinstance(window, TjsObject) and window is not NULL:
            this.set("_window", window)
        this.set("visible", 0)
        this.set("left", 0)
        this.set("top", 0)
        this.set("width", 0)
        this.set("height", 0)
        # KAG layout needs image dimensions even before a layer has an image.
        try:
            import renpy as _r0
            this.set("imageWidth", int(_r0.config.screen_width))
            this.set("imageHeight", int(_r0.config.screen_height))
        except Exception:
            this.set("imageWidth", 640)
            this.set("imageHeight", 480)
        this.set("_storage", "")
        this.set("_audio_balance", 0)
        this.set("_audio_volume", 0)
        this.set("_audio_mode", KRKRZ_CONSTANTS["vomOverlay"])
        this.set("_mode", KRKRZ_CONSTANTS["vomOverlay"])
        this.set("_layer1", NULL)
        this.set("_layer2", NULL)
        this.set("_mixing_bg_color", 0)
        this.set("_movie_format", MovieFormat())
        this.set("_frame_duration", None)
        this.set("_segment", None)
        this.set("periodEventFrame", -1)
        this.set("_period_reached", True)
        this.set("loop", False)
        this.set("_seek_position", None)
        this.set("playRate", 1.0)
        return None

    cls.methods["VideoOverlay"] = _fn("VideoOverlay", ctor)

    def _overlay_event(this, name, args):
        callback = this.get(name)
        if hasattr(callback, "call"):
            return interp.call_function(callback, this, args)

    def _overlay_activity(owner):
        return plugin_cache_activity(owner not in cache_disabled_overlays)

    def _open(this, args):
        if not args:
            raise TjsRuntimeError("VideoOverlay.open requires a storage name")
        if this.get("_plugin_overlay") is not None:
            _close(this, [])
        if _video(this) is not None:
            backend.stop_movie()
        name = to_str(_arg(args, 0, ""))
        try:
            overlay, cache_enabled = interp.plugins.open_video_overlay(name, this, _overlay_event, with_policy=True)
        except TjsRuntimeError:
            _close(this, [])
            raise
        if overlay is not None:
            this.set("_plugin_overlay", overlay)
            if not cache_enabled:
                cache_disabled_overlays.add(this)
            this.set("_storage", name)
            this.set("_movie_format", MovieFormat())
            this.set("_frame_duration", None)
            this.set("_seek_position", None)
            with _overlay_activity(this):
                overlay.set_status("stop")
            return None
        this.set("_storage", name)
        this.set("_audio_balance", 0)
        this.set("_audio_volume", 0)
        this.set("_audio_mode", this.get("_mode"))
        inspect_movie = getattr(backend, "movie_format", None)
        info = (inspect_movie(name) if name and inspect_movie is not None else None) or MovieFormat()
        this.set("_movie_format", info)
        this.set("_frame_duration", info.frame_duration)
        this.set("_seek_position", None)
        this.set("_mixing_bg_color", 0)
        this.delete("_mixing_layer_snapshot")
        if name and this.get("_mode") == KRKRZ_CONSTANTS["vomLayer"]:
            _notify_status(this, "stop")
        return None

    def _video(this):
        current = getattr(backend, "video", None)
        return current if current is not None and current.get("owner") is this else None

    def _notify_status(this, status):
        callback = this.get("onStatusChanged")
        if hasattr(callback, "call"):
            try:
                callback.call(interp, this, [status])
            except Exception:
                pass

    def _play(this, args, *, preparing=False):
        overlay = this.get("_plugin_overlay")
        if overlay is not None:
            with _overlay_activity(this):
                return overlay.play()
        video = _video(this)
        if video is not None and video.pop("paused", False):
            if preparing:
                video["preparing"] = True
            backend.set_audio_pause(video["channel"], False)
            if video.get("mode") == KRKRZ_CONSTANTS["vomLayer"]:
                _notify_status(this, "play")
            return None
        mode = this.get("_mode")
        options = {"mode": mode} if mode in (KRKRZ_CONSTANTS["vomLayer"], KRKRZ_CONSTANTS["vomMixer"]) else {}
        res = backend.play_movie(
            this.get("_storage"),
            this.get("left"), this.get("top"),
            this.get("width"), this.get("height"), **options)
        if res == "overlay":
            # poll_video stops playback when the video ends.
            if "video" in backend.__dict__ and backend.video is not None:
                backend.video["owner"] = this
                if preparing:
                    backend.video["preparing"] = True
                backend.set_movie_audio(backend.video["channel"], this.get("_audio_volume"), this.get("_audio_balance"))
                _refresh_mixer(this)
                position = this.get("_seek_position")
                if position is not None:
                    backend.video["seek_position"] = position
                    this.set("_seek_position", None)
            _notify_status(this, "play")
            return None
        # Complete the KAG video state when playback is skipped or unavailable.
        _notify_status(this, "play")
        _notify_status(this, "stop")
        return None

    def _stop(this, args):
        overlay = this.get("_plugin_overlay")
        if overlay is not None:
            with _overlay_activity(this):
                return overlay.stop()
        if _video(this) is not None:
            backend.stop_movie()
        _notify_status(this, "stop")
        return None

    def _close(this, args):
        overlay = this.get("_plugin_overlay")
        if overlay is not None:
            activity = _overlay_activity(this)
            cache_disabled_overlays.discard(this)
            this.delete("_plugin_overlay")
            this.set("_storage", "")
            with activity:
                overlay.close()
                return overlay.set_status("unload")
        layered = this.get("_mode") == KRKRZ_CONSTANTS["vomLayer"] and bool(this.get("_storage"))
        if _video(this) is not None:
            if layered:
                backend.stop_movie()
            else:
                _stop(this, args)
        this.set("_storage", "")
        this.set("_audio_balance", 0)
        this.set("_audio_volume", 0)
        this.set("_movie_format", MovieFormat())
        this.set("_frame_duration", None)
        this.set("_seek_position", None)
        this.set("_mixing_bg_color", 0)
        this.delete("_mixing_layer_snapshot")
        if layered:
            _notify_status(this, "unload")

    def _prepare(this, args):
        if not this.get("_storage") or this.get("_mode") != KRKRZ_CONSTANTS["vomLayer"]:
            return
        video = _video(this)
        if video is not None:
            _pause(this, [])
        else:
            _notify_status(this, "pause")
        if not this.get("_storage"):
            return
        _set_position(this, [0])
        _play(this, [], preparing=True)

    def _set_position(this, args):
        position = max(0, to_int(_arg(args, 0, 0)))
        video = _video(this)
        if video is None:
            this.set("_seek_position", position)
        elif backend.seek_media(video["channel"], position):
            video.pop("seek_position", None)
            video.pop("repeat_deadline", None)
        else:
            video["seek_position"] = position

    def _get_position(this, args):
        video = _video(this)
        if video is None:
            return this.get("_seek_position") or 0
        pending = video.get("seek_position")
        return backend.audio_time(video["channel"]) if pending is None else pending

    def _get_duration(this, args):
        video = _video(this)
        return backend.audio_time(video["channel"], total=True) if video is not None else 0

    def _get_frame(this, args):
        step = this.get("_frame_duration")
        return _get_position(this, []) * 1_000_000 // step if step else 0

    def _set_frame(this, args):
        frame = _media_int(args[0])
        if not this.get("_storage"):
            return
        step = this.get("_frame_duration")
        if not step:
            raise TjsRuntimeError("Video frame duration is unknown")
        _set_position(this, [_frame_millis(max(0, frame), step)])

    def _set_segment(this, args):
        if len(args) < 2:
            raise TjsRuntimeError("VideoOverlay.setSegmentLoop requires two frames")
        this.set("_segment", tuple(map(_media_int, args[:2])))
        video = _video(this)
        if video is not None:
            video.pop("repeat_deadline", None)

    def _pause(this, args):
        overlay = this.get("_plugin_overlay")
        if overlay is not None:
            with _overlay_activity(this):
                return overlay.set_status("pause")
        video = _video(this)
        if video is not None:
            backend.set_audio_pause(video["channel"], True)
            video["paused"] = True
        if this.get("_storage") and this.get("_mode") == KRKRZ_CONSTANTS["vomLayer"]:
            _notify_status(this, "pause")

    def _set_bounds(this, args):
        if len(args) < 4:
            raise TjsRuntimeError("VideoOverlay.setBounds requires x, y, width and height")
        _set_dimensions(this, args, ("left", "top", "width", "height"))

    def _set_dimensions(this, args, names):
        if len(args) < len(names):
            raise TjsRuntimeError("VideoOverlay requires %d coordinates" % len(names))
        for name, value in zip(names, args):
            this.set(name, to_int(value))

    def _set_period(this, args):
        if len(args) < 2:
            frame = _media_int(args[0]) if args else -1
            this.set("periodEventFrame", frame)
            this.set("_period_reached", frame <= _get_frame(this, []))

    def _set_mode(this, args):
        mode = _media_int(args[0])
        if not this.get("_storage"):
            this.set("_mode", mode)

    def _video_layer(value):
        if value is NULL:
            return value
        layer_class = interp.get_global("Layer")
        if not isinstance(value, TjsObject) or value.invalid or not interp.binop("T_INSTANCEOF", value, layer_class):
            raise TjsRuntimeError("Expected a Layer object or null")
        return value

    def _set_layer(this, args, slot):
        this.set(slot, _video_layer(args[0]))

    for name in ("layer1", "layer2"):
        slot = "_" + name
        cls.properties[name] = (
            _fn(name, lambda t, a, s=slot: t.get(s)),
            _fn(name, lambda t, a, s=slot: _set_layer(t, a, s)),
        )

    def _refresh_mixer(this):
        update = getattr(backend, "update_movie_mixer", None)
        if update is not None and this.get("_mode") == KRKRZ_CONSTANTS["vomMixer"]:
            update(this)

    def _set_mixing_layer(this, args):
        if not args:
            raise TjsRuntimeError("VideoOverlay.setMixingLayer requires a layer")
        layer = _video_layer(args[0])
        if not this.get("_storage") or this.get("_mode") != KRKRZ_CONSTANTS["vomMixer"]:
            return
        if layer is NULL or not to_bool(layer.get("visible")):
            _reset_mixing_layer(this, [])
            return
        pixels = backend._read_video_layer(layer).share()
        data = pixels.writable_data()
        data[3::4] = bytes((255,)) * (pixels.width * pixels.height)
        x = to_int(layer.get("left")) + to_int(layer.get("imageLeft"))
        y = to_int(layer.get("top")) + to_int(layer.get("imageTop"))
        opacity = to_int(layer.get("opacity")) / 255
        this.set("_mixing_layer_snapshot", (pixels.png(), x, y, opacity))
        _refresh_mixer(this)

    def _reset_mixing_layer(this, args):
        this.delete("_mixing_layer_snapshot")
        _refresh_mixer(this)

    def _set_mixing_bg_color(this, args):
        color = _media_int(args[0]) & 0xffffff
        if this.get("_storage") and this.get("_mode") == KRKRZ_CONSTANTS["vomMixer"]:
            this.set("_mixing_bg_color", color)
            _refresh_mixer(this)

    cls.properties["mixingMovieBGColor"] = (
        _fn("getMixingMovieBGColor", lambda t, a: t.get("_mixing_bg_color")),
        _fn("setMixingMovieBGColor", _set_mixing_bg_color),
    )
    cls.methods["setMixingLayer"] = _fn("setMixingLayer", _set_mixing_layer)
    cls.methods["resetMixingLayer"] = _fn("resetMixingLayer", _reset_mixing_layer)
    cls.methods["prepare"] = _fn("prepare", _prepare)

    def _set_unsupported_movie_adjustment(this, args):
        # The ordinary KRKRZ video backend converts the argument but does not
        # apply adjustments without hardware mixer support.
        _single_real(args[0])

    def _unavailable_movie_adjustment(this, args):
        return -1.0

    for control in ("brightness", "contrast", "hue", "saturation"):
        cls.properties[control] = (_fn(control, _unavailable_movie_adjustment),
                                   _fn(control, _set_unsupported_movie_adjustment))
        for suffix in ("RangeMin", "RangeMax", "DefaultValue", "StepSize"):
            name = control + suffix
            cls.properties[name] = (_fn(name, _unavailable_movie_adjustment), None)

    cls.properties["mixingMovieAlpha"] = (
        _fn("mixingMovieAlpha", lambda t, a: 0.0),
        _fn("mixingMovieAlpha", _set_unsupported_movie_adjustment),
    )

    def _select_stream(this, args, field):
        if not args:
            raise TjsRuntimeError("VideoOverlay stream selection requires an index")
        index = _media_int(args[0]) & 0xffffffff
        tracks = getattr(this.get("_movie_format"), field)
        if tracks > 1 and index < tracks:
            raise TjsRuntimeError("Ren'Py cannot switch streams in this movie")

    cls.methods["selectAudioStream"] = _fn("selectAudioStream", lambda t, a: _select_stream(t, a, "audio_tracks"))
    for name, field in (("enabledAudioStream", "audio_tracks"), ("enabledVideoStream", "video_tracks")):
        cls.properties[name] = (
            _fn(name, lambda t, a, f=field: 0 if getattr(t.get("_movie_format"), f) == 1 else -1),
            _fn(name, lambda t, a, f=field: _select_stream(t, a, f)),
        )

    def _set_audio(this, args, balance):
        value = _media_int(args[0])
        if not this.get("_storage"):
            return
        if balance:
            magnitude = min(100, abs(value) // 1000)
            attenuation = _movie_attenuation(100 - magnitude)
            this.set("_audio_balance", attenuation if value < 0 else -attenuation)
        else:
            this.set("_audio_volume", _movie_attenuation(max(0, min(100, value // 1000))))
        video = _video(this)
        if video is not None:
            backend.set_movie_audio(video["channel"], this.get("_audio_volume"), this.get("_audio_balance"))

    def _get_audio_balance(this, args):
        attenuation = this.get("_audio_balance")
        magnitude = 100 - int(_movie_gain(-abs(attenuation)) * 100)
        return (-magnitude if attenuation < 0 else magnitude) * 1000

    def _get_audio_volume(this, args):
        # DirectShow's GetAudioVolume returns before reading the decoder volume.
        if this.get("_audio_mode") != KRKRZ_CONSTANTS["vomMFEVR"]:
            return 100000
        return int(_movie_gain(this.get("_audio_volume")) * 100) * 1000

    cls.properties["audioVolume"] = (
        _fn("getAudioVolume", _get_audio_volume),
        _fn("setAudioVolume", lambda t, a: _set_audio(t, a, False)))
    cls.properties["audioBalance"] = (_fn("getAudioBalance", _get_audio_balance),
                                      _fn("setAudioBalance", lambda t, a: _set_audio(t, a, True)))
    cls.properties["mode"] = (_fn("getMode", lambda t, a: t.get("_mode")), _fn("setMode", _set_mode))
    for name, field in (("originalWidth", "width"), ("originalHeight", "height"),
                        ("numberOfAudioStream", "audio_tracks"), ("numberOfVideoStream", "video_tracks")):
        cls.properties[name] = (_fn(name, lambda t, a, f=field: getattr(t.get("_movie_format"), f)), None)
    for event, fields in (("onStatusChanged", ("status",)), ("onPeriod", ("reason",)),
                          ("onFrameUpdate", ("frame",)), ("onCallbackCommand", ("command", "arg"))):
        cls.methods[event] = _fn(event, lambda t, a, n=event, f=fields:
                                 _media_action(interp, t, a, t.get("_window"), n, f))
    def _finalize(this, args):
        overlay = this.get("_plugin_overlay")
        if overlay is not None:
            activity = _overlay_activity(this)
            cache_disabled_overlays.discard(this)
            this.delete("_plugin_overlay")
            this.set("_storage", "")
            with activity:
                overlay.close()

    cls.methods["finalize"] = _fn("finalize", _finalize)

    cls.methods["open"] = _fn("open", _open)
    cls.methods["play"] = _fn("play", _play)
    cls.methods["stop"] = _fn("stop", _stop)
    cls.methods["close"] = _fn("close", _close)
    cls.methods["pause"] = _fn("pause", _pause)
    cls.methods["rewind"] = _fn("rewind", lambda t, a: _set_position(t, [0]))
    cls.methods["setPos"] = _fn("setPos", lambda t, a: _set_dimensions(t, a, ("left", "top")))
    cls.methods["setSize"] = _fn("setSize", lambda t, a: _set_dimensions(t, a, ("width", "height")))
    cls.methods["setBounds"] = _fn("setBounds", _set_bounds)
    cls.methods["setSegmentLoop"] = _fn("setSegmentLoop", _set_segment)
    cls.methods["cancelSegmentLoop"] = _fn("cancelSegmentLoop", lambda t, a: _set_segment(t, [-1, -1]))
    cls.methods["setPeriodEvent"] = _fn("setPeriodEvent", _set_period)
    cls.methods["cancelPeriodEvent"] = _fn("cancelPeriodEvent", lambda t, a: _set_period(t, []))
    cls.properties["periodEventFrame"] = (_fn("(getter)", lambda t, a: t.get("periodEventFrame")),
                                           _fn("(setter)", _set_period))

    cls.methods["getFrame"] = _fn("getFrame", _get_frame)
    cls.methods["getTotalTime"] = _fn("getTotalTime", _get_duration)
    cls.methods["getPosition"] = _fn("getPosition", _get_position)
    cls.properties["position"] = (cls.methods["getPosition"], _fn("setPosition", _set_position))
    cls.properties["totalTime"] = (cls.methods["getTotalTime"], None)
    cls.properties["frame"] = (cls.methods["getFrame"], _fn("setFrame", _set_frame))
    cls.properties["fps"] = (_fn("getFPS", lambda t, a: 1e9 / t.get("_frame_duration")
                                  if t.get("_frame_duration") else 0.0), None)
    cls.properties["numberOfFrame"] = (
        _fn("getNumberOfFrame", lambda t, a: round(_get_duration(t, []) * 1_000_000 / t.get("_frame_duration"))
            if t.get("_frame_duration") else 0), None)
    for index, name in enumerate(("segmentLoopStartFrame", "segmentLoopEndFrame")):
        cls.properties[name] = (_fn(name, lambda t, a, i=index: (t.get("_segment") or (-1, -1))[i]), None)
    cls.methods["setPlayRate"] = _fn(
        "setPlayRate", lambda t, a: t.set("playRate", _arg(a, 0, 1.0)) or None)
    return cls


# ============================================================================
# Font
# ============================================================================


_FONT_STYLES = ("bold", "italic", "underline", "strikeout")
_DEFAULT_FONT = ("", -12, 0, False, False, False, False, False)


def _font_key(font):
    font = font.get("_font_source") or font
    height = to_int(font.get("height"))
    return (to_str(font.get("face")), height, to_int(font.get("angle")),
            *(to_bool(font.get(name)) for name in _FONT_STYLES), to_bool(font.get("faceIsFileName")))


def _font_origin(backend, font):
    if font is None:
        return 0, 24
    return _font_key_origin(backend, _font_key(font))


def _font_file_options(is_file_name):
    return {"face_is_file_name": True} if is_file_name else {}


def _font_key_origin(backend, key):
    face, height, angle, bold, italic = key[:5]
    options = _font_file_options(len(key) > 7 and key[7])
    try:
        ascent = backend.font_ascent(face, abs(height) or 24, bold, italic, **options)
    except (OSError, RuntimeError, AttributeError):
        ascent = abs(height)
    radians = math.radians(angle / 10)
    return int(math.sin(radians) * ascent), int(math.cos(radians) * ascent)


def _paint_bitmap_glyphs(pixels, glyphs, color, options, origin=(0, 0), *, cache=None):
    opacity, _, face, shadow, shadow_color, radius, shadow_x, shadow_y, hold_alpha, clip = options
    if not opacity:
        return None
    ox, oy = origin
    updated = None

    def paint(alpha, width, height, x, y, rgb, levels):
        nonlocal updated
        bounds = pixels.paint_mask(alpha, width, height, x + ox, y + oy, rgb, opacity, face, clip, hold_alpha,
                                  levels=levels)
        if bounds is not None:
            if updated is None:
                updated = bounds
            else:
                updated = (min(updated[0], bounds[0]), min(updated[1], bounds[1]),
                           max(updated[2], bounds[2]), max(updated[3], bounds[3]))

    if shadow:
        spread = abs(radius)
        clip_left, clip_top, clip_right, clip_bottom = pixels.bounds(clip)
        for x, y, width, height, alpha, levels in glyphs:
            sx, sy = x + shadow_x - radius, y + shadow_y - radius
            sw, sh = width + 2 * spread, height + 2 * spread
            if (sx + ox >= clip_right or sy + oy >= clip_bottom
                    or sx + ox + sw <= clip_left or sy + oy + sh <= clip_top):
                continue
            if sw * sh > 16_777_216:
                raise TjsRuntimeError("Text shadow bitmap is too large: %d×%d" % (sw, sh))
            mask = blur_bitmap_glyph(alpha, width, height, spread, shadow, levels - 1, cache=cache)
            paint(mask, sw, sh, sx, sy, shadow_color, levels)
    for x, y, width, height, alpha, levels in glyphs:
        paint(alpha, width, height, x, y, color, levels)
    return updated

def make_font_class(interp, backend, rect_class):
    cls = NativeClass("Font")

    def get_rasterizer(this, args):
        return backend.font_rasterizer

    def set_rasterizer(this, args):
        value = _input_integer(args[0])
        if value in (0, 1) and value != backend.font_rasterizer:
            backend.font_rasterizer = value
            backend.clear_font_cache()

    getter = _fn("getRasterizer", get_rasterizer)
    setter = _fn("setRasterizer", set_rasterizer)
    cls.static_properties["rasterizer"] = GlobalProperty(getter, setter)
    cls.properties["rasterizer"] = (getter, setter)

    def ctor(this, args):
        if args:
            layer = args[0]
            if (not isinstance(layer, TjsObject) or layer.invalid
                    or not interp.binop("T_INSTANCEOF", layer, interp.get_global("Layer"))):
                raise TjsRuntimeError("Font expects a Layer")
            this.set("_font_source", layer.get("font"))

    def _set_font_property(this, args, name, convert):
        font = this.get("_font_source") or this
        value = convert(args[0])
        if value != font.get(name):
            font.set(name, value)
            font.set("_measured_font", None)

    def _do_user_select(this, args):
        from .host_dialog import FontSelectDialog
        from .legacy_windows import legacy_string

        if len(args) < 4:
            raise TjsRuntimeError("Font.doUserSelect requires flags, caption, prompt and sample")
        flags = _input_integer(args[0]) & 0xffffffff
        font = this.get("_font_source") or this
        options = FontSelectDialog(*map(legacy_string, args[1:4]), to_str(font.get("face")), flags,
                                   to_bool(font.get("faceIsFileName")))
        select_font = getattr(backend, "select_user_font", None)
        selected = select_font(options) if select_font is not None else None
        if selected is None:
            return 0
        _set_font_property(this, [selected], "face", to_str)
        font.set("_measured_font", None)
        return 1

    for name, convert in (("face", to_str), ("height", lambda value: abs(to_int(value))),
                          ("angle", lambda value: to_int(value) % 3600), ("faceIsFileName", to_bool),
                          *((name, to_bool) for name in _FONT_STYLES)):
        cls.properties[name] = (
            _fn("(getter)", lambda t, a, key=name: (t.get("_font_source") or t).get(key)),
            _fn("(setter)", lambda t, a, key=name, cast=convert: _set_font_property(t, a, key, cast)),
        )

    def _width(key, s):
        """Measure text for KAG message line breaking and glyph placement."""
        face, height, _, bold, italic, _, _, face_is_file_name = key
        size = abs(height) or 24
        try:
            style = {name: True for name, active in (("bold", bold), ("italic", italic)) if active}
            style.update(_font_file_options(face_is_file_name))
            width = backend.measure_text_width(face, size, s, **style)
            if width is not None:
                return width
        except Exception:
            pass
        try:
            import unicodedata
            wide = ("W", "F", "A")
            w = 0
            for ch in s:
                if ch == "\t":
                    w += size * 4
                elif unicodedata.east_asian_width(ch) in wide:
                    w += size
                else:
                    w += max(1, size // 2)
            return w
        except Exception:
            return size * len(s)

    def _metric_text(args):
        if not args:
            raise TjsRuntimeError("Font measurement requires text")
        return to_str(args[0])

    def _measurement_height(font, key, text):
        if font.get("_layer_font") and font.get("_measured_font") != key:
            if not text:
                return 0
            font.set("_measured_font", key)
        return abs(key[1])

    def _text_width(this, args):
        text = _metric_text(args)
        font = this.get("_font_source") or this
        key = _font_key(font)
        _measurement_height(font, key, text)
        text = text.split("\0", 1)[0]
        if not text:
            return 0
        mapped = backend.prerendered_fonts.get(key)
        if mapped is None:
            return _width(key, text)
        return sum(glyph.advance if (glyph := mapped.find(ch)) is not None else _width(key, ch)
                   for ch in text)

    def _text_height(this, args):
        text = _metric_text(args)
        font = this.get("_font_source") or this
        return _measurement_height(font, _font_key(font), text)

    def _map_font(this, args):
        if not args:
            raise TjsRuntimeError("Font.mapPrerenderedFont requires a storage name")
        name = to_str(args[0])
        storage = backend.storage
        try:
            path = storage.find_storage(name) or name
            mapped = backend.prerendered_font_files.get(path)
            if mapped is None:
                mapped = PrerenderedFont(storage.storage_read(path))
                backend.prerendered_font_files[path] = mapped
        except (TjsRuntimeError, OSError, KeyError) as error:
            raise TjsRuntimeError("Cannot map pre-rendered font %s: %s" % (name, error)) from error
        backend.prerendered_fonts[_font_key(this)] = mapped
        (this.get("_font_source") or this).set("_measured_font", None)

    def _unmap_font(this, args):
        backend.prerendered_fonts.pop(_font_key(this), None)
        (this.get("_font_source") or this).set("_measured_font", None)

    def _escapement(this, args, *, width, vertical):
        angle = math.radians(_font_key(this)[2] / 10)
        if width:
            return _text_width(this, args) * (-math.sin(angle) if vertical else math.cos(angle))
        return _text_height(this, args) * (math.cos(angle) if vertical else math.sin(angle))

    def _glyph_rect(this, args):
        if not args:
            raise TjsRuntimeError("Font.getGlyphDrawRect requires text")
        text = to_str(args[0])
        if not text:
            return interp.construct(rect_class, [])
        key = _font_key(this)
        face, height, angle, *styles, face_is_file_name = key
        mask = backend.font_mask(face, abs(height) or 24, text, (*styles, angle), True,
                                 **_font_file_options(face_is_file_name))
        left, top, width, box_height = mask[:4] if mask is not None else (0, 0, _width(key, text), abs(height))
        return interp.construct(rect_class, [left, top, left + width, top + box_height])

    cls.methods["Font"] = _fn("Font", ctor)
    cls.methods["finalize"] = _fn("finalize", lambda t, a: None)
    cls.methods["getTextWidth"] = _fn("getTextWidth", _text_width)
    cls.methods["getEscWidth"] = _fn("getEscWidth", _text_width)
    for label, width, vertical in (("WidthX", True, False), ("WidthY", True, True),
                                   ("HeightX", False, False), ("HeightY", False, True)):
        name = "getEsc" + label
        cls.methods[name] = _fn(name, lambda t, a, w=width, v=vertical:
                                _escapement(t, a, width=w, vertical=v))
    cls.methods["getTextHeight"] = _fn("getTextHeight", _text_height)
    cls.methods["doUserSelect"] = _fn("doUserSelect", _do_user_select)
    cls.methods["getList"] = _fn("getList", lambda t, a: TjsArray(backend.list_fonts()))
    cls.methods["getHeight"] = _fn("getHeight", lambda t, a: abs(_font_key(t)[1]))
    cls.methods["getGlyphDrawRect"] = _fn("getGlyphDrawRect", _glyph_rect)
    cls.methods["mapPrerenderedFont"] = _fn("mapPrerenderedFont", _map_font)
    cls.methods["unmapPrerenderedFont"] = _fn("unmapPrerenderedFont", _unmap_font)
    cls.fields.update({
        "face": _DEFAULT_FONT[0], "size": 24, "height": _DEFAULT_FONT[1], "angle": 0, "color": 0xFFFFFF,
        "antialias": 1, "opacity": 255, "faceIsFileName": False, **dict.fromkeys(_FONT_STYLES, False),
    })
    return cls


# ============================================================================
# Bitmap
# ============================================================================


def _encode_bitmap(pixels, fmt, options=None):
    if fmt.startswith("png") or fmt == ".png":
        return pixels.png()
    if fmt.startswith("bmp") or fmt in (".bmp", ".dib"):
        bits = {"bmp24": 24, "bmp8": 8}.get(fmt, 32)
        if isinstance(options, TjsObject) and options is not NULL and options.has("bpp"):
            bits = {0: 32, 1: 24, 2: 8}.get(to_int(options.get("bpp")), bits)
        return pixels.bmp(bits)
    raise TjsRuntimeError("Unsupported image format: " + fmt)


def _bitmap_pixels(obj):
    if isinstance(obj, TjsObject) and obj.class_names and "Bitmap" in obj.class_names and not obj.invalid:
        if obj.get("_bitmap_loading"):
            raise TjsRuntimeError("Bitmap is loading")
        pixels = obj.get("_pixels")
        if pixels is not None:
            pixels.sync_native()
            return pixels
        raise TjsRuntimeError("Bitmap has no drawable image")
    raise TjsRuntimeError("Expected a Bitmap")


def make_bitmap_class(interp, backend):
    cls = NativeClass("Bitmap")

    def _load_header(this, args):
        if not args:
            raise TjsRuntimeError("Bitmap.loadHeader requires a storage name")
        name = to_str(args[0])
        if backend.storage.host_storage_unavailable(name):
            return None
        path = backend.bitmap_path(name) or name
        ext = _image_extension(path)
        try:
            with backend.storage.storage_open(path) as stream:
                fields = read_image_header(stream, ext)
        except (OSError, ValueError, KeyError) as exc:
            raise TjsRuntimeError("Bitmap.loadHeader(%s): %s" % (name, exc)) from exc
        header = TjsObject()
        header.props.update(fields)
        return header

    def _get_save_option(this, args):
        if not args:
            raise TjsRuntimeError("Bitmap.getSaveOption requires a format")
        fmt = to_str(args[0])
        result = TjsObject()

        def option(name, kind, description, default, **fields):
            entry = TjsObject()
            entry.props.update(type=kind, desc=description, default=default, **fields)
            result.set(name, entry)

        if fmt.startswith("bmp") or fmt in (".bmp", ".dib"):
            option("bpp", "select", "bpp", 0, items=TjsArray(["32", "24", "8"]))
        elif fmt.startswith("jpg") or fmt in (".jpg", ".jpeg", ".jif"):
            description = "100 is high quality, 1 is low quality"
            option("quality", "range", description, 90, min=1, max=100)
            option("subsampling", "select", "subsampling", 0, items=TjsArray(["4:2:0", "4:2:2", "4:4:4"]))
            option("dct", "select", "DCT method", 0, items=TjsArray(["islow", "ifast", "float"]))
            option("progressive", "boolean", description, 1)
        elif fmt.startswith("tlg") or fmt in (".tlg", ".tlg5", ".tlg6"):
            modes = ("opaque alpha add sub mul dodge darken lighten screen addalpha "
                     "psnormal psadd pssub psmul psscreen psoverlay pshlight psslight psdodge "
                     "psdodge5 psburn pslighten psdarken psdiff psdiff5 psexcl opaque")
            option("mode", "select text", "blending mode", "alpha", items=TjsArray(modes.split()))
            option("offs_x", "integer", "offset x", 0)
            option("offs_y", "integer", "offset y", 0)
            option("offs_unit", "select text", "offset unit", "pixel", items=TjsArray(["pixel"]))
        elif not (fmt.startswith("png") or fmt == ".png"):
            return None
        return result

    def _metadata_object(fields):
        if not fields:
            return NULL
        value = TjsObject()
        value.props.update(fields)
        return value

    def _load(this, args):
        if not args:
            raise TjsRuntimeError("Bitmap.load requires a storage name")
        if this.get("_bitmap_loading"):
            raise TjsRuntimeError("Bitmap is loading")
        name = to_str(args[0])
        if backend.storage.host_storage_unavailable(name):
            return None
        path = backend.bitmap_path(name)
        if path is None:
            raise TjsRuntimeError("Cannot find bitmap storage: " + name)
        try:
            pixels, metadata = backend.read_bitmap(path)
        except Exception as exc:
            raise TjsRuntimeError("Bitmap.load(%s): %s" % (name, exc)) from exc
        if len(args) > 1 and args[1] is not None:
            key = to_int(args[1])
            if 0 <= key <= 0xffffff:
                clear_rgb_key(pixels.writable_data(), key)
        this.set("_pixels", pixels)
        return _metadata_object(metadata)

    def _load_async(this, args):
        if not args:
            raise TjsRuntimeError("Bitmap.loadAsync requires a storage name")
        if this.get("_bitmap_loading"):
            raise TjsRuntimeError("Bitmap is loading")
        name = to_str(args[0])
        if backend.storage.host_storage_unavailable(name):
            return None
        this.set("_bitmap_loading", True)
        path = backend.bitmap_path(name)
        if path is None:
            raise TjsRuntimeError("Cannot find bitmap storage: " + name)
        cached = backend.cached_bitmap(path)
        if cached is None and not _image_extension(path):
            raise TjsRuntimeError("Bitmap storage has no filename extension: " + name)

        def loaded(pixels, metadata, message, *, queued=1):
            if this.invalid:
                return
            this.set("_bitmap_loading", False)
            if pixels is not None:
                this.set("_pixels", pixels)
            callback = interp.get_member(this, "onLoaded")
            if hasattr(callback, "call"):
                callback.call(interp, this, [_metadata_object(metadata), queued, int(bool(message)), message])

        if cached is None:
            backend.queue_bitmap(path, loaded)
        else:
            loaded(*cached, "", queued=0)

    def _resize(this, width, height):
        this.set("_pixels", _bitmap_pixels(this).resized(width, height))

    def ctor(this, args):
        if this.class_names is None:
            this.class_names = interp.class_instance_names(this)
        if "Bitmap" not in this.class_names:
            this.class_names.append("Bitmap")
        if args and isinstance(args[0], str):
            _load(this, args)
        elif not args:
            this.set("_pixels", LayerPixels(32, 32, b"\xff\xff\xff\0" * (32 * 32)))
        else:
            this.set("_pixels", LayerPixels(to_int(args[0]), to_int(_arg(args, 1))))

    def _copy_from(this, args):
        _bitmap_pixels(this)
        if not args:
            raise TjsRuntimeError("Bitmap.copyFrom requires a source")
        if args[0] is NULL:
            return
        pixels = _bitmap_pixels(args[0])
        this.set("_pixels", pixels.share())
        this.set("_bitmap_font", args[0].get("_bitmap_font"))

    def _save(this, args):
        if not args:
            raise TjsRuntimeError("Bitmap.save requires a storage name")
        name = to_str(args[0])
        if backend.storage.host_storage_unavailable(name):
            return
        fmt = _arg(args, 1)
        data = _encode_bitmap(_bitmap_pixels(this), "bmp" if fmt is None else to_str(fmt), _arg(args, 2))
        backend.storage.storage_write(name, data)
        backend.clear_graphic_cache()

    def _independ(this, args):
        copy = _arg(args, 0)
        _bitmap_pixels(this).independ("data", copy is None or _native_bool(copy))

    cls.methods.update({
        "Bitmap": _fn("Bitmap", ctor),
        "finalize": _fn("finalize", lambda t, a: None),
        "load": _fn("load", _load),
        "loadAsync": _fn("loadAsync", _load_async),
        "onLoaded": _fn("onLoaded", lambda t, a: None),
        "save": _fn("save", _save),
        "copyFrom": _fn("copyFrom", _copy_from),
        "setSize": _fn("setSize", lambda t, a: _resize(t, to_int(a[0]), to_int(a[1]))),
        "independ": _fn("independ", _independ),
    })
    cls.static_methods.update({
        "loadHeader": _fn("loadHeader", _load_header),
        "getSaveOption": _fn("getSaveOption", _get_save_option),
    })
    for name, plane in (("Pixel", "main"), ("MaskPixel", "mask")):
        cls.methods["get" + name] = _fn("get" + name, lambda t, a, p=plane:
                                       _bitmap_pixels(t).get(to_int(a[0]), to_int(a[1]), p))

        def _set_bitmap_pixel(this, args, p=plane):
            pixels = _bitmap_pixels(this)
            pixels.set(to_int(args[0]), to_int(args[1]), p, to_int(args[2]))
            pixels.sync_native()

        cls.methods["set" + name] = _fn("set" + name, _set_bitmap_pixel)
    cls.properties["width"] = (
        _fn("(getter)", lambda t, a: _bitmap_pixels(t).width),
        _fn("(setter)", lambda t, a: _resize(t, to_int(a[0]), _bitmap_pixels(t).height)),
    )
    cls.properties["height"] = (
        _fn("(getter)", lambda t, a: _bitmap_pixels(t).height),
        _fn("(setter)", lambda t, a: _resize(t, _bitmap_pixels(t).width, to_int(a[0]))),
    )
    cls.properties["loading"] = (_fn("(getter)", lambda t, a: int(bool(t.get("_bitmap_loading")))), None)
    for name, access in (("buffer", "read"), ("bufferForWrite", "write"), ("bufferPitch", "pitch")):
        cls.properties[name] = (_fn("get" + name, lambda t, a, mode=access:
                                    _pixel_buffer(_bitmap_pixels(t), mode)), None)
    return cls


# ============================================================================
# ImageFunction
# ============================================================================


def _gamma_channels(args):
    channels = []
    for start in (0, 3, 6):
        gamma, floor, ceiling = (_arg(args, start + offset) for offset in range(3))
        channels.append((1 if gamma is None else to_num(gamma), to_int(floor),
                         255 if ceiling is None else to_int(ceiling)))
    return channels


# Default dialog colors on hosts without the Win32 system palette.
_SYSTEM_DIALOG_COLORS = {5: 0xffffff, 8: 0x000000, 13: 0x0078d7, 14: 0xffffff,
                         15: 0xf0f0f0, 16: 0xa0a0a0,
                         17: 0x6d6d6d, 18: 0x000000, 20: 0xffffff}


def _actual_rgb(color, backend):
    color &= 0xffffffff
    if color & 0x80000000:
        storage = getattr(backend, "storage", None)
        if storage is None or not storage.supports_windows_host():
            return _SYSTEM_DIALOG_COLORS.get(color & 0xff, 0)
        from ctypes import windll

        color = windll.user32.GetSysColor(color & 0xff)
    elif color <= 0xffffff:
        return color
    return ((color & 0xff) << 16) | (color & 0xff00) | ((color >> 16) & 0xff)


def _stretch_filter(args, index, option_index=None):
    value = to_int(_arg(args, index))
    mode = value & 0xffff
    if mode in (3, 5):
        default = -1.0 if value == mode else 0.0
        option = index + 1 if option_index is None else option_index
        cubic = float(to_num(_arg(args, option, default)))
        if not math.isfinite(cubic):
            raise TjsRuntimeError("Invalid cubic sharpness")
        return mode, cubic
    if mode <= 19:
        return mode, 0.0
    raise TjsRuntimeError("Unsupported layer sampling filter: %d" % mode)


def _affine_matrix(values, width, height, matrix_mode):
    values = tuple(map(to_num, values))
    if matrix_mode:
        return values
    x, y, right_x, right_y, bottom_x, bottom_y = values
    a, b = (right_x - x) / width, (right_y - y) / width
    c, d = (bottom_x - x) / height, (bottom_y - y) / height
    return a, b, c, d, x + (a + c) / 2, y + (b + d) / 2


def make_image_function_class(interp, backend, rect_class, font_class):
    cls = NativeClass("ImageFunction")
    cls.methods["ImageFunction"] = _fn("ImageFunction", lambda t, a: None)
    cls.methods["finalize"] = _fn("finalize", lambda t, a: None)

    def rectangle(pixels, value):
        if value is NULL or interp.typeof(value) not in ("object", "function"):
            return pixels.bounds()
        if (not isinstance(value, TjsObject) or value.invalid
                or not interp.binop("T_INSTANCEOF", value, rect_class)):
            raise TjsRuntimeError("ImageFunction expects a Rect")
        return tuple(to_int(value.get(edge)) for edge in ("left", "top", "right", "bottom"))

    def dimensions(edges):
        x, y, right, bottom = edges
        return x, y, right - x, bottom - y

    def intersection(first, second):
        x, y = max(first[0], second[0]), max(first[1], second[1])
        right, bottom = min(first[2], second[2]), min(first[3], second[3])
        return (x, y, right, bottom) if x < right and y < bottom else None

    def result(edges):
        return interp.construct(rect_class, list(edges)) if edges is not None else None

    def draw(args, blend=False):
        pixels = _bitmap_pixels(args[0])
        color = to_int(args[1])
        if blend:
            requested = rectangle(pixels, _arg(args, 3))
            clip = rectangle(pixels, _arg(args, 5))
            face = to_int(_arg(args, 4))
            face = face if face in (0, 1, 2, 4) else 0
            opacity = _arg(args, 2)
            opacity = 255 if opacity is None else to_int(opacity)
            if (opacity == 0 and face != 2) or (opacity < 0 and face == 4):
                return None
        else:
            requested = rectangle(pixels, _arg(args, 2))
            clip = rectangle(pixels, _arg(args, 4))
            is_alpha = _arg(args, 3)
            face = 0 if is_alpha is None or to_int(is_alpha) else 1
            opacity = None

        edges = intersection(requested, clip)
        if edges is None:
            return None
        rect = dimensions(edges)
        left, top, right, bottom = pixels.bounds(rect)
        if right <= left or bottom <= top:
            return None
        if not blend and face == 0:
            color &= 0xffffffff
        elif face != 2 and not (face == 0 and opacity is not None and opacity < 0):
            color = _actual_rgb(color, backend)
        pixels.fill(rect, color, face, opacity, hold_alpha=True)
        return result(edges)

    def flip(args, horizontal):
        pixels = _bitmap_pixels(args[0])
        edges = rectangle(pixels, _arg(args, 1))
        left, top, right, bottom = edges
        if left < 0 or top < 0 or right > pixels.width or bottom > pixels.height:
            raise TjsRuntimeError("ImageFunction flip rectangle is outside the bitmap")
        pixels.flip(horizontal, dimensions(edges))
        return result(edges)

    def gray_scale(args):
        pixels = _bitmap_pixels(args[0])
        edges = rectangle(pixels, _arg(args, 1))
        pixels.grayscale(dimensions(edges))
        return result(edges)

    def gamma(args):
        if len(args) == 1:
            return None
        pixels = _bitmap_pixels(args[0])
        edges = rectangle(pixels, _arg(args, 10))
        pixels.gamma(_gamma_channels(args[1:10]), dimensions(edges), additive=bool(to_int(_arg(args, 11))))
        return result(edges)

    def box_blur(args):
        pixels = _bitmap_pixels(args[0])
        edges = rectangle(pixels, _arg(args, 3))
        rect = dimensions(edges)
        left, top, right, bottom = pixels.bounds(rect)
        x, y = (_arg(args, index) for index in (1, 2))
        x, y = (1 if value is None else abs(to_int(value)) for value in (x, y))
        if right <= left or bottom <= top or not (x or y):
            return None
        if (2 * x + 1) * (2 * y + 1) >= 1 << 24:
            raise TjsRuntimeError("ImageFunction blur area must contain fewer than 16777216 pixels")
        alpha = _arg(args, 4)
        pixels.box_blur(x, y, rect, alpha_weighted=alpha is None or bool(to_int(alpha)),
                        cache=backend.runtime_pixel_cache)
        return result(edges)

    def blend_options(mode, face, opacity, hold_alpha):
        mode, face = to_int(mode), to_int(face)
        if mode in (0, 128):
            mode = 2
        elif mode not in BLEND_MODES.values():
            mode, face = 2, 0
        opacity = 255 if opacity is None else min(255, to_int(opacity))
        if opacity < 0 and mode != 2:
            opacity = 0
        return {"operation": mode, "face": face if face in (0, 1, 4) else 0,
                "opacity": opacity, "hold_alpha": bool(to_int(hold_alpha)), "pixel_blend": blend_bitmap_pixel}

    def blit(dst, src, x, y, source, clip, options):
        sx, sy, sr, sb = source
        width, height = sr - sx, sb - sy
        updated = intersection((x, y, x + width, y + height), clip)
        if updated is None or not options["opacity"]:
            return None
        # Blt also clips to both Bitmap buffers. Its caller returns the earlier script clip.
        mapped = (x - sx, y - sy, x - sx + src.width, y - sy + src.height)
        actual = intersection(updated, dst.bounds())
        if actual is None or intersection(actual, mapped) is None:
            return None
        if (options["operation"], options["face"], options["opacity"], options["hold_alpha"]) == (1, 1, 255, False):
            dst.copy(src, dimensions(source), (x, y, width, height), clip=dimensions(clip))
        else:
            dst.copy(src, dimensions(source), (x, y, width, height), clip=dimensions(clip), **options)
        return updated

    def operate_rect(args):
        dst, src = _bitmap_pixels(args[0]), _bitmap_pixels(args[3])
        source = rectangle(src, args[4])
        clip = rectangle(dst, args[5])
        options = blend_options(*(_arg(args, i) for i in (6, 7, 8, 9)))
        return result(blit(dst, src, to_int(args[1]), to_int(args[2]), source, clip, options))

    def affine_blend(dst, src, source, matrix, clip, sampling, options):
        mode, face = options["operation"], options["face"]
        linear = bool(sampling & 0xffff) and face == 1 and mode in (1, 12) and not options["hold_alpha"]
        draw_pixels = mode in (1, 2, 12) and (mode, face) != (12, 0)
        return dst.affine(src, source, matrix, clip=dimensions(clip), linear=linear,
                          ref_no_clip=bool(sampling & 0x10000), report_bounds=True, draw=draw_pixels, **options)

    def operate_stretch(args):
        dst, src = _bitmap_pixels(args[0]), _bitmap_pixels(args[1])
        dest = rectangle(dst, _arg(args, 2))
        source = rectangle(src, _arg(args, 3))
        clip = rectangle(dst, _arg(args, 4))
        x, y, width, height = dimensions(dest)
        sx, sy, sw, sh = dimensions(source)
        if not width or not height or sw <= 0 or sh <= 0:
            return None
        options = blend_options(*(_arg(args, i) for i in (5, 6, 7, 9)))
        if (width, height) == (sw, sh) and intersection(dest, clip) == dest:
            return result(blit(dst, src, x, y, source, clip, options))
        normalized = (min(x, dest[2]), min(y, dest[3]), max(x, dest[2]), max(y, dest[3]))
        updated = intersection(normalized, clip)
        if updated is None:
            return None
        sampling, sharpness = _stretch_filter(args, 8, 10)
        if sampling < 2:
            a, d = width / sw, height / sh
            matrix = (a, 0, 0, d, x + (a - 1) / 2, y + (d - 1) / 2)
            changed = affine_blend(dst, src, (sx, sy, sw, sh), matrix, clip, to_int(_arg(args, 8)), options)
            return result(updated if changed is not None else None)
        if options["operation"] == 12 and options["face"] == 0:
            # The resampler uses its copy path when the requested blend has no function.
            options = {}
        dst.copy(src, (sx, sy, sw, sh), (x, y, width, height), clip=dimensions(clip),
                 sampling=sampling, sharpness=sharpness, **options)
        return result(updated)

    def operate_affine(args):
        dst, src = _bitmap_pixels(args[0]), _bitmap_pixels(args[1])
        source = dimensions(rectangle(src, args[8]))
        clip = rectangle(dst, args[9])
        if source[2] <= 0 or source[3] <= 0:
            return None
        matrix = _affine_matrix(args[2:8], source[2], source[3], args[10] is None or to_bool(args[10]))
        options = blend_options(*(_arg(args, i) for i in (11, 12, 13, 15)))
        return result(affine_blend(dst, src, source, matrix, clip, to_int(_arg(args, 14)), options))

    def paint_options(pixels, args):
        opacity = _arg(args, 0)
        opacity = 255 if opacity is None else to_int(opacity)
        aa = _arg(args, 1)
        aa = aa is None or to_bool(aa)
        face, shadow, shadow_color, radius, shadow_x, shadow_y = (to_int(_arg(args, i)) for i in range(2, 8))
        hold_alpha = to_bool(_arg(args, 8))
        clip = dimensions(rectangle(pixels, _arg(args, 9)))
        face = face if face in (0, 1, 4) else 0
        if face == 4 and opacity < 0:
            raise TjsRuntimeError("Negative text opacity is unsupported on an additive alpha face")
        opacity = max(-255 if face == 0 else 0, min(255, opacity))
        return opacity, aa, face, shadow, shadow_color, radius, shadow_x, shadow_y, hold_alpha, clip

    def text_glyphs(font, key, x, y, text, aa):
        face, height, angle, *styles, face_is_file_name = key

        def regular(x, y, text):
            options = _font_file_options(face_is_file_name)
            size = abs(height) or 24
            glyphs = backend.native_text_glyphs(face, size, text, (*styles, angle), aa, **options)
            if glyphs is not None:
                for left, top, width, height_px, alpha, levels in glyphs:
                    yield x + left, y + top, width, height_px, alpha, levels
                return
            mask = backend.font_mask(face, size, text, (*styles, angle), aa, **options)
            if mask is not None:
                left, top, width, height_px, alpha = mask
                if width and height_px:
                    yield x + left, y + top, width, height_px, alpha, 256

        mapped = backend.prerendered_fonts.get(key)
        if mapped is None:
            yield from regular(x, y, text)
            return

        ascent_x, ascent_y = _font_key_origin(backend, key)
        radians = math.radians(angle / 10)
        measure = font_class.methods["getTextWidth"]
        for ch in text:
            glyph = mapped.find(ch)
            if glyph is None:
                yield from regular(round(x), round(y), ch)
                advance = measure.call(interp, font, [ch])
                x += advance * math.cos(radians)
                y -= advance * math.sin(radians)
                continue
            if glyph.width and glyph.height:
                yield (round(x) + glyph.origin_x + ascent_x, round(y) - glyph.origin_y + ascent_y,
                       glyph.width, glyph.height, mapped.coverage(glyph), 65)
            x += glyph.advance_x
            y += -abs(glyph.advance_y) if angle < 1800 else abs(glyph.advance_y)

    def draw_text(args):
        bitmap, font, x, y, text, color = args[:6]
        pixels = _bitmap_pixels(bitmap)
        if (not isinstance(font, TjsObject) or font.invalid
                or not interp.binop("T_INSTANCEOF", font, font_class)):
            raise TjsRuntimeError("ImageFunction.drawText expects a Font")
        options = paint_options(pixels, args[6:])
        key = _font_key(font)
        bitmap.set("_bitmap_font", key)
        text = to_str(text).partition("\0")[0]
        if not options[0] or not text:
            return None
        glyphs = list(text_glyphs(font, key, to_int(x), to_int(y), text, options[1]))
        return result(_paint_bitmap_glyphs(pixels, glyphs, _actual_rgb(to_int(color), backend), options,
                                           cache=backend.runtime_pixel_cache))

    def draw_glyph(args):
        bitmap, x, y, glyph, color = args[:5]
        pixels = _bitmap_pixels(bitmap)
        if interp.typeof(glyph) not in ("object", "function"):
            raise TjsRuntimeError("ImageFunction.drawGlyph expects a glyph object")
        options = paint_options(pixels, args[5:])
        if not options[0]:
            return None
        count = to_int(interp.get_member(glyph, "count"))
        missing = object()
        fields = [interp.get_member(glyph, str(index), missing=missing) for index in range(min(count, 9))]
        if count < 8 or missing in fields:
            raise TjsRuntimeError("Invalid ImageFunction.drawGlyph glyph data")
        width, height, origin_x, origin_y, *_ = map(to_int, fields[:7])
        if count >= 9:
            # KRKRZ reads the optional color count over the Octet before converting it.
            raise TjsRuntimeError("Cannot convert ImageFunction.drawGlyph color count to Octet")
        alpha = fields[7]
        if width < 0 or height < 0 or not isinstance(alpha, bytes) or len(alpha) < width * height:
            raise TjsRuntimeError("Invalid ImageFunction.drawGlyph bitmap")
        if not width or not height:
            return None
        ascent_x, ascent_y = _font_key_origin(backend, bitmap.get("_bitmap_font") or _DEFAULT_FONT)
        glyphs = ((to_int(x) + origin_x + ascent_x, to_int(y) - origin_y + ascent_y,
                   width, height, alpha[:width * height], 256),)
        return result(_paint_bitmap_glyphs(pixels, glyphs, _actual_rgb(to_int(color), backend), options,
                                           cache=backend.runtime_pixel_cache))

    def register(name, count, callback):
        def invoke(this, args):
            if len(args) < count:
                raise TjsRuntimeError("ImageFunction.%s requires %d arguments" % (name, count))
            return callback(args)
        cls.static_methods[name] = _fn(name, invoke)

    register("fillRect", 2, draw)
    register("colorRect", 2, lambda args: draw(args, blend=True))
    register("flipLR", 1, lambda args: flip(args, True))
    register("flipUD", 1, lambda args: flip(args, False))
    register("doGrayScale", 1, gray_scale)
    register("adjustGamma", 1, gamma)
    register("doBoxBlur", 1, box_blur)
    register("operateRect", 6, operate_rect)
    register("operateStretch", 2, operate_stretch)
    register("operateAffine", 11, operate_affine)
    register("drawText", 6, draw_text)
    register("drawGlyph", 5, draw_glyph)
    return cls


# ============================================================================
# Layer
# ============================================================================


def make_layer_class(interp, backend):
    cls = NativeClass("Layer")

    def is_message_layer(layer_class):
        return (layer_class.name == "MessageLayer"
                or any(is_message_layer(base) for base in layer_class.bases))

    def ctor(this, args):
        win = _arg(args, 0)
        par = _arg(args, 1)
        primary = par is None or par is NULL
        tree = bitmap_layer_tree(win)
        if tree is not None:
            if len(args) < 2 or win.invalid:
                raise TjsRuntimeError("Expected a valid owner and a parent Layer or null")
            if not primary and (not interp.binop("T_INSTANCEOF", par, cls) or par.invalid
                                or par.get("window") is not win):
                raise TjsRuntimeError("Expected a parent Layer in this tree")
        register_primary = primary and interp.binop("T_INSTANCEOF", win, interp.get_global("Window"))
        if register_primary:
            previous = win.get("_primary_layer")
            if previous is not None and not previous.invalid:
                raise TjsRuntimeError("Window already has a primary layer")

        this.set("window", win)
        this.set("parent", par)
        this.set("children", TjsArray())
        # KiriKiri attaches the primary layer visibly and leaves child layers hidden.
        this.set("visible", primary if win is not None and win is not NULL
                 else not is_message_layer(this.cls))
        this.set("left", 0)
        this.set("top", 0)
        this.set("width", 0)
        this.set("height", 0)
        this.set("imageWidth", 0)
        this.set("imageHeight", 0)
        this.set("opacity", 255)
        # The native drawing mode must not overwrite a script subclass's face method.
        this.set("_draw_face", _DRAW_FACE_AUTO)
        this.set("holdAlpha", False)
        this.set("imageModified", True)
        this.set("_primary", primary)
        this.set("type", 1 if primary else 2)
        this.set("neutralColor", 0xffffffff if primary else 0xffffff)
        this.set("hitType", 0)
        this.set("hitThreshold", 0 if primary else 16)
        this.set("name", "")
        this.set("modal", False)
        this.set("enabled", True)
        this.set("focusable", False)
        this.set("joinFocusChain", True)
        this.set("hint", "")
        this.set("showParentHint", 1)
        this.set("ignoreHintSensing", 0)
        this.set("attentionLeft", 0)
        this.set("attentionTop", 0)
        this.set("useAttention", 0)
        this.set("imeMode", KRKRZ_CONSTANTS["imDisable"])
        this.set("_name", "")
        this._rpkrkr_image_storage = ""
        this._native_invalidate = _invalidate_layer
        if tree is not None:
            for dimension in ("width", "height", "imageWidth", "imageHeight"):
                this.set(dimension, 32)

        # Attach the font object exposed to TJS layer code.
        font_cls = interp.get_global("Font")
        if font_cls is not None:
            font = interp.construct(font_cls, [])
            font.set("_layer_font", True)
            this.set("font", font)

        if isinstance(par, TjsObject) and par is not NULL:
            add_child(par, this)
        if register_primary:
            win.set("_primary_layer", this)
        if tree is not None and primary:
            tree.roots.append(this)
        return None

    cls.methods["Layer"] = _fn("Layer", ctor)
    cls.properties["face"] = (
        _fn("getFace", lambda t, a: t.get("_draw_face")),
        _fn("setFace", lambda t, a: t.set("_draw_face", to_int(a[0]))),
    )

    def _set_cursor(layer, args):
        value = args[0]
        cursor = backend.load_layer_cursor(value) if isinstance(value, str) else _input_integer(value)
        layer.set("_cursor", cursor)
        window = layer.get("window")
        tree = bitmap_layer_tree(window)
        if tree is not None and (tree.capture or tree.hover) is layer and not tree.updating_hover:
            tree.notify("onSetMouseCursor", active_layer_cursor(layer))
        elif isinstance(window, TjsObject):
            root = backend.input_roots.get(window)
            if root is not None and root._pointer_hover is layer:
                backend.apply_layer_cursor(window, layer)

    cls.properties["cursor"] = (_fn("getCursor", lambda t, a: t.get("_cursor") or 0),
                                _fn("setCursor", _set_cursor))
    cls.properties["cached"] = (_fn("getCached", lambda t, a: t.get("_cached") or 0),
                                _fn("setCached", lambda t, a: t.set("_cached", _native_bool(a[0]))))

    def _invalidate_layer(layer):
        window = layer.get("window")
        _remove_tree_mode(layer)
        tree = bitmap_layer_tree(window)
        if tree is not None:
            tree.unregister(layer)
        elif isinstance(window, TjsObject) and window is not NULL:
            focused = window.get("focusedLayer")
            if _layer_in_subtree(focused, layer):
                nodes = backend._focus_nodes(window)
                if layer in nodes:
                    index = nodes.index(layer)
                    nodes = nodes[index + 1:] + nodes[:index]
                candidate = next((node for node in nodes if not _layer_in_subtree(node, layer)
                                  and backend.node_focusable(node) and to_bool(node.get("joinFocusChain"))), NULL)
                backend.focus_layer(candidate, window=window)
                if _layer_in_subtree(window.get("focusedLayer"), layer):
                    window.set("focusedLayer", NULL)
        if isinstance(window, TjsObject) and window.get("_primary_layer") is layer:
            window.delete("_primary_layer")
        parent = layer.get("parent")
        add_child(NULL, layer)
        children = layer.get("children").items
        for child in children:
            child.set("parent", NULL)
        children.clear()
        for key in ("_pixels", "_deferred_pixels", "_province_only", "_plugin_pixels_pending"):
            layer.delete(key)
        if tree is not None:
            interp.invalidate(layer.get("font"))
        layer.delete("font")
        backend.release_layer(layer)
        if tree is not None and parent not in (None, NULL):
            _update_bitmap_tree(parent)

    def _set_hint(layer, args):
        if isinstance(args[0], bytes):
            raise TjsRuntimeError("Cannot convert an Octet to a String")
        text = to_str(args[0])
        layer.set("hint", text)
        layer.set("showParentHint", 0)
        layer.set("ignoreHintSensing", 0)
        window = layer.get("window")
        tree = bitmap_layer_tree(window)
        if tree is not None:
            if not tree.updating_hover and (tree.capture or tree.hit(*tree.position)) is layer:
                tree.update_hint(layer)
            return
        root = backend.input_roots.get(window)
        if root is not None and root._pointer_hover is layer:
            backend.set_window_hint(window, layer, text)

    def _notify_attention(layer, *, ime=False):
        window = layer.get("window")
        if window is not None and window.get("focusedLayer") is layer:
            tree = bitmap_layer_tree(window)
            if tree is None:
                backend.redraw_window(window)
            elif ime:
                tree.ime_changed()
            else:
                tree.attention_changed()

    def _set_attention_pos(layer, args):
        if len(args) < 2:
            raise TjsRuntimeError("Layer.setAttentionPos requires x and y")
        left, top = map(_input_integer, args[:2])
        layer.set("attentionLeft", left)
        layer.set("attentionTop", top)
        _notify_attention(layer)

    def _set_input_property(layer, args, name, convert, notify):
        layer.set(name, convert(args[0]))
        if notify:
            _notify_attention(layer, ime=name == "imeMode")

    def _input_bool(value):
        return int(isinstance(value, bytes) or to_bool(value))

    cls.methods["setAttentionPos"] = _fn("setAttentionPos", _set_attention_pos)
    cls.properties["hint"] = (_fn("getHint", lambda t, a: t.get("hint")), _fn("setHint", _set_hint))
    for name, convert, notify in (
        ("showParentHint", _input_bool, False), ("ignoreHintSensing", _input_bool, False),
        ("attentionLeft", _input_integer, True), ("attentionTop", _input_integer, True),
        ("useAttention", _input_bool, True), ("imeMode", _input_integer, True),
    ):
        cls.properties[name] = (
            _fn("(getter)", lambda t, a, n=name: t.get(n)),
            _fn("(setter)", lambda t, a, n=name, c=convert, update=notify: _set_input_property(t, a, n, c, update)),
        )

    def _layer_action(this, args, name, fields):
        owner = this.get("window")
        if isinstance(owner, TjsObject) and owner is not NULL:
            if name == "onFocus" and len(args) == 1:
                # KRKRZ reads outside the one-argument list. Keep the direct-call
                # fallback and let _input_action reject short Array spreads.
                if not (isinstance(args, CallArguments) and args.array_spread):
                    args = [args[0], args[0]]
            return _input_action(interp, owner, this, name, fields, args)

    layer_actions = {
        "onClick": ("x", "y"), "onDoubleClick": ("x", "y"),
        "onMouseDown": ("x", "y", "button", "shift"), "onMouseUp": ("x", "y", "button", "shift"),
        "onMouseMove": ("x", "y", "shift"), "onMouseEnter": (), "onMouseLeave": (),
        "onMouseWheel": ("shift", "delta", "x", "y"), "onBlur": ("focused",),
        "onFocus": ("blurred", "direction"), "onNodeEnabled": (), "onNodeDisabled": (),
        "onPaint": (), "onTransitionCompleted": ("dest", "src"), **TOUCH_EVENTS,
    }
    for name, fields in layer_actions.items():
        cls.methods[name] = _fn(name, lambda t, a, n=name, f=fields: _layer_action(t, a, n, f))

    def _layer_key_action(this, args, name, fields):
        result = _layer_action(this, args, name, fields)
        if len(args) < len(fields) or not to_bool(args[len(fields) - 1]):
            return result
        window = this.get("window")
        if _window_primary_layer(window) is None:
            return result

        if name == "onKeyPress":
            key = to_str(args[0])[:1]
            propagate = key in ("\r", "\x1b")
            parent_args = [key, 1]
        else:
            key, shift = map(to_int, args[:2])
            modifiers = shift & 7  # ssShift | ssAlt | ssCtrl
            if name == "onKeyDown":
                if key in (9, 39, 40) and not modifiers:
                    backend.move_focus(window, True)
                elif key in (37, 38) or key == 9 and modifiers == 1:
                    backend.move_focus(window, False)
            propagate = key in (13, 27) and not modifiers
            parent_args = [key, shift, 1]

        parent = this.get("parent")
        if propagate and parent not in (None, NULL) and backend.node_enabled(parent):
            system = interp.get_global("System")
            if system is None or not to_bool(system.get("eventDisabled")):
                handler = interp.get_member(parent, name)
                if hasattr(handler, "call"):
                    try:
                        handler.call(interp, parent, parent_args)
                    except Exception as exc:
                        backend.log("Input %s failed: %r" % (name, exc))
        return result

    for name, fields in (("onKeyDown", ("key", "shift", "process")),
                         ("onKeyUp", ("key", "shift", "process")), ("onKeyPress", ("key", "process"))):
        cls.methods[name] = _fn(name, lambda t, a, n=name, f=fields: _layer_key_action(t, a, n, f))

    def _release_touch_capture(this, args):
        window = this.get("window")
        tree = bitmap_layer_tree(window)
        if tree is not None:
            tree.release_touch((_touch_number(args[0], to_int) & 0xffffffff) if args else None)
            return
        state = window.get("_touch_state") if isinstance(window, TjsObject) else None
        if state is not None:
            if args:
                state.captures.pop(_touch_number(args[0], to_int) & 0xffffffff, None)
            else:
                state.captures.clear()

    cls.methods["releaseTouchCapture"] = _fn("releaseTouchCapture", _release_touch_capture)

    # Indexed by tTVPLayerType, in the order in LayerIntf.cpp::SetType.
    white, gray = 0xffffff, 0x808080
    neutral_colors = (
        white, white, white, 0, white, white, white, white, 0, white, 0, 0, 0,
        0, 0, white, white, 0, gray, gray, gray, 0, 0, white, 0, white, 0, 0, 0,
    )
    imageless_types = (0, 6, 7)  # ltBinder, ltEffect, ltFilter

    def _require_main_image(layer):
        if layer.get("_without_image"):
            raise TjsRuntimeError("Layer has no drawable image")

    def _set_has_image(layer, enabled):
        if not enabled:
            # Keep the last clip rectangle after release, as KRKRZ does.
            layer.set("_pixel_clip", _get_clip(layer))
            layer.set("_without_image", True)
            _clear_image(layer, ())
        else:
            if layer.get("_without_image"):
                width = to_int(layer.get("width")) or 32
                height = to_int(layer.get("height")) or 32
                pixels = LayerPixels(width, height)
                pixels.fill((0, 0, width, height), layer.get("neutralColor"))
                province_only = layer.get("_province_only")
                if province_only is not None and province_only.province is not None:
                    if (width, height) == (province_only.width, province_only.height):
                        province_only.replace_data(pixels.data)
                        pixels = province_only
                    else:
                        province = bytearray(width * height)
                        columns = min(width, province_only.width)
                        for row in range(min(height, province_only.height)):
                            src = row * province_only.width
                            dst = row * width
                            province[dst:dst + columns] = province_only.province[src:src + columns]
                        pixels.replace_province(province)
                if province_only is not None:
                    layer.delete("_province_only")
                layer.set("imageWidth", width)
                layer.set("imageHeight", height)
                layer.set("imageLeft", 0)
                layer.set("imageTop", 0)
                layer.delete("_without_image")
                _publish_pixels(layer, pixels)
            layer.set("_pixel_clip", None)
        layer.set("imageModified", True)
        backend.redraw_layers()

    def _set_has_image_property(layer, args):
        enabled = to_bool(args[0])
        if enabled and layer.get("_can_have_image") is False:
            raise TjsRuntimeError("This layer type cannot have an image")
        _set_has_image(layer, enabled)

    cls.properties["hasImage"] = (
        _fn("getHasImage", lambda t, a: int(not t.get("_without_image"))),
        _fn("setHasImage", _set_has_image_property),
    )

    def _set_layer_type(this, args):
        value = to_int(args[0])
        if value != this.get("type"):
            this.set("type", value)
            if has_special_blend(value):
                backend.special_blend_layers.add(this)
            else:
                backend.special_blend_layers.discard(this)
            if 0 <= value < len(neutral_colors):
                this.set("neutralColor", neutral_colors[value])
                can_have_image = value not in imageless_types
                this.set("_can_have_image", can_have_image)
                _set_has_image(this, can_have_image)
                _update_bitmap_tree(this)

    cls.properties["type"] = (_fn("getType", lambda t, a: t.get("type")), _fn("setType", _set_layer_type))
    cls.properties["neutralColor"] = (
        _fn("getNeutralColor", lambda t, a: t.get("neutralColor")),
        _fn("setNeutralColor", lambda t, a: t.set("neutralColor", to_int(a[0]) & 0xffffffff)),
    )

    for name, convert in (("holdAlpha", to_int), ("imageModified", to_bool)):
        cls.properties[name] = (
            _fn("(getter)", lambda layer, args, key=name: int(to_bool(layer.get(key)))),
            _fn("(setter)", lambda layer, args, key=name, cast=convert: layer.set(key, bool(cast(args[0])))),
        )

    def _set_image_dimension(this, args, axis):
        _require_main_image(this)
        size = list(_image_dimensions(this))
        size[axis] = to_int(args[0])
        _set_image_size(this, size)

    def _get_image_dimension(layer, axis):
        _require_main_image(layer)
        key = ("imageWidth", "imageHeight")[axis]
        return 32 if layer.cls is cls and not layer.props.get(key) else to_int(layer.props.get(key))

    for axis, dimension in enumerate(("imageWidth", "imageHeight")):
        cls.properties[dimension] = (
            _fn("(getter)", lambda this, args, index=axis: _get_image_dimension(this, index)),
            _fn("(setter)", lambda this, args, index=axis: _set_image_dimension(this, args, index)),
        )

    def _image_offset(layer, field, args):
        _require_main_image(layer)
        if args:
            value = to_int(args[0])
            if value != layer.get(field):
                layer.set(field, value)
                _refresh_layer_bounds(layer)
        else:
            return to_int(layer.get(field))

    for field in ("imageLeft", "imageTop"):
        cls.properties[field] = (
            _fn("(getter)", lambda layer, args, key=field: _image_offset(layer, key, ())),
            _fn("(setter)", lambda layer, args, key=field: _image_offset(layer, key, args)),
        )

    def _set_call_on_paint(this, args):
        requested = to_bool(args[0])
        this.set("_call_on_paint", requested)
        if bitmap_layer_tree(this.get("window")) is not None:
            return
        if not requested or this.get("_paint_queued"):
            return

        def paint():
            this.set("_paint_queued", False)
            if this.invalid or not this.get("_call_on_paint"):
                return
            this.set("_call_on_paint", False)
            this.get("onPaint").call(interp, this, [])
            backend.redraw_layers()

        this.set("_paint_queued", True)
        backend.schedule(0, paint)

    def _update(this, args):
        if 0 < len(args) < 4:
            raise TjsRuntimeError("Layer.update requires no arguments or a rectangle")
        pending = this.get("_plugin_pixels_pending")
        if pending is not None:
            this.delete("_plugin_pixels_pending")
            if pending is this.get("_pixels"):
                _publish_pixels(this, pending)
        if bitmap_layer_tree(this.get("window")) is not None:
            rect = tuple(map(_input_integer, args[:4])) if args else None
            _update_bitmap_tree(this, rect)
            return
        _set_call_on_paint(this, [True])

    cls.methods["update"] = _fn("update", _update)
    cls.properties["callOnPaint"] = (
        _fn("getCallOnPaint", lambda this, args: bool(this.get("_call_on_paint"))),
        _fn("setCallOnPaint", _set_call_on_paint),
    )

    def _node_visible(layer, args):
        seen = set()
        while layer is not None and layer is not NULL:
            if id(layer) in seen or not to_bool(layer.get("visible")):
                return False
            seen.add(id(layer))
            layer = layer.get("parent")
        return True

    def _is_primary(layer, args):
        root = _window_primary_layer(layer.get("window"))
        if root is not None:
            return root is layer
        return layer.get("_primary") and layer.get("parent") in (None, NULL)

    cls.properties["isPrimary"] = (_fn("getIsPrimary", _is_primary), None)
    cls.properties["nodeVisible"] = (_fn("getNodeVisible", _node_visible), None)

    # ------------------------------------------------------------------
    # Persist the layer's image, glyphs, and fill alongside its script state.
    # Restore those entries so the renderer can display the saved layer.
    # ------------------------------------------------------------------
    def _store(this, args):
        dic = TjsObject()
        for k in ("left", "top", "width", "height", "imageWidth", "imageHeight",
                  "opacity", "visible", "absolute", "type", "_name"):
            try:
                dic.set(k, this.get(k))
            except Exception:
                pass
        if this.get("_without_image"):
            dic.set("hasImage", 0)
            return dic
        try:
            entry = backend.loaded.get(id(this))
            if entry is not None:
                _st = entry.get("storage") or ""
                if _st:
                    # A layer with no backing resource must stay empty after a fill.
                    try:
                        _nm = str(this.get("_name") or "")
                        _tail = _nm[1:] if _nm[:1] in ("表", "裏") else _nm
                        _best = getattr(backend, "_img_tail", {}).get(_tail)
                        if _best is not None and _best[1]:
                            _st = _best[1]
                    except Exception:
                        pass
                dic.set("storage", _st)
                texts = entry.get("texts") or {}
                arr = TjsArray()
                for x, y, txt, color, *_ in texts.values():
                    arr.items.append(TjsArray([x, y, txt, color]))
                dic.set("texts", arr)
                rect = entry.get("rect")
                if rect:
                    dic.set("rect", TjsArray(list(rect)))
        except Exception:
            pass
        return dic

    def _restore(this, args):
        dic = _arg(args, 0)
        if dic is None:
            return None
        for k in ("left", "top", "width", "height", "imageWidth", "imageHeight",
                  "opacity", "visible", "absolute", "type"):
            try:
                v = dic.get(k)
                if v is not None:
                    this.set(k, v)
            except Exception:
                pass
        if dic.get("hasImage") == 0:
            _set_has_image(this, False)
            return
        if this.get("_without_image") and this.get("type") not in imageless_types:
            this.delete("_without_image")
            this.delete("_province_only")
        # Treat an omitted visibility value as visible when restoring a layer.
        try:
            if this.get("visible") is None:
                this.set("visible", True)
        except Exception:
            pass
        try:
            entry = backend.loaded.get(id(this))
            if entry is None:
                entry = {"layer": this, "storage": "", "rect": None, "texts": {}}
                backend.loaded[id(this)] = entry
            st = dic.get("storage")
            if st:
                backend.load_image(this, to_str(st))
            texts = dic.get("texts")
            if texts is not None:
                entry["texts"] = {}
                for item in list(getattr(texts, "items", []) or []):
                    try:
                        vals = list(getattr(item, "items", []))
                        if len(vals) >= 4:
                            backend.draw_text(this, int(vals[0]), int(vals[1]),
                                              str(vals[2]), int(vals[3]))
                    except Exception:
                        continue
            rect = dic.get("rect")
            if rect is not None:
                try:
                    entry["rect"] = tuple(list(getattr(rect, "items", [])))
                except Exception:
                    pass
        except Exception:
            pass
        try:
            from renpy import exports as renpy
            root = backend.root
            if root is not None:
                renpy.redraw(root, 0)
        except Exception:
            pass
        return None

    cls.methods["store"] = _fn("store", _store)
    cls.methods["restore"] = _fn("restore", _restore)

    def add_child(parent, child):
        old_parent = child.get("parent")
        if isinstance(old_parent, TjsObject) and old_parent is not NULL:
            siblings = old_parent.get("children")
            if isinstance(siblings, TjsArray) and child in siblings.items:
                siblings.items.remove(child)
        if isinstance(parent, TjsObject) and parent is not NULL:
            children = parent.get("children")
            if isinstance(children, TjsArray) and child not in children.items:
                if parent.get("_absolute_order_mode"):
                    index = children.items[-1].get("_absolute_order_index") + 1 if children.items else 0
                    child.set("_absolute_order_index", index)
                children.items.append(child)
        child.set("parent", parent)

    def _set_parent(this, args):
        parent = args[0]
        if parent is not NULL:
            if not interp.binop("T_INSTANCEOF", parent, cls) or parent.invalid:
                raise TjsRuntimeError("Layer.parent requires a valid layer or null")
            if parent.get("window") is not this.get("window"):
                raise TjsRuntimeError("Cannot move a layer to another window")
            ancestor = parent
            seen = {id(this)}
            while isinstance(ancestor, TjsObject) and ancestor is not NULL:
                if id(ancestor) in seen:
                    raise TjsRuntimeError("Cannot create a cycle in the layer tree")
                seen.add(id(ancestor))
                ancestor = ancestor.get("parent")
        old_parent = this.get("parent")
        if old_parent is parent and isinstance(parent, TjsObject) and parent is not NULL:
            siblings = parent.get("children").items
            if siblings and siblings[-1] is this and not parent.get("_absolute_order_mode"):
                return
        add_child(parent, this)
        if old_parent is not parent:
            if parent is NULL:
                _remove_tree_mode(this)
            backend.layer_parent_changed(this)
            if old_parent not in (None, NULL):
                _update_bitmap_tree(old_parent)
        if parent is not NULL:
            backend.layer_order_changed(this)
            _update_bitmap_tree(this)

    def _add(this, args):
        child = _arg(args, 0)
        if child is not None:
            add_child(this, child)
        return None

    def _remove(this, args):
        child = _arg(args, 0)
        children = this.get("children")
        if isinstance(children, TjsArray) and child in children.items:
            _set_parent(child, [NULL])
        return None

    def _focus(this, args):
        return int(backend.focus_layer(this, to_bool(_arg(args, 0, True))))

    def _set_focusable(this, args):
        this.set("focusable", to_bool(args[0]))
        if _focused(this, []):
            backend.check_focus_after_layer_change(this)

    def _focused(this, args):
        window = this.get("window")
        return int(window is not None and window is not NULL and window.get("focusedLayer") is this)

    def _focus_event(this, args, event, fields):
        if not args:
            raise TjsRuntimeError("Layer.%s requires a target layer" % event)
        values = TjsObject()
        values.props.update({"type": event, "target": this, **dict(zip(fields, args))})
        window = this.get("window")
        action = interp.get_member(window, "action") if window is not NULL else None
        if hasattr(action, "call"):
            action.call(interp, window, [values])
        candidate = values.get("layer")
        if candidate is None:
            candidate = NULL
        if candidate is not NULL and not interp.binop("T_INSTANCEOF", candidate, cls):
            raise TjsRuntimeError("Expected a Layer or null")
        this.set("_focus_candidate", candidate)

    cls.properties["focusable"] = (_fn("getFocusable", lambda t, a: t.get("focusable")),
                                  _fn("setFocusable", _set_focusable))
    cls.properties["joinFocusChain"] = (
        _fn("getJoinFocusChain", lambda t, a: t.get("joinFocusChain")),
        _fn("setJoinFocusChain", lambda t, a: t.set("joinFocusChain", to_bool(a[0]))),
    )
    cls.properties["focused"] = (_fn("getFocused", _focused), None)
    cls.properties["nodeEnabled"] = (_fn("getNodeEnabled", lambda t, a: backend.node_enabled(t)), None)
    cls.properties["nodeFocusable"] = (_fn("getNodeFocusable", lambda t, a: backend.node_focusable(t)), None)
    for forward, suffix in ((True, "Next"), (False, "Prev")):
        member = suffix.lower() + "Focusable"
        cls.properties[member] = (_fn("get" + suffix + "Focusable",
                                     lambda t, a, direction=forward: backend.focus_neighbor(t, direction)), None)
        method = "focus" + suffix
        cls.methods[method] = _fn(method, lambda t, a, direction=forward: backend.move_focus(t.get("window"), direction))
        event = "onSearch" + suffix + "Focusable"
        cls.methods[event] = _fn(event, lambda t, a, name=event: _focus_event(t, a, name, ("layer",)))
    cls.methods["onBeforeFocus"] = _fn("onBeforeFocus", lambda t, a: _focus_event(
        t, a, "onBeforeFocus", ("layer", "blurred", "direction")))
    cls.methods["releaseCapture"] = _fn("releaseCapture", lambda t, a: backend.release_mouse_capture(t.get("window")))

    def _set_mode(this, args):
        this.set("modal", True)
        window = this.get("window")
        if window not in (None, NULL):
            modes = window.get("_modal_layers") or ()
            if this not in modes:
                window.set("_modal_layers", (*modes, this))
        return None

    def _remove_mode(this, args):
        this.set("modal", False)
        window = this.get("window")
        if window not in (None, NULL):
            modes = window.get("_modal_layers") or ()
            if this in modes:
                window.set("_modal_layers", tuple(layer for layer in modes if layer is not this))
        return None

    def _remove_tree_mode(root):
        window = root.get("window")
        if window in (None, NULL):
            return
        for layer in window.get("_modal_layers") or ():
            if _layer_in_subtree(layer, root):
                _remove_mode(layer, ())

    def _get_parent(this, args):
        return this.get("parent") or NULL

    cls.properties["parent"] = (_fn("(getter)", _get_parent), _fn("(setter)", _set_parent))

    def _get_window(this, args):
        return this.get("window")

    def _get_absolute(this, args):
        # Accumulate the parent layer offsets.
        x = to_int(this.get("left"))
        y = to_int(this.get("top"))
        p = this.get("parent")
        while isinstance(p, TjsObject):
            x += to_int(p.get("left"))
            y += to_int(p.get("top"))
            p = p.get("parent")
        return TjsArray([x, y])

    def _get_absolute_left(this, args):
        return _get_absolute(this, args).items[0]

    def _get_absolute_top(this, args):
        return _get_absolute(this, args).items[1]

    def _cursor_viewport(window):
        root = backend.input_roots.get(window)
        size = getattr(root, "_viewport_size", None) or getattr(backend, "viewport_size", (640, 480))
        return backend.window_viewport(window, *size)

    def _get_cursor_pos(this):
        window = this.get("window")
        if window is None or window is NULL:
            return 0, 0
        left, top = primary_layer_offset(this)
        tree = bitmap_layer_tree(window)
        if tree is not None and tree.primary is not None:
            x, y = tree.cursor()
            return x - left, y - top
        pointer = backend.pointer_event
        if pointer is not None and pointer[0] is window:
            return pointer[1] - left, pointer[2] - top
        get_pos = getattr(getattr(backend, "storage", None), "get_mouse_position", None)
        if get_pos is None:
            return -left, -top
        x, y = get_pos()
        sx, sy, x0, y0 = _cursor_viewport(window)
        return int((x - round(x0)) / sx) - left, int((y - round(y0)) / sy) - top

    def _set_cursor_pos(this, args):
        if len(args) < 2:
            raise TjsRuntimeError("Layer.setCursorPos requires x and y")
        window = this.get("window")
        tree = bitmap_layer_tree(window)
        if tree is not None:
            if tree.primary is not None:
                left, top = primary_layer_offset(this)
                tree.move_cursor(left + _input_integer(args[0]), top + _input_integer(args[1]))
            return
        move = getattr(getattr(backend, "storage", None), "set_mouse_position", None)
        if move is not None and window is not None and window is not NULL:
            left, top = primary_layer_offset(this)
            sx, sy, x0, y0 = _cursor_viewport(window)
            move(round(x0) + int((left + to_int(args[0])) * sx),
                 round(y0) + int((top + to_int(args[1])) * sy))

    cls.methods["setCursorPos"] = _fn("setCursorPos", _set_cursor_pos)
    # KiriKiri latches X and only moves the pointer when Y is written.
    cls.properties["cursorX"] = (
        _fn("getCursorX", lambda layer, args: _get_cursor_pos(layer)[0]),
        _fn("setCursorX", lambda layer, args: layer.set("_cursor_x_work", to_int(args[0]))),
    )
    cls.properties["cursorY"] = (
        _fn("getCursorY", lambda layer, args: _get_cursor_pos(layer)[1]),
        _fn("setCursorY", lambda layer, args: _set_cursor_pos(layer, [layer.get("_cursor_x_work"), args[0]])),
    )

    cls.methods["add"] = _fn("add", _add)
    cls.methods["remove"] = _fn("remove", _remove)

    def _image_dimensions(layer):
        pixels = layer.get("_pixels")
        if pixels is not None:
            return pixels.width, pixels.height
        default = 32 if layer.cls is cls else 1
        return (max(1, to_int(layer.get("imageWidth") or layer.get("width") or default)),
                max(1, to_int(layer.get("imageHeight") or layer.get("height") or default)))

    def _set_image_size(this, args):
        if len(args) < 2:
            raise TjsRuntimeError("Layer.setImageSize requires width and height")
        _require_main_image(this)
        # Use the virtual screen dimensions when the image size is unset.
        # KAG uses these dimensions to decide when a message page is full.
        _w = to_int(_arg(args, 0, 0))
        _h = to_int(_arg(args, 1, 0))
        if _w <= 0 or _h <= 0:
            try:
                import renpy as _r
                _w = _w if _w > 0 else int(_r.config.screen_width)
                _h = _h if _h > 0 else int(_r.config.screen_height)
            except Exception:
                _w = _w or 640
                _h = _h or 480
        if (_w, _h) != _image_dimensions(this):
            this.set("_pixel_clip", None)
            this.set("imageModified", True)
        this.set("imageWidth", _w)
        this.set("imageHeight", _h)
        _resize_pixels(this, _w, _h)
        return None

    def _resize_pixels(this, width, height):
        old = this.get("_pixels")
        pending = this.get("_deferred_pixels")
        if pending is not None and (pending.width, pending.height) != (width, height):
            if pending.province is not None:
                old = _load_pixels(this)
            else:
                this.delete("_deferred_pixels")
        if old is not None and (old.width, old.height) != (width, height):
            _publish_pixels(this, old.resized(width, height))

    def _set_pos(this, args):
        if len(args) < 2:
            raise TjsRuntimeError("Layer.setPos requires x and y")
        left, top = map(to_int, args[:2])
        if (left or top) and this.get("parent") in (None, NULL) and this.get("window") not in (None, NULL):
            raise TjsRuntimeError("Cannot move the primary layer")
        changed = (left, top) != (this.get("left"), this.get("top"))
        if changed and bitmap_layer_tree(this.get("window")) is not None:
            _update_bitmap_tree(this)
        this.set("left", left)
        this.set("top", top)
        if len(args) == 4 and args[2] is not None and args[3] is not None:
            _set_size(this, args[2:4])
        if changed:
            _refresh_layer_bounds(this)
        return None

    def _set_image_pos(this, args):
        _require_main_image(this)
        left, top = to_int(_arg(args, 0, 0)), to_int(_arg(args, 1, 0))
        if (left, top) != (this.get("imageLeft"), this.get("imageTop")):
            this.set("imageLeft", left)
            this.set("imageTop", top)
            _refresh_layer_bounds(this)

    def _set_size(this, args):
        if len(args) < 2:
            raise TjsRuntimeError("Layer.setSize requires width and height")
        width, height = map(to_int, args[:2])
        tree = bitmap_layer_tree(this.get("window"))
        changed = (width, height) != (this.get("width"), this.get("height"))
        if tree is not None:
            if min(width, height) < 1 or width * height > 16_777_216:
                raise TjsRuntimeError("Invalid bitmap layer size")
            if not changed:
                return
            _update_bitmap_tree(this)
        old_width, old_height = _image_dimensions(this)
        this.set("width", width)
        this.set("height", height)
        if (not this.get("_without_image") and (width > old_width or height > old_height)
                and (this.cls is cls or this.get("_pixels") is not None or this.get("_pixel_clip") is not None)):
            this.set("_pixel_clip", None)
            _set_image_size(this, [max(width, old_width), max(height, old_height)])
        if tree is not None:
            _update_bitmap_tree(this)
            tree.resize(this)
        elif changed:
            backend.redraw_window(this.get("window"))
        return None

    cls.methods["setImageSize"] = _fn("setImageSize", _set_image_size)
    cls.methods["setPos"] = _fn("setPos", _set_pos)
    cls.methods["setImagePos"] = _fn("setImagePos", _set_image_pos)
    cls.methods["setSize"] = _fn("setSize", _set_size)
    cls.methods["focus"] = _fn("focus", _focus)

    def _set_bounds_property(layer, args, name, pair, setter):
        if bitmap_layer_tree(layer.get("window")) is None:
            if args[0] != layer.get(name):
                layer.set(name, args[0])
                backend.redraw_window(layer.get("window"))
            return
        setter(layer, [args[0] if axis == name else layer.get(axis) for axis in pair])

    for pair, setter in ((("left", "top"), _set_pos), (("width", "height"), _set_size)):
        for name in pair:
            cls.properties[name] = (
                _fn("(getter)", lambda t, a, n=name: t.get(n)),
                _fn("(setter)", lambda t, a, n=name, p=pair, s=setter: _set_bounds_property(t, a, n, p, s)),
            )

    def _siblings(layer):
        parent = layer.get("parent")
        if isinstance(parent, TjsObject) and parent is not NULL:
            return getattr(parent.get("children"), "items", ())
        return ()

    def _order_index(layer, args):
        siblings = _siblings(layer)
        return siblings.index(layer) if layer in siblings else 0

    def _place(layer, siblings, target):
        if layer not in siblings:
            raise TjsRuntimeError("Cannot reorder a primary or unattached layer")
        previous = siblings.index(layer)
        if target != previous:
            siblings.insert(target, siblings.pop(previous))
            backend.layer_order_changed(layer)
            _update_bitmap_tree(layer)

    def _relative_order(layer, index):
        siblings = _siblings(layer)
        if layer not in siblings:
            raise TjsRuntimeError("Cannot reorder a primary or unattached layer")
        layer.get("parent").set("_absolute_order_mode", False)
        _place(layer, siblings, max(0, min(len(siblings) - 1, index)))

    def _move_relative(layer, args, in_front):
        other = _arg(args, 0)
        if not interp.binop("T_INSTANCEOF", other, cls) or other is NULL or other.invalid:
            raise TjsRuntimeError("Expected a layer")
        siblings = _siblings(layer)
        parent = layer.get("parent")
        if isinstance(parent, TjsObject) and parent is not NULL:
            parent.set("_absolute_order_mode", False)
        if len(siblings) < 2 or layer not in siblings or other not in siblings or layer is other:
            raise TjsRuntimeError("Layer must move relative to a different sibling")
        current, target = siblings.index(layer), siblings.index(other)
        _place(layer, siblings, target - int(current < target) + int(in_front))

    def _set_order_mode(layer, args):
        mode = to_bool(args[0])
        if mode and not layer.get("_absolute_order_mode"):
            for index, child in enumerate(layer.get("children").items):
                child.set("_absolute_order_index", index)
        layer.set("_absolute_order_mode", mode)

    def _get_absolute_order(layer, args):
        parent = layer.get("parent")
        if isinstance(parent, TjsObject) and parent.get("_absolute_order_mode"):
            return layer.get("_absolute_order_index")
        return _order_index(layer, args)

    def _dump_layer_tree(layer, args):
        type_names = (
            "ltBinder", "ltOpaque", "ltAlpha", "ltAdditive", "ltSubtractive", "ltMultiplicative",
            "ltEffect", "ltFilter", "ltDodge", "ltDarken", "ltLighten", "ltScreen", "ltAddAlpha",
            "PsNormal", "PsAdditive", "PsSubtractive", "PsMultiplicative", "PsScreen", "PsOverlay",
            "PsHardLight", "PsSoftLight", "PsColorDodge", "PsColorDodge5", "PsColorBurn", "PsLighten",
            "PsDarken", "PsDifference", "PsDifference5", "PsExclusion",
        )
        pending = [(layer, 0)]
        seen = set()
        while pending:
            current, depth = pending.pop()
            if current.invalid or current in seen:
                continue
            seen.add(current)
            name = _get_name(current, ()) or "<noname>"
            x, y, width, height = (to_int(current.get(key)) for key in ("left", "top", "width", "height"))
            visibility = "visible" if to_bool(current.get("visible")) else "invisible"
            order = _get_absolute_order(current, ())
            pixels = current.get("_pixels") or current.get("_deferred_pixels") or current.get("_province_only")
            province = " p" if pixels is not None and pixels.province is not None else ""
            type_value = to_int(current.get("type"))
            type_name = type_names[type_value] if 0 <= type_value < len(type_names) else "unknown"
            line = (f"{'  ' * depth}{name} (object 0x{id(current):X}) "
                    f"({x},{y})-({x + width},{y + height}) ({width}x{height}) "
                    f"{visibility} index={order}{province} {type_name}")
            if backend.storage is not None:
                backend.storage.log(line)
            pending.extend((child, depth + 1) for child in reversed(current.get("children").items))

    cls.methods["dump"] = _fn("dump", _dump_layer_tree)
    cls.methods["finalize"] = _fn("finalize", lambda t, a: None)

    def _set_absolute_order(layer, args):
        siblings = _siblings(layer)
        if layer not in siblings:
            raise TjsRuntimeError("Cannot reorder a primary or unattached layer")
        index = to_int(args[0])
        _set_order_mode(layer.get("parent"), [True])
        target = next((i for i, sib in enumerate(siblings) if sib.get("_absolute_order_index") >= index),
                      len(siblings))
        _place(layer, siblings, target - int(siblings.index(layer) < target))
        layer.set("_absolute_order_index", index)

    cls.methods["moveBefore"] = _fn("moveBefore", lambda t, a: _move_relative(t, a, True))
    cls.methods["moveBehind"] = _fn("moveBehind", lambda t, a: _move_relative(t, a, False))
    cls.methods["bringToFront"] = _fn("bringToFront", lambda t, a: _relative_order(t, len(_siblings(t)) - 1))
    cls.methods["bringToBack"] = _fn("bringToBack", lambda t, a: _relative_order(t, 0))
    cls.properties["order"] = (_fn("(getter)", _order_index),
                               _fn("(setter)", lambda t, a: _relative_order(t, to_int(a[0]))))
    cls.properties["absolute"] = (_fn("(getter)", _get_absolute_order), _fn("(setter)", _set_absolute_order))
    cls.properties["absoluteOrderMode"] = (_fn("(getter)", lambda t, a: int(bool(t.get("_absolute_order_mode")))),
                                            _fn("(setter)", _set_order_mode))

    def _set_visible(this, args):
        visible = to_bool(_arg(args, 0, True))
        tree = bitmap_layer_tree(this.get("window"))
        previous = this.get("visible")
        if tree is not None and not visible and previous and this in tree.roots:
            raise TjsRuntimeError("Cannot hide a primary layer")
        this.set("visible", visible)
        if visible != previous:
            if tree is None:
                backend.redraw_window(this.get("window"))
            else:
                _update_bitmap_tree(this, include_hidden_origin=not visible)
        backend.check_focus_after_layer_change(this)
        return None

    def _set_enabled(this, args):
        enabled = to_bool(args[0])
        if enabled == this.get("enabled"):
            return
        window = this.get("window")
        if not isinstance(window, TjsObject) or window is NULL or _window_primary_layer(window) is None:
            this.set("enabled", enabled)
            return

        previous = window.get("_enabled_snapshot")
        if previous is None:
            nodes = backend._focus_nodes(window)
            previous = {}
            for layer in nodes:
                previous[layer] = backend._snapshot_node_enabled(layer, previous)
            window.set("_enabled_snapshot", previous)
            owns_snapshot = True
        else:
            owns_snapshot = False
        same_tree = False
        try:
            this.set("enabled", enabled)
            # With no focused layer, the native focus check cannot run a handler
            # that reparents layers or changes the active KAG page.
            if (owns_snapshot and type(this) is TjsObject and type(window) is TjsObject
                    and type(backend).check_focus_after_layer_change is GuiBackend.check_focus_after_layer_change):
                focused = window.get("focusedLayer")
                same_tree = focused is None or focused is NULL
            backend.check_focus_after_layer_change(this)
        finally:
            if owns_snapshot:
                window.delete("_enabled_snapshot")
                states = {}
                for layer in nodes if same_tree else backend._focus_nodes(window):
                    active = backend._snapshot_node_enabled(layer, states)
                    states[layer] = active
                    if layer in previous and previous[layer] != active:
                        name = "onNodeEnabled" if active else "onNodeDisabled"
                        interp.get_member(layer, name).call(interp, layer, [])
                        # Handlers can change the ancestors of layers still to be visited.
                        states.clear()

    def _set_opacity(this, args):
        value = to_int(_arg(args, 0, 255))
        tree = bitmap_layer_tree(this.get("window"))
        if tree is not None:
            value = max(0, min(255, value))
            if this in tree.roots and value != 255:
                raise TjsRuntimeError("Cannot change the opacity of a primary layer")
        if value != this.get("opacity"):
            this.set("opacity", value)
            _refresh_layer_bounds(this)
        return None

    def _size_to_image(this, args):
        _require_main_image(this)
        width = to_int(this.get("imageWidth"))
        height = to_int(this.get("imageHeight"))
        if bitmap_layer_tree(this.get("window")) is not None:
            _set_size(this, [width, height])
            return
        if width > 0 and height > 0:
            _resize_pixels(this, width, height)
        this.set("width", width)
        this.set("height", height)
        return None

    def _set_font(this, args):
        this.set("font", _arg(args, 0))
        return None

    def _noop(this, args):
        return None

    cls.methods["setVisible"] = _fn("setVisible", _set_visible)
    cls.properties["visible"] = (_fn("getVisible", lambda t, a: t.get("visible")), _fn("setVisible", _set_visible))
    cls.properties["enabled"] = (_fn("getEnabled", lambda t, a: t.get("enabled")), _fn("setEnabled", _set_enabled))
    cls.methods["setOpacity"] = _fn("setOpacity", _set_opacity)
    def _set_opacity_property(layer, args):
        if bitmap_layer_tree(layer.get("window")) is None:
            previous = layer.get("opacity")
            layer.set("opacity", args[0])
            if args[0] != previous:
                backend.redraw_window(layer.get("window"))
        else:
            _set_opacity(layer, args)

    cls.properties["opacity"] = (_fn("getOpacity", lambda t, a: t.get("opacity")),
                                 _fn("setOpacity", _set_opacity_property))
    cls.methods["setSizeToImageSize"] = _fn("setSizeToImageSize", _size_to_image)
    cls.methods["setFont"] = _fn("setFont", _set_font)

    def _load_images(this, args):
        _require_main_image(this)
        storage = to_str(_arg(args, 0, ""))
        storage_backend = getattr(backend, "storage", None)
        prediction = backend.callback_image_prediction
        if storage_backend is not None and storage_backend.host_storage_unavailable(storage):
            if prediction is not None:
                prediction.observe(this, storage, None)
            return
        if storage:
            this.delete("_deferred_pixels")
            this.delete("_province_only")
            this.set("_pixels", None)
            this.set("_rect", None)
        # Store the image on the layer as in KiriKiri's LoadImages.
        this._rpkrkr_image_storage = storage
        # Remember the asset by logical name in case KAG recreates the layer.
        try:
            win = this.get("window")
            if win is not None:
                imgs = win.get("_krkr_images")
                if imgs is None:
                    imgs = TjsObject()
                    win.set("_krkr_images", imgs)
                nm = this.get("_name")
                if nm:
                    imgs.set(nm, storage)
        except Exception:
            pass
        tree = bitmap_layer_tree(this.get("window"))
        if tree is None:
            backend.load_image(this, storage)
        storage_pixels = (png_storage_name(storage, tlg_only=True) != storage
                          or storage.casefold().startswith("zip://")
                          or (storage_backend is not None and storage_backend.plugin_storage_scheme(storage)))
        if storage and (this.cls is cls or tree is not None or storage_pixels):
            pixels = _load_pixels(this, observe_load=True)
            this.set("imageWidth", pixels.width)
            this.set("imageHeight", pixels.height)
            if storage_pixels and tree is None:
                backend.publish_layer_pixels(this, pixels)
        else:
            if prediction is not None:
                prediction.observe(this, storage, None)
            if storage:
                size = backend.image_size(storage)
                if size:
                    this.set("imageWidth", size[0])
                    this.set("imageHeight", size[1])
        if storage:
            # Layer.loadImages also loads the matching province bitmap. Keep
            # the color plane lazy when Ren'Py already owns the image.
            province = backend.province_companion_path(storage)
            if province is not None:
                pixels = this.get("_pixels")
                if pixels is None:
                    pixels = LayerPixels.deferred(*_image_dimensions(this))
                    this.set("_deferred_pixels", pixels)
                _read_province_plane(pixels, province)
            # Loading a new image clears text drawn on the previous image.
            this.set("_pixel_clip", None)
            this.set("imageModified", True)
            if tree is None:
                backend.clear_text(this)
            else:
                _update_bitmap_tree(this)
        parent = this.get("parent")
        if parent is not None and parent.get("Anim_cellLayer") is this:
            this.set("visible", False)
            preparation = backend.runtime_dynamic_images
            if storage and preparation is not None:
                source = this.get("_pixels")
                width, height = parent.get("imageWidth"), parent.get("imageHeight")
                if source is not None and type(width) is int and type(height) is int:
                    preparation.prepare_atlas(source, width, height)
        return None

    def _position_tag(this, args):
        """Apply KAG position and layout attributes, including the message frame."""
        elm = _arg(args, 0)
        if elm is None or not hasattr(elm, "get"):
            return 0
        pairs = (("left", "left"), ("top", "top"),
                 ("width", "width"), ("height", "height"),
                 ("marginL", "marginl"), ("marginT", "margint"),
                 ("marginR", "marginr"), ("marginB", "marginb"),
                 ("frameOpacity", "opacity"),
                 ("frameColor", "color"))
        for dst, src in pairs:
            try:
                v = elm.get(src)
            except Exception:
                continue
            if v is None or v == "":
                continue
            try:
                this.set(dst, to_int(v))
            except Exception:
                pass
        try:
            fv = elm.get("frame")
            if fv is not None:
                this.set("frameGraphic", to_str(fv))
            fk = elm.get("framekey")
            if fk is not None:
                this.set("frameKey", fk)
        except Exception:
            pass
        try:
            vv = elm.get("visible")
            if vv is not None:
                this.set("visible", to_bool(vv))
        except Exception:
            pass
        try:
            this.set("imageModified", True)
        except Exception:
            pass
        return 0

    cls.methods["position"] = _fn("position", _position_tag)
    # Use the same implementation for MessageLayer.setPosition.
    cls.methods["setPosition"] = _fn("setPosition", _position_tag)

    cls.methods["loadImages"] = _fn("loadImages", _load_images)

    def _assign_images(this, args):
        source = _arg(args, 0)
        if not isinstance(source, TjsObject) or source.invalid or not interp.binop("T_INSTANCEOF", source, cls):
            raise TjsRuntimeError("Layer.assignImages requires a source layer")
        if source.get("_without_image"):
            province_only = source.get("_province_only")
            _set_has_image(this, False)
            if province_only is not None:
                this.set("_province_only", province_only.share())
            return
        if source is not this:
            this.delete("_without_image")
            this.delete("_province_only")
            pixels = source.get("_pixels")
            pending = None
            if pixels is None:
                # Resource layers can remain renderer-backed until a pixel is needed.
                pending = source.get("_deferred_pixels")
                if pending is None:
                    pending = LayerPixels.deferred(*_image_dimensions(source))
                    source.set("_deferred_pixels", pending)
                pending = pending.share()
            else:
                pixels = pixels.share()
            old = this.get("_pixels") or this.get("_deferred_pixels")
            assigned = pixels or pending
            main_changed = old is None or not assigned.shares_main(old)
            this._rpkrkr_image_storage = source._rpkrkr_image_storage
            for key in ("_rect", "imageWidth", "imageHeight"):
                this.set(key, source.get(key))
            this.set("_pixels", pixels)
            this.set("_deferred_pixels", pending)
            if main_changed:
                for extent, offset, size in (("width", "imageLeft", assigned.width),
                                             ("height", "imageTop", assigned.height)):
                    length = to_int(this.get(extent))
                    if length > size:
                        this.set(extent, size)
                        this.set(offset, 0)
                    elif to_int(this.get(offset)) + size < length:
                        this.set(offset, length - size)
            if bitmap_layer_tree(this.get("window")) is None:
                backend.assign_layer_image(this, source, pixels)
            else:
                _update_bitmap_tree(this)
        this.set("_pixel_clip", None)
        this.set("imageModified", True)

    cls.methods["assignImages"] = _fn("assignImages", _assign_images)

    def _independ_plane(layer, args, plane):
        pixels = layer.get("_pixels") or layer.get("_deferred_pixels") or layer.get("_province_only")
        copy = not args or args[0] is None or to_bool(args[0])
        if pixels is None or not pixels.independ(plane, copy=copy) or copy:
            return
        if plane == "data":
            layer.set("_pixels", pixels)
            layer.delete("_deferred_pixels")
            backend.clear_text(layer)
            backend.publish_layer_pixels(layer, pixels)

    cls.methods["independMainImage"] = _fn("independMainImage", lambda t, a: _independ_plane(t, a, "data"))
    cls.methods["independProvinceImage"] = _fn("independProvinceImage", lambda t, a: _independ_plane(t, a, "province"))

    def _draw_text(this, args):
        _require_main_image(this)
        x = to_int(_arg(args, 0, 0))
        y = to_int(_arg(args, 1, 0))
        # Mark the layer modified so clearLayer can clear text and restore its frame.
        this.set("imageModified", True)
        text = to_str(_arg(args, 2, "")).partition("\0")[0]
        if not text:
            return
        color = _actual_rgb(to_int(_arg(args, 3, 0xFFFFFF)), backend)
        paint = _read_text_paint(args)
        font = this.get("font")
        mapped = backend.prerendered_fonts.get(_font_key(font)) if font is not None else None
        if mapped is not None:
            _draw_mapped_text(this, font, mapped, x, y, text, color, paint)
        else:
            _draw_regular_text(this, x, y, text, color, paint if len(args) > 4 else ())

    def _draw_regular_text(layer, x, y, text, color, paint):
        options = paint or _read_text_paint(())
        font = layer.get("font")
        if font is not None:
            face, height, angle, *styles, face_is_file_name = _font_key(font)
            glyphs = backend.native_text_glyphs(face, abs(height) or 24, text, (*styles, angle), options[1],
                                               **_font_file_options(face_is_file_name))
            if glyphs is not None:
                if glyphs:
                    opacity, aa, shadow, shadow_color, radius, shadow_x, shadow_y = options
                    draw_face = _face(layer)
                    if draw_face not in (0, 1, 4):
                        raise TjsRuntimeError("Text requires an RGB drawing face")
                    if opacity < 0 and draw_face == 4:
                        raise TjsRuntimeError("Negative text opacity is unsupported on an additive alpha face")
                    opacity = max(-255 if draw_face == 0 else 0, min(255, opacity))
                    pixels = _load_pixels(layer)
                    glyph_options = (opacity, aa, draw_face, shadow, shadow_color, radius, shadow_x, shadow_y,
                                     to_bool(layer.get("holdAlpha")), layer.get("_pixel_clip"))
                    updated = _paint_bitmap_glyphs(pixels, glyphs, color, glyph_options, (x, y),
                                                   cache=backend.runtime_pixel_cache)
                    if updated is not None:
                        _publish_pixels(layer, pixels)
                return
        mask = backend.text_mask(layer, text, options[1])
        if mask is None:
            if bitmap_layer_tree(layer.get("window")) is not None:
                if text:
                    raise TjsRuntimeError("No text rasterizer for the bitmap layer")
                return
            if paint:
                backend.draw_text(layer, x, y, text, color, paint)
            else:
                backend.draw_text(layer, x, y, text, color)
            return
        left, top, width, height, alpha = mask
        _paint_text_mask(layer, x + left, y + top, width, height, alpha, color, options)

    def _clear_text(this, args):
        backend.clear_text(this)
        return None

    cls.methods["drawText"] = _fn("drawText", _draw_text)
    cls.methods["clearText"] = _fn("clearText", _clear_text)

    def _forget_image_storage(layer):
        key = id(layer)
        entry = getattr(backend, "loaded", {}).get(key)
        if not (layer._rpkrkr_image_storage or (entry and entry.get("storage"))):
            return
        layer._rpkrkr_image_storage = ""
        if entry is not None:
            entry["storage"] = ""
        images = getattr(backend, "images", None)
        if isinstance(images, dict):
            images.pop(key, None)
        KRKR_IMAGES.pop(key, None)
        window = layer.get("window")
        if isinstance(window, TjsObject) and window is not NULL:
            images = window.get("_krkr_images")
            name = layer.get("_name")
            if images is not None and name:
                images.delete(name)

    def _fill_rect(this, args):
        if len(args) < 5:
            raise TjsRuntimeError("Layer.fillRect requires a rectangle and color")
        x, y, w, h, color = map(to_int, args[:5])
        if w <= 0 or h <= 0:
            return None
        face = _face(this)
        hold_alpha = to_bool(this.get("holdAlpha"))
        clip = this.get("_pixel_clip")
        rect = (x, y, w, h)
        covers_origin = x <= 0 and y <= 0
        replaces_main = face in (0, 1, 4) and not (face == 1 and hold_alpha)
        tree = bitmap_layer_tree(this.get("window"))
        needs_pixels = (this.cls is cls or tree is not None or this.get("_pixels") is not None
                        or not replaces_main or face == 4 or clip is not None)
        if not needs_pixels:
            pending = this.get("_deferred_pixels")
            if covers_origin:
                image_width, image_height = _image_dimensions(this)
                covers_image = x + w >= image_width and y + h >= image_height
            else:
                covers_image = False
            if pending is not None and pending.province is not None:
                needs_pixels = True
            elif not covers_image:
                entry = getattr(backend, "loaded", {}).get(id(this)) or {}
                needs_pixels = (entry.get("storage") or entry.get("rect") or this._rpkrkr_image_storage
                                or (pending is not None and pending.data is not None))
        if needs_pixels:
            if this.get("_without_image") and not _clip_intersects(_get_clip(this), rect):
                return None
            pixels = _load_province_pixels(this) if face == 3 else _load_pixels(this)
            if face == 1 and hold_alpha:
                color = _actual_rgb(color, backend)
            if not pixels.fill(rect, color, face, clip=clip, hold_alpha=hold_alpha):
                return None
            if face == 3:
                this.set("imageModified", True)
                return None
            if (covers_origin and x + w >= pixels.width and y + h >= pixels.height
                    and (clip is None or pixels.bounds(clip) == pixels.bounds())):
                if replaces_main:
                    _forget_image_storage(this)
                # Ren'Py separately caches text drawn onto the layer.
                if face != 2 and tree is None:
                    backend.clear_text(this)
            _publish_pixels(this, pixels, rect)
            return None
        if covers_image:
            # Keep the solid fill deferred without leaving an image to decode later.
            _forget_image_storage(this)
        # Keep the fill with the layer.
        this.set("imageModified", True)
        this.delete("_deferred_pixels")
        this.set("_rect", TjsArray([x, y, w, h, color]))
        backend.draw_rect(this, x, y, w, h, color)
        return None

    cls.methods["fillRect"] = _fn("fillRect", _fill_rect)
    def _color_rect(this, args):
        if len(args) < 5:
            raise TjsRuntimeError("Layer.colorRect requires a rectangle and color")
        face = _face(this)
        rect = tuple(map(to_int, args[:4]))
        if not _clip_intersects(_get_clip(this), rect):
            return
        # Script subclasses can draw before any operation has allocated their bitmap.
        pixels = _load_province_pixels(this) if face == 3 else _load_pixels(this)
        opacity = _arg(args, 5)
        color = to_int(args[4])
        if face not in (2, 3):
            color = _actual_rgb(color, backend)
        if pixels.fill(rect, color, face, 255 if opacity is None else to_int(opacity), this.get("_pixel_clip")):
            if face == 3:
                this.set("imageModified", True)
            else:
                _publish_pixels(this, pixels, rect)

    cls.methods["colorRect"] = _fn("colorRect", _color_rect)

    def _clear_image(this, args):
        this._rpkrkr_image_storage = ""
        this.set("_rect", None)
        this.set("_pixels", None)
        this.delete("_deferred_pixels")
        this.delete("_province_only")
        if bitmap_layer_tree(this.get("window")) is not None:
            _update_bitmap_tree(this)
            return
        backend.publish_layer_pixels(this, None)
        images = getattr(backend, "images", None)
        if isinstance(images, dict):
            images.pop(id(this), None)
        entry = getattr(backend, "loaded", {}).get(id(this))
        if entry is not None:
            entry["storage"] = ""
            entry["rect"] = None
        backend.clear_text(this)
        root = getattr(backend, "root", None)
        if root is not None:
            try:
                from renpy import exports as renpy
                renpy.redraw(root, 0)
            except Exception:
                pass
        return None

    cls.methods["clearImage"] = _fn("clearImage", _clear_image)

    def _begin_transition(this, args):
        if not args:
            raise TjsRuntimeError("Layer.beginTransition requires a transition name")
        method = to_str(args[0])
        with_children = _arg(args, 1)
        source = _arg(args, 2)
        if not isinstance(source, TjsObject) or source is NULL:
            raise TjsRuntimeError("Layer.beginTransition requires a source layer")
        options = _arg(args, 3)
        options = options.get if isinstance(options, TjsObject) else lambda name: None
        duration = options("time")
        duration = max(0, to_int(duration)) / 1000 if duration is not None else 0.5
        vague = options("vague")
        direction, stay = options("from"), options("stay")
        directions = {0: "left", 1: "top", 2: "right", 3: "bottom"}
        stops = {0: "nostay", 1: "stayfore", 2: "stayback"}
        prepare = interp.plugins.transitions.get(method)
        transition = None
        transition_cache_enabled = True
        if prepare is not None:
            transition_cache_enabled = (plugin_cache_allowed()
                                        and getattr(prepare, "_krkr_smart_cache_enabled", True))
            transition = prepare(this, source, options)
            with plugin_cache_activity(transition_cache_enabled):
                duration = transition.duration
        backend.transition_layer = this
        backend.transition_src = source
        backend.transition_request = (method, duration, {
            "rule": to_str(options("rule")),
            "vague": 64 if vague is None else max(0, to_int(vague)),
            "from": directions.get(direction, to_str(direction)),
            "stay": stops.get(stay, to_str(stay)),
            "children": with_children is None or to_bool(with_children),
            "plugin_transition": transition,
            "plugin_transition_cache_enabled": transition_cache_enabled,
        })

    def _stop_transition(this, args):
        root = getattr(backend, "root", None)
        if root is not None:
            root.stop_layer_transition(this)
        elif this is getattr(backend, "transition_layer", None):
            backend.transition_request = None
            backend.transition_layer = None
            backend.transition_src = None

    cls.methods["beginTransition"] = _fn("beginTransition", _begin_transition)
    cls.methods["stopTransition"] = _fn("stopTransition", _stop_transition)

    def _pile_rect(this, args):
        # pileRect can merge finalized line glyphs into the message layer.
        dx = _arg(args, 0, 0)
        dy = _arg(args, 1, 0)
        src = _arg(args, 2)
        if src is not None and src is not this:
            backend.commit_texts(src, this, dx, dy)
        if len(args) >= 7 and src is not None and src.get("_pixels") is not None:
            sx, sy, width, height = args[3:7]
            _operate_pixels(this, src, (sx, sy, width, height), (dx, dy, width, height), 2, 255)
        return None

    def _copy_rect(this, args):
        if len(args) < 7:
            raise TjsRuntimeError("Layer.copyRect requires a source image and rectangle")
        dx, dy, source, sx, sy, width, height = args[:7]
        is_layer = _drawable_layer(source)
        if is_layer:
            if source is not this:
                backend.commit_texts(source, this, dx, dy)
            if not (this.cls is cls or this.get("_pixels") is not None
                    or source.get("_pixels") is not None or source._rpkrkr_image_storage):
                return
        original = _image_source(source, "copyRect")
        _copy_from_pixels(this, original, (sx, sy, width, height), (dx, dy, width, height),
                          bitmap_province=not is_layer)

    def _face(layer):
        face = layer.get("_draw_face")
        if face in (0, 1, 2, 3, 4):
            return int(face)
        if face == _DRAW_FACE_AUTO and layer.get("type") == BLEND_MODES["omAddAlpha"]:
            return 4
        return 0

    def _load_pixels(layer, *, observe_load=False):
        _require_main_image(layer)
        pixels = layer.get("_pixels")
        if pixels is not None:
            pixels.sync_native()
            return pixels
        pending = layer.get("_deferred_pixels")
        if pending is None or pending.data is None:
            entry = getattr(backend, "loaded", {}).get(id(layer)) or {}
            storage = entry.get("storage") or layer._rpkrkr_image_storage
            if storage:
                if observe_load and backend.callback_image_prediction is not None:
                    pixels = backend.read_layer_pixels(storage, observed_layer=layer)
                else:
                    pixels = backend.read_layer_pixels(storage)
            else:
                width, height = _image_dimensions(layer)
                pixels = LayerPixels(width, height)
                if bitmap_layer_tree(layer.get("window")) is not None:
                    pixels.fill((0, 0, width, height), 0x00ffffff)
                rect = entry.get("rect")
                if rect:
                    pixels.fill(rect[:4], rect[4])
            if pending is not None:
                pending.materialize(pixels)
        if pending is not None:
            pixels = pending
            layer.delete("_deferred_pixels")
        layer.set("_pixels", pixels)
        return pixels

    def _load_province_pixels(layer):
        if not layer.get("_without_image"):
            return _load_pixels(layer)
        pixels = layer.get("_province_only")
        if pixels is None:
            width = to_int(layer.get("width")) or 32
            height = to_int(layer.get("height")) or 32
            pixels = LayerPixels.deferred(width, height)
            layer.set("_province_only", pixels)
        return pixels

    backend.layer_main_pixels = _load_pixels

    def _publish_pixels(layer, pixels, rect=None):
        pixels.sync_native()
        layer.delete("_deferred_pixels")
        layer.set("_pixels", pixels)
        layer.set("imageModified", True)
        if bitmap_layer_tree(layer.get("window")) is None:
            backend.publish_layer_pixels(layer, pixels)
        else:
            if rect is not None:
                x0, y0, x1, y1 = pixels.bounds(rect)
                left, top, right, bottom = pixels.bounds(layer.get("_pixel_clip"))
                x, y = max(x0, left), max(y0, top)
                rect = (x + to_int(layer.get("imageLeft")), y + to_int(layer.get("imageTop")),
                        min(x1, right) - x, min(y1, bottom) - y)
            _update_bitmap_tree(layer, rect)

    backend.commit_layer_pixels = _publish_pixels

    def _assign_video_frame(layer, frame):
        _require_main_image(layer)
        width, height = frame.width, frame.height
        pixels = frame.share()
        old = layer.get("_pixels") or layer.get("_deferred_pixels")
        if (width, height) != _image_dimensions(layer):
            layer.set("_pixel_clip", None)
            if old is not None and old.province is not None:
                province = bytearray(width * height)
                columns = min(width, old.width)
                for row in range(min(height, old.height)):
                    src = row * old.width
                    dst = row * width
                    province[dst:dst + columns] = old.province[src:src + columns]
                pixels.replace_province(province)
        elif old is not None and old.province is not None:
            pixels.replace_province(bytearray(old.province))
        layer.set("imageWidth", width)
        layer.set("imageHeight", height)
        layer.set("_pixels", pixels)
        pixels.video_rgb = True
        if (width, height) != (layer.get("width"), layer.get("height")):
            _set_size(layer, [width, height])
        _publish_pixels(layer, pixels)

    backend._read_video_layer = _load_pixels
    backend._assign_video_frame = _assign_video_frame
    backend.commit_plugin_layer_pixels = _publish_pixels

    def _get_layer_buffer(layer, plane, access):
        cached = layer.get("_pixels") or layer.get("_deferred_pixels") or layer.get("_province_only")
        if plane == "province":
            if access == "write":
                cached = _load_province_pixels(layer)
                if cached.province is None:
                    cached.replace_province(bytearray(cached.width * cached.height))
        else:
            if layer.get("_without_image"):
                return 0
            if access == "pitch":
                return -bitmap_pitch(_image_dimensions(layer)[0], plane)
            cached = _load_pixels(layer)
        if access == "write":
            layer.set("imageModified", True)
        return _pixel_buffer(cached, access, plane)

    for prefix, plane in (("mainImage", "data"), ("provinceImage", "province")):
        for suffix, access in (("Buffer", "read"), ("BufferForWrite", "write"), ("BufferPitch", "pitch")):
            name = prefix + suffix
            cls.properties[name] = (_fn("get" + name, lambda t, a, key=plane, mode=access:
                                        _get_layer_buffer(t, key, mode)), None)

    def _refresh_layer_bounds(layer):
        window = layer.get("window")
        if bitmap_layer_tree(window) is None:
            backend.redraw_window(window)
        else:
            _update_bitmap_tree(layer)

    def _update_bitmap_tree(layer, rect=None, *, include_hidden_origin=False):
        tree = bitmap_layer_tree(layer.get("window"))
        if tree is None or tree.owner.invalid or tree.bitmap.invalid:
            return
        root = layer
        while root.get("parent") not in (None, NULL):
            if not root.get("visible") and (root is not layer or not include_hidden_origin):
                return
            root = root.get("parent")
        if root not in tree.roots:
            return
        left, top = primary_layer_offset(layer)
        x0, y0, x1, y1 = layer_clip(layer, (left, top))
        if rect is not None:
            x, y, width, height = rect
            x0, y0 = max(x0, left + x), max(y0, top + y)
            x1, y1 = min(x1, left + x + width), min(y1, top + y + height)
        if x0 >= x1 or y0 >= y1:
            return
        dirty = (x0, y0, x1 - x0, y1 - y0)
        tree.resize_bitmap((root.get("width"), root.get("height")))
        result = tree.bitmap.get("_pixels")
        if any(not child.invalid and child.get("window") is tree.owner for child in backend.special_blend_layers):
            def main_pixels(node):
                if node.get("_call_on_paint"):
                    node.set("_call_on_paint", False)
                    tree.emit(node, "onPaint")
                return None if node.get("_without_image") else _load_pixels(node)

            composite = complete_bitmap(root, main_pixels)
            if composite is not None:
                result.copy(composite, dirty, dirty)
                if root is tree.primary:
                    tree.notify("onChangeLayerImage")
                return
        result.fill(dirty, 0)

        def draw(node, x, y, bounds, opacity):
            if node.invalid or not node.get("visible"):
                return
            left, top, right, bottom = bounds
            left, top = max(x, left), max(y, top)
            right = min(x + node.get("width"), right)
            bottom = min(y + node.get("height"), bottom)
            if left >= right or top >= bottom:
                return
            if node.get("_call_on_paint"):
                node.set("_call_on_paint", False)
                tree.emit(node, "onPaint")
            opacity = opacity * node.get("opacity") // 255
            if not node.get("_without_image"):
                source = _load_pixels(node)
                clip = (left, top, right - left, bottom - top)
                dx = x + to_int(node.get("imageLeft"))
                dy = y + to_int(node.get("imageTop"))
                mode = node.get("type")
                operation = mode if node is not root and mode in BLEND_MODES.values() else None
                result.copy(source, (0, 0, source.width, source.height), (dx, dy, source.width, source.height),
                            clip=clip, face=0,
                            operation=operation, opacity=opacity)
            for child in tuple(node.get("children").items):
                if child.get("parent") is node:
                    draw(child, x + child.get("left"), y + child.get("top"), (left, top, right, bottom), opacity)

        draw(root, 0, 0, (x0, y0, x1, y1), 255)
        if root is tree.primary:
            tree.notify("onChangeLayerImage")

    def _copy_from_pixels(layer, source, src, dest, *, sampling=0, sharpness=0.0, bitmap_province=False):
        pixels = _load_pixels(layer)
        face = _face(layer)
        if face == 4 or (face == 1 and not to_bool(layer.get("holdAlpha"))):
            face = 0
        src, dest = tuple(map(to_int, src)), tuple(map(to_int, dest))
        clip = layer.get("_pixel_clip")
        if sampling in (0, 1, 2, 4) and not (bitmap_province and face == 3):
            backend._copy_image_pixels(pixels, source, src, dest, clip=clip, face=face, linear=bool(sampling))
        else:
            pixels.copy(source, src, dest, clip=clip, face=face, sampling=sampling, sharpness=sharpness,
                        bitmap_province=bitmap_province)
        _publish_pixels(layer, pixels)

    def _drawable_layer(source):
        return (isinstance(source, TjsObject) and not source.invalid
                and interp.binop("T_INSTANCEOF", source, cls) and not source.get("_without_image"))

    def _image_source(source, method):
        if _drawable_layer(source):
            return _load_pixels(source)
        if isinstance(source, TjsObject) and source is not NULL and not source.invalid:
            if source.class_names and "Bitmap" in source.class_names:
                return _bitmap_pixels(source)
        raise TjsRuntimeError("Layer.%s requires a Layer with an image or a Bitmap" % method)

    def _stretch_copy(layer, args):
        if len(args) < 9:
            raise TjsRuntimeError("Layer.stretchCopy requires a source image and two rectangles")
        dx, dy, width, height, source, sx, sy, sw, sh = args[:9]
        original = _image_source(source, "stretchCopy")
        sampling, sharpness = _stretch_filter(args, 9)
        _copy_from_pixels(layer, original, (sx, sy, sw, sh), (dx, dy, width, height),
                          sampling=sampling, sharpness=sharpness)

    def _stretch_pile(layer, args):
        if len(args) < 9:
            raise TjsRuntimeError("Layer.stretchPile requires a source layer and two rectangles")
        # KRKRZ's legacy-method example uses omAuto to honor the source layer type.
        opacity = _arg(args, 9, 255)
        sampling = _arg(args, 10, 0)
        operation = interp.get_member(layer, "operateStretch")
        interp.call_function(operation, layer, [*args[:9], 128, opacity, sampling])

    def _operation(source, value):
        mode = 128 if value is None else to_int(value)
        if mode == 128:
            source_type = source.get("type") if interp.binop("T_INSTANCEOF", source, cls) else None
            mode = 2 if source_type in (None, 0) else to_int(source_type)
        if mode not in BLEND_MODES.values():
            raise TjsRuntimeError("Unsupported layer blend operation: %d" % mode)
        return mode

    def _blend_pixels(layer, source, src, dst, operation, opacity, *, sampling=0, sharpness=0.0):
        pixels = _load_pixels(layer)
        linear = sampling in (1, 2, 4)
        src, dst = tuple(map(to_int, src)), tuple(map(to_int, dst))
        clip = layer.get("_pixel_clip")
        opacity = max(0, min(255, to_int(255 if opacity is None else opacity)))
        face, hold_alpha = _face(layer), to_bool(layer.get("holdAlpha"))
        prepared = None
        if (operation == 2 and face == 0 and sampling == 0 and source is not pixels
                and (src[2] != dst[2] or src[3] != dst[3])):
            preparation = backend.runtime_dynamic_images
            if preparation is not None:
                prepared = preparation.stretch_source(source)
        used = pixels.copy(source, src, dst, clip=clip, operation=operation, opacity=opacity,
                           face=face, hold_alpha=hold_alpha, linear=linear,
                           sampling=0 if linear else sampling, sharpness=sharpness, prepared=prepared)
        _publish_pixels(layer, pixels)
        if used and prepared is not None:
            preparation.stats["stretch_hits"] += 1

    def _operate_pixels(layer, source, src, dst, mode, opacity):
        _blend_pixels(layer, _load_pixels(source), src, dst, _operation(source, mode), opacity)

    def _operate_rect(layer, args):
        if len(args) < 7:
            raise TjsRuntimeError("Layer.operateRect requires a source image and rectangle")
        dx, dy, source, sx, sy, width, height = args[:7]
        original = _image_source(source, "operateRect")
        _blend_pixels(layer, original, (sx, sy, width, height), (dx, dy, width, height),
                      _operation(source, _arg(args, 7)), _arg(args, 8))

    def _operate_stretch(layer, args):
        if len(args) < 9:
            raise TjsRuntimeError("Layer.operateStretch requires a source image and two rectangles")
        dx, dy, width, height, source, sx, sy, sw, sh = args[:9]
        original = _image_source(source, "operateStretch")
        sampling, sharpness = _stretch_filter(args, 11)
        _blend_pixels(layer, original, (sx, sy, sw, sh), (dx, dy, width, height),
                      _operation(source, _arg(args, 9)), _arg(args, 10),
                      sampling=sampling, sharpness=sharpness)

    def _affine(layer, args, operate=False):
        method = "operateAffine" if operate else "affineCopy"
        if len(args) < 12:
            raise TjsRuntimeError("Layer.%s requires a source image, rectangle and transform" % method)
        source = args[0]
        original = _image_source(source, method)
        face = _face(layer)
        mode = _operation(source, _arg(args, 12)) if operate else None
        if face in (2, 3) and mode in (None, 1, 2, 12):
            raise TjsRuntimeError("Invalid Layer.%s drawing face" % method)
        sx, sy, width, height = map(to_int, args[1:5])
        if width <= 0 or height <= 0:
            return
        matrix = _affine_matrix(args[6:12], width, height, to_bool(args[5]))
        opacity = _arg(args, 13)
        clear = to_int(layer.get("neutralColor")) if not operate and to_bool(opacity) else None
        pixels = _load_pixels(layer)
        sampling = to_int(_arg(args, 14 if operate else 12))
        hold_alpha = (operate or face == 1) and to_bool(layer.get("holdAlpha"))
        # The original affine code uses bilinear sampling for copy and some opaque-face blends.
        linear = bool(sampling & 0xffff) and not hold_alpha and (
            not operate or (face == 1 and mode in (1, 12)))
        pixels.affine(original, (sx, sy, width, height), matrix, clip=layer.get("_pixel_clip"),
                      linear=linear, ref_no_clip=bool(sampling & 0x10000), face=face, hold_alpha=hold_alpha,
                      clear=clear, operation=mode,
                      opacity=max(0, min(255, to_int(255 if opacity is None else opacity))))
        _publish_pixels(layer, pixels)

    def _draw_filter(layer, method, *args, **properties):
        pixels = _load_pixels(layer)
        getattr(pixels, method)(*args, clip=layer.get("_pixel_clip"), **properties)
        _publish_pixels(layer, pixels)

    def _flip(layer, horizontal):
        if layer.get("type") == 0:
            raise TjsRuntimeError("Layer has no drawable image")
        pixels = _load_pixels(layer)
        pixels.flip(horizontal)
        _publish_pixels(layer, pixels)

    def _convert_type(layer, args):
        if not args:
            raise TjsRuntimeError("Layer.convertType requires a source drawing face")
        source_face = to_int(args[0])
        dest_face = layer.get("_draw_face")
        if dest_face in (None, _DRAW_FACE_AUTO):
            layer_type = to_int(layer.get("type"))
            dest_face = 4 if layer_type == 12 else 0 if layer_type == 2 or 13 <= layer_type <= 28 else 1
        direction = (source_face, dest_face)
        if direction not in ((0, 4), (4, 0)):
            raise TjsRuntimeError("Cannot convert between the given drawing faces")
        if layer.get("type") == 0:
            layer.set("imageModified", True)
        else:
            pixels = _load_pixels(layer)
            pixels.convert_alpha(additive=dest_face == 4)
            _publish_pixels(layer, pixels)

    def _copy_nine_patch(layer, args):
        original = _image_source(_arg(args, 0), "copy9Patch")
        if layer.get("type") == 0:
            raise TjsRuntimeError("Layer has no drawable image")
        pixels = _load_pixels(layer)
        if pixels is original:
            original = original.resized(original.width, original.height)
        margin = pixels.copy_nine_patch(original)
        if margin is None:
            layer.set("imageModified", False)
            return None
        _publish_pixels(layer, pixels)
        return interp.construct(interp.get_global("Rect"), list(margin))

    def _box_blur(layer, args):
        x, y = (to_int(1 if _arg(args, i) is None else args[i]) for i in range(2))
        _draw_filter(layer, "box_blur", x, y, alpha_weighted=_face(layer) == 0,
                     cache=backend.runtime_pixel_cache)
        preparation = backend.runtime_dynamic_images
        if preparation is not None and (x or y):
            preparation.prepare_stretch(layer.get("_pixels"))

    def _adjust_gamma(layer, args):
        if args:
            _draw_filter(layer, "gamma", _gamma_channels(args), additive=_face(layer) == 4)

    def _read_province_plane(pixels, name):
        pixels.replace_province(None)
        width, height, province = decode_province(backend.storage.storage_read(name))
        if width > pixels.width or height > pixels.height:
            raise TjsRuntimeError("Province image size must match the layer: " + name)
        if (width, height) != (pixels.width, pixels.height):
            repeats = (pixels.width + width - 1) // width
            rows = [(province[y * width:(y + 1) * width] * repeats)[:pixels.width]
                    for y in range(height)]
            province = bytearray().join(rows[y % height] for y in range(pixels.height))
        pixels.replace_province(province)

    def _load_province_image(layer, args):
        name = to_str(args[0])
        if backend.storage.host_storage_unavailable(name):
            return
        pixels = _load_pixels(layer)
        _read_province_plane(pixels, name)
        layer.set("imageModified", True)

    def _piled_copy(layer, args):
        dx, dy, source, sx, sy, width, height = args[:7]
        dx, dy, sx, sy, width, height = map(to_int, (dx, dy, sx, sy, width, height))
        if width <= 0 or height <= 0:
            return
        composite = LayerPixels(width, height)
        source_page = backend.is_primary(source)

        def draw(current, x, y, inherited_opacity):
            opacity = current.get("opacity")
            opacity = inherited_opacity * (255 if opacity is None else to_int(opacity)) // 255
            if not current.get("_without_image"):
                pixels = _load_pixels(current)
                composite.copy(pixels, (0, 0, pixels.width, pixels.height),
                               (x, y, pixels.width, pixels.height), blend=True, opacity=opacity)
            for child in getattr(current.get("children"), "items", ()):
                # KAG keeps the back page in the front layer's tree.
                if not child.invalid and child.get("visible") and backend.is_primary(child) == source_page:
                    draw(child, x + to_int(child.get("left")), y + to_int(child.get("top")), opacity)

        draw(source, -sx, -sy, 255)
        pixels = _load_pixels(layer)
        pixels.copy(composite, (0, 0, width, height), (dx, dy, width, height), clip=layer.get("_pixel_clip"))
        _publish_pixels(layer, pixels)

    def _set_clip(layer, args):
        _require_main_image(layer)
        if not args:
            layer.set("_pixel_clip", None)
            return
        if len(args) < 4:
            raise TjsRuntimeError("Layer.setClip requires no arguments or a rectangle")
        x, y, width, height = map(to_int, args[:4])
        image_width, image_height = _image_dimensions(layer)
        left, top = max(0, x), max(0, y)
        layer.set("_pixel_clip", (left, top, max(0, min(image_width, x + width) - left),
                                  max(0, min(image_height, y + height) - top)))

    def _get_clip(layer):
        return layer.get("_pixel_clip") or (0, 0, *_image_dimensions(layer))

    def _clip_intersects(clip, rect):
        x, y, width, height = rect
        left, top, cw, ch = clip
        return max(x, left) < min(x + width, left + cw) and max(y, top) < min(y + height, top + ch)

    def _set_clip_part(layer, args, index):
        rect = list(_get_clip(layer))
        rect[index] = args[0]
        _set_clip(layer, rect)

    for index, name in enumerate(("clipLeft", "clipTop", "clipWidth", "clipHeight")):
        cls.properties[name] = (
            _fn("(getter)", lambda layer, args, part=index: _get_clip(layer)[part]),
            _fn("(setter)", lambda layer, args, part=index: _set_clip_part(layer, args, part)),
        )

    def _get_pixel(layer, args, plane):
        if len(args) < 2:
            raise TjsRuntimeError("Layer pixel getter requires x and y")
        x, y = map(to_int, args[:2])
        if plane == "province":
            return _province_pixel(_province_pixels(layer), x, y)
        return _load_pixels(layer).get(x, y, plane)

    def _set_pixel(layer, args, plane):
        if len(args) < 3:
            raise TjsRuntimeError("Layer pixel setter requires x, y and a value")
        x, y, value = map(to_int, args[:3])
        pixels = _load_province_pixels(layer) if plane == "province" else _load_pixels(layer)
        if plane == "province" and pixels.province is None:
            pixels.replace_province(bytearray(pixels.width * pixels.height))
        left, top, right, bottom = pixels.bounds(layer.get("_pixel_clip"))
        if not (left <= x < right and top <= y < bottom):
            return
        pixels.set(x, y, plane, value)
        if plane != "province":
            _publish_pixels(layer, pixels, (x, y, 1, 1))
        else:
            layer.set("imageModified", True)

    def _save_layer_image(layer, args):
        storage = getattr(backend, "storage", None)
        if storage is None:
            raise TjsRuntimeError("Layer.saveLayerImage requires a storage backend")
        name = to_str(args[0])
        if storage.host_storage_unavailable(name):
            return
        fmt = to_str(_arg(args, 1, "bmp") or "bmp").lower()
        storage.storage_write(name, _encode_bitmap(_load_pixels(layer), fmt))

    def _copy_to_bitmap(layer, args):
        target = args[0]
        _bitmap_pixels(target)
        pixels = _load_pixels(layer)
        target.set("_pixels", LayerPixels(pixels.width, pixels.height, pixels.data))

    def _copy_from_bitmap(layer, args):
        source = _bitmap_pixels(args[0])
        layer.delete("_without_image")
        old = layer.get("_pixels")
        if old is not None and old.province is not None:
            pixels = old.share() if (old.width, old.height) == (source.width, source.height) else old.resized(source.width, source.height)
            pixels.replace_data(source.data)
        else:
            pixels = LayerPixels(source.width, source.height, source.data)
        layer.set("imageWidth", pixels.width)
        layer.set("imageHeight", pixels.height)
        layer.set("_pixel_clip", None)
        backend.clear_text(layer)
        _publish_pixels(layer, pixels)

    def _read_text_paint(args):
        return tuple(to_int(value) if (value := _arg(args, index)) is not None else default
                     for index, default in enumerate((255, True, 0, 0, 0, 0, 0), 4))

    def _paint_text_mask(layer, x, y, width, height, alpha, color, paint):
        if not width or not height:
            return
        opacity, _, shadow, shadow_color, radius, shadow_x, shadow_y = paint
        face = _face(layer)
        if face not in (0, 1, 4):
            raise TjsRuntimeError("Text requires an RGB drawing face")
        if opacity < 0 and face == 4:
            raise TjsRuntimeError("Negative text opacity is unsupported on an additive alpha face")
        opacity = max(-255 if face == 0 else 0, min(255, opacity))
        if not opacity:
            return
        pixels = _load_pixels(layer)
        clip = layer.get("_pixel_clip")
        hold_alpha = to_bool(layer.get("holdAlpha"))

        if shadow > 0:
            blurred = alpha
            radius = abs(radius)
            sw, sh = width + 2 * radius, height + 2 * radius
            if radius:
                if sw * sh > 16_777_216:
                    raise TjsRuntimeError("Text shadow bitmap is too large: %d×%d" % (sw, sh))
                mask = bytearray(sw * sh)
                for row in range(height):
                    offset = (row + radius) * sw + radius
                    mask[offset:offset + width] = alpha[row * width:(row + 1) * width]
                blurred = blur_alpha_mask(mask, sw, sh, radius, cache=backend.runtime_pixel_cache)
            if shadow != 255:
                lookup = bytes(min(255, level * shadow // 255) for level in range(256))
                blurred = blurred.translate(lookup)
            pixels.paint_mask(blurred, sw, sh, x + shadow_x - radius, y + shadow_y - radius,
                              shadow_color, opacity, face, clip, hold_alpha)
        pixels.paint_mask(alpha, width, height, x, y, color, opacity, face, clip, hold_alpha)
        _publish_pixels(layer, pixels)

    def _draw_glyph_mask(layer, x, y, width, height, bitmap, colors, color, paint):
        if not width or not height:
            return
        if paint[1]:
            lookup = bytes(min(255, level * 255 // (colors - 1)) for level in range(256))
        else:
            lookup = bytes(255 if level * 2 >= colors else 0 for level in range(256))
        alpha = bitmap[:width * height].translate(lookup)
        _paint_text_mask(layer, x, y, width, height, alpha, color, paint)

    def _draw_mapped_text(layer, font, mapped, x, y, text, color, paint):
        ascent_x, ascent_y = _font_origin(backend, font)
        angle = math.radians(to_int(font.get("angle")) / 10)
        measure = interp.get_member(font, "getTextWidth")
        for ch in text:
            glyph = mapped.find(ch)
            if glyph is None:
                _draw_regular_text(layer, round(x), round(y), ch, color, paint)
                width = to_num(measure.call(interp, font, [ch]))
                x += width * math.cos(angle)
                y -= width * math.sin(angle)
                continue
            _draw_glyph_mask(layer, round(x) + glyph.origin_x + ascent_x,
                             round(y) - glyph.origin_y + ascent_y, glyph.width, glyph.height,
                             mapped.coverage(glyph), 65, color, paint)
            x += glyph.advance_x
            y += glyph.advance_y

    def _draw_glyph(layer, args):
        glyph = _arg(args, 2)
        if not isinstance(glyph, TjsArray) or len(glyph.items) < 8:
            raise TjsRuntimeError("Invalid Layer.drawGlyph glyph data")
        width, height, origin_x, origin_y = map(to_int, glyph.items[:4])
        bitmap = glyph.items[7]
        if width < 0 or height < 0 or not isinstance(bitmap, bytes) or len(bitmap) < width * height:
            raise TjsRuntimeError("Invalid Layer.drawGlyph bitmap")
        colors = to_int(_arg(glyph.items, 8, 256))
        if not 2 <= colors <= 256:
            raise TjsRuntimeError("Layer.drawGlyph requires a grayscale glyph")
        ascent_x, ascent_y = _font_origin(backend, layer.get("font"))
        _draw_glyph_mask(layer, to_int(args[0]) + origin_x + ascent_x,
                         to_int(args[1]) - origin_y + ascent_y, width, height,
                         bitmap, colors, args[3], _read_text_paint(args))

    cls.methods["pileRect"] = _fn("pileRect", _pile_rect)
    cls.methods["copyRect"] = _fn("copyRect", _copy_rect)
    cls.methods["stretchCopy"] = _fn("stretchCopy", _stretch_copy)
    cls.methods["stretchPile"] = _fn("stretchPile", _stretch_pile)
    cls.methods["affineCopy"] = _fn("affineCopy", _affine)
    cls.methods["operateRect"] = _fn("operateRect", _operate_rect)
    cls.methods["operateStretch"] = _fn("operateStretch", _operate_stretch)
    cls.methods["operateAffine"] = _fn("operateAffine", lambda t, args: _affine(t, args, True))
    cls.methods["doBoxBlur"] = _fn("doBoxBlur", _box_blur)
    cls.methods["adjustGamma"] = _fn("adjustGamma", _adjust_gamma)
    cls.methods["doGrayScale"] = _fn("doGrayScale", lambda t, args: _draw_filter(t, "grayscale"))
    cls.methods["flipLR"] = _fn("flipLR", lambda t, a: _flip(t, True))
    cls.methods["flipUD"] = _fn("flipUD", lambda t, a: _flip(t, False))
    cls.methods["convertType"] = _fn("convertType", _convert_type)
    cls.methods["copy9Patch"] = _fn("copy9Patch", _copy_nine_patch)
    cls.methods["loadProvinceImage"] = _fn("loadProvinceImage", _load_province_image)
    cls.methods["piledCopy"] = _fn("piledCopy", _piled_copy)
    cls.methods["setClip"] = _fn("setClip", _set_clip)
    cls.methods["setClipRect"] = _fn("setClipRect", _set_clip)
    cls.methods["saveLayerImage"] = _fn("saveLayerImage", _save_layer_image)
    cls.methods["copyToBitmapFromMainImage"] = _fn("copyToBitmapFromMainImage", _copy_to_bitmap)
    cls.methods["copyFromBitmapToMainImage"] = _fn("copyFromBitmapToMainImage", _copy_from_bitmap)
    cls.methods["drawGlyph"] = _fn("drawGlyph", _draw_glyph)
    for label, plane in (("Main", "main"), ("Mask", "mask"), ("Province", "province")):
        getter, setter = "get" + label + "Pixel", "set" + label + "Pixel"
        cls.methods[getter] = _fn(getter, lambda layer, args, p=plane: _get_pixel(layer, args, p))
        cls.methods[setter] = _fn(setter, lambda layer, args, p=plane: _set_pixel(layer, args, p))

    for _name in ("freeImages", "atEndOfTransition", "setCompLayer",
                  "setMixingMode", "setProvince", "setProvinceImage", "setMaskImage"):
        cls.methods[_name] = _fn(_name, _noop)
    cls.methods["blur"] = cls.methods["doBoxBlur"]

    cls.methods["getMixingMode"] = _fn(
        "getMixingMode", lambda t, a: t.get("mixingMode") or 0)
    cls.methods["setMode"] = _fn("setMode", _set_mode)
    cls.methods["removeMode"] = _fn("removeMode", _remove_mode)
    cls.methods["getParent"] = _fn("getParent", _get_parent)
    cls.methods["getWindow"] = _fn("getWindow", _get_window)
    cls.methods["getAbsolute"] = _fn("getAbsolute", _get_absolute)

    def _get_layer_at(this, args):
        if len(args) < 2:
            raise TjsRuntimeError("Layer.getLayerAt requires x and y")
        x, y = map(to_int, args[:2])
        exclude = this if to_bool(_arg(args, 2)) else None
        include_disabled = to_bool(_arg(args, 3))
        root = this
        ancestry = {id(root)}
        while isinstance(parent := root.get("parent"), TjsObject) and parent is not NULL:
            x += to_int(root.get("left"))
            y += to_int(root.get("top"))
            if id(parent) in ancestry:
                return NULL
            ancestry.add(id(parent))
            root = parent
        seen = set()

        def pick(layer, px, py, enabled):
            if layer.invalid or id(layer) in seen or not to_bool(layer.get("visible")):
                return None
            seen.add(id(layer))
            px -= to_int(layer.get("left"))
            py -= to_int(layer.get("top"))
            if not (0 <= px < to_int(layer.get("width")) and 0 <= py < to_int(layer.get("height"))):
                return None
            enabled = enabled and to_bool(layer.get("enabled"))
            for child in reversed(getattr(layer.get("children"), "items", ())):
                if child.get("parent") is layer:
                    hit = pick(child, px, py, enabled)
                    if hit is not None:
                        return hit
            if layer is exclude:
                return None
            if layer.get("hitType") == 1:
                ix = px - to_int(layer.get("imageLeft"))
                iy = py - to_int(layer.get("imageTop"))
                if not _province_pixel(_province_pixels(layer), ix, iy):
                    return None
            elif not backend.layer_mask_hit(layer, px, py):
                return None
            layer.set("_hit_test_result", True)
            interp.get_member(layer, "onHitTest").call(interp, layer, [px, py, 1])
            if not layer.invalid and to_bool(layer.get("_hit_test_result")):
                return layer if enabled or include_disabled else NULL
            return None

        return pick(root, x, y, True) or NULL

    cls.methods["getLayerAt"] = _fn("getLayerAt", _get_layer_at)

    def _on_hit_test(this, args):
        if len(args) < 3:
            raise TjsRuntimeError("Layer.onHitTest requires x, y and hit")
        this.set("_hit_test_result", to_bool(args[2]))

    cls.methods["onHitTest"] = _fn("onHitTest", _on_hit_test)
    # Layer name accessors.
    def _get_name(this, args):
        return to_str(this.get("_name") or "")

    def _set_name(this, args):
        v = _arg(args, 0, "")
        this.set("_name", to_str(v))
        return None

    cls.properties["name"] = (
        _fn("(getter)", _get_name),
        _fn("(setter)", _set_name),
    )

    # Layer attributes exposed to script subclasses.
    cls.fields.update({
        "visible": True, "enabled": True, "left": 0, "top": 0,
        "width": 0, "height": 0, "imageLeft": 0, "imageTop": 0, "opacity": 255,
    })

    return cls


# ============================================================================
# Window
# ============================================================================


def make_window_class(interp, backend):
    cls = NativeClass("Window")
    cls.methods["finalize"] = _fn("finalize", lambda t, a: None)
    storage = getattr(backend, "storage", None)
    supports_desktop_host = getattr(storage, "supports_desktop_host", lambda: True)
    get_position = getattr(storage, "get_window_position", None)
    set_position = getattr(storage, "set_window_position", None)
    set_size_limits = getattr(storage, "set_window_size_limits", None)
    get_display_metrics = getattr(storage, "get_display_metrics", None)
    get_screen_size = getattr(storage, "get_screen_size", lambda: (640, 480))
    get_hwnd = getattr(storage, "get_window_hwnd", lambda: 0)

    def _recreate_draw_device(this, args):
        last_zoom = this.get("_drawer_zoomed")
        this.set("_drawer", 0)
        this.delete("_drawer_zoomed")
        owner = this.get("_window_ref")
        window = owner() if owner is not None else None
        if window is not None and not window.invalid and window.get("_draw_device") is this:
            if last_zoom is not None:
                legacy_drawer_ready(window, zoomed=last_zoom)
            backend.redraw_window(window)

    def _draw_device_class(name):
        device = NativeClass(name)
        device.methods[name] = _fn(name, lambda t, a: None)
        device.methods["finalize"] = _fn("finalize", lambda t, a: None)
        device.methods["recreate"] = _fn("recreate", _recreate_draw_device)
        device.properties["interface"] = (_fn("getInterface", lambda t, a: id(t)), None)
        device.properties["preferredDrawer"] = (
            _fn("getPreferredDrawer", lambda t, a: t.get("_preferred_drawer") or 0),
            _fn("setPreferredDrawer", lambda t, a: t.set("_preferred_drawer", _input_integer(a[0]))),
        )
        device.properties["drawer"] = (_fn("getDrawer", lambda t, a: t.get("_drawer") or 0), None)
        for enum, value in _DRAWER_TYPES.items():
            getter = _fn("get_" + enum, lambda t, a, v=value: v)
            device.properties[enum] = (getter, None)
            device.static_properties[enum] = GlobalProperty(getter, None)
        cls.members[name] = device
        return device

    draw_device = _draw_device_class("BasicDrawDevice")
    pass_through = _draw_device_class("PassThroughDrawDevice")

    def _is_draw_device(value):
        return (isinstance(value, TjsObject) and not value.invalid
                and (interp.binop("T_INSTANCEOF", value, draw_device)
                     or interp.binop("T_INSTANCEOF", value, pass_through)))

    def _replace_draw_device(this, value):
        old_device = this.get("_draw_device")
        if isinstance(old_device, TjsObject) and old_device is not NULL:
            old_device.delete("_window_ref")
        interp.invalidate(old_device)
        this.set("_draw_device", value)
        backend.redraw_window(this)
        if isinstance(value, (TjsObject, TjsClass, TjsFunction, NativeFunction)):
            if not _is_draw_device(value):
                raise TjsRuntimeError("Cannot retrieve a compatible interface from the draw device")
            value.set("_drawer", 0)
            value.delete("_drawer_zoomed")
            value.set("_window_ref", ref(this))

    def _dispose_window(this):
        backend.windows.discard(this)
        remove_region = getattr(storage, "set_window_mask_region", None)
        if this is backend.main_window and this.get("_mask_region") is not None and remove_region is not None:
            remove_region(None)
        this.get("_touch_state").clear()
        this.set("focusedLayer", NULL)
        this.set("visible", 0)
        _replace_draw_device(this, None)
        interp.invalidate(this.get("_window_menu"))
        if this is backend.main_window:
            backend.apply_window_cursor_state(this, active=False)
            release = getattr(storage, "release_window_host", None)
            if release is not None:
                release()
                backend._cursor_ids.clear()
            backend.main_window = None
            system = interp.get_global("System")
            if system is not None and interp.get_member(system, "exitOnWindowClose"):
                interp.get_member(system, "terminate").call(interp, system, [0])

    cls.properties["drawDevice"] = (
        _fn("getDrawDevice", lambda t, a: t.get("_draw_device")),
        _fn("setDrawDevice", lambda t, a: _replace_draw_device(t, a[0])),
    )
    cls.properties["HWND"] = (_fn("getHWND", lambda t, a: get_hwnd() if t is backend.main_window else 0), None)
    cls.properties["layerTreeOwnerInterface"] = (_fn("getLayerTreeOwnerInterface", lambda t, a: id(t)), None)

    def ctor(this, args):
        this.set("children", TjsArray())
        this.set("width", 640)
        this.set("height", 480)
        this.set("innerWidth", 640)
        this.set("innerHeight", 480)
        this.set("visible", 0)
        this.set("zoomNumer", 1)
        this.set("zoomDenom", 1)
        this.set("layerLeft", 0)
        this.set("layerTop", 0)
        this.set("title", "")
        this.set("parent", None)
        this.set("_closed", False)
        this.set("_touch_state", TouchState())
        this.set("_inner_sunken", 1)
        this.set("_show_scroll_bars", 1)
        backend._window_serial += 1
        this.set("_window_serial", backend._window_serial)
        if get_display_metrics is not None:
            this.set("_display_rotation", get_display_metrics()[:2])
        this.set("focusedLayer", NULL)
        _replace_draw_device(this, interp.construct(draw_device, []))
        this._native_invalidate = _dispose_window
        if not backend.windows:
            backend.main_window = this
            apply_edge = getattr(storage, "set_window_client_edge", None)
            if supports_desktop_host() and apply_edge is not None and not backend.window_fullscreen(this):
                apply_edge(True)
            menu = interp.get_global("menu")
            if menu is None or menu.invalid:
                menu = _install_global_menu(interp, interp.get_global("MenuItem"))
        else:
            menu = interp.construct(interp.get_global("MenuItem"), [this])
        backend.windows.add(this)
        menu.set("_menu_window", this)
        this.set("_window_menu", menu)
        return None

    cls.methods["Window"] = _fn("Window", ctor)

    def _set_window_input_option(this, args, name):
        enabled = _native_bool(args[0])
        this.set("_" + name, enabled)
        if name == "trapKey" and enabled:
            this.set("_trapped_keys_ready", False)
        if name == "useMouseKey":
            root = backend.input_roots.get(this)
            if root is not None:
                root.reset_mouse_keys(enabled)

    for key in ("trapKey", "useMouseKey"):
        cls.properties[key] = (
            _fn("(getter)", lambda t, a, p=key: t.get("_" + p) or 0),
            _fn("(setter)", lambda t, a, p=key: _set_window_input_option(t, a, p)),
        )

    def _set_wait_vsync(this, args):
        value = int(bool(_input_integer(args[0])))
        this.set("_waitVSync", value)
        if this is backend.main_window:
            set_vsync = getattr(storage, "set_window_vsync", None)
            if set_vsync is not None:
                set_vsync(value)

    cls.properties["waitVSync"] = (_fn("getWaitVSync", lambda t, a: t.get("_waitVSync") or 0),
                                   _fn("setWaitVSync", _set_wait_vsync))

    def _set_window_mask(this, region):
        this.set("_mask_region", region)
        if this is backend.main_window:
            apply = getattr(storage, "set_window_mask_region", None)
            if apply is not None:
                apply(region)

    def _set_mask_region(this, args):
        value = _arg(args, 0)
        threshold = 1 if value is None else _input_integer(value) & 0xffffffff
        layer = _window_primary_layer(this) if window_has_draw_device(this) else None
        if layer is None:
            raise TjsRuntimeError("Window has no layer")
        pixels = backend.layer_main_pixels(layer)
        passes = bytes(255 if alpha >= threshold else 0 for alpha in range(256))
        _set_window_mask(this, (pixels.width, pixels.height, pixels.data[3::4].translate(passes)))

    cls.methods["setMaskRegion"] = _fn("setMaskRegion", _set_mask_region)
    cls.methods["removeMaskRegion"] = _fn("removeMaskRegion", lambda t, a: _set_window_mask(t, None))

    def _find_fullscreen_candidates(this, args):
        if len(args) < 5:
            raise TjsRuntimeError("Window.findFullScreenCandidates requires five arguments")
        values = tuple(map(_input_integer, args[:5]))
        metrics = get_display_metrics()[2:] if get_display_metrics is not None else (32, *get_screen_size())
        bpp, width, height = metrics
        desktop = width, height, bpp or 32
        get_modes = getattr(storage, "get_fullscreen_modes", None)
        modes = get_modes() if get_modes is not None else ()
        for candidate in fullscreen_candidates(values, desktop, modes):
            if storage is not None:
                storage.log("Full screen candidate: %dx%d, BitsPerPixel=%d, Zoom=%d/%d, Rank=%s" % candidate)

    cls.methods["findFullScreenCandidates"] = _fn("findFullScreenCandidates", _find_fullscreen_candidates)

    def _register_message_receiver(this, args):
        if len(args) < 3:
            raise TjsRuntimeError("Window.registerMessageReceiver requires three arguments")
        mode = _input_integer(args[0])
        pointer, userdata = (_window_message_pointer(value) for value in args[1:3])
        receivers = this.get("_message_receivers")
        if receivers is None:
            receivers = {}
            this.set("_message_receivers", receivers)
        if mode == 0:
            receivers.setdefault(pointer, userdata)
            hook = getattr(storage, "set_window_message_dispatch", None)
            if this is backend.main_window and hook is not None:
                hook(lambda message, wparam, lparam: _dispatch_window_message(this, message, wparam, lparam))
        elif mode == 1:
            receivers.pop(pointer, None)

    def _window_message_pointer(value):
        if value is not None and not isinstance(value, (int, float, str)):
            raise TjsRuntimeError("Cannot convert the value to an Integer")
        return to_int(value)

    def _dispatch_window_message(this, message, wparam, lparam):
        if this.invalid:
            return None
        result = None
        for pointer, userdata in tuple(this.get("_message_receivers").items()):
            callback = backend.window_message_callbacks.get(pointer)
            if callback is not None:
                try:
                    value = callback(message, wparam, lparam, userdata)
                    if value is not None:
                        result = int(value)
                except Exception as error:
                    storage.log("Window message receiver failed: " + str(error))
        return result

    cls.methods["registerMessageReceiver"] = _fn("registerMessageReceiver", _register_message_receiver)
    cls.properties["menu"] = (_fn("getMenu", lambda t, a: t.get("_window_menu")), None)
    cls.properties["hintDelay"] = (
        _fn("getHintDelay", lambda t, a: t.props.get("hintDelay", 500)),
        _fn("setHintDelay", lambda t, a: t.set("hintDelay", _input_integer(a[0]))),
    )

    def _set_default_ime_mode(this, args):
        # The Win32 default-mode setter validates the value without applying it.
        _input_integer(args[0])

    cls.properties["imeMode"] = (
        _fn("getDefaultImeMode", lambda t, a: KRKRZ_CONSTANTS["imClose"]),
        _fn("setDefaultImeMode", _set_default_ime_mode),
    )

    def _set_focused_layer(this, args):
        layer = args[0]
        if layer is None:
            layer = NULL
        if layer is not NULL and not interp.binop("T_INSTANCEOF", layer, interp.get_global("Layer")):
            raise TjsRuntimeError("Window.focusedLayer requires a Layer or null")
        backend.focus_layer(layer, window=this)

    def _main_window(this, args):
        main = backend.main_window
        return main if main is not None and not main.invalid else NULL

    cls.properties["focusedLayer"] = (_fn("getFocusedLayer", lambda t, a: t.get("focusedLayer")),
                                     _fn("setFocusedLayer", _set_focused_layer))
    cls.properties["mainWindow"] = (_fn("getMainWindow", _main_window), None)
    cls.methods["update"] = _fn("update", lambda t, a: backend.redraw_window(t))

    def _get_primary_layer(this, args):
        layer = _window_primary_layer(this)
        if layer is None:
            raise TjsRuntimeError("Window has no primary layer")
        return layer

    cls.properties["primaryLayer"] = (_fn("getPrimaryLayer", _get_primary_layer), None)

    def _add(this, args):
        child = _arg(args, 0)
        children = this.get("children")
        if child is not None and isinstance(children, TjsArray):
            children.items.append(child)
            child.set("window", this)
        return None

    def _remove(this, args):
        child = _arg(args, 0)
        children = this.get("children")
        if isinstance(children, TjsArray) and child in children.items:
            children.items.remove(child)
        return None

    def _close(this, args):
        if this.get("_closed") or this.get("_closing"):
            return
        this.set("_closing", True)
        this.set("_can_close", True)
        try:
            query = interp.get_member(this, "onCloseQuery")
            if hasattr(query, "call"):
                query.call(interp, this, [True])
            if this.get("_can_close"):
                this.set("_closed", True)
                if this is backend.main_window:
                    interp.invalidate(this)
                else:
                    this.set("visible", False)
                    this.get("_touch_state").clear()
                    this.set("focusedLayer", NULL)
        finally:
            this.set("_closing", False)

    def _close_query(this, args):
        if this.get("_closing"):
            this.set("_can_close", to_bool(_arg(args, 0, True)))

    cls.methods["add"] = _fn("add", _add)
    cls.methods["remove"] = _fn("remove", _remove)
    cls.methods["close"] = _fn("close", _close)

    def _set_inner_size(this, args):
        _set_size(this, args)
        size = this.get("width"), this.get("height")
        this.set("innerWidth", size[0])
        this.set("innerHeight", size[1])
        resize = getattr(getattr(backend, "storage", None), "set_window_client_size", None)
        if this is backend.main_window and resize is not None and min(size) > 0:
            if resize(size, initial=getattr(backend, "root", None) is None):
                this.set("_client_view_size", size)
        backend.redraw_layers()

    def _set_size(this, args):
        if len(args) < 2:
            raise TjsRuntimeError("Window size requires width and height")
        width, height = _bounded_size(this, *map(_window_int, args[:2]))
        this.set("width", width)
        this.set("height", height)

    def _window_int(value):
        if value is not None and not isinstance(value, (int, float, str)):
            raise TjsRuntimeError("Window geometry requires a numeric value")
        return ((to_int(value) + 0x80000000) & 0xffffffff) - 0x80000000

    def _windowed(this):
        if not supports_desktop_host():
            return
        # Ren'Py can restore fullscreen before the script creates its window.
        # The script sets its initial windowed geometry before it shows the window.
        if (this.get("visible") or this.get("_fullscreen")) and backend.window_fullscreen(this):
            raise TjsRuntimeError("Cannot change window geometry in fullscreen mode")

    def _set_inner_sunken(this, args):
        value = _native_bool(args[0])
        if backend.window_fullscreen(this):
            # A stored host preference can be fullscreen before the game's first show.
            if this.get("visible") or this.get("_fullscreen"):
                raise TjsRuntimeError("Cannot change window geometry in fullscreen mode")
        elif this is backend.main_window:
            apply_edge = getattr(storage, "set_window_client_edge", None)
            if apply_edge is not None:
                apply_edge(value)
        this.set("_inner_sunken", value)
        backend.redraw_window(this)

    def _set_show_scroll_bars(this, args):
        this.set("_show_scroll_bars", _native_bool(args[0]))
        if not this.get("_show_scroll_bars"):
            this.delete("_legacy_scroll")
        backend.redraw_window(this)

    cls.properties["innerSunken"] = (
        _fn("getInnerSunken", lambda t, a: int(not backend.window_fullscreen(t) and t.get("_inner_sunken"))),
        _fn("setInnerSunken", _set_inner_sunken),
    )
    cls.properties["showScrollBars"] = (
        _fn("getShowScrollBars", lambda t, a: t.get("_show_scroll_bars")),
        _fn("setShowScrollBars", _set_show_scroll_bars),
    )

    def _bounds(this, kind):
        return this.props.get(kind + "Width", 0), this.props.get(kind + "Height", 0)

    def _bounded_size(this, width, height):
        minimum, maximum = _bounds(this, "min"), _bounds(this, "max")
        result = []
        for size, lower, upper in zip((width, height), minimum, maximum):
            if upper > 0:
                size = min(size, upper)
            if lower > 0:
                size = max(size, lower)
            result.append(size)
        return tuple(result)

    def _set_size_bound(this, args, kind):
        if len(args) < 2:
            raise TjsRuntimeError("Window size limits require width and height")
        values = tuple(map(_window_int, args[:2]))
        _windowed(this)
        this.set(kind + "Width", values[0])
        this.set(kind + "Height", values[1])
        old_size = this.get("width"), this.get("height")
        _set_size(this, old_size)
        for axis, old in zip(("Width", "Height"), old_size):
            change = this.get(axis.lower()) - old
            if change:
                prop = "inner" + axis
                this.set(prop, max(1, this.get(prop) + change))
        if this is backend.main_window and set_size_limits is not None:
            set_size_limits(_bounds(this, "min"), _bounds(this, "max"))

    for kind in ("min", "max"):
        name = "set" + kind.title() + "Size"
        cls.methods[name] = _fn(name, lambda t, a, k=kind: _set_size_bound(t, a, k))
        for index, axis in enumerate(("Width", "Height")):
            key = kind + axis

            def _set_bound_dimension(this, args, k=kind, i=index):
                values = list(_bounds(this, k))
                values[i] = args[0]
                _set_size_bound(this, values, k)

            cls.properties[key] = (_fn("(getter)", lambda t, a, p=key: t.props.get(p, 0)),
                                   _fn("(setter)", _set_bound_dimension))

    def _set_zoom(this, args):
        if len(args) < 2:
            raise TjsRuntimeError("Window.setZoom requires a numerator and denominator")
        numer, denom = map(to_int, args[:2])
        if not numer and not denom:
            raise TjsRuntimeError("Window zoom cannot be 0/0")
        divisor, remainder = numer, denom
        # C++ uses a remainder with the dividend's sign.
        while remainder:
            sign = -1 if divisor < 0 else 1
            divisor, remainder = remainder, sign * (abs(divisor) % abs(remainder))
        this.set("zoomNumer", numer // divisor)
        this.set("zoomDenom", denom // divisor)
        backend.redraw_layers()

    def _set_layer_pos(this, args):
        if len(args) < 2:
            raise TjsRuntimeError("Window.setLayerPos requires x and y")
        x, y = map(to_int, args[:2])
        if (x, y) != (this.get("layerLeft"), this.get("layerTop")):
            this.set("layerLeft", x)
            this.set("layerTop", y)
            backend.redraw_layers()

    def _set_pos(this, args):
        if len(args) < 2:
            raise TjsRuntimeError("Window.setPos requires x and y")
        position = tuple(map(_window_int, args[:2]))
        _windowed(this)
        if this is backend.main_window and set_position is not None:
            set_position(position)
        this.set("left", position[0])
        this.set("top", position[1])

    def _window_pos(this):
        if this is backend.main_window and get_position is not None:
            position = get_position()
            if position is not None:
                this.set("left", position[0])
                this.set("top", position[1])
        return this.props.get("left", 0), this.props.get("top", 0)

    for index, key in enumerate(("left", "top")):
        def _set_position_axis(this, args, axis=index):
            position = list(_window_pos(this))
            position[axis] = args[0]
            _set_pos(this, position)

        cls.properties[key] = (_fn("(getter)", lambda t, a, i=index: _window_pos(t)[i]),
                               _fn("(setter)", _set_position_axis))

    for index, key in enumerate(("displayOrientation", "displayRotate")):
        def _get_orientation(this, args, i=index):
            if get_display_metrics is not None:
                return get_display_metrics()[i]
            width, height = get_screen_size()
            return (1 if width < height else 2 if width > height else 0) if i == 0 else 0

        cls.properties[key] = (_fn("(getter)", _get_orientation), None)

    def _show(this, args):
        this.set("visible", True)
        this.set("_closed", False)
        backend.apply_window_cursor_state(this)
        return None

    def _hide(this, args):
        this.set("visible", False)
        this.get("_touch_state").clear()
        backend.apply_window_cursor_state(this, active=False)
        return None

    def _show_modal(this, args):
        show = getattr(backend, "show_modal_window", None)
        if show is not None:
            _show(this, [])
            try:
                show(this)
            finally:
                _hide(this, [])

    cls.methods["setInnerSize"] = _fn("setInnerSize", _set_inner_size)
    cls.methods["setSize"] = _fn("setSize", _set_size)
    cls.methods["setZoom"] = _fn("setZoom", _set_zoom)
    cls.methods["setLayerPos"] = _fn("setLayerPos", _set_layer_pos)
    for index, key in enumerate(("width", "height")):
        def _set_dimension(this, args, axis=index):
            size = [this.get("width"), this.get("height")]
            size[axis] = args[0]
            _set_size(this, size)

        cls.properties[key] = (_fn("(getter)", lambda t, a, p=key: t.get(p)),
                               _fn("(setter)", _set_dimension))
    for index, key in enumerate(("innerWidth", "innerHeight")):
        def _set_inner_dimension(this, args, axis=index):
            size = [this.get("innerWidth"), this.get("innerHeight")]
            size[axis] = args[0]
            _set_inner_size(this, size)

        cls.properties[key] = (_fn("(getter)", lambda t, a, prop=key: t.get(prop)),
                               _fn("(setter)", _set_inner_dimension))
    for index, key in enumerate(("layerLeft", "layerTop")):
        def _set_layer_part(this, args, part=index):
            values = [this.get("layerLeft"), this.get("layerTop")]
            values[part] = args[0]
            _set_layer_pos(this, values)

        cls.properties[key] = (_fn("(getter)", lambda t, a, prop=key: t.get(prop)),
                               _fn("(setter)", _set_layer_part))
    for index, key in enumerate(("zoomNumer", "zoomDenom")):
        def _set_zoom_part(this, args, part=index):
            values = [this.get("zoomNumer"), this.get("zoomDenom")]
            values[part] = args[0]
            _set_zoom(this, values)

        cls.properties[key] = (_fn("(getter)", lambda t, a, prop=key: t.get(prop)),
                               _fn("(setter)", _set_zoom_part))
    cls.methods["setPos"] = _fn("setPos", _set_pos)
    cls.methods["show"] = _fn("show", _show)
    cls.methods["hide"] = _fn("hide", _hide)
    cls.methods["showModal"] = _fn("showModal", _show_modal)

    def _set_window_option(this, args, prop, action, convert):
        value = convert(args[0])
        if prop == "borderStyle":
            _windowed(this)
        this.set(prop, int(value))
        apply = getattr(storage, action, None)
        if this is backend.main_window and apply is not None:
            if prop != "borderStyle" or 0 <= value <= 5:
                apply(value)
                if prop == "borderStyle" and set_size_limits is not None:
                    set_size_limits(_bounds(this, "min"), _bounds(this, "max"))

    for key, default, action, convert in (
        ("borderStyle", 2, "set_window_border_style", _window_int),
        ("focusable", 1, "set_window_focusable", lambda value: bool(_window_int(value))),
        ("stayOnTop", 0, "set_window_stay_on_top", to_bool),
    ):
        cls.fields[key] = default
        cls.properties[key] = (
            _fn("(getter)", lambda t, a, p=key: t.get(p)),
            _fn("(setter)", lambda t, a, p=key, fn=action, cast=convert:
                _set_window_option(t, a, p, fn, cast)),
        )

    def _bring_to_front(this, args):
        _show(this, [])
        raise_window = getattr(storage, "raise_window", None)
        if this is backend.main_window and raise_window is not None:
            raise_window()

    cls.methods["bringToFront"] = _fn("bringToFront", _bring_to_front)

    def _set_title(this, a):
        title = to_str(_arg(a, 0, ""))
        this.set("title", title)
        if this is backend.main_window:
            set_caption = getattr(getattr(backend, "storage", None), "set_window_caption", None)
            if set_caption is not None:
                set_caption(title)
        return None

    def _set_mouse_cursor(this, a):
        this.set("mouseCursor", to_int(_arg(a, 0, 0)))
        return None

    def _hide_mouse_cursor(this, args):
        backend.set_window_cursor_state(this, 1)

    cls.fields["mouseCursorState"] = 0
    cls.properties["mouseCursorState"] = (
        _fn("(getter)", lambda t, a: t.get("mouseCursorState")),
        _fn("(setter)", lambda t, a: backend.set_window_cursor_state(t, _window_int(a[0]))),
    )

    def _set_fullscreen(this, a):
        enabled = to_bool(_arg(a, 0, False))
        if this is backend.main_window:
            switch = getattr(getattr(backend, "storage", None), "set_fullscreen", None)
            if switch is not None:
                switch(enabled)
        this.set("_fullscreen", enabled)

    cls.methods["setTitle"] = _fn("setTitle", _set_title)
    cls.properties["caption"] = (_fn("(getter)", lambda t, a: t.get("title")), _fn("(setter)", _set_title))
    cls.methods["setMouseCursor"] = _fn("setMouseCursor", _set_mouse_cursor)
    cls.methods["hideMouseCursor"] = _fn("hideMouseCursor", _hide_mouse_cursor)

    def _mouse_velocity(this, args):
        if len(args) < 3:
            raise TjsRuntimeError("Window.getMouseVelocity requires three arguments")
        return _write_pointer_velocity(args, 0, this.get("_mouse_velocity"))

    def _touch_velocity(this, args):
        if len(args) < 4:
            raise TjsRuntimeError("Window.getTouchVelocity requires a touch ID and three outputs")
        touch_id = _touch_number(args[0], to_int) & 0xffffffff
        tracker = this.get("_touch_state").velocities.get(touch_id)
        return _write_pointer_velocity(args, 1, tracker)

    def _touch_point(this, args):
        if not args:
            raise TjsRuntimeError("Window.getTouchPoint requires a touch point index")
        index = ((_touch_number(args[0], to_int) + 0x80000000) & 0xffffffff) - 0x80000000
        points = this.get("_touch_state").active_points()
        if index >= len(points):
            raise TjsRuntimeError("Invalid touch point index")
        result = TjsObject()
        if index < 0:
            result.props.update(startX=0.0, startY=0.0, x=0.0, y=0.0, ID=0.0)
        else:
            point = points[index]
            result.props.update(startX=point.start_x, startY=point.start_y, x=point.x, y=point.y, ID=float(point.id))
        return result

    def _get_enable_touch(this, args):
        state = this.get("_touch_state")
        return int(state.available and state.enabled)

    def _enable_touch(this, args):
        state = this.get("_touch_state")
        state.enabled = bool(_touch_number(args[0], to_int) & 0xffffffff)
        if not state.enabled:
            state.clear()

    cls.properties["enableTouch"] = (_fn("getEnableTouch", _get_enable_touch),
                                     _fn("setEnableTouch", _enable_touch))
    cls.properties["touchPointCount"] = (
        _fn("getTouchPointCount", lambda t, a: len(t.get("_touch_state").active_points())), None,
    )
    for prop, attr in (("touchScaleThreshold", "scale_threshold"), ("touchRotateThreshold", "rotate_threshold")):
        cls.properties[prop] = (
            _fn("get" + prop, lambda t, a, key=attr: getattr(t.get("_touch_state"), key)),
            _fn("set" + prop, lambda t, a, key=attr:
                setattr(t.get("_touch_state"), key, float(_touch_number(a[0], to_num)))),
        )
    cls.methods["getTouchPoint"] = _fn("getTouchPoint", _touch_point)
    cls.methods["getTouchVelocity"] = _fn("getTouchVelocity", _touch_velocity)

    cls.methods["getMouseVelocity"] = _fn("getMouseVelocity", _mouse_velocity)
    cls.methods["resetMouseVelocity"] = _fn("resetMouseVelocity", lambda t, a: backend.reset_mouse_velocity(t))
    cls.methods["setFullScreen"] = _fn("setFullScreen", _set_fullscreen)
    cls.properties["fullScreen"] = (
        _fn("getFullScreen", lambda t, a: int(backend.window_fullscreen(t))),
        cls.methods["setFullScreen"],
    )
    cls.methods["onCloseQuery"] = _fn("onCloseQuery", _close_query)

    def _post_input_event(this, args):
        if not args:
            raise TjsRuntimeError("Window.postInputEvent requires an event name")
        name = to_str(args[0])
        params = _arg(args, 1, NULL)
        if not isinstance(params, TjsObject):
            raise TjsRuntimeError("Window.postInputEvent parameters must be an Object")
        if this.get("_closed"):
            return
        if name not in ("onKeyDown", "onKeyUp", "onKeyPress"):
            raise TjsRuntimeError("Unknown input event: " + name)
        if params is NULL:
            raise TjsRuntimeError("Window.postInputEvent requires event parameters")

        def read(field):
            missing = object()
            value = interp.get_member(params, field, missing=missing)
            if value is missing:
                if type(params) is TjsObject and params.cls is None:
                    return 0
                raise TjsRuntimeError("Window.postInputEvent requires " + field)
            return to_int(value)

        key = read("key") & 0xffff
        if name == "onKeyPress":
            # Win32 posts a signed, single-byte character widened to a WORD.
            key &= 0xff
            if not key:
                return
            event_args = [chr(key if key < 128 else key + 0xff00)]
        else:
            shift = read("shift")
            if name == "onKeyUp":
                # OnKeyUp reconstructs the modifier flags and adds current mouse buttons.
                shift &= 7
                get_key_state = getattr(getattr(backend, "storage", None), "get_key_state", None)
                if get_key_state is not None:
                    for vk, flag in ((1, 8), (2, 16), (4, 32)):
                        if get_key_state(vk):
                            shift |= flag
            else:
                shift = ((shift + 0x80000000) & 0xffffffff) - 0x80000000
            event_args = [key, shift]

        def deliver():
            system = interp.get_global("System")
            if (this.invalid or this.get("_closed") or not to_bool(this.get("visible"))
                    or (system is not None and to_bool(system.get("eventDisabled")))):
                return
            interp.get_member(this, name).call(interp, this, event_args)
            if this.invalid or this.get("_closed") or (system is not None and to_bool(system.get("eventDisabled"))):
                return
            focused = this.get("focusedLayer")
            if isinstance(focused, TjsObject) and not focused.invalid:
                interp.get_member(focused, name).call(interp, focused, [*event_args, 1])

        backend.schedule(0, deliver)

    cls.methods["postInputEvent"] = _fn("postInputEvent", _post_input_event)

    events = {
        "onActivate": (), "onDeactivate": (), "onResize": (), "onPopupHide": (),
        "onDisplayRotate": ("orientation", "angle", "bpp", "width", "height"),
        "onMouseEnter": (), "onMouseLeave": (), "onClick": ("x", "y"),
        "onDoubleClick": ("x", "y"), "onMouseMove": ("x", "y", "shift"),
        "onMouseDown": ("x", "y", "button", "shift"), "onMouseUp": ("x", "y", "button", "shift"),
        "onMouseWheel": ("shift", "delta", "x", "y"), "onFileDrop": ("files",),
        "onKeyDown": ("key", "shift"), "onKeyUp": ("key", "shift"), "onKeyPress": ("key",),
        **TOUCH_EVENTS,
    }
    for ev, fields in events.items():
        cls.methods[ev] = _fn(ev, lambda t, a, name=ev, keys=fields: _input_action(interp, t, t, name, keys, a))

    cls.fields.update({"width": 640, "height": 480, "visible": 0,
                       "title": "", "mouseCursor": 0})
    return cls


# ============================================================================
# Timer
# ============================================================================


def _init_action(this, args):
    owner = _arg(args, 0)
    if owner not in (NULL, None) and not (isinstance(owner, TjsObject) or hasattr(owner, "call")):
        raise TjsRuntimeError("Event action owner must be an object")
    name = _arg(args, 1)
    this.set("callback", owner)
    this.set("_action_name", "action" if name is None else to_str(name))
    this.set("mode", 0)


def _event_action(interp, this, name, *, deliver=None):
    owner = this.get("callback")
    action = this.get("_action_name")
    callback = interp.get_member(owner, action) if action and isinstance(owner, TjsObject) and owner is not NULL else owner
    if hasattr(callback, "call"):
        event = TjsObject()
        event.set("type", name)
        event.set("target", this)
        context = owner if isinstance(owner, TjsObject) else this
        if deliver is None:
            callback.call(interp, context, [event])
        else:
            deliver(callback, context, [event])


def _inactive_scenario_event(backend, event, *properties):
    kag = getattr(backend, "kag", None)
    active = kag.get("conductor") if kag is not None else None
    if active is None:
        return False
    for name in ("mainConductor", "extraConductor"):
        conductor = kag.get(name)
        if conductor is not None and conductor is not active:
            if any(conductor.get(prop) is event for prop in properties):
                return True
    return False


def make_timer_class(interp, backend):
    cls = NativeClass("Timer")
    scheduled_action = None
    tracked_tokens = WeakKeyDictionary()

    def _invalidate_registration(timer):
        token = tracked_tokens.pop(timer, None)
        prediction = backend.callback_image_prediction
        if token is not None and prediction is not None:
            prediction.invalidate(token)

    cls.methods["finalize"] = _fn("finalize", lambda t, a: _invalidate_registration(t))

    def _run_scheduled(timer, generation, callback, context, args):
        prediction = backend.callback_image_prediction
        owner = getattr(callback, "this", context)
        token = ("timer", ref(timer), generation, id(getattr(callback, "func", callback)), id(owner))
        if tracked_tokens.get(timer) != token:
            _invalidate_registration(timer)
            tracked_tokens[timer] = token
        prediction.run(token, callback.call, interp, context, args)

    def _on_timer(this, args):
        nonlocal scheduled_action
        if scheduled_action is not None and scheduled_action[0] is this:
            _, generation = scheduled_action
            scheduled_action = None
            _event_action(interp, this, "onTimer",
                          deliver=lambda callback, context, event: _run_scheduled(this, generation,
                                                                                  callback, context, event))
        else:
            _event_action(interp, this, "onTimer")

    default_callback = _fn("onTimer", _on_timer)

    def ctor(this, args):
        _init_action(this, args)
        this.set("interval", 1000 / 65536)
        this.set("capacity", 6)
        this.set("enabled", False)
        this.set("_enabled", False)
        this.set("_generation", 0)
        return None

    cls.methods["Timer"] = _fn("Timer", ctor)

    def _fire(this, args, *, scheduled_generation=None):
        nonlocal scheduled_action
        if not (to_bool(this.get("_enabled")) or to_bool(this.get("enabled"))):
            return None
        if _inactive_scenario_event(backend, this, "timer", "timeOutTimer"):
            return None
        try:
            import time as _t
            this.set("_last_fire", _t.time())
        except Exception:
            pass
        cb = interp.get_member(this, "onTimer")
        if hasattr(cb, "call"):
            if scheduled_generation is None or backend.callback_image_prediction is None:
                cb.call(interp, this, [])
            elif getattr(cb, "func", cb) is default_callback:
                previous = scheduled_action
                scheduled_action = this, scheduled_generation
                try:
                    cb.call(interp, this, [])
                finally:
                    if scheduled_action is not None:
                        _invalidate_registration(this)
                    scheduled_action = previous
            else:
                _run_scheduled(this, scheduled_generation, cb, this, [])
        elif scheduled_generation is not None:
            _invalidate_registration(this)
        return None

    def _get_enabled(this, args):
        if to_bool(this.get("_enabled")):
            return True
        return to_bool(this.get("enabled"))

    def _set_enabled(this, args):
        value = to_bool(_arg(args, 0, False))
        if value == to_bool(this.get("_enabled")):
            return
        this.set("_enabled", value)
        this.set("enabled", value)
        _invalidate_registration(this)
        gen = to_int(this.get("_generation")) + 1
        this.set("_generation", gen)
        if value:
            _schedule(this, gen)
        return None

    def _schedule(this, gen):
        interval = this.get("interval")
        if not interval or this.invalid:
            return

        def _cb():
            if this.invalid or not to_bool(this.get("_enabled")) or to_int(this.get("_generation")) != gen:
                return
            if _inactive_scenario_event(backend, this, "timer", "timeOutTimer"):
                # A due timeout remains pending until its scenario is active again.
                backend.schedule(20, _cb)
                return
            try:
                try:
                    _fire(this, [], scheduled_generation=gen)
                except Exception as _e:
                    # An exception in a script callback must leave the timer chain intact.
                    try:
                        backend.log("timer cb exception: %r" % (_e,))
                    except Exception:
                        pass
            finally:
                try:
                    if to_bool(this.get("_enabled")) and to_int(this.get("_generation")) == gen:
                        _schedule(this, gen)
                except Exception:
                    pass

        backend.schedule(interval, _cb)

    def _get_interval(this, args):
        return this.get("interval")

    def _set_interval(this, args):
        interval = to_num(args[0]) * 65536
        if not math.isfinite(interval) or not -(1 << 63) <= interval < (1 << 63):
            raise TjsRuntimeError("Timer interval is out of range")
        interval = (int(interval + 0.5) & ((1 << 64) - 1)) / 65536
        if this.get("interval") == interval:
            return
        this.set("interval", interval)
        # Reschedule immediately when the interval changes to preserve text pacing.
        if to_bool(this.get("_enabled")):
            _invalidate_registration(this)
            gen = to_int(this.get("_generation")) + 1
            this.set("_generation", gen)
            _schedule(this, gen)
        return None

    cls.methods["fire"] = _fn("fire", _fire)
    cls.methods["onTimer"] = default_callback
    cls.methods["setEnabled"] = _fn("setEnabled", _set_enabled)
    cls.properties["enabled"] = (
        _fn("(getter)", _get_enabled),
        _fn("(setter)", _set_enabled),
    )
    cls.properties["interval"] = (
        _fn("(getter)", _get_interval),
        _fn("(setter)", _set_interval),
    )
    for key in ("mode", "capacity"):
        cls.properties[key] = (_fn("(getter)", lambda t, a, name=key: t.get(name)),
                               _fn("(setter)", lambda t, a, name=key: t.set(name, to_int(a[0]))))
    return cls


# ============================================================================
# AsyncTrigger
# ============================================================================


def make_async_trigger_class(interp, backend):
    cls = NativeClass("AsyncTrigger")
    cls.methods["finalize"] = _fn("finalize", lambda t, a: None)

    def ctor(this, args):
        if not args:
            raise TjsRuntimeError("AsyncTrigger requires an action owner")
        _init_action(this, args)
        this.set("cached", True)
        this.set("_pending", {})
        return None

    cls.methods["AsyncTrigger"] = _fn("AsyncTrigger", ctor)

    def _trigger(this, args):
        pending = this.get("_pending")
        if this.get("cached"):
            pending.clear()
        token = object()
        pending[token] = True

        def _deliver():
            if this.invalid or token not in pending:
                return
            if _inactive_scenario_event(backend, this, "oneshot"):
                backend.schedule(20, _deliver)
                return
            pending.pop(token)
            # The scenario timer and its oneshot share the same conductor.
            kag = getattr(backend, "kag", None)
            co = kag.get("conductor") if kag is not None else None
            if co is not None and co.get("oneshot") is this:
                if to_int(co.get("status")) != 1 and co.get("pending") is None:
                    return
                timer = co.get("timer")
                if timer is not None and to_bool(timer.get("enabled")) and to_num(timer.get("interval")) > 0:
                    return
            callback = interp.get_member(this, "onFire")
            if hasattr(callback, "call"):
                callback.call(interp, this, [])

        backend.trigger(_deliver, this.get("mode"))

    def _cancel(this, args):
        this.get("_pending").clear()

    def _fire(this, args):
        if this.get("_pending") and not this.invalid:
            _cancel(this, [])
            _event_action(interp, this, "onFire")

    def _set_option(this, args, key, convert):
        value = convert(args[0])
        if this.get(key) != value:
            this.set(key, value)
            _cancel(this, [])

    cls.methods["trigger"] = _fn("trigger", _trigger)
    cls.methods["cancel"] = _fn("cancel", _cancel)
    cls.methods["fire"] = _fn("fire", _fire)
    cls.methods["onFire"] = _fn("onFire", lambda t, a: _event_action(interp, t, "onFire"))
    for key, convert in (("cached", to_bool), ("mode", to_int)):
        cls.properties[key] = (_fn("(getter)", lambda t, a, name=key: t.get(name)),
                               _fn("(setter)", lambda t, a, name=key, conv=convert:
                                   _set_option(t, a, name, conv)))
    return cls


# ============================================================================
# Audio bindings.
# ============================================================================


class _WaveFlags(TjsObject):
    def __init__(self):
        super().__init__()
        self.reset()
        self.props["count"] = 16
        self.props["reset"] = _fn("reset", lambda t, a: self.reset())
        self.props["finalize"] = _fn("finalize", lambda t, a: None)

    def reset(self):
        self.props.update({str(index): 0 for index in range(16)})

    def snapshot(self):
        return tuple(self.props.get(str(index), 0) for index in range(16))

    def set(self, name, value):
        name = to_str(name)
        if name == "count":
            raise TjsRuntimeError("WaveSoundBuffer.flags.count is read-only")
        if name.isascii() and name.isdecimal() and int(name) < 16:
            value = max(0, min(9999, to_int(value)))
        super().set(name, value)


def _apply_wave_flag_label(flags, label):
    if (edit := wave_flag_edit(label, flags.get)) is not None:
        flags.set(*edit)


def _reset_wave_cursor(buffer, position=0):
    rate = buffer.get("_source_rate") or 0
    buffer.set("_wave_cursor", round(position * rate / 1000))
    buffer.set("_wave_token", object())


_PHASE_VOCODER_DEFAULTS = {"window": 4096, "overlap": 0, "pitch": 1.0, "time": 1.0}


def _make_phase_vocoder_class(interfaces):
    cls = NativeClass("PhaseVocoder")
    handles = count(1)

    def construct(this, args):
        handle = next(handles)
        interfaces[handle] = this
        this.set("_interface", handle)
        this.props.update(_PHASE_VOCODER_DEFAULTS)

    def set_value(this, args, field):
        if field in ("window", "overlap"):
            value = _media_int(args[0])
            if field == "window" and (not 64 <= value <= 32768 or value & (value - 1)):
                raise TjsRuntimeError("PhaseVocoder window must be a power of two from 64 to 32768")
            if field == "overlap" and value not in (0, 2, 4, 8, 16, 32):
                raise TjsRuntimeError("PhaseVocoder overlap must be 0 or a power of two from 2 to 32")
        else:
            value = _single_real(args[0])
        this.set(field, value)

    cls.methods["PhaseVocoder"] = _fn("PhaseVocoder", construct)
    cls.methods["finalize"] = _fn("finalize", lambda t, a: None)
    cls.properties["interface"] = (_fn("getInterface", lambda t, a: t.get("_interface")), None)
    for field in _PHASE_VOCODER_DEFAULTS:
        cls.properties[field] = (
            _fn("(getter)", lambda t, a, key=field: t.get(key)),
            _fn("(setter)", lambda t, a, key=field: set_value(t, a, key)),
        )
    return cls


def _wave_time_scale(buffer):
    prepared = buffer.get("_wave_active_pcm")
    return prepared.scale if prepared is not None else 1.0


def make_sound_buffer_class(interp, backend, name):
    native_wave = name == "WaveSoundBuffer"
    cls = NativeClass(name, strict_member_reads=native_wave)
    if native_wave:
        interfaces = WeakValueDictionary()
        cls.static_methods["PhaseVocoder"] = _make_phase_vocoder_class(interfaces)
    elif name == "MIDISoundBuffer":
        def midi_out(this, args):
            if not args or not isinstance(args[0], bytes):
                raise TjsRuntimeError("MIDISoundBuffer.midiOut requires a MIDI message Octet")
            if len(args[0]) > MAX_INIT_BYTES:
                raise TjsRuntimeError("MIDISoundBuffer.midiOut MIDI message is too large")
            backend.midi_initialization = args[0]

        cls.static_methods["midiOut"] = _fn("midiOut", midi_out)

    def _cancel_preparation(this):
        cancel = this.get("_wave_preparation")
        if cancel is not None:
            cancel.set()
            this.set("_wave_preparation", None)

    def _clear_chain(this):
        for filter_object in this.get("_wave_chain") or ():
            filter_object.delete("_source")
        this.set("_wave_chain", ())
        this.set("_wave_prepared", None)
        this.set("_wave_active_pcm", None)
        _clear_wave_vis_pcm(this)

    def _invalidate(this):
        _cancel_preparation(this)
        channel = this.get("_channel")
        if channel and backend.audio_buffers.get(channel) is this:
            backend.stop_audio(channel)
        _reset_wave_cursor(this)
        _clear_chain(this)

    def _build_chain(this):
        chain = []
        for candidate in this.get("_wave_filters").items:
            if candidate is None or candidate is NULL or getattr(candidate, "invalid", False):
                continue
            if interp.type_name(candidate) != "Object":
                raise TjsRuntimeError("WaveSoundBuffer filter must be an Object")
            missing = object()
            interface = interp.get_member(candidate, "interface", missing=missing)
            if interface is missing:
                continue
            filter_object = interfaces.get(interface) if isinstance(interface, int) else None
            if filter_object is None:
                raise TjsRuntimeError("Unknown WaveSoundBuffer filter interface")
            source = filter_object.get("_source")
            if filter_object in chain or (source is not None and source() is not None):
                raise TjsRuntimeError("Cannot connect a filter to multiple WaveSoundBuffers at once")
            chain.append(filter_object)
        source = ref(this)
        for filter_object in chain:
            filter_object.set("_source", source)
        this.set("_wave_chain", tuple(chain))
        return chain

    def _uses_music_mixer(buffer_class):
        return (buffer_class.name in {"KAGSoundBuffer", "KAGWaveSoundBuffer", "KAGMIDISoundBuffer",
                                     "KAGCDDASoundBuffer", "MIDISoundBuffer", "CDDASoundBuffer"}
                or any(_uses_music_mixer(base) for base in buffer_class.bases))

    def _channel(this):
        # Assign independent channels so simultaneous sound and music buffers do not replace one another.
        ch = this.get("_channel")
        if ch:
            return ch
        pool = "bgm" if _uses_music_mixer(this.cls or cls) else "se"
        ch = backend.alloc_audio_channel(pool)
        this.set("_channel", ch)
        return ch

    def _volume_value(value):
        return max(0, min(100000, to_int(value)))

    def ctor(this, args):
        if native_wave:
            if not args:
                raise TjsRuntimeError("WaveSoundBuffer requires an action owner")
            owner = args[0]
            if interp.type_name(owner) != "Object":
                raise TjsRuntimeError("WaveSoundBuffer action owner must be an Object")
            this.set("_action_owner", owner)
            this.set("_native_wave", True)
            this.set("_wave_pan_ready", False)
            this.set("_wave_xyz", (0.0, 0.0, 0.0))
            this.set("_wave_filters", TjsArray())
            this.set("_wave_vis_buffer", False)
            this._native_invalidate = _invalidate
        this.set("_name", "")
        this.set("_channel", "")
        this.set("_volume", 100000)
        this.set("_volume2", 100000)
        this.set("_pan", 0)
        this.set("_fade_token", None)
        this.set("frequency", 0)
        this.set("looping", False)
        this.set("_paused", False)
        this.set("status", "unload")
        if native_wave:
            this.set("bitsPerSample", 0)
            this.set("channels", 0)
        this.set("_wave_flags", _WaveFlags())
        this.set("_wave_labels", TjsObject())
        return None

    cls.methods[name] = _fn(name, ctor)

    def _open(this, args):
        if not args:
            raise TjsRuntimeError("WaveSoundBuffer.open requires a storage name")
        name = to_str(_arg(args, 0, ""))
        channel = this.get("_channel")
        if channel and backend.audio_buffers.get(channel) is this:
            _stop(this, [])
        if native_wave:
            _clear_chain(this)
            try:
                chain = _build_chain(this)
            except TjsRuntimeError:
                this.set("_name", "")
                this.set("_source_rate", 0)
                this.set("_wave_samples", 0)
                this.set("_wave_loop", None)
                this.set("_wave_labels", TjsObject())
                this.get("_wave_flags").reset()
                _reset_wave_cursor(this)
                this.set("channels", 0)
                this.set("bitsPerSample", 0)
                this.set("frequency", 0)
                _set_sound_status(interp, backend, this, "unload")
                raise
        this.set("_name", name)
        this.set("_seek_position", None)
        inspect_audio = getattr(backend, "audio_format", None)
        info = inspect_audio(name) if name and inspect_audio is not None else None
        read_loop = getattr(backend, "wave_loop", None)
        metadata = read_loop(name) if info is not None and read_loop is not None else None
        this.set("_wave_loop", metadata)
        this.set("_wave_samples", getattr(info, "samples", 0))
        this.set("_source_rate", info.rate if info is not None else 0)
        labels = TjsObject()
        if metadata is not None:
            for sample, label in metadata.labels:
                if label:
                    item = TjsObject()
                    item.props.update(name=label, samplePosition=sample, position=sample * 1000 // info.rate)
                    labels.set(label, item)
        this.set("_wave_labels", labels)
        this.get("_wave_flags").reset()
        _reset_wave_cursor(this)
        if info is not None:
            this.set("sampleRate", info.rate)
            this.set("frequency", info.rate)
            this.set("channels", info.channels)
            this.set("bitsPerSample", 32 if native_wave and chain else info.bits)
        else:
            this.set("frequency", 0)
            if native_wave:
                this.set("bitsPerSample", 0)
                this.set("channels", 0)
        _set_sound_status(interp, backend, this, "stop")
        return None

    def _start_playback(this, ch, prepared=None):
        this.set("_fade_token", None)
        _reset_wave_cursor(this, this.get("_seek_position") or 0)
        if native_wave and backend.wave_focus_mode:
            backend.refresh_wave_gain()
        this.set("_wave_active_pcm", prepared)
        ok = None
        loop_info = this.get("_wave_loop")
        play_linked = getattr(backend, "play_linked_audio", None)
        if loop_info is not None and loop_info.needs_link_player and play_linked is not None:
            ok = play_linked(ch, this, prepared)
        if ok is None:
            options = {"prepared": prepared} if prepared is not None else {}
            ok = backend.play_audio(
                ch, this.get("_name"), to_bool(this.get("looping")), backend.sound_gain(this), **options)
        if ok:
            if native_wave:
                this.set("_wave_pan_ready", True)
            backend.set_audio_pan(ch, this.get("_pan") / 100000.0)
            backend.set_audio_pause(ch, to_bool(this.get("_paused")))
            this.set("_started", False)
            this.set("_start_deadline", time.monotonic() + 2.0)
            backend.audio_buffers[ch] = this
        else:
            backend.stop_audio(ch)
        _set_sound_status(interp, backend, this, "play" if ok else "stop")
        return None

    def _play(this, args):
        name = this.get("_name")
        if not name or this.get("_wave_preparation") is not None:
            return
        ch = _channel(this)
        chain = this.get("_wave_chain")
        if not chain:
            return _start_playback(this, ch)
        settings = tuple(tuple(f.get(key) for key in _PHASE_VOCODER_DEFAULTS) for f in chain)
        previous = this.get("_wave_prepared")
        if previous is not None and previous[0] == settings:
            return _start_playback(this, ch, previous[1])
        if all(pitch == stretch == 1.0 for _, _, pitch, stretch in settings):
            return _start_playback(this, ch)
        prepare = getattr(backend, "prepare_wave_audio", None)
        if prepare is None:
            return _start_playback(this, ch)
        cancel = Event()
        this.set("_wave_preparation", cancel)
        backend.audio_buffers[ch] = this
        this.set("_started", False)
        _set_sound_status(interp, backend, this, "play")

        def ready(prepared, error):
            if cancel.is_set() or this.invalid or this.get("_wave_preparation") is not cancel:
                return
            this.set("_wave_preparation", None)
            if error is not None:
                backend.log("WaveSoundBuffer filter %r: %r" % (name, error))
            if prepared is not None:
                this.set("_wave_prepared", (settings, prepared))
            _start_playback(this, ch, prepared)

        if not cancel.is_set():
            prepare(name, settings, cancel, ready)

    def _stop(this, args):
        if this.get("status") == "unload":
            return
        _cancel_preparation(this)
        this.set("_wave_active_pcm", None)
        this.set("_fade_token", None)
        this.set("_seek_position", None)
        _reset_wave_cursor(this)
        ch = this.get("_channel")
        if ch:
            backend.stop_audio(ch)
        _set_sound_status(interp, backend, this, "stop")
        return None

    def _begin_fade(this, to, ms, stop_when_done=False):
        ch = _channel(this)
        token = object()
        now = time.monotonic()
        this.set("_fade_token", token)
        this.set("_fade_ramp", (now, now + ms / 1000.0, this.get("_volume"), to))
        backend.set_audio_volume(ch, backend.sound_gain(this, to), ms / 1000.0)

        def _done():
            if this.get("_fade_token") is not token:
                return
            this.set("_fade_token", None)
            if stop_when_done:
                _stop(this, [])
                return
            this.set("_volume", to)
            cb = this.get("onFadeCompleted")
            if hasattr(cb, "call"):
                try:
                    cb.call(interp, this, [])
                except Exception as e:
                    backend.log("onFadeCompleted: %r" % (e,))

        backend.schedule(ms, _done)

    def _fade(this, args):
        _begin_fade(this, _volume_value(_arg(args, 0, 0)), max(0, to_int(_arg(args, 1, 0))))

    def _fade_out_and_stop(this, args):
        _begin_fade(this, 0, max(0, to_int(_arg(args, 0, 0))), stop_when_done=True)

    def _stop_fade(this, args):
        if this.get("_fade_token") is not None:
            this.set("_fade_token", None)
            backend.set_audio_volume(this.get("_channel"), backend.sound_gain(this))

    cls.methods["open"] = _fn("open", _open)
    cls.methods["play"] = _fn("play", _play)
    cls.methods["stop"] = _fn("stop", _stop)
    cls.methods["fadeOutAndStop"] = _fn("fadeOutAndStop", _fade_out_and_stop)

    def _noop(this, args):
        return None

    def _status(this, args):
        status = this.get("status")
        if isinstance(status, str) and status:
            return status
        return "unload" if native_wave else "stop"

    cls.methods["fade"] = _fn("fade", _fade)
    cls.methods["stopFade"] = _fn("stopFade", _stop_fade)
    cls.methods["getStatus"] = _fn("getStatus", _status)
    for event, fields in (("onFadeCompleted", ()), ("onStatusChanged", ("status",)), ("onLabel", ("name",))):
        cls.methods[event] = _fn(event, lambda t, a, n=event, f=fields:
                                 _media_action(interp, t, a, t.get("_action_owner"), n, f))
    cls.properties["flags"] = (_fn("(getter)", lambda t, a: t.get("_wave_flags")), None)
    cls.properties["labels"] = (_fn("(getter)", lambda t, a: t.get("_wave_labels")), None)
    cls.fields.update({
        "status": "unload",
        "frequency": 0, "looping": False, "_paused": False,
        "sampleRate": 44100, "bitsPerSample": 16, "channels": 2,
    })

    def _set_vol(t, a, field="_volume"):
        t.set(field, _volume_value(_arg(a, 0, 100000)))
        t.set("_fade_token", None)
        if t.get("_channel"):
            backend.set_audio_volume(t.get("_channel"), backend.sound_gain(t))
        return None

    def _set_pan(t, a):
        value = max(-100000, min(100000, to_int(_arg(a, 0, 0))))
        if native_wave and value != t.get("_pan") and not t.get("_wave_pan_ready"):
            ratio = _single_real(value / 100000)
            x = _single_real(ratio * _single_real(ratio * 0.003))
            t.set("_wave_xyz", (math.copysign(x, ratio), _single_real(0.001), 0.0))
        t.set("_pan", value)
        if t.get("_channel"):
            backend.set_audio_pan(t.get("_channel"), value / 100000.0)
        return None

    def _set_freq(t, a):
        value = _arg(a, 0, 44100)
        t.set("frequency", _media_int(value) if native_wave else to_int(value))
        return None

    volume = _fn("getVolume", lambda t, a: t.get("_volume"))
    set_volume = _fn("setVolume", _set_vol)
    pan = _fn("getPan", lambda t, a: t.get("_pan"))
    set_pan = _fn("setPan", _set_pan)
    cls.methods["setVolume"] = set_volume
    cls.methods["getVolume"] = volume
    cls.methods["setPan"] = set_pan
    cls.methods["getPan"] = pan
    cls.properties["volume"] = (volume, set_volume)
    cls.properties["volume2"] = (_fn("(getter)", lambda t, a: t.get("_volume2")),
                                _fn("(setter)", lambda t, a: _set_vol(t, a, "_volume2")))
    cls.properties["pan"] = (pan, set_pan)
    cls.methods["setFrequency"] = _fn("setFrequency", _set_freq)
    cls.methods["getFrequency"] = _fn("getFrequency", lambda t, a: t.get("frequency"))
    def _get_time(t, total=False):
        pending = t.get("_seek_position")
        if pending is not None and not total:
            return int(pending)
        if total:
            rate = t.get("_source_rate")
            samples = t.get("_wave_samples")
            if rate and samples:
                return samples * 1000 // rate
        channel = t.get("_channel")
        if not channel:
            return 0
        return int(backend.audio_time(channel, total) / _wave_time_scale(t))

    def _set_position(t, args):
        position = max(0, to_int(_arg(args, 0, 0)))
        _seek_position(t, position)

    def _seek_position(t, position):
        seek = getattr(backend, "seek_sound_buffer", None)
        if seek is None:
            t.set("_seek_position", position)
        else:
            seek(t, position)

    def _get_samples(t, args):
        rate = t.get("_source_rate") or 0
        pending = t.get("_seek_position")
        if pending is not None:
            return round(pending * rate / 1000)
        channel = t.get("_channel")
        return round(backend.audio_seconds(channel) * rate / _wave_time_scale(t)) if channel and rate else 0

    def _set_samples(t, args):
        rate = t.get("_source_rate")
        if not rate:
            raise TjsRuntimeError("Cannot seek by samples without the source sample rate")
        _seek_position(t, max(0, to_int(_arg(args, 0, 0))) * 1000 / rate)

    def _set_paused(t, a):
        paused = to_bool(_arg(a, 0, False))
        t.set("_paused", paused)
        if t.get("_channel"):
            backend.set_audio_pause(t.get("_channel"), paused)

    position = _fn("getPosition", lambda t, a: _get_time(t))
    total_time = _fn("getTotalTime", lambda t, a: _get_time(t, total=True))
    cls.methods["getPosition"] = position
    cls.methods["getTotalTime"] = total_time
    cls.properties["position"] = (position, _fn("setPosition", _set_position))
    cls.properties["samplePosition"] = (_fn("getSamplePosition", _get_samples),
                                        _fn("setSamplePosition", _set_samples))
    cls.properties["bits"] = (_fn("getBits", lambda t, a: t.get("bitsPerSample")), None)
    cls.properties["totalTime"] = (total_time, None)
    cls.properties["paused"] = (_fn("(getter)", lambda t, a: t.get("_paused")),
                                _fn("(setter)", _set_paused))
    if native_wave:
        def get_vis_buffer(this, args):
            if len(args) < 3:
                raise TjsRuntimeError("WaveSoundBuffer.getVisBuffer requires a buffer, sample count and channels")
            dest = args[0]
            active = (this.get("_wave_vis_buffer") and this.get("status") == "play"
                      and not this.get("_paused") and this.get("_wave_preparation") is None)
            if not isinstance(dest, (bytearray, memoryview)) and not (active and isinstance(dest, TjsArray)):
                dest = _media_int(dest)
            ahead = _media_int(args[3]) if len(args) >= 4 else 0
            count, channels = _media_int(args[1]), _media_int(args[2])
            channel = this.get("_channel")
            if count <= 0 or not active or not channel or not backend.audio_playing(channel):
                return 0
            if isinstance(dest, int):
                dest = backend._wave_pcm_buffers.get(dest)
                if dest is None:
                    return 0
            linked = getattr(backend, "_linked_audio", {}).get(channel)
            prepared = this.get("_wave_active_pcm")
            pcm = (linked.pcm if linked is not None else
                   prepared.pcm if prepared is not None else this.get("_wave_vis_pcm"))
            if pcm is None:
                read_samples = getattr(backend, "open_audio_samples", None)
                read = getattr(backend, "open_audio_pcm", None)
                try:
                    if read_samples is not None:
                        pcm = read_samples(this.get("_name"))
                    elif read is not None:
                        with read(this.get("_name")) as stream:
                            pcm = WavePCM.read(stream)
                except (OSError, EOFError, wave.Error, ValueError):
                    pass
                if pcm is None:
                    this.set("_wave_vis_pcm", False)
                    return 0
                this.set("_wave_vis_pcm", pcm)
            if not pcm or channels not in (1, pcm.channels):
                return 0
            if isinstance(dest, TjsArray):
                interp._check_object(dest)
                count = min(count, max(pcm.rate, len(dest.items) // channels))
            else:
                output = memoryview(dest)
                if output.readonly or not output.c_contiguous:
                    raise TjsRuntimeError("WaveSoundBuffer visualization buffer must be writable and contiguous")
                count = min(count, output.nbytes // (2 * channels))
            try:
                if linked is not None:
                    samples = backend.linked_wave_vis_samples(channel, ahead, count, channels)
                else:
                    loop_info = this.get("_wave_loop")
                    if loop_info is not None and loop_info.loop is not None:
                        scale = _wave_time_scale(this)
                        loop = tuple(round(sample * scale) for sample in loop_info.loop)
                    else:
                        loop = (0, -1) if this.get("looping") else None
                    first = int(backend.audio_seconds(channel) * pcm.rate) + ahead
                    samples = pcm.read_samples(first, count, channels, loop)
            except (OSError, ValueError):
                _clear_wave_vis_pcm(this)
                this.set("_wave_vis_pcm", False)
                return 0
            if isinstance(dest, TjsArray):
                dest.items[:len(samples)] = samples
            else:
                write_pcm_samples(dest, samples)
            return len(samples) // channels

        def set_use_vis_buffer(this, args):
            enabled = bool(_media_int(args[0]))
            this.set("_wave_vis_buffer", enabled)
            if not enabled:
                _clear_wave_vis_pcm(this)

        def set_position(this, args):
            if len(args) < 3:
                raise TjsRuntimeError("WaveSoundBuffer.setPos requires three coordinates")
            this.set("_wave_xyz", tuple(map(_single_real, args[:3])))

        def set_axis(this, args, index):
            axes = list(this.get("_wave_xyz"))
            axes[index] = _single_real(args[0])
            this.set("_wave_xyz", tuple(axes))

        def set_global_volume(this, args):
            value = _volume_value(_media_int(args[0]))
            if backend.wave_global_volume != value:
                backend.wave_global_volume = value
                backend.refresh_wave_gain(changed=True)

        def set_focus_mode(this, args):
            mode = _media_int(args[0])
            if backend.wave_focus_mode != mode:
                backend.wave_focus_mode = mode
                backend.refresh_wave_gain()

        def free_direct_sound(this, args):
            for channel, buffer in list(backend.audio_buffers.items()):
                if buffer.get("_native_wave") and backend.audio_buffers.get(channel) is buffer:
                    _stop(buffer, [])

        cls.methods["setPos"] = _fn("setPos", set_position)
        cls.methods["freeDirectSound"] = _fn("freeDirectSound", free_direct_sound)
        cls.methods["finalize"] = _fn("finalize", _noop)
        cls.methods["getVisBuffer"] = _fn("getVisBuffer", get_vis_buffer)
        cls.properties["filters"] = (_fn("getFilters", lambda t, a: t.get("_wave_filters")), None)
        cls.properties["useVisBuffer"] = (
            _fn("getUseVisBuffer", lambda t, a: int(t.get("_wave_vis_buffer"))),
            _fn("setUseVisBuffer", set_use_vis_buffer),
        )
        for index, field in enumerate(("posX", "posY", "posZ")):
            cls.properties[field] = (_fn(field, lambda t, a, i=index: t.get("_wave_xyz")[i]),
                                     _fn(field, lambda t, a, i=index: set_axis(t, a, i)))
        cls.static_properties["globalVolume"] = GlobalProperty(
            _fn("getGlobalVolume", lambda t, a: backend.wave_global_volume), _fn("setGlobalVolume", set_global_volume))
        cls.static_properties["globalFocusMode"] = GlobalProperty(
            _fn("getGlobalFocusMode", lambda t, a: backend.wave_focus_mode), _fn("setGlobalFocusMode", set_focus_mode))
        cls.properties["channels"] = (_fn("getChannels", lambda t, a: t.get("channels")), None)
        cls.properties["frequency"] = (cls.methods["getFrequency"], cls.methods["setFrequency"])
        cls.properties["status"] = (_fn("getStatus", _status), None)
        cls.properties["totalTime"] = (total_time, _fn("setTotalTime", _noop))
    return cls


# ============================================================================
# Register native GUI classes.
# ============================================================================


def _install_global_menu(interp, menu_item):
    menu = interp.construct(menu_item, [])
    menu.set("autoEnable", False)
    menu.set("accessible", True)
    menu.set("stopRecur", False)
    interp.set_global("menu", menu)
    return menu


def install_gui_native(interp, backend):
    interp.set_global("Bitmap", make_bitmap_class(interp, backend))
    interp.set_global("BitmapLayerTreeOwner", make_bitmap_layer_tree_owner_class(interp, backend))
    system = interp.get_global("System")
    if system is not None:
        def to_actual_color(this, args):
            if not args:
                raise TjsRuntimeError("System.toActualColor requires a color")
            return _actual_rgb(to_int(args[0]), backend)

        def touch_images(this, args):
            images = _arg(args, 0)
            if not isinstance(images, TjsObject) or images is NULL:
                raise TjsRuntimeError("System.touchImages requires an image list")
            names = []
            while (name := interp.get_member(images, len(names))) is not None:
                names.append(to_str(name))
            backend.touch_images(names, to_int(_arg(args, 1)), to_int(_arg(args, 2)))

        def do_compact(this, args):
            level = _arg(args, 0)
            backend.compact_graphics(KRKRZ_CONSTANTS["clAll"] if level is None else to_int(level))

        system.set("toActualColor", _fn("toActualColor", to_actual_color))
        system.set("touchImages", _fn("touchImages", touch_images))
        system.set("doCompact", _fn("doCompact", do_compact))
        system.set("clearGraphicCache", _fn("clearGraphicCache", lambda t, a: backend.clear_graphic_cache()))
        system.set("graphicCacheLimit", GlobalProperty(
            _fn("(getter)", lambda t, a: backend.graphic_cache_limit),
            _fn("(setter)", lambda t, a: backend.set_graphic_cache_limit(a[0])),
        ))
    interp.schedule_gui_event = backend.schedule
    try:
        backend.interp = interp
    except Exception:
        pass
    rect_class = make_rect_class(interp)
    interp.set_global("Rect", rect_class)
    font_class = make_font_class(interp, backend, rect_class)
    interp.set_global("Font", font_class)
    interp.set_global("ImageFunction", make_image_function_class(interp, backend, rect_class, font_class))
    interp.set_global("VideoOverlay", make_video_overlay_class(interp, backend))
    interp.set_global("Layer", make_layer_class(interp, backend))
    interp.set_global("Window", make_window_class(interp, backend))
    interp.set_global("Timer", make_timer_class(interp, backend))
    interp.set_global("AsyncTrigger", make_async_trigger_class(interp, backend))
    menu_item = make_menu_item_class(interp, backend)
    interp.set_global("MenuItem", menu_item)
    _install_global_menu(interp, menu_item)
    for name, value in {"dfBoth": 0, "dfAlpha": 0, "dfMain": 1, "dfOpaque": 1,
                        "dfMask": 2, "dfProvince": 3, "dfAddAlpha": 4, "dfAuto": _DRAW_FACE_AUTO,
                        "stNearest": 0, "stFastLinear": 1, "stLinear": 2,
                        "omAuto": 128, "htMask": 0, "htProvince": 1, **BLEND_MODES,
                        **{"lt" + name[2:]: value for name, value in BLEND_MODES.items()},
                        "ltTransparent": 2, "ltAlpha": 2, "ltCoverRect": 1, "ltOpaque": 1,
                        "perLoop": 0, "perPeriod": 1, "perPrepare": 2, "perSegLoop": 3}.items():
        interp.set_global(name, value)

    # KRKRZ ScriptMgnIntf.cpp supplies this dictionary to AnimationLayer.tjs.
    # Its entries are mutable, independent dictionaries in each TJS runtime.
    image_tag_types = TjsObject()
    for tag, kind in {
        "opaque": "Opaque", "rect": "Opaque", "alpha": "Alpha", "transparent": "Alpha",
        "addalpha": "AddAlpha", "add": "Additive", "sub": "Subtractive", "mul": "Multiplicative",
        "dodge": "Dodge", "darken": "Darken", "lighten": "Lighten", "screen": "Screen",
        "psnormal": "PsNormal", "psadd": "PsAdditive", "pssub": "PsSubtractive",
        "psmul": "PsMultiplicative", "psscreen": "PsScreen", "psoverlay": "PsOverlay",
        "pshlight": "PsHardLight", "psslight": "PsSoftLight", "psdodge": "PsColorDodge",
        "psdodge5": "PsColorDodge5", "psburn": "PsColorBurn", "pslighten": "PsLighten",
        "psdarken": "PsDarken", "psdiff": "PsDifference", "psdiff5": "PsDifference5",
        "psexcl": "PsExclusion",
    }.items():
        entry = TjsObject()
        entry.set("type", interp.get_global("lt" + kind))
        image_tag_types.set(tag, entry)
    interp.set_global("imageTagLayerType", image_tag_types)

    for name in ("WaveSoundBuffer", "KAGWaveSoundBuffer", "KAGMIDISoundBuffer",
                 "KAGCDDASoundBuffer", "SESoundBuffer",
                 "MIDISoundBuffer", "CDDASoundBuffer"):
        interp.set_global(name, make_sound_buffer_class(interp, backend, name))

    from ..plugins import PluginRegistry

    interp.plugins = PluginRegistry(interp, backend)
    interp.set_global("Plugins", interp.plugins.tjs_object())

    # Application is a compatibility placeholder supplied separately from Pad.
    app = NativeObject()
    app.set("exit", _fn("exit", lambda t, a: None))
    interp.set_global("Application", app)

    from .legacy_windows import LegacyWindows, make_pad_class

    storage = getattr(backend, "storage", None)
    backend.legacy_windows = storage.legacy_windows if storage is not None else LegacyWindows()

    def minimum_pad_width():
        if storage is not None and storage.supports_windows_host():
            from ctypes import windll

            return max(70, windll.user32.GetSystemMetrics(34))  # SM_CXMINTRACK
        return 70

    interp.set_global("Pad", make_pad_class(backend.legacy_windows, lambda color: _actual_rgb(color, backend),
                                           minimum_pad_width))

    return interp
