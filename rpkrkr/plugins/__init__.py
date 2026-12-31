"""Registration and lifecycle for Python implementations of KiriKiri plugins."""

import ast
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from functools import lru_cache
from importlib import import_module
from importlib.util import find_spec
from itertools import count
from logging import getLogger
from math import isfinite
from pkgutil import iter_modules
import re
import sys
from types import SimpleNamespace
from weakref import ref

from ..plugin_cache import (PluginCacheScope, plugin_cache_activity, plugin_cache_allowed,
                            preserve_plugin_cache_activity)
from ..tjs.interp import (BoundMethod, GlobalProperty, NativeClass, NativeFunction, NativeObject, TjsArray, TjsClass,
                          TjsObject, TjsRuntimeError, to_int, to_str)
from ._media_host import PluginMediaHost
from ._pixels import PluginPixels
from ._tjs import PluginTjs

__all__ = ["PLUGIN_API_VERSION", "LayerImage", "PluginContext", "PluginRegistry",
           "PythonPlugin", "register_python_plugin"]

PLUGIN_API_VERSION = 3
_EVENTS = ("ready", "restore", "rollback")
_MISSING = object()
_log = getLogger(__name__)
_DECLARATION_SUFFIX = re.compile(
    r'\([ \t\r\n]*(?:PythonPlugin\("[A-Za-z0-9._-]+", [A-Za-z_][A-Za-z0-9_]*\),[ \t\r\n]*)+\)'
)


def _module_name(name):
    return to_str(name).replace("\\", "/").rsplit("/", 1)[-1].casefold()


_providers = {}
_receiver_tokens = count(1)


@dataclass(frozen=True)
class PythonPlugin:
    """Declare an installer in the module-level PLUGINS tuple."""

    name: str
    install: object
    autoload: bool = field(default=False, kw_only=True)
    smart_cache: bool = field(default=True, kw_only=True)

    def __post_init__(self):
        name = _module_name(self.name)
        if not name or not callable(self.install):
            raise ValueError("A plugin name and a callable installer are required")
        object.__setattr__(self, "name", name)


def register_python_plugin(name, install, *, autoload=False, smart_cache=True):
    """Register a trusted Python installer before a game starts.

    The installer receives a PluginContext and may return an uninstall callback.
    The callback may return False if it cannot release an active resource.
    With autoload enabled, the game links the plugin before startup.tjs.
    Set smart_cache=False to bypass smart caching during this plugin's calls.
    """
    provider = PythonPlugin(name, install, autoload=autoload, smart_cache=smart_cache)
    existing = _providers.get(provider.name)
    if existing is not None and (existing.install is not install or existing.autoload != autoload
                                 or existing.smart_cache != smart_cache):
        raise ValueError("Python plugin already registered: " + provider.name)
    _providers[provider.name] = provider


def _plugin_module_names():
    names = {module.name for module in iter_modules(__path__) if not module.ispkg}
    list_files = getattr(sys.modules.get("renpy.exports"), "list_files", None)
    if list_files is not None:
        # Ren'Py's importer can also resolve .py sources inside a game archive.
        package_path = __name__.replace(".", "/")
        plugin_dirs = {package_path, "python-packages/" + package_path}
        for path in list_files():
            directory, _, filename = path.rpartition("/")
            if directory in plugin_dirs and filename.endswith(".py"):
                names.add(filename[:-3])
    return tuple(__name__ + "." + name for name in sorted(names)
                 if name.isidentifier() and not name.startswith("_") and not name.endswith("_ren"))


def _declares_plugins(source, filename):
    if source is None or "PLUGINS" not in source:
        return False
    # A trailing tuple after a blank line has balanced delimiters and no
    # multiline string terminators. Any enclosing syntax would remain open
    # at EOF. Normal import compilation rejects a malformed source before execution.
    _, marker, suffix = source.rpartition("\n\nPLUGINS = ")
    if marker and _DECLARATION_SUFFIX.fullmatch(suffix.rstrip()):
        return True
    for statement in ast.parse(source, filename=filename).body:
        if isinstance(statement, ast.Assign):
            targets = statement.targets
        elif isinstance(statement, ast.AnnAssign):
            targets = (statement.target,)
        else:
            continue
        if any(isinstance(target, ast.Name) and target.id == "PLUGINS" for target in targets):
            return True
    return False


@lru_cache(maxsize=1)
def _declared_plugins(module_names):
    providers = {}
    origins = {}
    for module_name in module_names:
        try:
            spec = find_spec(module_name)
            get_source = getattr(spec.loader, "get_source", None) if spec is not None else None
            # Inspect the source without importing helpers with optional platform dependencies.
            if get_source is None or not _declares_plugins(get_source(module_name), spec.origin or module_name):
                continue
            entries = import_module(module_name).PLUGINS
            if not isinstance(entries, (tuple, list)) or not all(isinstance(entry, PythonPlugin) for entry in entries):
                raise TypeError("PLUGINS must contain PythonPlugin declarations")
        except Exception:
            _log.exception("Could not read Python plugin declarations in %s", module_name)
            continue
        for entry in entries:
            if entry.name in providers:
                _log.warning("Python plugin %s declared by both %s and %s",
                             entry.name, origins[entry.name], module_name)
                continue
            providers[entry.name] = entry
            origins[entry.name] = module_name
    return providers


@dataclass(frozen=True)
class LayerImage:
    """Packed RGBA bytes for a Layer's main image, in top-to-bottom row order."""

    width: int
    height: int
    rgba: bytes


class PluginContext(PluginMediaHost):
    api_version = PLUGIN_API_VERSION

    def __init__(self, interpreter, gui, name, *, link_name=None, smart_cache=True):
        self.interpreter = interpreter
        self.gui = gui
        self.storage = getattr(gui, "storage", None)
        self.name = name
        self.link_name = name if link_name is None else link_name
        self.state = {}
        self._cache_scope = PluginCacheScope(gui, enabled=smart_cache)
        self.tjs = PluginTjs(interpreter, self._cache_scope.activity)
        self.pixels = PluginPixels()
        self._closed = False
        self._events = {}
        self._cleanup = []
        self._scheduled = {}
        self._kag_tags = {}
        self._exports = {}
        self._methods = {}
        self._properties = {}
        self._interceptors = {}
        self._window_receivers = {}
        self._video_formats = {}
        self._audio_decoders = {}
        self._transitions = {}
        self._storage_media = {}

    def pure(self, name, compute, *, steps=None):
        """Declare a side-effect-free operation with explicit immutable inputs."""
        return self._cache_scope.pure(name, compute, steps=steps)

    def callback(self, handler):
        """Bind a Python callback to this link's lifetime and cache policy."""
        if not callable(handler):
            raise ValueError("A callable plugin handler is required")

        def invoke(*args, **kwargs):
            if not self._closed:
                with self._cache_scope.activity():
                    return handler(*args, **kwargs)

        invoke._krkr_smart_cache_enabled = self._cache_scope.enabled
        return invoke

    def call(self, target, *args, this=None, result_required=True):
        """Call a TJS function value, a named global, or a receiver's named member."""
        if isinstance(target, str):
            owner = self.interpreter.globals if this is None else this
            target, this = self.interpreter.read_callable_member(owner, target, owner)
        if not callable(getattr(target, "call", None)):
            raise TjsRuntimeError("Plugin call target is not a TJS callable")
        return self.tjs.call_function(target, this, list(args), result_required=result_required)

    def layer_snapshot(self, layer):
        """Return an immutable snapshot of a live Layer's main RGBA image."""
        pixels = self._layer_pixels(layer)
        return LayerImage(pixels.width, pixels.height, bytes(pixels.data))

    def layer_edit(self, layer, transform):
        """Transform a Layer snapshot and publish the returned same-size RGBA bytes."""
        pixels = self._layer_pixels(layer)
        before = LayerImage(pixels.width, pixels.height, bytes(pixels.data))
        with self._cache_scope.activity():
            rgba = transform(before)
        if type(rgba) is not bytes or len(rgba) != len(before.rgba):
            raise ValueError("Layer image edit must return bytes of the original RGBA length")
        current = self._layer_pixels(layer)
        if (current is not pixels or (current.width, current.height) != (before.width, before.height)
                or current.data != before.rgba):
            raise TjsRuntimeError("Layer image changed during plugin edit")
        if rgba != before.rgba:
            pixels.replace_data(rgba)
            self.gui.commit_layer_pixels(layer, pixels)

    def _layer_pixels(self, layer):
        if not self.tjs.is_instance(layer, "Layer"):
            raise TjsRuntimeError("Plugin layer operation requires a live Layer")
        return self.layer_pixels(layer)

    def layer_pixels(self, layer):
        """Get the main RGBA/province buffer of a layer for a direct pixel operation."""
        return self.gui.layer_main_pixels(layer)

    def layer_has_image(self, layer):
        """Check whether the native Layer's main image is enabled."""
        return not layer.get("_without_image")

    def layer_clip(self, layer):
        """Return the native image clip as (x, y, width, height), or None."""
        return layer.get("_pixel_clip")

    def layer_mark_modified(self, layer, pixels=None):
        """Set imageModified and optionally queue pixels for the next Layer.update."""
        layer.set("imageModified", True)
        if pixels is not None:
            layer.set("_plugin_pixels_pending", pixels)

    def layer_commit_pixels(self, layer, pixels, *, clear_pending=False):
        """Publish edited pixels immediately through the native layer operation."""
        if clear_pending:
            layer.delete("_plugin_pixels_pending")
        self.gui.commit_plugin_layer_pixels(layer, pixels)

    def layer_publish_pixels(self, layer, pixels):
        """Flag an edited Layer and publish to the renderer without calling script."""
        self.layer_mark_modified(layer)
        self.gui.publish_layer_pixels(layer, pixels)

    def layer_assign_frame(self, layer, pixels):
        """Assign a decoded frame as the Layer's main image."""
        self.gui._assign_video_frame(layer, pixels)

    def clear_graphic_cache(self):
        """Refresh the resource image cache after replacing a stored image."""
        self.gui.clear_graphic_cache()

    def scoped_pcm_buffer(self, destination):
        """Yield a temporary numeric buffer handle for WaveSoundBuffer.getVisBuffer."""
        return self.gui.scoped_pcm_buffer(destination)

    def font_asset(self, name):
        """Resolve a local or archived game font for the host font engine."""
        resolve = getattr(self.storage, "asset_path", None)
        return resolve(name, include_game_files=True) if resolve else self.storage.find_storage(name)

    def register_font_faces(self, faces):
        """Register font name aliases for the lifetime of the plugin link."""
        available = self.gui.plugin_font_faces
        registered = tuple(faces.items())
        for alias, variant in registered:
            available.setdefault(alias, []).append(variant)

        def cleanup():
            for alias, variant in reversed(registered):
                options = available[alias]
                options.remove(variant)
                if not options:
                    del available[alias]

        self.defer(cleanup)

    def zip_domain_mounted(self, domain):
        """Check the backend's shared zip:// domain namespace."""
        return domain.casefold() in getattr(self.storage, "zip_mounts", ())

    def mount_zip(self, domain, archive, entries):
        """Register a zip:// domain without replacing any existing mount."""
        domain = domain.casefold()
        if not domain or "/" in domain or "\\" in domain or self.zip_domain_mounted(domain):
            return False
        mounts = getattr(self.storage, "zip_mounts", None)
        if mounts is None:
            mounts = self.storage.zip_mounts = {}
        mounts[domain] = (archive, entries)
        return True

    def unmount_zip(self, domain, archive):
        """Remove a zip:// mount only if it still points to the supplied archive."""
        mounts = getattr(self.storage, "zip_mounts", None)
        domain = domain.casefold()
        entry = mounts.get(domain) if mounts is not None else None
        if entry is None or entry[0] is not archive:
            return False
        del mounts[domain]
        return True

    def kag_tag(self, name, handler):
        """Register a KAG handler taking (kag, attributes) and returning a TJS value."""
        if (type(name) is not str or not name.isascii() or not name.isalnum()
                or name != name.lower() or not name[0].isalpha() or name in self._kag_tags):
            raise ValueError("Invalid or duplicate KAG tag: %r" % (name,))
        self._kag_tags[name] = self.callback(handler)

    def on(self, event, handler):
        """Listen for ready, restore, or rollback with a zero-argument callback."""
        if event not in _EVENTS or self._closed:
            raise ValueError("Invalid plugin session event: %r" % (event,))
        self._events.setdefault(event, []).append(self.callback(handler))

    def defer(self, cleanup):
        """Release an acquired resource after failed install or successful unload."""
        if self._closed or not callable(cleanup):
            raise ValueError("A callable cleanup for a live plugin is required")
        self._cleanup.append(cleanup)

    def schedule(self, delay_ms, handler):
        """Schedule a one-shot callback on the game thread and return its cancel function."""
        try:
            valid_delay = type(delay_ms) in (int, float) and delay_ms >= 0 and isfinite(delay_ms)
        except OverflowError:
            valid_delay = False
        if self._closed or not valid_delay:
            raise ValueError("A non-negative finite delay for a live plugin is required")
        handler = self.callback(handler)
        token = object()
        self._scheduled[token] = handler
        owner = ref(self)

        def cancel():
            if (context := owner()) is not None:
                context._scheduled.pop(token, None)

        def deliver():
            if (context := owner()) is not None:
                callback = context._scheduled.pop(token, None)
                if callback is not None:
                    callback()

        try:
            self.gui.schedule(delay_ms, deliver)
        except Exception:
            cancel()
            raise
        return cancel

    def run_in_background(self, work):
        """Start a worker if the host supports threads; False requests caller fallback."""
        if self._closed or not callable(work):
            raise ValueError("A callable worker for a live plugin is required")
        with self._cache_scope.activity():
            return self.gui.run_in_background(preserve_plugin_cache_activity(work))

    def log(self, message):
        """Log a diagnostic to the host's compatibility log."""
        self.gui.log(message)

    def _close(self, error=None):
        self._closed = True
        self._scheduled.clear()
        self._cache_scope.close()
        with self._cache_scope.activity():
            while self._cleanup:
                try:
                    self._cleanup.pop()()
                except Exception as exc:
                    if error is None:
                        _log.exception("Plugin cleanup failed for %s", self.link_name)
                    else:
                        error.add_note("Plugin cleanup failed: %s" % exc)
        self.state.clear()

    def export(self, name, value):
        """Make a value, NativeClass, or NativeObject available to TJS."""
        if not name or name in self._exports:
            raise ValueError("Invalid or duplicate TJS export: %r" % name)
        self._exports[name] = value

    def function(self, name, callback):
        """Export a callback taking (this, args) and returning a TJS value."""
        self.export(name, NativeFunction(name, self.callback(callback)))

    def method(self, target, callback, *, static=False, without_result=None):
        """Attach a method to an existing native object or class until unlink."""
        member = self._member_name(target)
        no_result = None if without_result is None else self.callback(without_result)
        self._methods[target] = (NativeFunction(member, self.callback(callback), without_result=no_result), static)

    def property(self, target, getter, setter=None, *, static=False):
        """Attach a property to a native class until unlink."""
        self._member_name(target)
        if not callable(getter) or (setter is not None and not callable(setter)):
            raise ValueError("A callable TJS property accessor is required")
        reader = NativeFunction("(getter)", self.callback(getter))
        writer = NativeFunction("(setter)", self.callback(setter)) if setter is not None else None
        self._properties[target] = (GlobalProperty(reader, writer) if static else (reader, writer), static)

    def constant(self, target, value):
        """Attach a value to an existing native object until unlink."""
        self._member_name(target)
        self._methods[target] = (value, True)

    def _member_name(self, target):
        if not isinstance(target, str):
            raise ValueError("A TJS member target is required")
        symbol, sep, member = target.partition(".")
        if not sep or not symbol or not member or "." in member or target in self._methods or target in self._properties:
            raise ValueError("Invalid or duplicate TJS member: %r" % target)
        return member

    def intercept(self, target, handler):
        """Intercept a native function or method with handler(next_call, this, args)."""
        if (not isinstance(target, str) or not target or target in self._interceptors
                or not callable(handler)):
            raise ValueError("Invalid or duplicate TJS interceptor: %r" % target)
        def intercept(next_call, this, args):
            if self._closed:
                return next_call(args)
            with self._cache_scope.activity():
                return handler(next_call, this, args)

        self._interceptors[target] = intercept

    def registry_reader(self, handler):
        """Customize System.readRegValue with handler(path, next_read)."""
        if not callable(handler):
            raise ValueError("A callable registry reader is required")

        def intercept(next_call, this, args):
            if not args or isinstance(args[0], bytes):
                return next_call(args)

            path = to_str(args[0]).partition("\0")[0]
            return handler(path, lambda: next_call(args))

        self.intercept("System.readRegValue", intercept)

    def window_message_receiver(self, callback):
        """Return a token for Window.registerMessageReceiver on Windows.

        callback(message, wparam, lparam, userdata) returns an integer to
        consume the message or None to let the host window process it.
        """
        if not callable(callback):
            raise ValueError("A callable window message receiver is required")

        token = next(_receiver_tokens)
        self._window_receivers[token] = self.callback(callback)
        return token

    def main_window(self):
        """Return the currently active native main Window, if present."""
        return self.gui.main_window

    def windows(self):
        """Return a snapshot of the host's native window objects."""
        return tuple(self.gui.windows)

    def detach_window_message_receiver(self, window, token):
        """Remove an attached token even if the Window is being invalidated."""
        receivers = window.get("_message_receivers")
        if receivers is not None:
            receivers.pop(token, None)

    def dispatch_window_message_receiver(self, token, message, wparam, lparam, userdata):
        """Call the registered numeric receiver, returning None for an unknown token."""
        receiver = self.gui.window_message_callbacks.get(token)
        return receiver(message, wparam, lparam, to_int(userdata)) if receiver is not None else None

    def video_format(self, extension, open_overlay):
        """Register a VideoOverlay factory for a storage extension such as '.swf'."""
        if not isinstance(extension, str):
            raise ValueError("A video extension is required")
        extension = extension.casefold()
        if (not extension.startswith(".") or not extension[1:].isalnum()
                or not callable(open_overlay) or extension in self._video_formats):
            raise ValueError("Invalid or duplicate video format: " + extension)
        self._video_formats[extension] = self.callback(open_overlay)

    def audio_decoder(self, extension, decode):
        """Register a decoder taking a binary stream and returning WavePCM or None."""
        if not isinstance(extension, str):
            raise ValueError("An audio extension is required")
        extension = extension.casefold()
        if (not extension.startswith(".") or not extension[1:].isalnum()
                or not callable(decode) or extension in self._audio_decoders):
            raise ValueError("Invalid or duplicate audio decoder: " + extension)
        self._audio_decoders[extension] = self.callback(decode)

    def transition(self, name, prepare):
        """Register a Layer transition option parser and displayable factory."""
        if not isinstance(name, str) or not name or not callable(prepare) or name in self._transitions:
            raise ValueError("Invalid or duplicate transition: %r" % name)
        self._transitions[name] = self.callback(prepare)

    def storage_media(self, scheme, media):
        """Register a storage scheme with exists, open, output, update and directory."""
        if (not isinstance(scheme, str) or not scheme.isascii() or not scheme.isalpha() or scheme != scheme.lower()
                or scheme in ("file", "zip") or scheme in self._storage_media):
            raise ValueError("Invalid or duplicate storage scheme: %r" % (scheme,))
        if not all(callable(getattr(media, method, None)) for method in ("exists", "open", "output", "update", "directory")):
            raise ValueError("Incomplete storage handler for " + scheme)

        def writer(open_writer):
            @contextmanager
            def stream(*args):
                if self._closed:
                    raise FileNotFoundError(args[0])

                with self._cache_scope.activity():
                    manager = open_writer(*args)
                    exit_method = type(manager).__exit__
                    output = type(manager).__enter__(manager)

                def close(*details):
                    with self._cache_scope.activity():
                        return exit_method(manager, *details)

                with ExitStack() as stack:
                    stack.push(close)
                    yield output
            return stream

        self._storage_media[scheme] = SimpleNamespace(
            exists=self.callback(media.exists), open=self.callback(media.open), directory=self.callback(media.directory),
            output=writer(media.output), update=writer(media.update),
        )


@dataclass
class _LoadedPlugin:
    provider: str
    exports: dict
    members: tuple
    uninstall: object
    targets: tuple
    window_receivers: tuple
    video_formats: tuple
    audio_decoders: tuple
    transitions: tuple
    storage_media: tuple
    context: PluginContext


class PluginRegistry:
    def __init__(self, interpreter, gui):
        self.interpreter = interpreter
        self.gui = gui
        self.providers = {**_declared_plugins(_plugin_module_names()), **_providers}
        self.loaded = {}
        self.changing = set()
        self.video_formats = {}
        self.audio_decoders = {}
        self.transitions = {}
        self._ready = False
        self._closed = False
        self._kag = None
        self._kag_handlers = None
        self._installed_tags = {}

    def bind_kag(self, kag, *, handlers=None, tolerate_conflicts=False):
        """Bind the dictionary used by the game's KAG tag dispatcher."""
        if self._closed:
            return
        explicit = handlers is not None
        if not explicit and isinstance(kag, TjsObject) and not kag.invalid:
            handlers = kag.props.get("tagHandlers")
        if type(handlers) is TjsObject and handlers.cls is None and not handlers.invalid:
            handlers = handlers.props
        elif type(handlers) is not dict or not explicit:
            if explicit:
                raise ValueError("KAG handler table must be a plain dictionary")
            handlers = None

        tags = {name: callback for plugin in self.loaded.values()
                for name, callback in plugin.context._kag_tags.items()}
        conflicts = self._tag_conflicts(tags, handlers)
        if conflicts and not tolerate_conflicts:
            raise TjsRuntimeError("KAG tag already exists: " + conflicts[0])
        for name in conflicts:
            _log.warning("Restored KAG handler took precedence over plugin tag %s", name)
            del tags[name]
        self._remove_tags(self._installed_tags.copy())
        self._kag, self._kag_handlers = kag, handlers
        self._install_tags(tags)

    def _tag_conflicts(self, tags, handlers):
        if handlers is None:
            return []
        return [name for name in tags if name in handlers
                and (handlers is not self._kag_handlers
                     or handlers[name] is not self._installed_tags.get(name, _MISSING))]

    def _install_tags(self, tags):
        if self._kag_handlers is None:
            return

        def tag_function(name, handler):
            def call(this, args):
                if self._installed_tags.get(name) is callback and self._kag_handlers.get(name) is callback:
                    return handler(self._kag, args[0] if args else None)
            callback = NativeFunction(name, call)
            return callback

        for name, handler in tags.items():
            callback = tag_function(name, handler)
            self._kag_handlers[name] = callback
            self._installed_tags[name] = callback

    def _remove_tags(self, tags):
        for name in tags:
            callback = self._installed_tags.pop(name, _MISSING)
            if callback is not _MISSING and self._kag_handlers.get(name, _MISSING) is callback:
                del self._kag_handlers[name]

    def _notify(self, context, event):
        for handler in tuple(context._events.get(event, ())):
            try:
                handler()
            except Exception:
                _log.exception("Plugin %s callback failed for %s", event, context.link_name)

    def emit(self, event):
        """Notify active links of game lifecycle events."""
        if event not in _EVENTS:
            raise ValueError("Unknown plugin session event: %r" % (event,))
        if self._closed:
            return
        if event == "ready":
            if self._ready:
                return
            self._ready = True
        for plugin in tuple(self.loaded.values()):
            self._notify(plugin.context, event)

    def load_startup_plugins(self, tpm_names=()):
        for name, provider in self.providers.items():
            if provider.autoload:
                self.link(name)
        if not tpm_names:
            return
        loaded = {plugin.provider for plugin in self.loaded.values()}
        missing = set()
        for filename in tpm_names:
            tpm = _module_name(filename)
            name = tpm if tpm in self.providers else tpm.removesuffix(".tpm") + ".dll"
            if name in loaded or tpm in missing:
                continue
            if name not in self.providers:
                missing.add(tpm)
                message = "No Python implementation registered for startup plugin: " + filename
                _log.warning(message)
                log = getattr(self.gui, "log", None)
                if log is not None:
                    log(message)
                continue
            self.link(name)
            loaded.add(name)

    def open_video_overlay(self, storage, owner, notify, *, with_policy=False):
        name = storage.partition("?")[0].replace("\\", "/").rsplit("/", 1)[-1]
        stem, dot, suffix = name.rpartition(".")
        extension = dot + suffix.casefold() if stem and dot else ""
        if extension == ".swf" and extension not in self.video_formats:
            self.link("krflash.dll")
        factory = self.video_formats.get(extension)
        enabled = getattr(factory, "_krkr_smart_cache_enabled", True)
        overlay = None
        if factory is not None:
            with plugin_cache_activity(enabled):
                overlay = factory(storage, owner, preserve_plugin_cache_activity(notify))
        if with_policy:
            return overlay, plugin_cache_allowed() and (overlay is None or enabled)
        return overlay

    def _resolve_interceptor(self, path, added, members):
        symbol, separator, member = path.partition(".")
        target = added.get(symbol, self.interpreter.get_global(symbol))
        if path in members:
            target = members[path][2]
        elif separator:
            if isinstance(target, TjsClass):
                target = target.lookup(member, None)
            elif isinstance(target, TjsObject):
                target = target.props.get(member)
            else:
                target = None
        if isinstance(target, BoundMethod):
            target = target.func
        if type(target) is not NativeFunction:
            raise TjsRuntimeError("Plugin interceptor target is not a native callable: " + path)
        return target

    def _resolve_members(self, context, added):
        resolved = {}
        seen = set()
        for path, (value, static) in {**context._methods, **context._properties}.items():
            symbol, _, member = path.partition(".")
            owner = added.get(symbol, self.interpreter.get_global(symbol))
            is_property = path in context._properties
            if isinstance(owner, NativeObject) and not is_property:
                members = owner.props
                taken = member in members
            elif symbol == "Array" and isinstance(owner, NativeFunction) and not (static or is_property):
                members = self.interpreter.array_methods
                taken = member in members
            elif isinstance(owner, NativeClass):
                if is_property:
                    members = owner.static_properties if static else owner.properties
                else:
                    members = owner.static_methods if static else owner.methods
                taken = (member in owner.static_methods or member in owner.static_properties
                         or member in owner.members or owner.lookup(member, None) is not None)
            else:
                raise TjsRuntimeError("Invalid native plugin member target: " + path)
            slot = id(owner), member
            if taken or slot in seen:
                raise TjsRuntimeError("Plugin member already exists: " + path)
            seen.add(slot)
            resolved[path] = (members, member, value)
        return resolved

    def link(self, path):
        load_name = to_str(path)
        name = _module_name(load_name)
        if self._closed:
            raise TjsRuntimeError("Plugin registry is closed")
        if load_name in self.changing:
            raise TjsRuntimeError("Plugin lifecycle is already running: " + name)
        if load_name in self.loaded:
            return
        provider = self.providers.get(name)
        if provider is None:
            raise TjsRuntimeError("No Python implementation registered for plugin: " + to_str(path))

        exports = self.interpreter.global_scope.vars
        context = PluginContext(self.interpreter, self.gui, name, link_name=load_name,
                                smart_cache=provider.smart_cache)
        self.changing.add(load_name)
        uninstall = None
        try:
            with context._cache_scope.activity():
                uninstall = provider.install(context)
            if uninstall is not None and not callable(uninstall):
                raise TypeError("Plugin installer must return a callable or None")
            added = {}
            for symbol, value in context._exports.items():
                if symbol not in exports:
                    added[symbol] = value
                else:
                    current_value = exports[symbol]
                    owned_by_same_plugin = any(
                        plugin.provider == name
                        and plugin.exports.get(symbol, _MISSING) is current_value
                        for plugin in self.loaded.values()
                    )
                    if owned_by_same_plugin:
                        added[symbol] = value
                    elif current_value is not value:
                        raise TjsRuntimeError("Plugin export already exists: " + symbol)
            members = self._resolve_members(context, added)
            hooks = {}
            for target, handler in context._interceptors.items():
                function = self._resolve_interceptor(target, added, members)
                if function in hooks:
                    raise TjsRuntimeError("Plugin already intercepts this callable: " + target)
                hooks[function] = handler
            for extension in context._video_formats:
                if extension in self.video_formats:
                    raise TjsRuntimeError("Plugin video format already registered: " + extension)
            for extension in context._audio_decoders:
                if extension in self.audio_decoders:
                    raise TjsRuntimeError("Plugin audio decoder already registered: " + extension)
            for transition in context._transitions:
                if transition in self.transitions:
                    raise TjsRuntimeError("Plugin transition already registered: " + transition)
            if context._storage_media:
                if context.storage is None:
                    raise TjsRuntimeError("Plugin requires a storage backend: " + name)
                for scheme in context._storage_media:
                    if scheme in context.storage.plugin_storage_media:
                        raise TjsRuntimeError("Plugin storage scheme already registered: " + scheme)
            for tag in context._kag_tags:
                if any(tag in plugin.context._kag_tags for plugin in self.loaded.values()):
                    raise TjsRuntimeError("KAG tag already registered: " + tag)
            conflicts = self._tag_conflicts(context._kag_tags, self._kag_handlers)
            if conflicts:
                raise TjsRuntimeError("KAG tag already exists: " + conflicts[0])
            exports.update(added)
            for registry, member, value in members.values():
                registry[member] = value
            dispatch = self.interpreter._native_interceptors
            for function, handler in hooks.items():
                dispatch.setdefault(function, {})[load_name] = handler
            self.gui.window_message_callbacks.update(context._window_receivers)
            self.video_formats.update(context._video_formats)
            self.audio_decoders.update(context._audio_decoders)
            self.transitions.update(context._transitions)
            if context._storage_media:
                context.storage.plugin_storage_media.update(context._storage_media)
            self._install_tags(context._kag_tags)
            self.loaded[load_name] = _LoadedPlugin(name, added, tuple(members.values()), uninstall,
                                                   tuple(hooks), tuple(context._window_receivers),
                                                   tuple(context._video_formats), tuple(context._audio_decoders),
                                                   tuple(context._transitions), tuple(context._storage_media), context)
            context._cache_scope.activate()
        except Exception as error:
            if callable(uninstall):
                try:
                    with context._cache_scope.activity():
                        uninstall()
                except Exception as cleanup_error:
                    error.add_note("Plugin cleanup failed: %s" % cleanup_error)
            context._close(error)
            raise
        finally:
            self.changing.remove(load_name)
        if self._ready:
            self._notify(context, "ready")

    def unlink(self, path):
        load_name = to_str(path)
        if load_name in self.changing:
            raise TjsRuntimeError("Plugin lifecycle is already running: " + load_name)
        plugin = self.loaded.get(load_name)
        if plugin is None:
            raise TjsRuntimeError("Plugin is not loaded: " + load_name)
        self.changing.add(load_name)
        try:
            if plugin.uninstall is not None:
                with plugin.context._cache_scope.activity():
                    if plugin.uninstall() is False:
                        return False
            self._detach(load_name, plugin)
            return True
        finally:
            self.changing.remove(load_name)

    def _detach(self, load_name, plugin):
        exports = self.interpreter.global_scope.vars
        for symbol, value in plugin.exports.items():
            if exports.get(symbol, _MISSING) is value:
                previous = next((
                    loaded.exports[symbol]
                    for other_name, loaded in reversed(tuple(self.loaded.items()))
                    if other_name != load_name
                    and loaded.provider == plugin.provider
                    and symbol in loaded.exports
                ), _MISSING)
                if previous is _MISSING:
                    del exports[symbol]
                else:
                    exports[symbol] = previous
        for members, member, value in plugin.members:
            if members.get(member, _MISSING) is value:
                del members[member]
        dispatch = self.interpreter._native_interceptors
        for function in plugin.targets:
            del dispatch[function][load_name]
            if not dispatch[function]:
                del dispatch[function]
        for token in plugin.window_receivers:
            self.gui.window_message_callbacks.pop(token, None)
        for extension in plugin.video_formats:
            del self.video_formats[extension]
        for extension in plugin.audio_decoders:
            del self.audio_decoders[extension]
        for transition in plugin.transitions:
            del self.transitions[transition]
        for scheme in plugin.storage_media:
            del self.gui.storage.plugin_storage_media[scheme]
        self._remove_tags(plugin.context._kag_tags)
        del self.loaded[load_name]
        plugin.context._close()

    def close(self):
        """Release the session's plugins in reverse link order at game exit."""
        if self.changing:
            raise TjsRuntimeError("Plugin lifecycle is already running")
        if self._closed:
            return
        self._closed = True
        for name in reversed(tuple(self.loaded)):
            if name not in self.loaded:
                continue
            try:
                self.unlink(name)
            except Exception:
                _log.exception("Plugin uninstall failed for %s at game exit", name)
            if name in self.loaded:
                self._detach(name, self.loaded[name])
        self._kag = self._kag_handlers = None

    def tjs_object(self):
        api = NativeObject(static_class_name="Plugins")

        def change(operation, args):
            if not args or not _module_name(args[0]):
                raise TjsRuntimeError("A plugin filename is required")
            return operation(args[0])

        api.set("finalize", NativeFunction("finalize", lambda this, args: None))
        api.set("link", NativeFunction("link", lambda this, args: change(self.link, args)))
        api.set("unlink", NativeFunction("unlink", lambda this, args: change(self.unlink, args)))
        api.set("getList", NativeFunction("getList", lambda this, args: TjsArray(self.loaded)))
        return api
