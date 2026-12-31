"""TJS surface for the AlphaMovie plugin and AJPM frame decoder."""

import sys
import zlib
from weakref import finalize as release_on_gc

from . import PythonPlugin
from .tjs import NativeClass, NativeFunction, TjsRuntimeError, to_int, to_str
if sys.platform == "emscripten":
    from ._alphamovie_web import load as load_decoder
else:
    from ._alphamovie_decoder import load as load_decoder


_MAX_LAYER_PIXELS = 16_777_216


def _int32(value):
    value &= 0xffffffff
    return value - 0x100000000 if value & 0x80000000 else value


def _inflate_alpha(compressed, expected):
    inflater = zlib.decompressobj()
    try:
        alpha = inflater.decompress(compressed, expected + 1)
        if len(alpha) > expected or inflater.unconsumed_tail:
            raise TjsRuntimeError("Decode error.")
        alpha += inflater.flush(expected + 1 - len(alpha))
    except zlib.error as error:
        raise TjsRuntimeError("Decode error.") from error
    if len(alpha) != expected or not inflater.eof:
        raise TjsRuntimeError("Decode error.")
    return alpha


def install(context):
    cls = NativeClass("AlphaMovie", strict_member_reads=True)
    tjs = context.tjs

    def state(this, name, default=None):
        value = this.get("_alphamovie_" + name)
        return default if value is None else value

    def set_state(this, name, value):
        this.set("_alphamovie_" + name, value)

    def close_handle(this):
        release = state(this, "release")
        if release is not None:
            release()
            set_state(this, "release", None)
        set_state(this, "native_handle", 0)
        set_state(this, "data", None)

    def invalidate(this):
        close_handle(this)

    def construct(this, args):
        if state(this, "initialized", False):
            return None
        set_state(this, "initialized", True)
        set_state(this, "storage", "")
        set_state(this, "data", None)
        set_state(this, "native_handle", 0)
        set_state(this, "width", 0)
        set_state(this, "height", 0)
        set_state(this, "frames", 0)
        set_state(this, "fps_scale", 0)
        set_state(this, "fps_rate", 0)
        set_state(this, "alpha_encoding", 0)
        set_state(this, "packet_count", 0)
        set_state(this, "packet_index", 0)
        set_state(this, "frame", 0)
        set_state(this, "last_presented", 0)
        set_state(this, "hold_frame", False)
        set_state(this, "loop", True)
        set_state(this, "next_loop", True)
        set_state(this, "preload_samples", 5)
        set_state(this, "playing", True)
        set_state(this, "ready", False)
        set_state(this, "position", (0, 0))
        set_state(this, "next_storage", "")
        tjs.on_invalidate(this, invalidate)

    def load_movie(this, name):
        decoder = load_decoder()
        if decoder is None:
            raise TjsRuntimeError("AlphaMovie native decoder is unavailable")
        data = None
        try:
            if sys.platform == "emscripten":
                with context.storage.storage_open(name) as stream:
                    handle, error_code = decoder.open_stream(stream)
            else:
                data = bytes(context.storage.storage_read(name))
                handle, error_code = decoder.open(data)
        except (OSError, KeyError, ValueError) as error:
            raise TjsRuntimeError("File open faild.") from error
        if not handle:
            raise TjsRuntimeError(decoder.error_text(error_code))
        try:
            info = decoder.info(handle)
        except BaseException:
            decoder.close(handle)
            raise

        close_handle(this)
        # The native handle borrows the input bytes. Keep them alive until
        # close, including when the script drops the last reference.
        release = release_on_gc(this, _close_movie, decoder, handle, data)
        release.atexit = False
        set_state(this, "release", release)
        set_state(this, "storage", name)
        set_state(this, "data", data)
        set_state(this, "native_handle", handle)
        set_state(this, "width", info.width)
        set_state(this, "height", info.height)
        set_state(this, "frames", info.frame_count)
        set_state(this, "fps_scale", info.fps_scale)
        set_state(this, "fps_rate", info.fps_rate)
        set_state(this, "alpha_encoding", info.alpha_encoding)
        set_state(this, "packet_count", info.packet_count)
        set_state(this, "packet_index", 0)
        set_state(this, "frame", 0)
        set_state(this, "last_presented", 0)
        set_state(this, "hold_frame", False)
        set_state(this, "ready", False)
        return None

    def open_movie(this, args):
        if not args:
            raise TjsRuntimeError("AlphaMovie.open requires a storage name")
        name = to_str(args[0])
        # An explicit open discards the current stream before replacing it,
        # even if the replacement fails. The exposed metadata stays readable.
        close_handle(this)
        set_state(this, "last_presented", 0)
        set_state(this, "ready", False)
        return load_movie(this, name)

    def finalize(this, args):
        return None

    def play(this, args):
        set_state(this, "playing", True)
        if not state(this, "native_handle", 0):
            return None
        set_state(this, "packet_index", 0)
        set_state(this, "frame", 0)
        set_state(this, "last_presented", 0)
        set_state(this, "hold_frame", False)
        set_state(this, "ready", True)

    def switch_to_next_movie(this):
        next_storage = state(this, "next_storage", "")
        if not next_storage:
            return False
        set_state(this, "next_storage", "")
        set_state(this, "loop", state(this, "next_loop", True))
        try:
            load_movie(this, next_storage)
        except TjsRuntimeError:
            if state(this, "loop", True):
                set_state(this, "packet_index", 0)
                set_state(this, "hold_frame", True)
            return False
        set_state(this, "ready", True)
        return True

    def show_next_image(this, args):
        if not args or not _is_layer(context, args[0]):
            raise TjsRuntimeError("AlphaMovie.showNextImage requires a Layer")
        handle = state(this, "native_handle", 0)
        if not handle or not state(this, "playing", True) or not state(this, "ready", False):
            return state(this, "last_presented", 0)

        packet_index = state(this, "packet_index", 0)
        packet_count = state(this, "packet_count", 0)
        decoder = load_decoder()
        if decoder is None:
            raise TjsRuntimeError("AlphaMovie native decoder is unavailable")

        packet = None
        if packet_index < packet_count:
            packet = decoder.packet(handle, packet_index)
        if packet is None or packet.sequence >= state(this, "frames", 0):
            if state(this, "loop", True):
                packet_index = 0
            else:
                if not switch_to_next_movie(this):
                    return state(this, "last_presented", 0)
                handle = state(this, "native_handle", 0)
                packet_index = 0
            packet = decoder.packet(handle, packet_index)

        if packet.width and packet.height:
            pixels = packet.width * packet.height
            if pixels > _MAX_LAYER_PIXELS:
                raise TjsRuntimeError("Invalid layer image size")
            try:
                from ..tjs.layer_pixels import LayerPixels

                alpha = b""
                if state(this, "alpha_encoding", 0) == 2:
                    data = state(this, "data")
                    if data is None:
                        compressed = decoder.compressed_alpha(handle, packet)
                    else:
                        start = packet.alpha_offset
                        compressed = memoryview(data)[start:start + packet.alpha_size]
                    alpha = _inflate_alpha(compressed, pixels)
                frame = LayerPixels(packet.width, packet.height)
                decoder.decode_into(
                    handle, packet_index, alpha, frame.writable_data())
            except ValueError as error:
                raise TjsRuntimeError(str(error)) from error
            _present_layer(context, args[0], packet, frame,
                           state(this, "position", (0, 0)))

        if not state(this, "hold_frame", False):
            set_state(this, "frame", packet.sequence)
        set_state(this, "last_presented", packet.sequence)
        set_state(this, "packet_index", packet_index + 1)
        return packet.sequence

    def stop(this, args):
        set_state(this, "playing", False)
        set_state(this, "frame", 0)
        set_state(this, "last_presented", 0)
        set_state(this, "hold_frame", False)

    def clear(this, args):
        set_state(this, "ready", False)

    def set_frame(this, args):
        if not args:
            raise TjsRuntimeError("AlphaMovie.frame requires a value")
        frame = _int32(to_int(args[0]))
        if frame < 0 or frame >= state(this, "frames", 0):
            return
        handle = state(this, "native_handle", 0)
        if not handle:
            return
        decoder = load_decoder()
        if decoder is None:
            raise TjsRuntimeError("AlphaMovie native decoder is unavailable")
        for index in range(state(this, "packet_count", 0)):
            if decoder.packet(handle, index).sequence == frame:
                set_state(this, "packet_index", index)
                set_state(this, "frame", max(0, frame - 1))
                set_state(this, "last_presented", max(0, frame - 1))
                set_state(this, "hold_frame", False)
                return
        raise TjsRuntimeError("No found frame.")

    def set_position(this, args):
        if len(args) < 2:
            raise TjsRuntimeError("AlphaMovie.setPosition requires two coordinates")
        set_state(this, "position", (_int32(to_int(args[0])), _int32(to_int(args[1]))))

    def set_position_component(this, args, component):
        if not args:
            raise TjsRuntimeError("AlphaMovie property requires a value")
        position = list(state(this, "position", (0, 0)))
        position[component] = _int32(to_int(args[0]))
        set_state(this, "position", tuple(position))

    def set_next_file(this, args):
        if not args:
            raise TjsRuntimeError("AlphaMovie.setNextMovieFile requires a storage name")
        set_state(this, "next_storage", to_str(args[0]))

    def assign_integer(this, args, key, minimum=None, maximum=None):
        if not args:
            raise TjsRuntimeError("AlphaMovie property requires a value")
        value = _int32(to_int(args[0]))
        if minimum is not None and not minimum <= value <= maximum:
            return
        set_state(this, key, value)

    def assign_boolean(this, args, key):
        if not args:
            raise TjsRuntimeError("AlphaMovie property requires a value")
        set_state(this, key, _int32(to_int(args[0])) != 0)

    cls.methods.update({
        "AlphaMovie": NativeFunction("AlphaMovie", construct),
        "finalize": NativeFunction("finalize", finalize),
        "open": NativeFunction("open", open_movie),
        "clear": NativeFunction("clear", clear),
        "showNextImage": NativeFunction("showNextImage", show_next_image),
        "isPlaying": NativeFunction("isPlaying", lambda this, args: int(state(this, "playing", True))),
        "play": NativeFunction("play", play),
        "stop": NativeFunction("stop", stop),
        "setPosition": NativeFunction("setPosition", set_position),
        "setNextMovieFile": NativeFunction("setNextMovieFile", set_next_file),
    })

    for name, key, default in (
        ("numOfFrame", "frames", 0),
        ("frame", "frame", 0),
        ("loop", "loop", True),
        ("nextLoop", "next_loop", True),
        ("screenWidth", "width", 0),
        ("screenHeight", "height", 0),
        ("FPSScale", "fps_scale", 0),
        ("FPSRate", "fps_rate", 0),
        ("preloadSamples", "preload_samples", 5),
    ):
        getter = NativeFunction("get" + name, lambda this, args, k=key, d=default: state(this, k, d))
        setter = None
        if name == "frame":
            setter = NativeFunction("set" + name, set_frame)
        elif name in ("loop", "nextLoop"):
            setter = NativeFunction(
                "set" + name,
                lambda this, args, k=key: assign_boolean(this, args, k))
        elif name == "preloadSamples":
            setter = NativeFunction(
                "set" + name,
                lambda this, args, k=key: assign_integer(this, args, k, 1, 30))
        cls.properties[name] = (getter, setter)

    for name, component in (("left", 0), ("top", 1)):
        getter = NativeFunction(
            "get" + name,
            lambda this, args, index=component: state(this, "position", (0, 0))[index],
        )
        setter = NativeFunction(
            "set" + name,
            lambda this, args, index=component: set_position_component(this, args, index),
        )
        cls.properties[name] = (getter, setter)

    context.export("AlphaMovie", cls)


def _close_movie(decoder, handle, _data):
    decoder.close(handle)


def _present_layer(context, layer, packet, pixels, position):
    if not _is_layer(context, layer):
        raise TjsRuntimeError("AlphaMovie.showNextImage requires a Layer")

    context.layer_assign_frame(layer, pixels)
    set_pos = context.tjs.get_member(layer, "setPos")
    context.tjs.invoke(set_pos, layer, [_int32(position[0] + packet.left), _int32(position[1] + packet.top)])


def _is_layer(context, value):
    return context.tjs.is_instance(value, "Layer")


PLUGINS = (PythonPlugin("alphamovie.dll", install),)
