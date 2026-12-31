"""Built-in Layer movie API backed by the Ren'Py movie decoder."""

from dataclasses import dataclass
from weakref import WeakKeyDictionary

from . import PythonPlugin
from .tjs import to_bool, to_str
from .legacy_parsers import require


@dataclass
class _Movie:
    path: str
    alpha: bool
    sized: bool = False


def install(context):
    tjs = context.tjs
    layer_class = tjs.get_global("Layer")
    movies = WeakKeyDictionary()

    def notify(layer, event):
        callback = tjs.get_member(layer, event)
        if hasattr(callback, "call"):
            tjs.call_function(callback, layer, [], result_required=False)

    def size_layer(layer, movie, width, height):
        width = width // 2 if movie.alpha else width
        if width > 0 and height > 0:
            tjs.call_class_method(layer_class, "setImageSize", layer, [width, height], resolve_name=False)
            kind = "ltAlpha" if movie.alpha else "ltOpaque"
            tjs.set_class_property(layer_class, "type", layer, tjs.get_global(kind), resolve_name=False)
            movie.sized = True

    def open_movie(layer, args):
        require(args, 1, "Layer.openMovie")
        if layer in movies:
            context.stop_layer_movie(layer)
            del movies[layer]
        name = to_str(args[0])
        path = context.resolve_movie(name, missing_message="Layer.openMovie: movie not found: %r" % (name,))
        if not path:
            return
        movie = _Movie(path, len(args) > 1 and to_bool(args[1]))
        info = context.movie_format(path)
        if info is not None:
            size_layer(layer, movie, info.width, info.height)
        movies[layer] = movie

    def frame_ready(layer, frame):
        movie = movies[layer]
        if not movie.sized:
            size_layer(layer, movie, frame.width, frame.height)
        if not context.layer_has_image(layer):
            return
        pixels = context.layer_pixels(layer)
        source_width = frame.width // 2 if movie.alpha else frame.width
        width, height = min(pixels.width, source_width), min(pixels.height, frame.height)
        if not width or not height:
            return
        data = pixels.writable_data()
        length = width * 4
        opaque = None if movie.alpha else b"\xff" * width
        for row in range(height):
            source = row * frame.width * 4
            dest = row * pixels.width * 4
            data[dest:dest + length] = frame.data[source:source + length]
            if opaque is not None:
                data[dest + 3:dest + length:4] = opaque
        if movie.alpha:
            context.pixels.apply_mask_into(data, pixels.width, pixels.height, frame.data, frame.width, frame.height,
                                           (source_width, 0, width, height), channel="b", mode="replace")
        context.layer_mark_modified(layer, pixels)
        notify(layer, "onUpdateMovie")

    def movie_finished(layer):
        movies.pop(layer, None)
        notify(layer, "onStopMovie")

    def start_movie(layer, args):
        movie = movies.get(layer)
        if movie is not None:
            loop = bool(args and to_bool(args[0]))
            if context.play_layer_movie(layer, movie.path, loop, frame_ready, movie_finished):
                notify(layer, "onStartMovie")

    def stop_movie(layer, args):
        if movies.pop(layer, None) is not None and context.stop_layer_movie(layer):
            notify(layer, "onStopMovie")

    def is_playing(layer, args):
        return context.is_layer_movie_playing(layer)

    def uninstall():
        for layer in tuple(movies):
            context.stop_layer_movie(layer)
        movies.clear()

    context.method("Layer.openMovie", open_movie)
    context.method("Layer.startMovie", start_movie)
    context.method("Layer.stopMovie", stop_movie)
    context.method("Layer.isPlayingMovie", is_playing)
    return uninstall


PLUGINS = (PythonPlugin("layerexmovie.dll", install),)
