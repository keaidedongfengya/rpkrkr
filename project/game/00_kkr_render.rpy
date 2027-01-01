# Render KiriKiri's layer tree through Ren'Py displayables.

python early:
    class KrkrPadInput(renpy.display.behavior.Input):
        def event(self, ev, x, y, st):
            from renpy.display.behavior import map_event

            if self.editable and not self.edit_text and map_event(ev, "input_enter"):
                caret = self.caret_pos
                self.caret_pos += 1
                self.update_text(self.content[:caret] + "\n" + self.content[caret:], True)
                renpy.redraw(self, 0)
                raise renpy.IgnoreEvent()
            return super().event(ev, x, y, st)

    renpy.register_sl_displayable("krkr_pad_input", KrkrPadInput, "input", replaces=True).copy_properties("input")

    class KrkrWin32TemplateViewport(renpy.display.viewport.Viewport):
        def __init__(self, **properties):
            super().__init__(mousewheel=True, draggable=True, **properties)

        def event(self, ev, x, y, st):
            if 0 <= x < self.width and 0 <= y < self.height and (
                    renpy.map_event(ev, "viewport_wheelup") or renpy.map_event(ev, "viewport_wheeldown")):
                # Give an inner list the wheel before trying to scroll its dialog.
                result = renpy.display.layout.Container.event(self, ev, x, y, st)
                if result is not None:
                    return result
            return super().event(ev, x, y, st)

    renpy.register_sl_displayable("krkr_win32_client_viewport", KrkrWin32TemplateViewport,
                                  "viewport", 1, replaces=True).add_property("child_size")

init -9 python:

    import math
    import ntpath
    import os
    from collections import OrderedDict
    from weakref import WeakKeyDictionary, ref
    import pygame_sdl2 as _krkr_pygame
    from renpy.display.matrix import Matrix2D

    from rpkrkr.plugin_cache import plugin_cache_activity
    from rpkrkr.tjs.geometry import layer_clip
    from rpkrkr.tjs.layer_composite import (PASSTHROUGH_TYPES, complete_bitmap, has_special_blend,
                                            layer_child_alpha, layer_parent_alpha)
    from rpkrkr.tjs.menu import activate_menu_shortcut
    from rpkrkr.tjs.keyboard import virtual_key as _krkr_virtual_key
    from rpkrkr.tjs.native_gui import (KRKR_IMAGES, _window_primary_layer, exchange_layer_subtrees,
                                       legacy_drawer_ready, window_has_draw_device)
    from rpkrkr.tjs.interp import NULL, TjsArray
    from rpkrkr.tjs.layer_pixels import LayerPixels, straight_alpha_rgba

    _krkr_finger_events = {
        _krkr_pygame.FINGERDOWN: "onTouchDown",
        _krkr_pygame.FINGERMOTION: "onTouchMove",
        _krkr_pygame.FINGERUP: "onTouchUp",
        _krkr_pygame.FINGERCANCELED: "onTouchUp",
    }
    for _krkr_event in (*_krkr_finger_events, _krkr_pygame.DROPBEGIN,
                        _krkr_pygame.DROPFILE, _krkr_pygame.DROPCOMPLETE,
                        _krkr_pygame.DISPLAYORIENTATION):
        if _krkr_event not in config.pygame_events:
            config.pygame_events.append(_krkr_event)

    _krkr_ascii_lower = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")

    def _krkr_drop_storage(path):
        path = path.replace("\\", "/")
        if renpy.windows:
            path = path.translate(_krkr_ascii_lower)
            if path.startswith("//"):
                return "file:" + path
            drive, path = ntpath.splitdrive(path)
            return "file://./" + drive.rstrip(":") + path
        return "file://." + path

    #: KiriKiri's universal transition reveals darker mask values first.
    KRKR_UNIVERSAL_DARK_FIRST = True

    class KAGBitmapImage(renpy.display.im.ImageBase):
        obsolete = False
        const_size = True

        def __init__(self, rgba, size, software_alpha, opaque, owner, **kwargs):
            # Equal bitmaps can share an upload within one window. Another
            # window controls the lifetime of its own cached texture.
            super().__init__(rgba, size, software_alpha, opaque, owner, **kwargs)
            self.rgba = rgba
            self.size = size
            self.software_alpha = software_alpha
            self.opaque = opaque

        def load(self):
            rgba = self.rgba
            if self.software_alpha:
                width, height = self.size
                if type(rgba) is bytes and min(width, height) > 0 and width * height <= 16_777_216:
                    rgba = straight_alpha_rgba(rgba, width, height)
                else:
                    rgba = LayerPixels(width, height, rgba).straight_alpha_rgba()
            elif self.opaque and rgba[3::4].count(255) != self.size[0] * self.size[1]:
                rgba = bytearray(rgba)
                rgba[3::4] = b"\xff" * (self.size[0] * self.size[1])
            surface = renpy.display.pgrender.surface(self.size, True)
            surface.from_data(rgba)
            return surface

    class KAGPrefetchImage(renpy.display.im.Image):
        def __init__(self, filename):
            super().__init__(filename)
            if type(self) is KAGPrefetchImage:
                # The normal Image and native pixel readers share this cache key.
                self.identity = ("Image",) + self.identity[1:]

        def get_oversampled_image(self):
            image = super().get_oversampled_image()
            return self if image is self else type(self)(image.filename)

        def load(self, unscaled=False):
            try:
                backend = krkr_state.get("backend")
                prefetch = backend.runtime_prefetch if backend is not None else None
                surface = prefetch.take(self.filename) if prefetch is not None and prefetch.enabled else None
                prediction = backend.callback_image_prediction if backend is not None else None
                if surface is None and prediction is not None:
                    surface = prediction.take(self.filename)
                if surface is not None:
                    renpy.display.im.cache.add_load_log(self.filename)
                    return surface
            except Exception:
                pass
            return super().load(unscaled)

    class KAGOpaqueImage(KAGPrefetchImage):
        def get_oversampled_image(self):
            image = super().get_oversampled_image()
            return self if image is self else KAGOpaqueImage(image.filename)

        def load(self, unscaled=False):
            source = super().load(unscaled)
            if not source.get_masks()[3]:
                return source
            target = renpy.display.pgrender.surface(source.get_size(), True)
            identity = bytes(range(256))
            renpy.display.module.map(source, target, identity, identity, identity, b"\xff" * 256)
            return target

    def _krkr_frozen_images(entries, canvas, root=None):
        # Bitmap sources are already frozen by _freeze_entry. Resolve storage
        # images at their existing draw site, where resource lookup belongs.
        images = {}
        for entry in entries:
            left, top, right, bottom = entry["clip"]
            x, y = (a + b for a, b in zip(entry["origin"], entry["image_offset"]))
            if entry.get("opacity") == 0:
                continue
            image = entry.get("bitmap_image")
            if image is None and root is not None and entry.get("storage"):
                image = root._image(entry["storage"], opaque=entry["layer_type"] == 1)
            # The software canvas composites additive bitmap pixels directly.
            if image is None or (canvas and isinstance(image, KAGBitmapImage) and image.software_alpha):
                continue
            if not hasattr(image, "size"):
                images[id(image)] = image
                continue
            w, h = image.size
            if max(left, x) < min(right, x + w) and max(top, y) < min(bottom, y + h):
                images[id(image)] = image
        return tuple(images.values())

    class KAGSnapshot(renpy.Displayable):
        """Snapshot one KAG layer stack for a transition between the fore and back pages."""

        def __init__(self, root, entries, *, canvas=False, tree_order=False, presorted=False, **kwargs):
            super(KAGSnapshot, self).__init__(**kwargs)
            self.root = root
            self.entries = entries
            self.canvas = canvas
            self.tree_order = tree_order
            self.presorted = presorted
            self._drawn_images = _krkr_frozen_images(entries, canvas and not tree_order, root)

        def render(self, width, height, st, at):
            rv = renpy.Render(width, height)
            images = {}
            if self.tree_order:
                for entry in self.entries:
                    self.root._draw_entries(rv, (entry,), 1.0, width, height, st, at, images=images)
            else:
                self.root._draw_entries(rv, self.entries, 1.0, width, height, st, at,
                                        canvas=self.canvas, images=images, presorted=self.presorted)
            self._drawn_images = tuple(images.values())
            return rv

        def visit(self):
            return list(self._drawn_images)

        def __getstate__(self):
            # Snapshots hold live TJS layers and are discarded when saving.
            return {}

        def __setstate__(self, d):
            self.root = None
            self.entries = []
            self.canvas = False
            self.tree_order = False
            self.presorted = False
            self._drawn_images = ()

    class KAGTransitionScene(renpy.Displayable):
        def __init__(self, backdrop, transition, above):
            super().__init__()
            self.backdrop = backdrop
            self.transition = transition
            self.above = above
            self._drawn_images = _krkr_frozen_images(above, canvas=True, root=backdrop.root)

        def visit(self):
            return [self.backdrop, self.transition, *self._drawn_images]

        def render(self, width, height, st, at):
            rv = renpy.Render(width, height)
            for part in (self.backdrop, self.transition):
                rv.blit(renpy.render(part, width, height, st, at), (0, 0))
            images = {}
            self.backdrop.root._draw_entries(rv, self.above, 1.0, width, height, st, at,
                                             canvas=True, images=images)
            self._drawn_images = tuple(images.values())
            return rv

    class KAGPlacedTransition(renpy.Displayable):
        """Clip a transition in layer coordinates before adding it to the scene."""

        def __init__(self, child, position, clip, *, opacity=255, backdrop=None, size=None):
            super().__init__()
            self.child = child if opacity == 255 else Transform(child=child, alpha=opacity / 255.0)
            self.effect = child
            self.position = position
            self.clip = clip
            self.opacity = opacity
            self.backdrop = backdrop
            self.size = size

        def visit(self):
            return [self.child]

        def render(self, width, height, st, at):
            rv = renpy.Render(width, height)
            if self.backdrop is not None and not renpy.display.render.models:
                backdrop = renpy.render(self.backdrop, width, height, st, at)
                pixels = self.effect.software_frame(*self.size, st, at)
                _krkr_blit_additive(rv, backdrop, pixels, self.size, self.position, self.clip, self.opacity)
                renpy.redraw(self, 0)
                return rv
            frame = renpy.render(self.child, *(self.size or (width, height)), st, at)
            KAGRoot._blit_layer(rv, frame, *self.position, self.clip)
            return rv

    def _krkr_blit_additive(target, backdrop, rgba, size, position, clip, opacity):
        """Blend the stored RGB contribution over the software game canvas."""
        x, y = position
        w, h = size
        width, height = target.get_size()
        x0, y0 = max(0, x, clip[0]), max(0, y, clip[1])
        x1, y1 = min(width, x + w, clip[2]), min(height, y + h, clip[3])
        if x0 >= x1 or y0 >= y1 or opacity <= 0:
            return 0
        rect = (x0, y0, x1 - x0, y1 - y0)
        under = backdrop.subsurface(rect).render_to_texture(False).copy()
        source = renpy.display.pgrender.surface(size, True)
        source.from_data(rgba)
        if opacity != 255:
            scaled = renpy.display.pgrender.surface(size, True)
            ramp = bytes((value * opacity + 127) // 255 for value in range(256))
            renpy.display.module.map(source, scaled, ramp, ramp, ramp, ramp)
            source = scaled
        under.blit(source, (0, 0), (x0 - x, y0 - y, x1 - x0, y1 - y0),
                   special_flags=_krkr_pygame.BLEND_PREMULTIPLIED)
        target.blit(under, (x0, y0))
        return 1

    class KAGSoftwareDissolve(renpy.display.transition.Dissolve):
        """Keep the color of a layer when fading to or from transparent pixels."""
        _surfaces = None

        @staticmethod
        def _fill_clear_pixels(frame, other):
            # SW interpolates straight RGBA, then applies alpha on blit. Black
            # RGB in a cleared pixel would attenuate the visible color twice.
            # Copy the opposite RGB only where alpha is zero, preserving alpha.
            identity = bytes(range(256))
            clear = other.copy()
            renpy.display.module.map(other, clear, identity, identity, identity, bytes(256))
            result = frame.copy()
            renpy.display.module.imageblend(frame, clear, result, frame, b"\xff" + bytes(255))
            return result

        def render(self, width, height, st, at):
            if st >= self.time or renpy.game.less_updates:
                return super(KAGSoftwareDissolve, self).render(width, height, st, at)
            if self._surfaces is None or self._surfaces[0].get_size() != (width, height):
                old = renpy.render(self.old_widget, width, height, st, at).render_to_texture(True)
                new = renpy.render(self.new_widget, width, height, st, at).render_to_texture(True)
                self._surfaces = (self._fill_clear_pixels(old, new), self._fill_clear_pixels(new, old))
            old, new = self._surfaces
            mixed = old.copy()
            renpy.display.module.blend(old, new, mixed, int(st * 255 / self.time))
            rv = renpy.Render(width, height)
            rv.blit(mixed, (0, 0))
            renpy.redraw(self, 0)
            return rv

    class KAGRoot(renpy.Displayable, NoRollback):
        """Root displayable for the KAG layer tree."""

        #: Keep live TJS objects outside the displayable's saved state.
        _LIVE = {}
        _STORAGE_IMAGE_LIMIT = 256

        @property
        def kag(self):
            live = KAGRoot._LIVE.get(id(self))
            return live[0] if live else None

        @property
        def backend(self):
            live = KAGRoot._LIVE.get(id(self))
            return live[1] if live else None

        def __init__(self, kag, images, texts=None, rects=None, backend=None, **kwargs):
            super(KAGRoot, self).__init__(**kwargs)
            self.images = images
            self.texts = texts if texts is not None else {}
            self.rects = rects if rects is not None else {}
            try:
                self._live_key = id(self)
                KAGRoot._LIVE[self._live_key] = (kag, backend)
            except Exception:
                self._live_key = None
            #: KAG storage location saved with the displayable.
            self._cache = OrderedDict()
            self._drawn_images = ()
            self._bitmap_images = {}
            self._bitmap_sources = WeakKeyDictionary()
            self._cached_layer_images = WeakKeyDictionary()
            self._live_composites = WeakKeyDictionary()
            self._bitmap_image_owner = object()
            self._text_cache = {}
            # Transition state.
            self._prev_entries = None
            self._trans_start = None
            self._trans_started_at = None
            self._trans_duration = 0.0
            self._trans_src = None
            self._trans_dst = None
            self._trans_with_children = True
            self._trans_messages = ()
            self._trans_characters = ()
            self._trans_t = 1.0
            #: Layer awaiting transition cleanup outside the render call.
            self._trans_finished = None
            #: Whether the transition still needs to be committed to KAG.
            self._trans_pending = False
            #: Displayable that composites the transition.
            self._trans_disp = None
            self._trans_plugin_final = None
            #: Static layers around a layer transition.
            self._trans_static = None
            self._pointer_hover = None
            self._pointer_capture = {}
            self._left_down_pos = None
            self._left_double_click = False
            self._left_dismiss_consumed = False
            self._drop_files = None
            if backend is not None:
                backend.input_roots[kag] = self
                touch = kag.get("_touch_state")
                if touch is not None and renpy.mobile:
                    touch.available = True
            self._right_button_down = None
            self._game_press_pos = None
            self._trans_old = None
            self._trans_new = None

        def __getstate__(self):
            """Exclude live TJS objects and render caches from saves."""
            d = dict(self.__dict__)
            d.pop("kag", None)
            d.pop("backend", None)
            d["images"] = {}
            d["texts"] = {}
            d["rects"] = {}
            d["_cache"] = {}
            d.pop("_drawn_images", None)
            d.pop("_bitmap_images", None)
            d.pop("_bitmap_sources", None)
            d.pop("_cached_layer_images", None)
            d.pop("_live_composites", None)
            d.pop("_bitmap_image_owner", None)
            d["_text_cache"] = {}
            d["_trans_disp"] = None
            d["_trans_plugin_final"] = None
            d["_trans_src"] = None
            d["_trans_dst"] = None
            d["_trans_static"] = None
            d["_trans_old"] = None
            d["_trans_new"] = None
            d["_prev_entries"] = None
            d["_trans_finished"] = None
            d["_trans_pending"] = False
            d["_trans_started_at"] = None
            d["_trans_messages"] = ()
            d["_trans_characters"] = ()
            d["_pointer_hover"] = None
            d["_pointer_capture"] = {}
            d["_left_down_pos"] = None
            d["_left_double_click"] = False
            d["_left_dismiss_consumed"] = False
            d["_drop_files"] = None
            d.pop("_host_client_size", None)
            d["_right_button_down"] = None
            d.pop("_game_press_pos", None)
            return d

        def __setstate__(self, d):
            self.__dict__.update(d)
            try:
                live = KAGRoot._LIVE.get(getattr(self, "_live_key", None))
            except Exception:
                live = None
            self._cache = OrderedDict()
            self._drawn_images = ()
            self._bitmap_images = {}
            self._bitmap_sources = WeakKeyDictionary()
            self._cached_layer_images = WeakKeyDictionary()
            self._live_composites = WeakKeyDictionary()
            self._bitmap_image_owner = object()
            if not isinstance(getattr(self, "_text_cache", None), dict):
                self._text_cache = {}
            self._trans_disp = None
            self._trans_plugin_final = None
            self._trans_old = None
            self._trans_new = None
            self._trans_pending = False
            self._trans_started_at = None
            self._trans_finished = None
            self._trans_messages = ()
            self._trans_characters = ()
            self._pointer_hover = None
            self._pointer_capture = {}
            self._left_down_pos = None
            self._left_double_click = False
            self._left_dismiss_consumed = False
            self._drop_files = None
            self.__dict__.pop("_host_client_size", None)
            self._right_button_down = None
            self._game_press_pos = None

        def _image(self, storage, *, opaque=False):
            path = self.backend.resolve_image(storage) if self.backend is not None else None
            if path is None:
                return None
            key = (path, True) if opaque else path
            displayable = self._cache.get(key)
            if displayable is None:
                image = self.backend.runtime_image_factory or renpy.display.im.Image
                displayable = KAGOpaqueImage(path) if opaque else image(path)
                self._cache[key] = displayable
                if len(self._cache) > self._STORAGE_IMAGE_LIMIT:
                    self._cache.popitem(last=False)
            else:
                self._cache.move_to_end(key)
            return displayable

        def _image_dependencies(self, entries):
            """Return only resources belonging to the currently presented tree."""
            result = {}
            for entry in entries:
                layer = entry.get("layer")
                if layer is None or layer.invalid:
                    continue
                try:
                    if not self.backend.is_primary(layer) or not self.backend.interp.get_member(layer, "nodeVisible"):
                        continue
                except Exception:
                    continue
                storage = entry.get("storage") or self.images.get(id(layer))
                image = entry.get("bitmap_image")
                if image is None and storage:
                    image = self._image(storage, opaque=layer.get("type") == 1)
                if image is not None:
                    result[id(image)] = image
            return tuple(result.values())

        def _draw_texts(self, rv, layer, width, height, st, at, origin, clip):
            entries = self.texts.get(id(layer))
            if not entries:
                return
            for (x, y, text, color) in entries:
                try:
                    key = (text, color)
                    d = self._text_cache.get(key)
                    if d is None:
                        d = renpy.text.text.Text(
                            text, color="#%06x" % (int(color) & 0xFFFFFF), size=24)
                        self._text_cache[key] = d
                    cr = renpy.render(d, width, height, st, at)
                    self._blit_layer(rv, cr, origin[0] + x, origin[1] + y, clip)
                except Exception as _e:
                    try:
                        _errs = krkr_state.setdefault('render_errors', [])
                        if len(_errs) < 8: _errs.append(repr(_e))
                    except Exception:
                        pass
                    continue

        def _draw_layer(self, rv, layer, width, height, st, at, images):
            if (layer is None or layer.invalid
                    or not self.backend.interp.get_member(layer, "nodeVisible")):
                return 0
            count = 0
            origin = self._layer_origin(layer)
            clip = layer_clip(layer, origin)
            try:
                rect = None
                if rect is not None:
                    try:
                        rx, ry, rw, rh, rcolor = rect.items
                        d = Solid(color="#%06x" % (int(rcolor) & 0xFFFFFF))
                        cr = renpy.render(d, rw, rh, st, at)
                        rv.blit(cr, (rx, ry))
                        count += 1
                    except Exception:
                        pass

                has_image = not layer.get("_without_image")
                storage = layer._rpkrkr_image_storage if has_image else None
                if has_image and not storage:
                    storage = self.images.get(id(layer))
                if has_image and not storage:
                    win = layer.get("window")
                    if win is not None:
                        imgs = win.get("_krkr_images")
                        nm = layer.get("_name")
                        if imgs is not None and nm:
                            storage = imgs.get(nm)
                if has_image and not storage and self.kag is not None:
                    w2 = layer.get("window") or self.kag
                    imgs2 = w2.get("_krkr_images")
                    nm2 = layer.get("_name")
                    if imgs2 is not None and nm2:
                        storage = imgs2.get(nm2)
                if storage:
                    d = self._image(storage, opaque=layer.get("type") == 1)
                    if d is not None:
                        cr = renpy.render(d, width, height, st, at)
                        dx, dy = self._image_offset(layer)
                        painted = self._blit_layer(rv, cr, origin[0] + dx, origin[1] + dy, clip)
                        if painted:
                            images[id(d)] = d
                        count += painted

                self._draw_texts(rv, layer, width, height, st, at, origin, clip)

                children = layer.get("children")
                if children is not None:
                    for child in children.items:
                        count += self._draw_layer(rv, child, width, height, st, at, images)
            except Exception:
                pass
            return count

        def _draw_page(self, rv, page, width, height, st, at, images):
            if page is None:
                return 0
            count = self._draw_layer(rv, page.get("base"), width, height, st, at, images)
            for key in ("layers", "messages"):
                arr = page.get(key)
                if arr is not None:
                    for layer in arr.items:
                        count += self._draw_layer(rv, layer, width, height, st, at, images)
            return count

        def _window_entries(self):
            return (entry for entry in self.backend.loaded.values()
                    if entry["layer"].get("window") is self.kag)

        def _layer_origin(self, layer, stop_at=None):
            """Convert layer-local coordinates by accumulating parent offsets.

            KAG moves finalized text from the line layer into the message layer.
            Using the same offsets before and after that move keeps glyphs in place.
            """
            x = y = 0
            cur = layer
            seen = set()
            while cur is not None and cur is not stop_at and id(cur) not in seen:
                seen.add(id(cur))
                try:
                    x += int(cur.get("left") or 0)
                    y += int(cur.get("top") or 0)
                except Exception:
                    pass
                try:
                    cur = cur.get("parent")
                except Exception:
                    cur = None
            return x, y

        def _viewport_transform(self):
            if self.backend is None:
                return 1.0, 1.0, 0.0, 0.0
            width, height = getattr(self, "_viewport_size", (config.screen_width, config.screen_height))
            sx, sy, left, top = self.backend.window_viewport(self.kag, width, height)
            bars = getattr(self, "_legacy_scrollbars", None)
            if bars is not None:
                offset_x, offset_y = bars.clamp(self.kag.get("_legacy_scroll") or (0, 0))
                left -= offset_x
                top -= offset_y
            return sx, sy, left, top

        def _scene_extent(self, width, height):
            self._viewport_size = (width, height)
            self._legacy_scrollbars = self.backend.window_scrollbars(self.kag, width, height) if self.backend is not None else None
            if self.backend is not None and self.kag is self.backend.main_window:
                self.backend.viewport_size = (width, height)
                client_size = renpy.get_physical_size()
                previous = getattr(self, "_host_client_size", None)
                if client_size != previous:
                    self._host_client_size = client_size
                    if previous is not None:
                        def resized():
                            if (self._host_client_size == client_size and self.kag is not None
                                    and self.kag.get("visible")):
                                self.backend.dispatch_input(self.kag, "onResize", [])
                        self.backend.schedule(0, resized)
            sx, sy, left, top = self._viewport_transform()
            bars = self._legacy_scrollbars
            if bars is not None:
                width, height = bars.width, bars.height
            elif (sx, sy) == (1.0, 1.0):
                return width, height
            fore = self.kag.get("fore") if self.kag is not None else None
            base = fore.get("base") if fore is not None else _window_primary_layer(self.kag)
            if base is None:
                return width, height
            max_width = max(width, int(base.get("width") or 0))
            max_height = max(height, int(base.get("height") or 0))
            return (max(1, min(max_width, math.ceil((width - left) / sx))),
                    max(1, min(max_height, math.ceil((height - top) / sy))))

        def _place_viewport(self, content, width, height):
            bars = self._legacy_scrollbars
            if bars is not None:
                viewport = renpy.Render(width, height)
                viewport.blit(self._place_viewport_content(content, bars.width, bars.height, clip=True), (0, 0))
                self._draw_scrollbars(viewport, bars, width, height)
                return viewport
            return self._place_viewport_content(content, width, height)

        def _place_viewport_content(self, content, width, height, clip=False):
            sx, sy, left, top = self._viewport_transform()
            if not clip and (sx, sy, left, top) == (1.0, 1.0, 0.0, 0.0):
                return content
            placed = renpy.Render(width, height)
            placed.xclipping = placed.yclipping = True
            x, y = round(left), round(top)
            if x >= width or y >= height:
                return placed
            if (sx, sy) != (1.0, 1.0):
                src_width, src_height = content.get_size()
                scaled = renpy.Render(max(1, min(width - x, math.ceil(src_width * sx))),
                                      max(1, min(height - y, math.ceil(src_height * sy))))
                scaled.forward = Matrix2D(1 / sx, 0, 0, 1 / sy)
                scaled.reverse = Matrix2D(sx, 0, 0, sy)
                scaled.blit(content, (0, 0))
                content = scaled
            placed.blit(content, (x, y))
            return placed

        def _draw_scrollbars(self, render, bars, width, height):
            position = bars.clamp(self.kag.get("_legacy_scroll") or (0, 0))
            track = Solid("#e3e3e3")
            handle = Solid("#858585")

            def paint(displayable, x, y, w, h):
                render.blit(renpy.render(displayable, w, h, 0, 0), (x, y))

            if bars.horizontal:
                paint(track, 0, bars.height, width, bars.thickness)
                start, length = bars.thumb(0, position[0])
                paint(handle, start, bars.height + 2, length, bars.thickness - 4)
            if bars.vertical:
                paint(track, bars.width, 0, bars.thickness, height)
                start, length = bars.thumb(1, position[1])
                paint(handle, bars.width + 2, start, bars.thickness - 4, length)

        def _legacy_scroll_event(self, event, x, y):
            import pygame_sdl2 as pygame

            bars = getattr(self, "_legacy_scrollbars", None)
            if event.type == pygame.WINDOWFOCUSLOST or bars is None or not self.kag.get("_show_scroll_bars"):
                self._legacy_scroll_drag = None
                return False
            moving = event.type == pygame.MOUSEMOTION
            button = getattr(event, "button", 0)
            press = event.type == pygame.MOUSEBUTTONDOWN and button == 1
            release = event.type == pygame.MOUSEBUTTONUP and button == 1
            wheel = event.type == pygame.MOUSEWHEEL
            dragging = getattr(self, "_legacy_scroll_drag", None)
            if dragging is None:
                horizontal = bars.horizontal and 0 <= x < bars.width and bars.height <= y < bars.height + bars.thickness
                vertical = bars.vertical and 0 <= y < bars.height and bars.width <= x < bars.width + bars.thickness
                if not (horizontal or vertical):
                    return False
                axis = 0 if horizontal else 1
            else:
                axis = dragging[0]
            pointer = (x, y)[axis]
            position = list(bars.clamp(self.kag.get("_legacy_scroll") or (0, 0)))
            before = tuple(position)
            if dragging is not None and (moving or release):
                position[axis] = bars.from_thumb(axis, pointer - dragging[1])
            if release:
                self._legacy_scroll_drag = None
            elif press:
                start, length = bars.thumb(axis, position[axis])
                if start <= pointer < start + length:
                    self._legacy_scroll_drag = axis, pointer - start
                else:
                    position[axis] += (bars.width, bars.height)[axis] * (-1 if pointer < start else 1)
            elif wheel:
                position[axis] -= (event.x if axis == 0 and event.x else event.y) * 42
            after = bars.clamp(position)
            if after != before:
                self.kag.set("_legacy_scroll", after)
                renpy.redraw(self, 0)
            return bool(moving or press or release or wheel or event.type in (pygame.MOUSEBUTTONDOWN, pygame.MOUSEBUTTONUP))

        @staticmethod
        def _image_offset(layer):
            return int(layer.get("imageLeft") or 0), int(layer.get("imageTop") or 0)

        @staticmethod
        def _blit_layer(target, frame, x, y, clip):
            width, height = frame.get_size()
            left, top, right, bottom = clip
            x0, y0 = max(x, left), max(y, top)
            x1, y1 = min(x + width, right), min(y + height, bottom)
            if x0 >= x1 or y0 >= y1:
                return 0
            if (x0, y0, x1, y1) != (x, y, x + width, y + height):
                frame = frame.subsurface((x0 - x, y0 - y, x1 - x0, y1 - y0))
            target.blit(frame, (x0, y0))
            return 1

        def _bitmap_image(self, bitmap, layer_type):
            bitmap.sync_native()
            size = bitmap.width, bitmap.height
            previous = self._bitmap_sources.get(bitmap)
            previous = previous() if previous is not None else None
            # Reuse the immutable buffer only after comparing the current pixels.
            if previous is not None and previous.size == size and previous.rgba == bitmap.data:
                rgba = previous.rgba
            else:
                rgba = bytes(bitmap.data)
            add_alpha = layer_type == 12  # ltAddAlpha stores coverage-weighted RGB.
            opaque = layer_type == 1
            software_alpha = add_alpha and renpy.get_renderer_info().get("renderer") == "sw"
            key = (rgba, size, add_alpha, software_alpha, opaque)
            image = self._bitmap_images.get(key)
            if image is None:
                options = {"premultiply": False, "optimize_bounds": False} if add_alpha and not software_alpha else {}
                image = KAGBitmapImage(rgba, size, software_alpha, opaque, self._bitmap_image_owner, **options)
                self._bitmap_images[key] = image
            if previous is not image:
                self._bitmap_sources[bitmap] = ref(image)
            return image

        def _prune_bitmap_images(self, used, *, release_all=False):
            # Ren'Py's static image cache may keep all images used during the
            # current interaction. KAG bitmaps change within an interaction.
            cache = renpy.display.im.cache
            if release_all:
                self._cached_layer_images.clear()
                self._bitmap_sources.clear()
                self._live_composites.clear()
            for layer, image in tuple(self._cached_layer_images.items()):
                if not layer.invalid and layer.get("_cached"):
                    used.add(image)
                else:
                    self._cached_layer_images.pop(layer, None)
            for key, image in list(self._bitmap_images.items()):
                if image not in used:
                    del self._bitmap_images[key]
                    with cache.lock:
                        entry = cache.cache.get(image)
                        if entry is not None:
                            cache.kill(entry)

        def _composite_rect(self, layer, entry):
            frame_graphic = entry.get("frame_graphic") if entry.get("frozen") else layer.get("frameGraphic")
            if entry.get("storage") and frame_graphic:
                return None
            if "メッセージ" in (layer.get("_name") or "") and layer is not self.kag.get("current"):
                return None
            return entry.get("rect")

        @staticmethod
        def _composite_source(layer, pixels, rect):
            if rect is None:
                return pixels
            x, y, w, h, color = rect
            if pixels is None:
                # Deferred rectangles use the layer clip when drawn directly.
                # The previous bitmap dimensions do not bound this draw.
                dx, dy = KAGRoot._image_offset(layer)
                size = (min(x + w, int(layer.get("width") or 0) - dx),
                        min(y + h, int(layer.get("height") or 0) - dy))
                if max(0, x) >= size[0] or max(0, y) >= size[1]:
                    return None
            else:
                size = pixels.width, pixels.height
            frame = LayerPixels(*size)
            frame.fill((x, y, w, h), int(color))
            if pixels is not None:
                frame.copy(pixels, (0, 0, *size), (0, 0, *size), blend=True)
            return frame

        def _complete_live_bitmap(self, root, nodes, visible, layers, used, region):
            sources = {}
            signature = [region]
            keys = ("type", "width", "height", "left", "top", "imageWidth", "imageHeight",
                    "imageLeft", "imageTop", "opacity", "neutralColor")
            for node in nodes:
                entry = layers.get(node, {})
                bitmap = entry.get("pixels")
                image = entry.get("bitmap_image")
                storage = entry.get("storage")
                if bitmap is not None:
                    image = self._bitmap_image(bitmap, node.get("type"))
                    used.add(image)
                elif storage and image is None:
                    bitmap = self.backend.read_layer_pixels(storage)
                    image = self._bitmap_image(bitmap, node.get("type"))
                    used.add(image)
                rect = self._composite_rect(node, entry)
                sources[node] = image, rect
                signature.append((id(node), id(node.get("parent")), image, rect, *(node.get(key) for key in keys)))

            previous = self._live_composites.get(root)
            if previous is not None and previous[0] == signature:
                return previous[1]

            def pixels_for(node):
                image, rect = sources[node]
                pixels = LayerPixels(*image.size, image.rgba) if image is not None else None
                return self._composite_source(node, pixels, rect)

            pixels = complete_bitmap(root, pixels_for, include_layer=visible.__contains__, region=region)
            if pixels is None:
                return None
            image = self._bitmap_image(pixels, root.get("type"))
            self._live_composites[root] = signature, image
            return image

        def _blend_live_layers(self, entries, used, width, height):
            """Complete the native parent bitmap when a child needs its destination RGB."""
            roots = set()
            for layer in tuple(self.backend.special_blend_layers):
                if (layer.invalid or layer.get("window") is not self.kag or not self.backend.is_primary(layer)
                        or not layer_child_alpha(layer) or not layer_parent_alpha(layer)
                        or not self.backend.interp.get_member(layer, "nodeVisible")):
                    continue
                parent = layer.get("parent")
                while parent not in (None, NULL) and parent.get("type") in PASSTHROUGH_TYPES:
                    parent = parent.get("parent")
                if parent not in (None, NULL):
                    roots.add(parent)
            if not roots:
                self._live_composites.clear()
                return entries

            layers = {entry["layer"]: entry for entry in entries
                      if entry.get("layer") not in (None, NULL) and not entry["layer"].invalid}
            parents = {root for root in roots if not any(
                root is not other and self._in_transition_tree(root, other) for other in roots)}
            for root in tuple(self._live_composites):
                if root not in parents:
                    del self._live_composites[root]

            grouped = {}
            replacements = {}
            for root in parents:
                origin = self._layer_origin(root)
                x, y = origin
                l, t, r, b = layer_clip(root, origin)
                clip = (max(l, 0), max(t, 0), min(r, width), min(b, height))
                if clip[0] >= clip[2] or clip[1] >= clip[3]:
                    continue
                region = (clip[0] - x, clip[1] - y, clip[2] - x, clip[3] - y)
                nodes = []

                def collect(node):
                    nodes.append(node)
                    for child in getattr(node.get("children"), "items", ()):
                        if (not child.invalid and child.get("visible") and child.get("opacity")
                                and self.backend.is_primary(child)):
                            collect(child)

                collect(root)
                visible = set(nodes)
                try:
                    image = self._complete_live_bitmap(root, nodes, visible, layers, used, region)
                except (OSError, ValueError):
                    self._live_composites.pop(root, None)
                    continue
                if image is None:
                    continue
                used.add(image)
                replacements[root] = {
                    "layer": root, "bitmap_image": image, "image_offset": (region[0], region[1]),
                    "origin": origin, "clip": clip,
                }
                grouped.update((node, root) for node in nodes)

            result = []
            remaining_roots = set(replacements)
            for entry in entries:
                layer = entry["layer"]
                root = grouped.get(layer)
                if root is None:
                    result.append(entry)
                    continue
                if root in remaining_roots and (layer is root or root not in layers):
                    result.append(replacements[root])
                    remaining_roots.remove(root)
                if entry.get("texts"):
                    # KAG draws its deferred message glyphs over the graphic layers.
                    result.append({"layer": layer, "texts": entry["texts"]})
            return result

        def _blend_snapshot_layers(self, entries):
            """Resolve destination-dependent pixels in each frozen old/new image."""
            blends = [e["layer"] for e in entries if has_special_blend(e["layer_type"])
                      and e["opacity"] != 0 and e.get("parent_alpha", 1.0)
                      and (e["bitmap_image"] is not None or e["storage"] or e["rect"])]
            if not blends:
                return entries

            layers = {e["layer"]: e for e in entries}

            def source(layer):
                entry = layers.get(layer)
                return entry["source_layer"] if entry is not None else layer

            roots = set()
            for layer in blends:
                parent = layer.get("parent")
                while parent not in (None, NULL) and source(parent).get("type") in PASSTHROUGH_TYPES:
                    parent = parent.get("parent")
                if parent not in (None, NULL):
                    roots.add(parent)
            roots = {root for root in roots if not any(
                root is not other and self._in_transition_tree(root, other) for other in roots)}
            grouped, replacements = {}, {}
            for root in roots:
                group = {layer for layer in layers if self._in_transition_tree(layer, root)}
                # Keep intermediate containers even if they do not have a drawable entry.
                visible = {root}
                for layer in group:
                    while layer not in visible:
                        visible.add(layer)
                        layer = layer.get("parent")

                def origin(layer):
                    if layer in layers:
                        return layers[layer]["origin"]
                    if layer is root:
                        return self._layer_origin(layer)
                    x, y = origin(layer.get("parent"))
                    return x + int(layer.get("left") or 0), y + int(layer.get("top") or 0)

                def layout_for(layer):
                    node = source(layer)
                    x, y = origin(layer)
                    px, py = (x, y) if layer is root else origin(layer.get("parent"))
                    return {"visible": True, "left": x - px, "top": y - py, **{
                        key: node.get(key) for key in (
                            "type", "width", "height", "opacity", "imageLeft", "imageTop", "neutralColor")
                    }}

                def pixels_for(layer):
                    entry = layers.get(layer)
                    if entry is None:
                        return None
                    node = source(layer)
                    image = entry["bitmap_image"]
                    if image is not None:
                        pixels = LayerPixels(*image.size, image.rgba)
                    elif entry["storage"]:
                        pixels = self.backend.read_layer_pixels(entry["storage"])
                    else:
                        pixels = None
                    return self._composite_source(node, pixels, self._composite_rect(layer, entry))

                x, y = origin(root)
                base = layers.get(root)
                clip = base["clip"] if base is not None else layer_clip(root, (x, y))
                region = (clip[0] - x, clip[1] - y, clip[2] - x, clip[3] - y)
                try:
                    pixels = complete_bitmap(root, pixels_for, include_layer=visible.__contains__,
                                             layout_for=layout_for, region=region)
                except (OSError, ValueError):
                    continue
                if pixels is None:
                    continue
                node = source(root)
                kind = node.get("type")
                replacements[root] = {
                    "layer": root, "layer_type": kind, "bitmap_image": self._bitmap_image(pixels, kind),
                    "origin": (x, y), "clip": clip, "image_offset": (region[0], region[1]),
                    "opacity": base["opacity"] if base is not None else node.get("opacity"),
                    "parent_alpha": base.get("parent_alpha", 1.0) if base is not None else layer_parent_alpha(root),
                    "frozen": True,
                }
                grouped.update((layer, root) for layer in group)

            result = []
            for entry in entries:
                layer = entry["layer"]
                root = grouped.get(layer)
                if root is None:
                    result.append(entry)
                    continue
                if layer is root or root not in layers:
                    replacement = replacements.pop(root, None)
                    if replacement is not None:
                        result.append(replacement)
                if entry["texts"]:
                    result.append(dict(entry, bitmap_image=None, storage="", rect=None))
            return result

        def _ordered_entries(self, entries, page=None):
            entries = list(entries)
            if page is None and self.kag is not None:
                page = self.kag.get("fore")
            if page not in (None, NULL):
                entries.sort(key=lambda entry: self._page_draw_order(entry.get("layer"), page))
            return self.backend.order_layers(entries, lambda entry: entry.get("layer"))

        def _draw_entries(self, rv, entries, alpha, width, height, st, at, *, live=False, canvas=False,
                          images=None, presorted=False):
            drawn = 0
            current = self.kag.get("current") if self.kag is not None else None
            if not presorted:
                entries = self._ordered_entries(entries)
            # Draw a glyph once if a finalized line is present in both message layers for one frame.
            self._drawn_chars = set()
            text_layers = []
            used_bitmap_images = set() if live else None
            if live:
                entries = self._blend_live_layers(entries, used_bitmap_images, width, height)

            # Draw layer fills and images before text.
            for entry in entries:
                try:
                    layer = entry.get("layer")
                    if layer is None or layer is self.kag or layer.invalid:
                        continue
                    # Transition snapshots already account for layer visibility.
                    frozen = bool(entry.get("frozen"))
                    layer_type = entry["layer_type"] if frozen else layer.get("type")
                    if not frozen:
                        if not self.backend.is_primary(layer):
                            continue
                        if not self.backend.interp.get_member(layer, "nodeVisible"):
                            continue
                    parent_alpha = entry.get("parent_alpha", 1.0) if frozen else layer_parent_alpha(layer)
                    if not parent_alpha:
                        continue
                    origin = entry["origin"] if "origin" in entry else self._layer_origin(layer)
                    left, top = origin
                    clip = entry["clip"] if "clip" in entry else layer_clip(layer, origin)
                    if clip[0] >= clip[2] or clip[1] >= clip[3]:
                        continue
                    dx, dy = entry["image_offset"] if "image_offset" in entry else self._image_offset(layer)
                    if entry.get("texts"):
                        text_layers.append((entry, layer, origin, clip, dx, dy, parent_alpha))
                    # Preserve zero opacity for fully transparent message backgrounds.
                    _op = entry.get("opacity") if frozen else layer.get("opacity")
                    opacity = 255 if _op is None else int(_op)
                    a = max(0.0, min(1.0, opacity / 255.0)) * alpha * parent_alpha
                    rect = entry.get("rect")
                    frame_graphic = entry.get("frame_graphic") if frozen else layer.get("frameGraphic")
                    if frame_graphic and entry.get("storage"):
                        # Saved layers can contain both an image and a previous fill.
                        rect = None
                    if rect and layer is not None:
                        nm = layer.get("_name") or ""
                        # A message background can appear before the first glyph is drawn.
                        if "メッセージ" in nm and layer is not current:
                            rect = None
                    if rect:
                        rx, ry, rw, rh, rc = rect
                        # KAG uses ARGB. A zero fill clears the layer with fully transparent pixels.
                        ra = ((int(rc) >> 24) & 0xFF) / 255.0
                        if ra > 0 and rw > 0 and rh > 0:
                            a_rect = a * ra
                            d = Solid(color="#%06x" % (int(rc) & 0xFFFFFF))
                            if a_rect < 1.0:
                                d = Transform(child=d, alpha=a_rect)
                            cr = renpy.render(d, rw, rh, st, at)
                            drawn += self._blit_layer(rv, cr, left + dx + rx, top + dy + ry, clip)

                    d = entry.get("bitmap_image")
                    bitmap = entry.get("pixels")
                    if bitmap is not None:
                        d = self._bitmap_image(bitmap, layer_type)
                        if live and layer.get("_cached"):
                            self._cached_layer_images[layer] = d
                    if d is None:
                        d = self._image(entry.get("storage"), opaque=layer_type == 1)
                    elif live:
                        used_bitmap_images.add(d)
                    if d is not None:
                        if (live or canvas) and isinstance(d, KAGBitmapImage) and d.software_alpha:
                            painted = _krkr_blit_additive(rv, rv, d.rgba, d.size, (left + dx, top + dy),
                                                          clip, round(a * 255))
                            if painted and images is not None:
                                images[id(d)] = d
                            drawn += painted
                            continue
                        source = d
                        if a < 1.0:
                            d = Transform(child=d, alpha=a)
                        cr = renpy.render(d, width, height, st, at)
                        painted = self._blit_layer(rv, cr, left + dx, top + dy, clip)
                        if painted and a and images is not None:
                            images[id(source)] = source
                        drawn += painted
                except Exception as _e:
                    try:
                        _errs = krkr_state.setdefault('render_errors', [])
                        if len(_errs) < 8: _errs.append(repr(_e))
                    except Exception:
                        pass
                    continue

            if live:
                self._prune_bitmap_images(used_bitmap_images)

            # Draw text after all backgrounds so later image entries cannot cover it.
            resolved_fonts = {}
            for entry, layer, (ox, oy), clip, dx, dy, parent_alpha in text_layers:
                try:
                    # KAG message background opacity is separate from text alpha.
                    a_text = alpha * parent_alpha

                    font = layer.get("font") if layer is not None else None
                    fsize = 24
                    face = None
                    if font is not None:
                        try:
                            # KAG font heights can be negative.
                            fsize = abs(int(font.get("height")
                                            or font.get("size") or 24)) or 24
                        except Exception:
                            fsize = 24
                        try:
                            face = font.get("face") or None
                        except Exception:
                            face = None
                    ox, oy = ox + dx, oy + dy
                    _texts = entry.get("texts") or {}
                    # Layer entries may come from ordinary Python dictionaries or Ren'Py's revertable dictionaries.
                    if hasattr(_texts, "values"):
                        _texts = list(_texts.values())
                    else:
                        _texts = list(_texts)

                    # KAG positions each glyph separately and keeps existing positions when appending text.
                    _seen = getattr(self, "_drawn_chars", None)
                    for _item in _texts:
                        try:
                            if len(_item) >= 6:
                                _x, _y, _txt, _col, _sz, _fc = _item[:6]
                            else:
                                _x, _y, _txt, _col = _item[:4]
                                _sz, _fc = fsize, face
                            _sz = int(_sz or fsize or 24) or 24
                            face_is_file_name = bool(_item[8]) if len(_item) > 8 else False
                            font_key = (_fc, face_is_file_name)
                            if font_key not in resolved_fonts:
                                resolved_fonts[font_key] = self.backend.resolve_text_font(*font_key)
                            _fc, using_fallback = resolved_fonts[font_key]
                            style = tuple(_item[6]) if len(_item) > 6 and _item[6] else (False, False, False, False, 0)
                            paint = tuple(_item[7]) if len(_item) > 7 and _item[7] else (255, True, 0, 0, 0, 0, 0)
                            bold, italic, underline, strikeout, angle = style
                            opacity, antialias, shadow, shadow_color, shadow_width, sx, sy = paint
                            glyph_alpha = a_text * max(0, min(255, int(opacity))) / 255.0
                            if not glyph_alpha:
                                continue
                            # The line layer and pileRect offsets already include KAG margins.
                            _x = int(ox + _x)
                            _y = int(oy + _y)
                            _txt = str(_txt)
                            if not _txt:
                                continue
                            _gk = (_x, _y, _txt, int(_col))
                            if _seen is not None and _gk in _seen:
                                continue
                            _key = (_txt, int(_col), _sz, _fc, round(a_text, 2), style, paint)
                            cached = self._text_cache.get(_key)
                            if cached is None:
                                properties = {
                                    "color": "#%06x" % (int(_col) & 0xFFFFFF),
                                    "bold": bold, "italic": italic, "underline": underline,
                                    "strikethrough": strikeout, "antialias": bool(antialias),
                                }
                                if shadow:
                                    color = "#%06x%02x" % (int(shadow_color) & 0xFFFFFF,
                                                          min(255, abs(int(shadow))))
                                    properties["outlines"] = [(max(0, int(shadow_width)),
                                                                color, int(sx), int(sy))]
                                text_displayable = self.backend.text_displayable(_txt, _fc, _sz, **properties)
                                displayable = text_displayable
                                if glyph_alpha < 1.0 or angle:
                                    displayable = Transform(child=displayable, alpha=glyph_alpha,
                                                            rotate=-angle / 10.0, rotate_pad=False)
                                layout = text_displayable.get_virtual_layout()
                                baseline_offset = max(0, round(layout.baseline) - _sz) if layout else 0
                                self._text_cache[_key] = (displayable, baseline_offset)
                            else:
                                displayable, baseline_offset = cached
                            glyph_render = renpy.render(displayable, width, height, st, at)
                            if using_fallback:
                                _y -= baseline_offset
                            painted = self._blit_layer(rv, glyph_render, _x, _y, clip)
                            drawn += painted
                            if painted and _seen is not None:
                                _seen.add(_gk)
                        except Exception:
                            continue
                except Exception as _e:
                    try:
                        _errs = krkr_state.setdefault('render_errors', [])
                        if len(_errs) < 8: _errs.append(repr(_e))
                    except Exception:
                        pass
                    continue
            return drawn

        def _page_draw_order(self, layer, page):
            """Draw each KAG page's background, characters and messages in page order."""
            base = page.get("base")
            characters = getattr(page.get("layers"), "items", ())
            messages = getattr(page.get("messages"), "items", ())
            depth = 0
            seen = set()
            while layer is not None and layer is not NULL and id(layer) not in seen:
                if layer is base:
                    return (0, 0, depth) if depth == 0 else (3, 0, depth)
                if layer in characters:
                    return 1, characters.index(layer), depth
                if layer in messages:
                    return 2, messages.index(layer), depth
                seen.add(id(layer))
                layer = layer.get("parent")
                depth += 1
            return 3, 0, depth

        def _transition_layer_pairs(self, src, dst, group):
            if self.kag is None or src is None or dst is None:
                return ()
            fore = self.kag.get("fore")
            back = self.kag.get("back")
            if fore is None or back is None:
                return ()
            pairs = tuple(zip(getattr(fore.get(group), "items", ()),
                              getattr(back.get(group), "items", ())))
            if dst is fore.get("base") and src is back.get("base"):
                return pairs if self._trans_with_children else ()
            return tuple((f, b) for f, b in pairs if f is dst and b is src)

        def _assign_transition_layer(self, dst, src):
            if dst is None or src is None or dst.invalid or src.invalid:
                return False
            interp = self.backend.interp
            try:
                assign = interp.get_member(dst, "assign")
                if hasattr(assign, "call"):
                    interp.call_function(assign, dst, [src], result_required=False)
                    return True
            except Exception as exc:
                self.backend.log("Transition layer assign %r failed: %r" % (dst.get("_name"), exc))
            return False

        def _assign_transition_layers(self, pairs):
            for dst, src in pairs:
                self._assign_transition_layer(dst, src)

        def _commit_transition(self, src, dst):
            """Transfer the transitioning graphic layer to the front page."""
            if src is None or dst is None or src.invalid or dst.invalid or self.backend is None:
                return
            interp = self.backend.interp
            page_transition = self._is_page_transition(src, dst)
            # The KAG base layer's assign() also transfers script-owned state,
            # including province actions. The native image copy only knows pixels.
            if not (page_transition and src is not dst and self._assign_transition_layer(dst, src)):
                interp.get_global("Layer").methods["assignImages"].call(interp, dst, [src])
            # Apply the incoming layer properties.
            try:
                image_left, image_top = self._image_offset(src)
                dst.set("imageLeft", image_left)
                dst.set("imageTop", image_top)
                for _k in ("left", "top", "width", "height",
                           "imageWidth", "imageHeight",
                           "marginL", "marginT", "marginR", "marginB",
                           "frameGraphic", "frameKey", "frameColor",
                           "frameOpacity", "font", "vertical",
                           "opacity"):
                    try:
                        _v = src.get(_k)
                    except Exception:
                        continue
                    if _v is None:
                        continue
                    try:
                        dst.set(_k, _v)
                    except Exception:
                        pass
            except Exception:
                pass
            if not page_transition:
                dst.set("visible", src.get("visible"))

        def _exchange_transition_trees(self, dst, src):
            if self.kag.get("fore") not in (None, NULL) or not exchange_layer_subtrees(self.kag, dst, src):
                return False
            self.backend.layer_order_changed(dst)
            self.backend.layer_order_changed(src)
            return True

        # Transition snapshots and compositing.

        def _visible_in_snapshot(self, layer, visibility):
            override = visibility.get(id(layer))
            if not (layer.get("visible") if override is None else override):
                return False
            # A hidden back-page message layer must also hide its glyphs and wait indicator.
            parent = layer.get("parent")
            seen = set()
            while parent is not None and parent is not NULL and id(parent) not in seen:
                key = id(parent)
                if not visibility.get(key, parent.get("visible")):
                    return False
                seen.add(key)
                parent = parent.get("parent")
            return True

        def _is_page_transition(self, src, dst):
            if self.kag is None or src in (None, NULL) or dst in (None, NULL):
                return False
            fore, back = self.kag.get("fore"), self.kag.get("back")
            return (fore not in (None, NULL) and back not in (None, NULL)
                    and dst is fore.get("base") and src is back.get("base"))

        def _page_exchange_hook(self, dst, src):
            interp = self.backend.interp
            if interp is not None and self._is_page_transition(src, dst):
                if hasattr(interp.get_member(self.kag, "exchangeForeBack"), "call"):
                    hook = dst.get("atEndOfTransition")
                    if hasattr(hook, "call"):
                        return hook

        def _freeze_entry(self, layer, layout, origin, clip, parent_alpha=None):
            entry = self.backend.loaded.get(id(layout), {})
            texts = entry.get("texts") or {}
            bitmap = entry.get("pixels")
            return {
                "layer": layer,
                "source_layer": layout,
                "layer_type": layout.get("type"),
                "storage": entry.get("storage") or "",
                "bitmap_image": self._bitmap_image(bitmap, layout.get("type")) if bitmap is not None else None,
                "rect": entry.get("rect"),
                "texts": list(texts.values()) if hasattr(texts, "values") else list(texts),
                "origin": origin,
                "clip": clip,
                "image_offset": self._image_offset(layout),
                "opacity": layout.get("opacity"),
                "parent_alpha": layer_parent_alpha(layer) if parent_alpha is None else parent_alpha,
                "frame_graphic": layout.get("frameGraphic"),
                "frozen": True,
            }

        def _capture_entries(self, layouts=None):
            """Freeze the visible layers, substituting source content for mapped destinations."""
            out = []
            if self.backend is None:
                return out
            layouts = layouts or {}
            visibility = {id(dst): bool(src.get("visible")) for dst, src in layouts.items()
                          if not self._is_page_transition(src, dst)}
            loaded = self.backend.loaded
            layers = dict.fromkeys(e.get("layer") for e in loaded.values())
            layers.update(dict.fromkeys(layouts))
            fore = self.kag.get("fore")
            back = self.kag.get("back")
            fore_base = fore.get("base") if fore is not None else None
            back_base = back.get("base") if back is not None else None
            for layer in layers:
                if layer is None or layer is self.kag or layer.invalid or layer.get("window") is not self.kag:
                    continue
                try:
                    if not self._visible_in_snapshot(layer, visibility):
                        continue
                    if not self.backend.is_primary(layer):
                        continue
                except Exception:
                    continue
                layout = layouts.get(layer, layer)
                if layout is layer or layer is fore_base or layout is back_base:
                    origin = self._layer_origin(layer)
                elif back_base is not None and not self.backend.is_primary(layout):
                    x, y = self._layer_origin(layout, stop_at=back_base)
                    bx, by = self._layer_origin(fore_base)
                    origin = x + bx, y + by
                else:
                    origin = self._layer_origin(layer)
                parent_alpha = layer_parent_alpha(layer, layouts)
                if parent_alpha:
                    out.append(self._freeze_entry(layer, layout, origin, layer_clip(layout, origin), parent_alpha))
            return out

        def _capture_page_destination(self, old_entries, dst, src):
            """Capture the incoming page in the outgoing page's slot."""
            entries = [entry for entry in old_entries
                       if not self._in_transition_tree(entry["layer"], dst)]
            if not self._visible_in_snapshot(dst, {}):
                return entries

            x, y = self._layer_origin(dst)
            bounds = (x, y, x + int(src.get("width") or 0), y + int(src.get("height") or 0))
            parent = dst.get("parent")
            if parent not in (None, NULL):
                left, top, right, bottom = layer_clip(parent, self._layer_origin(parent))
                bounds = (max(bounds[0], left), max(bounds[1], top),
                          min(bounds[2], right), min(bounds[3], bottom))
            alpha = layer_parent_alpha(dst)
            if alpha and bounds[0] < bounds[2] and bounds[1] < bounds[3]:
                # KAG can hide back.base itself. Its children's own visibility
                # still controls what becomes visible after the page swap.
                entries.extend(self._capture_transition_entries(src, (x, y), bounds, alpha, exclude=dst))
            return entries

        def _capture_transition_entries(self, root, origin, bounds, parent_alpha=1.0, *,
                                        opaque_root=False, exclude=None):
            entries = []

            def visit(layer, x, y, clip, alpha):
                entries.append(self._freeze_entry(layer, layer, (x, y), clip, alpha))
                if layer is not root or not opaque_root:
                    alpha *= layer_child_alpha(layer)
                    if not alpha:
                        return
                for child in getattr(layer.get("children"), "items", ()):
                    if child is exclude or child.invalid or not child.get("visible"):
                        continue
                    left, top = x + int(child.get("left") or 0), y + int(child.get("top") or 0)
                    bounds = (max(left, clip[0]), max(top, clip[1]),
                              min(left + int(child.get("width") or 0), clip[2]),
                              min(top + int(child.get("height") or 0), clip[3]))
                    if bounds[0] < bounds[2] and bounds[1] < bounds[3]:
                        visit(child, left, top, bounds, alpha)

            visit(root, *origin, bounds, parent_alpha)
            return entries

        def _capture_transition_tree(self, root, size):
            entries = self._capture_transition_entries(root, (0, 0), (0, 0, *size), opaque_root=True)
            entries[0]["opacity"] = 255
            return KAGSnapshot(self, entries, tree_order=True)

        def _native_subtree_transition(self, dst, src):
            return (self._trans_with_children and dst not in (None, NULL) and src not in (None, NULL)
                    and dst is not src and not dst.invalid and not src.invalid
                    and not self._is_page_transition(src, dst)
                    and "KAGLayer" not in self.backend.interp.class_instance_names(dst))

        def _subtree_transition_frames(self, old_entries, dst, src):
            """Present the source subtree at the destination's draw slot during the effect."""
            if (not self.backend.is_primary(dst) or not self._visible_in_snapshot(dst, {})
                    or self._in_transition_tree(dst, src) or self._in_transition_tree(src, dst)):
                return None
            origin = self._layer_origin(dst)
            bounds = layer_clip(dst, origin)
            source_bounds = (bounds[0], bounds[1],
                             min(bounds[2], origin[0] + int(src.get("width") or 0)),
                             min(bounds[3], origin[1] + int(src.get("height") or 0)))
            if not any(entry["layer"] is dst for entry in old_entries):
                old_entries.append(self._freeze_entry(dst, dst, origin, bounds))
            source_origin = self._layer_origin(src)
            if (src.get("parent") is dst.get("parent")
                    and source_origin == origin and source_bounds == bounds
                    and layer_clip(src, source_origin) == bounds):
                # A visible source at the same position supplies the new frame.
                # Its live subtree can cover the whole old frame if drawn in both.
                ordered = self._ordered_entries(old_entries)
                source_entries = [entry for entry in ordered if self._in_transition_tree(entry["layer"], src)]
                if source_entries:
                    old, new = [], []
                    for entry in ordered:
                        layer = entry["layer"]
                        if self._in_transition_tree(layer, src):
                            continue
                        old.append(entry)
                        if layer is dst:
                            new.extend(source_entries)
                        if not self._in_transition_tree(layer, dst):
                            new.append(entry)
                    return self._blend_snapshot_layers(old), self._blend_snapshot_layers(new)
            old = self._ordered_entries(self._blend_snapshot_layers(old_entries))
            new, inserted = [], False
            for entry in old:
                if not self._in_transition_tree(entry["layer"], dst):
                    new.append(entry)
                elif not inserted:
                    new.extend(self._capture_transition_entries(
                        src, origin, source_bounds, layer_parent_alpha(dst)))
                    inserted = True
            return (old, new) if inserted else None

        def _plugin_bitmap_transition(self, effect, factory, old, new, backdrop):
            if factory is None or not old.entries or not new.entries:
                return None
            first, second = old.entries[0], new.entries[0]
            images = first["bitmap_image"], second["bitmap_image"]
            if any(image is None or image.size != effect.size for image in images):
                return None
            if any(entry["texts"] or entry["rect"] for entry in (first, second)):
                return None
            if self._trans_with_children and (first["image_offset"] != (0, 0) or second["image_offset"] != (0, 0)):
                return None

            # Keep unassociated RGB and additive RGB intact in the transition inputs.
            raw = tuple(KAGBitmapImage(image.rgba, image.size, False, False, self._bitmap_image_owner,
                                       premultiply=False, optimize_bounds=False, cache=False)
                        for image in images)
            position = tuple(a + b for a, b in zip(first["origin"], first["image_offset"]))
            return self._place_bitmap_effect(effect, factory(*images, raw), position, first["clip"],
                                             first["opacity"], backdrop)

        @staticmethod
        def _place_bitmap_effect(effect, child, position, clip, opacity, backdrop):
            opacity = 255 if opacity is None else max(0, min(255, int(opacity)))
            backdrop = backdrop if effect.layer_type == 12 else None
            return KAGPlacedTransition(child, position, clip, opacity=opacity, backdrop=backdrop,
                                       size=effect.size)

        @staticmethod
        def _in_transition_tree(layer, root):
            seen = set()
            while layer is not None and layer is not NULL and layer not in seen:
                if layer is root:
                    return True
                seen.add(layer)
                layer = layer.get("parent")
            return False

        def _plugin_tree_images(self, effect, dst, src):
            def pixels_for(layer):
                entry = self.backend.loaded.get(id(layer), {})
                if entry.get("texts"):
                    return False
                pixels = entry.get("pixels")
                storage = entry.get("storage")
                if storage and pixels is None:
                    try:
                        pixels = layer.get("_pixels") or self.backend.read_layer_pixels(storage)
                    except (OSError, ValueError):
                        return False
                return self._composite_source(layer, pixels, self._composite_rect(layer, entry))

            images = []
            for layer in (dst, src):
                pixels = complete_bitmap(layer, pixels_for)
                if pixels is None or (pixels.width, pixels.height) != effect.size:
                    return None
                images.append(self._bitmap_image(pixels, effect.layer_type))
            return images

        def _build_plugin_transition(self, effect, old, new):
            dst = self._trans_dst
            origin = self._layer_origin(dst)
            factory = getattr(effect, "bitmap_displayable", None)
            grouped = self._trans_with_children and any(
                getattr(layer.get("children"), "items", ()) for layer in (dst, self._trans_src))
            if grouped and (factory is None or not self._visible_in_snapshot(dst, {})):
                return effect.displayable(old, new, origin)
            if not grouped and factory is not None and effect.layer_type not in (2, 12):
                factory = None
            if self._trans_with_children and factory is None:
                return effect.displayable(old, new, origin)

            # Keep layers outside the transitioning bitmap in their original draw order.
            ordered = list(old.entries)
            if not any(entry["layer"] is dst for entry in ordered):
                ordered.append({"layer": dst})
            fore = self.kag.get("fore") if self.kag is not None else None
            if fore is not None:
                ordered.sort(key=lambda entry: self._page_draw_order(entry["layer"], fore))
            ordered = self.backend.order_layers(ordered, lambda entry: entry["layer"])
            index = next(i for i, entry in enumerate(ordered) if entry["layer"] is dst)
            before, after = ordered[:index], ordered[index + 1:]
            if grouped:
                images = self._plugin_tree_images(effect, dst, self._trans_src)
                before = [entry for entry in before if not self._in_transition_tree(entry["layer"], dst)]
                after = [entry for entry in after if not self._in_transition_tree(entry["layer"], dst)]
            backdrop = KAGSnapshot(self, before, canvas=True)
            if grouped:
                if images is None:
                    first = self._capture_transition_tree(dst, effect.size)
                    second = self._capture_transition_tree(self._trans_src, effect.size)
                    child = effect.displayable(first, second, (0, 0))
                else:
                    raw = tuple(KAGBitmapImage(image.rgba, image.size, False, False, self._bitmap_image_owner,
                                               premultiply=False, optimize_bounds=False, cache=False)
                                for image in images)
                    child = factory(*images, raw)
                transition = self._place_bitmap_effect(effect, child, origin,
                                                       layer_clip(dst, origin), dst.get("opacity"), backdrop)
            else:
                old_layer = KAGSnapshot(self, [entry for entry in old.entries if entry["layer"] is dst])
                new_layer = KAGSnapshot(self, [entry for entry in new.entries if entry["layer"] is dst])
                transition = self._plugin_bitmap_transition(effect, factory, old_layer, new_layer, backdrop)
                if transition is None:
                    if self._trans_with_children:
                        return effect.displayable(old, new, origin)
                    transition = effect.displayable(old_layer, new_layer, origin)
            result = KAGTransitionScene(backdrop, transition, after)
            if isinstance(transition, KAGPlacedTransition):
                self._trans_plugin_final = (result, effect.duration, grouped)
            return result

        def _build_transition(self, method, duration, opts):
            """Select a Ren'Py transition for the requested KAG method and rule mask."""
            old_w = self._trans_old
            new_w = self._trans_new
            if old_w is None or new_w is None:
                return None
            try:
                method = str(method or "crossfade").lower()
                opts = opts or {}
                plugin_transition = opts.get("plugin_transition")
                if plugin_transition is not None:
                    with plugin_cache_activity(opts.get("plugin_transition_cache_enabled", True)):
                        return self._build_plugin_transition(plugin_transition, old_w, new_w)
                if method == "universal" and not __import__("os").environ.get("KKR_NO_MASK"):
                    rule = opts.get("rule") or ""
                    mask = self._image(rule) if rule else None
                    if mask is not None:
                        try:
                            vague = int(opts.get("vague") if opts.get("vague") is not None else 64)
                        except Exception:
                            vague = 64
                        # KRKRZ advances the mask by 255 + vague, including widths above 255.
                        ramplen = max(1, vague)
                        return renpy.display.transition.ImageDissolve(
                            mask, duration, ramplen=ramplen,
                            reverse=KRKR_UNIVERSAL_DARK_FIRST, alpha=True,
                            old_widget=old_w, new_widget=new_w)
                if method == "scroll":
                    direction = {"top": "down", "bottom": "up", "left": "right", "right": "left"}.get(
                        str(opts.get("from") or "left").lower(), "right")
                    stay = opts.get("stay")
                    if stay in ("stayfore", "stayback"):
                        mode = ("slide" if stay == "stayfore" else "slideaway") + direction
                        return renpy.display.transition.CropMove(
                            duration, mode, old_widget=old_w, new_widget=new_w)
                    return renpy.display.transition.PushMove(
                        duration, "push" + direction,
                        old_widget=old_w, new_widget=new_w)
                dissolve = (renpy.display.transition.Dissolve if renpy.display.render.models
                            else KAGSoftwareDissolve)
                return dissolve(duration, alpha=True, old_widget=old_w, new_widget=new_w)
            except Exception as e:
                try:
                    krkr_state.setdefault("render_errors", []).append(
                        "transition %r failed: %r" % (method, e))
                except Exception:
                    pass
                return None

        def _start_transition(self, method, duration, opts):
            self._trans_plugin_final = None
            self._trans_dst = self.backend.transition_layer
            self._trans_src = self.backend.transition_src
            self._trans_with_children = (opts or {}).get("children") is not False
            self._trans_messages = self._transition_layer_pairs(self._trans_src, self._trans_dst, "messages")
            self._trans_characters = self._transition_layer_pairs(self._trans_src, self._trans_dst, "layers")
            try:
                _dn = ""
                try:
                    _dn = (self._trans_dst.get("_name") or "") if self._trans_dst is not None else ""
                except Exception:
                    _dn = ""
                self.backend.log("TRANS start method=%r dur=%.2f layer=%r "
                                 "children=%r from=%r stay=%r" % (
                                     method, duration, _dn,
                                     (opts or {}).get("children"),
                                     (opts or {}).get("from"),
                                     (opts or {}).get("stay")))
            except Exception:
                pass
            self._trans_duration = max(0.002, duration)
            self._trans_t = 0.0
            self._trans_pending = True
            # Use the live scene for the old frame and replace the target layer with its back-page image.
            old_entries = self._capture_entries()
            messages = dict(self._trans_messages)
            for fore, back in self._trans_messages:
                for key in ("lineLayer", "highlightLayer"):
                    dst, src = fore.get(key), back.get(key)
                    if dst is not None and src is not None:
                        messages[dst] = src
            layouts = dict(self._trans_characters)
            layouts.update(messages)
            if self._trans_dst is not None and self._trans_src is not None:
                layouts[self._trans_dst] = self._trans_src
            plugin = (opts or {}).get("plugin_transition")
            page_swap = (self._trans_with_children
                         and self._page_exchange_hook(self._trans_dst, self._trans_src) is not None)
            subtree_frames = (self._subtree_transition_frames(old_entries, self._trans_dst, self._trans_src)
                              if plugin is None and self._native_subtree_transition(self._trans_dst, self._trans_src)
                              else None)
            if page_swap:
                new_entries = self._capture_page_destination(old_entries, self._trans_dst, self._trans_src)
            elif subtree_frames is None:
                new_entries = self._capture_entries(layouts)
            else:
                old_entries, new_entries = subtree_frames

            # A scroll moves the background geometrically. Keep the layers above it fixed.
            self._trans_static = None
            fore = self.kag.get("fore") if self.kag is not None else None
            if (str(method).lower() == "scroll" and not self._trans_with_children and fore is not None
                    and self._trans_dst is fore.get("base")):
                static = [e for e in old_entries if e["layer"] is not self._trans_dst]
                if static:
                    self._trans_static = KAGSnapshot(self, static)
                    old_entries = [e for e in old_entries if e["layer"] is self._trans_dst]
                    new_entries = [e for e in new_entries if e["layer"] in (self._trans_dst, self._trans_src)]
            if self._trans_static is None and plugin is None and subtree_frames is None:
                old_entries = self._blend_snapshot_layers(old_entries)
                new_entries = self._blend_snapshot_layers(new_entries)
            if page_swap:
                new_entries = self._ordered_entries(new_entries, self.kag.get("back"))
            self._trans_old = KAGSnapshot(self, old_entries, presorted=subtree_frames is not None)
            self._trans_new = KAGSnapshot(self, new_entries, presorted=page_swap or subtree_frames is not None)
            self._prune_bitmap_images({
                entry["bitmap_image"]
                for snapshot in (self._trans_old, self._trans_new, self._trans_static)
                if snapshot is not None
                for entry in snapshot.entries
                if entry.get("bitmap_image") is not None
            })
            self._trans_disp = self._build_transition(method, self._trans_duration, opts)
            self._trans_started_at = None
            if self._trans_disp is None:
                self._finish_transition()

        def _finish_transition(self):
            """Keep the final frame visible until the timer commits the layer state."""
            layer = self._trans_dst
            try:
                import time as _t
                if self._trans_started_at is not None:
                    self.backend.log("transition %.2fs (want %.2fs)" % (
                        _t.monotonic() - self._trans_started_at,
                        self._trans_duration))
            except Exception:
                pass
            self._trans_pending = False
            self._trans_disp = None
            self._trans_old = None
            self._trans_started_at = None
            self._trans_start = None
            self._trans_t = 1.0
            if self.backend is not None and self.backend.transition_request is None:
                self.backend.transition_layer = None
                self.backend.transition_src = None
            self._trans_finished = layer

        def cancel_transition(self):
            """Cancel the active transition without committing any layer changes."""
            self._trans_disp = None
            self._trans_plugin_final = None
            self._trans_pending = False
            self._trans_src = None
            self._trans_dst = None
            self._trans_old = None
            self._trans_new = None
            self._trans_static = None
            self._trans_started_at = None
            self._trans_start = None
            self._trans_t = 1.0
            self._trans_finished = None
            self._trans_messages = ()
            self._trans_characters = ()
            if self.backend is not None and self._pointer_hover is not None:
                self.backend.set_window_hint(self.kag, None, "")
            self._pointer_hover = None
            self._pointer_capture.clear()
            self._left_dismiss_consumed = False
            self._right_button_down = None
            self._game_press_pos = None

        def stop_layer_transition(self, layer):
            if self._trans_dst is layer:
                if self._trans_pending:
                    self._finish_transition()
                self.flush_transition()
                return
            if self.backend.transition_layer is layer and self.backend.transition_request:
                method, duration, opts = self.backend.transition_request
                self.backend.transition_request = None
                self._start_transition(method, duration, opts)
                self._finish_transition()
                self.flush_transition()

        def queue_layer_redraw(self):
            # Every pixel edit has already been committed. One request is
            # enough until Ren'Py calls render again.
            if not getattr(self, "_layer_redraw_pending", False):
                renpy.redraw(self, 0)
                self._layer_redraw_pending = True

        def render(self, width, height, st, at):
            self._layer_redraw_pending = False
            import time
            viewport = (width, height)
            width, height = self._scene_extent(width, height)
            rv = renpy.Render(width, height)

            # Capture the fore and back pages before compositing the transition.
            if (self.backend is not None and self.backend.transition_request is not None
                    and not self._trans_pending and self._trans_finished is None):
                method, duration, opts = self.backend.transition_request
                self.backend.transition_request = None
                try:
                    self._start_transition(method, duration, opts)
                except Exception as _e:
                    self._trans_new = None
                    self._trans_static = None
                    self._finish_transition()
                    try:
                        krkr_state.setdefault("render_errors", []).append(
                            "start_transition %r failed: %r" % (method, _e))
                    except Exception:
                        pass

            drawn = 0
            images = {}
            if self._trans_disp is not None:
                elapsed = 0.0 if self._trans_started_at is None else time.monotonic() - self._trans_started_at
                if elapsed < self._trans_duration:
                    self._trans_t = elapsed / self._trans_duration
                    try:
                        cr = renpy.render(self._trans_disp, width, height,
                                          elapsed, 0.0)
                        rv.blit(cr, (0, 0))
                        if getattr(self, "_trans_static", None) is not None:
                            _sr = renpy.render(self._trans_static, width,
                                               height, elapsed, 0.0)
                            rv.blit(_sr, (0, 0))
                        # Like StartProcess in KRKRZ, show phase zero first. Preparing
                        # the snapshots must not consume the short fades.
                        if self._trans_started_at is None:
                            self._trans_started_at = time.monotonic()
                        drawn = -1
                    except Exception as _e:
                        self._finish_transition()
                        try:
                            krkr_state.setdefault("render_errors", []).append(
                                "transition render failed: %r" % (_e,))
                        except Exception:
                            pass
                    renpy.redraw(self, 0)
                else:
                    # Finish the visual transition here and defer script callbacks until after rendering.
                    self._finish_transition()

            if drawn == 0 and self._trans_finished is not None and self._trans_new is not None:
                if self._trans_plugin_final is not None:
                    final, duration, _ = self._trans_plugin_final
                    rv.blit(renpy.render(final, width, height, duration, duration), (0, 0))
                else:
                    rv.blit(renpy.render(self._trans_new, width, height, st, at), (0, 0))
                if self._trans_static is not None:
                    rv.blit(renpy.render(self._trans_static, width, height, st, at), (0, 0))
                drawn = -1
            if drawn == 0:
                if self.backend is not None:
                    drawn += self._draw_entries(
                        rv, self._window_entries(),
                        1.0, width, height, st, at, live=True, images=images)
                if drawn == 0 and self.kag is not None and (self.backend is None or not self.backend.loaded):
                    drawn += self._draw_page(rv, self.kag.get("fore"),
                                             width, height, st, at, images)
            if self.backend is not None and not window_has_draw_device(self.kag):
                rv = renpy.Render(width, height)
                drawn = 0
                images.clear()
            self._drawn_images = tuple(images.values())
            try:
                krkr_state["render_count"] = krkr_state.get("render_count", 0) + 1
                krkr_state["drawn"] = drawn
            except Exception:
                pass
            if drawn:
                self._update_legacy_drawer()
            self._place_text_input(rv)
            return self._place_viewport(rv, *viewport)

        def _update_legacy_drawer(self):
            sx, sy, _, _ = self._viewport_transform()
            legacy_drawer_ready(self.kag, zoomed=(sx, sy) != (1.0, 1.0))

        def _place_text_input(self, render):
            if self.backend is None:
                return
            rect = self.backend.text_input_rect(self.kag)
            if rect is not None:
                x, y, width, height = rect
                caret = renpy.Render(width, height)
                caret.text_input = True
                render.blit(caret, (x, y))

        def flush_transition(self):
            """Commit a completed transition outside render.

            Update the transition count, call the layer hook, and notify the
            window so any waiting [wt] tag can resume.
            """
            layer = self._trans_finished
            if (layer is None and self._trans_pending
                    and self._trans_started_at is not None):
                import time
                if time.monotonic() - self._trans_started_at >= self._trans_duration:
                    self._finish_transition()
                    layer = self._trans_finished
            if layer is None:
                return
            self._trans_finished = None
            src, self._trans_src = self._trans_src, None
            self._trans_dst = None
            with_children = self._trans_with_children

            interp = self.backend.interp
            # MessageLayer.assign copies KAG's margins, cursor, line layer and links.
            # Invoke it before resuming @wt, outside the displayable's render call.
            pairs = self._trans_characters + self._trans_messages
            grouped = self._trans_plugin_final is not None and self._trans_plugin_final[2]
            self._trans_plugin_final = None
            self._trans_characters = ()
            self._trans_messages = ()
            self._trans_new = None
            self._trans_static = None
            native_subtree = self._native_subtree_transition(layer, src)
            if ((native_subtree and exchange_layer_subtrees(self.kag, layer, src))
                    or (grouped and self._exchange_transition_trees(layer, src))):
                if native_subtree:
                    self.backend.layer_order_changed(layer)
                    self.backend.layer_order_changed(src)
                layer.set("inTransition", False)
                renpy.redraw(self, 0)
                callback = interp.get_member(layer, "onTransitionCompleted")
                if hasattr(callback, "call"):
                    try:
                        callback.call(interp, layer, [layer, src])
                    except Exception as exc:
                        krkr_state.setdefault("render_errors", []).append("Layer transition: %r" % (exc,))
                return
            # KAG's full-page completion hook expects the native layer trees
            # to have exchanged slots. A copy leaves ongoing draws on the back page.
            cb = self._page_exchange_hook(layer, src) if with_children else None

            def exchange_trees():
                if not exchange_layer_subtrees(self.kag, layer, src):
                    return False
                self.backend.layer_order_changed(layer)
                self.backend.layer_order_changed(src)
                return True

            def copy_layers():
                if all(dst is not layer for dst, _ in pairs):
                    self._commit_transition(src, layer)
                self._assign_transition_layers(pairs)

            page_swap = cb is not None and exchange_trees()
            if not page_swap:
                copy_layers()
                cb = layer.get("atEndOfTransition") if interp is not None else None
            layer.set("inTransition", False)
            renpy.redraw(self, 0)
            win = None
            try:
                win = layer.get("window")
            except Exception:
                win = None
            if win is None:
                return

            # Balance the increment from KAGLayer.beginTransition.
            try:
                tc = win.get("transCount")
                if isinstance(tc, (int, float)) and tc > 0:
                    win.set("transCount", int(tc) - 1)
            except Exception:
                pass

            if hasattr(cb, "call"):
                # 2. Give the KAG hook the original source only after a tree exchange.
                try:
                    args = [src, with_children, layer.get("transExchange")] if page_swap else [NULL, with_children, False]
                    cb.call(interp, layer, args)
                except Exception as exc:
                    if page_swap:
                        krkr_state.setdefault("render_errors", []).append("KAG page transition: %r" % (exc,))
                if page_swap and self._is_page_transition(src, layer):
                    # An overridden hook may decline to swap KAG's page objects.
                    if exchange_trees():
                        page_swap = False
                        copy_layers()
                    else:
                        krkr_state.setdefault("render_errors", []).append("Could not restore the original KAG layer order")

            # Avoid restarting a stopped conductor unless it is waiting for the transition.
            try:
                co = win.get("conductor")
                if co is not None:
                    st = to_int_eval = co.get("status")
                    if st == 0:
                        # Deliver the completion signal if the conductor is waiting for trans.
                        _waiting = False
                        try:
                            _wu = co.get("waitUntil")
                            if _wu is not None:
                                for _k in _wu.keys():
                                    if str(_k) == "trans":
                                        _waiting = True
                                        break
                        except Exception:
                            _waiting = False
                        if not _waiting:
                            self.backend.log(
                                "transition notify skipped (conductor stopped)")
                            self._trans_finished = None
                            return
                        self.backend.log(
                            "transition notify forced (wt waiting on trans)")
            except Exception:
                pass
            try:
                fn = win.get("onLayerTransitionCompleted")
                if hasattr(fn, "call"):
                    fn.call(interp, win, [layer, layer, src] if page_swap else [layer, NULL, NULL])
            except Exception:
                pass

        def visit(self):
            # This also runs for focus discovery and on cached Ren'Py renders.
            # Read only presented sources and the already constructed transition.
            if self._trans_disp is not None:
                rv = [self._trans_disp]
            elif self._trans_finished is not None and self._trans_new is not None:
                final = self._trans_plugin_final
                rv = [self._trans_new if final is None else final[0]]
            else:
                if self.backend is not None:
                    self._drawn_images = self._image_dependencies(self._window_entries())
                    return list(self._drawn_images)
                return list(self._drawn_images)
            if self._trans_static is not None:
                rv.append(self._trans_static)
            return rv

        def _waiting_for_transition(self):
            conductor = self.kag.get("conductor") if self.kag is not None else None
            wait = conductor.get("waitUntil") if conductor is not None else None
            return wait is not None and wait.get("trans") is not None

        def _story_dismiss_state(self):
            window = self.kag
            conductor = window.get("conductor") if window is not None else None
            if conductor is None or conductor is NULL:
                return None
            wait = conductor.get("waitUntil")
            click = wait.get("click") if wait is not None and wait is not NULL else None
            return conductor, window.get("clickCount"), conductor.get("status"), conductor.get("curLine"), click

        def _exec_ma(self, layer, storage, r, g, b):
            """Find and invoke the .ma action at the pointer location."""
            if self._waiting_for_transition():
                return False
            try:
                from rpkrkr.utils.ma import decode_ma
                from rpkrkr.tjs.interp import to_num
                entry = self.backend.loaded.get(id(layer))
                if entry is None or entry.get("map_disabled"):
                    return False
                ma_path = storage.removesuffix("_p.png") + ".ma"
                table = decode_ma(self.backend.storage.storage_read(ma_path),
                                  self.backend.storage.text_encoding)
                action = table.action(r) or table.action((r << 16) | (g << 8) | b)
                if not action:
                    return False
                target = action.get("target") or ""
                dest = action.get("storage") or ""
                exp = action.get("exp") or ""
                conductor = self.kag.get("conductor") if self.kag else None
                interp = krkr_state.get("interp")
                if conductor is None or interp is None:
                    return False

                # A map region may evaluate a TJS expression.
                if exp:
                    if "shutdown" in exp or "System.exit" in exp:
                        # Use the host confirmation dialog for mapped exit actions.
                        renpy.show_screen(
                            "confirm",
                            message="确定要退出游戏吗？",
                            yes_action=Quit(confirm=False),
                            no_action=Hide("confirm"),
                        )
                        return True
                    try:
                        from rpkrkr.tjs.parser import parse_expression
                        node = parse_expression(exp, "<ma>")
                        interp.eval(node, interp.global_scope)
                    except Exception:
                        pass
                if dest or target:
                    jump = conductor.get("gotoStorageAndLabel" if dest else "gotoLabel")
                    if not hasattr(jump, "call"):
                        return bool(exp)
                    # Disable map hit testing before a jump unless entry zero sets autodisable=0.
                    auto = (table.action(0) or {}).get("autodisable")
                    if auto is None or to_num(auto):
                        self.backend.disable_layer_map(layer)
                    jump.call(interp, conductor, [dest, target] if dest else [target])
                    # Restart the conductor after changing labels so a preceding [s] does not keep it stopped.
                    fn = conductor.get("run")
                    if hasattr(fn, "call"):
                        fn.call(interp, conductor, [])
                    return True
                return bool(exp)
            except Exception:
                pass
            return False

        def _set_pointer_hover(self, layer):
            if layer is self._pointer_hover:
                return
            self.backend.dispatch_input(self._pointer_hover, "onMouseLeave", [])
            self._pointer_hover = layer
            self.backend.dispatch_input(layer, "onMouseEnter", [])
            self.backend.layer_hover_hint(self.kag, layer)
            self.backend.apply_layer_cursor(self.kag, layer)

        def release_mouse_capture(self):
            # Remember which button releases must skip Click after explicit cancellation.
            self._pointer_capture = dict.fromkeys(self._pointer_capture)

        def _native_key_input(self, name, key, shift):
            backend = self.backend
            window = backend.key_target(self.kag, name)
            if window is None:
                return True
            if (name == "onKeyDown" and not shift & 128 and backend.interp is not None
                    and activate_menu_shortcut(backend.interp, window, key, shift)):
                return True
            root = backend.input_roots.get(window)
            if root is not None and window.get("_useMouseKey") and root._mouse_key_event(name, key):
                return True
            handled = backend.dispatch_input(window, name, [key, shift])
            focused = window.get("focusedLayer")
            if backend.input_visible(focused):
                handled = backend.dispatch_input(focused, name, [key, shift, True]) or handled
            return handled or bool(window.get("_trapKey"))

        def _mouse_key_pointer(self, event, button, *, cancel_click=False):
            import pygame_sdl2 as pygame

            px, py = renpy.get_mouse_pos()
            if 0 <= px < self.kag.get("innerWidth") and 0 <= py < self.kag.get("innerHeight"):
                fake = pygame.event.Event(event, {"button": button, "mod": 0, "pos": (px, py),
                                                 "_krkr_emulated_mouse": True,
                                                 "_krkr_cancel_mouse_click": cancel_click})
                try:
                    self.event(fake, px, py, 0)
                except renpy.IgnoreEvent:
                    pass

        def reset_mouse_keys(self, enabled):
            import pygame_sdl2 as pygame

            if not enabled:
                for button in self.kag.get("_mouse_key_buttons") or ():
                    self._mouse_key_pointer(pygame.MOUSEBUTTONUP, button, cancel_click=True)
            self.kag.set("_mouse_key_buttons", set())
            self.kag.set("_mouse_key_motion", None)

        def _mouse_key_event(self, name, key):
            import pygame_sdl2 as pygame

            if key in (13, 27, 32, 0x1c0, 0x1c1):
                button = 3 if key in (27, 0x1c1) else 1
                state = self.kag.get("_mouse_key_buttons")
                if state is None:
                    state = set()
                    self.kag.set("_mouse_key_buttons", state)
                if name == "onKeyDown":
                    state.add(button)
                    self._mouse_key_pointer(pygame.MOUSEBUTTONDOWN, 1)
                else:
                    state.discard(button)
                    self._mouse_key_pointer(pygame.MOUSEBUTTONUP, button)
                return True
            if name == "onKeyDown" and key in (37, 38, 39, 40, 0x1b5, 0x1b6, 0x1b7, 0x1b8):
                self.step_mouse_keys(first=True)
                return True
            return False

        def step_mouse_keys(self, first=False):
            if not self.kag.get("_useMouseKey"):
                return
            import pygame_sdl2 as pygame

            before = self.kag.get("_mouse_key_motion")
            ax, ay, deadline = before or (0, 0, 0)
            tick = pygame.time.get_ticks()
            if tick < deadline or first and (ax or ay):
                return
            is_down = self.backend.storage.get_key_state
            left, up, right, down = [bool(is_down(code) or is_down(pad))
                                     for code, pad in zip((37, 38, 39, 40), range(0x1b5, 0x1b9))]
            if not (left or up or right or down):
                self.kag.set("_mouse_key_motion", None)
                return
            shift = is_down(16)

            def accelerate(acceleration, negative, positive):
                direction = int(positive) - int(negative)
                if direction:
                    if shift:
                        return direction * 40
                    speed = max(0, direction * acceleration)
                    return direction * min(speed + 2, 30)
                return acceleration - (int(acceleration > 0) - int(acceleration < 0))

            ax, ay = accelerate(ax, left, right), accelerate(ay, up, down)
            x, y = renpy.get_mouse_pos()
            renpy.set_mouse_pos(x + ax, y + ay)
            self.kag.set("_mouse_key_motion", (ax, ay, tick + (145 if first else 45)))

        def _native_input(self, ev, x, y, replay_right_click=False):
            import pygame_sdl2 as pygame

            backend = self.backend
            window = self.kag
            if backend is None:
                return False
            event = ev.type
            if event == pygame.WINDOWFOCUSLOST:
                backend.storage.clear_keys()
                self.reset_mouse_keys(True)
                self._pointer_capture.clear()
                self._set_pointer_hover(None)
                self._right_button_down = None
                self._left_down_pos = None
                self._left_double_click = False
                self._left_dismiss_consumed = False
                self._drop_files = None
                if self is backend.root:
                    krkr_cancel_right_click()
                if window is not None:
                    touch = window.get("_touch_state")
                    if touch is not None:
                        touch.clear()
                if window is not None and window.get("visible"):
                    backend.dispatch_input(window, "onDeactivate", [])
                return False
            if window is None or not window.get("visible"):
                return False
            if event == pygame.DISPLAYORIENTATION:
                backend.dispatch_display_rotation(window)
                return False
            touch = window.get("_touch_state")
            if event in _krkr_finger_events:
                if touch is None:
                    return False
                touch.available = True
                if not touch.enabled:
                    return False
                width, height = renpy.get_physical_size()
                vx, vy = renpy.display.draw.translate_point(ev.x * width, ev.y * height)
                sx, sy, left, top = self._viewport_transform()
                source = ev.touch_id, ev.finger_id
                tx, ty = (vx - round(left)) / sx, (vy - round(top)) / sy
                if event == pygame.FINGERDOWN and self is backend.root:
                    self._game_press_pos = (math.floor(tx), math.floor(ty))
                return backend.dispatch_touch(window, _krkr_finger_events[event], source, tx, ty,
                                              pygame.time.get_ticks())
            if (touch is not None and touch.enabled
                    and event in (pygame.MOUSEMOTION, pygame.MOUSEBUTTONDOWN, pygame.MOUSEBUTTONUP)
                    and (getattr(ev, "touch", False) or getattr(ev, "which", None) == pygame.TOUCH_MOUSEID)):
                return True
            if event == pygame.WINDOWMOUSEENTER:
                backend.reset_mouse_velocity(window)
                backend.dispatch_input(window, "onMouseEnter", [])
                return False
            if event == pygame.WINDOWMOUSELEAVE:
                if not any(layer is not None for layer in self._pointer_capture.values()):
                    self._set_pointer_hover(None)
                backend.dispatch_input(window, "onMouseLeave", [])
                return False
            if event == pygame.WINDOWFOCUSGAINED:
                backend.dispatch_input(window, "onActivate", [])
                return False
            if event == pygame.DROPBEGIN:
                self._drop_files = []
                return False
            if event == pygame.DROPFILE:
                path = getattr(ev, "file", None) or getattr(ev, "data", None)
                files = [_krkr_drop_storage(path)] if path and os.path.exists(path) else []
                if self._drop_files is None:
                    backend.dispatch_input(window, "onFileDrop", [TjsArray(files)])
                else:
                    self._drop_files.extend(files)
                return False
            if event == pygame.DROPCOMPLETE:
                if self._drop_files is not None:
                    files, self._drop_files = self._drop_files, None
                    backend.dispatch_input(window, "onFileDrop", [TjsArray(reversed(files))])
                return False
            if event == pygame.TEXTINPUT:
                if backend.text_input_rect(window) is None:
                    return False
                window = backend.key_target(window, "onKeyPress")
                if window is None:
                    return True
                focused = window.get("focusedLayer")
                text = ev.text.encode("utf-16-le", "surrogatepass")
                for lo, hi in zip(text[::2], text[1::2]):
                    char = chr(lo | (hi << 8))
                    backend.dispatch_input(window, "onKeyPress", [char])
                    if backend.input_visible(focused):
                        backend.dispatch_input(focused, "onKeyPress", [char, 1])
                return True

            controller = getattr(ev, "controller", "")
            if controller:
                name, _, state = controller.removeprefix("repeat_").removeprefix("pad_").rpartition("_")
                mapping = {"dpleft": 0x1b5, "dpup": 0x1b6, "dpright": 0x1b7, "dpdown": 0x1b8,
                           "a": 0x1c0, "b": 0x1c1, "x": 0x1c2, "y": 0x1c3,
                           "leftshoulder": 0x1c4, "rightshoulder": 0x1c5,
                           "back": 0x1c6, "start": 0x1c7, "leftstick": 0x1c8, "rightstick": 0x1c9}
                key = mapping.get(name)
                if key is None or state not in ("press", "release"):
                    return False
                pressed = state == "press"
                repeat = controller.startswith("repeat_")
                backend.storage.note_key(key, pressed, repeat=repeat)
                callback = "onKeyDown" if pressed else "onKeyUp"
                return self._native_key_input(callback, key, 128 if repeat else 0)
            if event not in (pygame.KEYDOWN, pygame.KEYUP, pygame.MOUSEMOTION,
                             pygame.MOUSEBUTTONDOWN, pygame.MOUSEBUTTONUP, pygame.MOUSEWHEEL):
                return False
            if not replay_right_click and (event == pygame.MOUSEMOTION or (
                    event in (pygame.MOUSEBUTTONDOWN, pygame.MOUSEBUTTONUP) and ev.button in (1, 2, 3, 6, 7))):
                # Sample the client coordinates before translating to the script's layer space.
                cx, cy = getattr(ev, "pos", (x, y))
                backend.record_mouse_movement(window, pygame.time.get_ticks(), int(cx), int(cy))
            mods = getattr(ev, "mod", None)
            if mods is None:
                mods = pygame.key.get_mods()
            shift = (int(bool(mods & pygame.KMOD_SHIFT))
                     | (int(bool(mods & pygame.KMOD_ALT)) << 1)
                     | (int(bool(mods & pygame.KMOD_CTRL)) << 2))
            for i, pressed in enumerate(pygame.mouse.get_pressed()[:3]):
                if pressed:
                    shift |= (8, 32, 16)[i]

            if event in (pygame.KEYDOWN, pygame.KEYUP):
                scancode = getattr(ev, "scancode", 0)
                key = _krkr_virtual_key(pygame, ev.key, scancode, mods)
                pressed = event == pygame.KEYDOWN
                repeat = getattr(ev, "repeat", False)
                key = backend.storage.note_keyboard_key((bool(scancode), scancode or ev.key), key, pressed, repeat=repeat)
                name = "onKeyDown" if pressed else "onKeyUp"
                if repeat:
                    shift |= 128
                return self._native_key_input(name, key, shift)

            x, y = int(x), int(y)
            # Mouse handlers may read cursorX/Y on an ancestor of the event target.
            previous = backend.pointer_event
            backend.pointer_event = (window, x, y)
            try:
                return self._native_pointer_input(ev, x, y, shift, replay_right_click)
            finally:
                backend.pointer_event = previous

        def _dispatch_right_click(self, down, up):
            backend = self.backend
            window = self.kag

            def deliver():
                handled = self._native_input(*down, replay_right_click=True)
                return self._native_input(*up, replay_right_click=True) or handled

            native_bound = False
            if krkr_state.get("kag") is not window:
                native_bound = backend.has_mouse_button_handler(window, window)
                if not native_bound:
                    target = next((layer for layer in self._pointer_capture.values() if layer is not None), None)
                    if not backend.input_visible(target):
                        target = backend.pointer_layer(window, down[1], down[2])
                    if not backend.input_visible(target):
                        target = backend.pointer_layer(window, up[1], up[2])
                    native_bound = backend.has_mouse_button_handler(target, window)
            krkr_right_click(deliver, native_bound=native_bound)

        def touch_right_click(self):
            import pygame_sdl2 as pygame

            window = self.kag
            if window is None or not window.get("visible"):
                krkr_right_click()
                return

            # The overlay can be dragged anywhere. Target the last game press,
            # or the client center until the player has touched the game.
            width = max(1, int(window.get("innerWidth") or 1))
            height = max(1, int(window.get("innerHeight") or 1))
            x, y = self._game_press_pos or (width // 2, height // 2)
            if not (0 <= x < width and 0 <= y < height):
                x, y = width // 2, height // 2
            down = pygame.event.Event(pygame.MOUSEBUTTONDOWN, button=3, mod=0)
            up = pygame.event.Event(pygame.MOUSEBUTTONUP, button=3, mod=0)
            self._dispatch_right_click((down, x, y), (up, x, y))

        def _native_pointer_input(self, ev, x, y, shift, replay_right_click):
            import pygame_sdl2 as pygame

            backend = self.backend
            window = self.kag
            event = ev.type
            if event in (pygame.MOUSEBUTTONDOWN, pygame.MOUSEBUTTONUP) and ev.button in (1, 2, 3):
                backend.storage.note_key((1, 4, 2)[ev.button - 1], event == pygame.MOUSEBUTTONDOWN)
                if self is backend.root and not replay_right_click:
                    if ev.button == 3:
                        if event == pygame.MOUSEBUTTONDOWN:
                            self._right_button_down = (ev, x, y)
                        else:
                            down, self._right_button_down = self._right_button_down, None

                            if down is not None:
                                self._dispatch_right_click(down, (ev, x, y))
                        return True
                    if event == pygame.MOUSEBUTTONDOWN:
                        if ev.button == 1:
                            self._game_press_pos = (x, y)
                        krkr_finish_right_click()
            if event == pygame.MOUSEWHEEL or (
                    event == pygame.MOUSEBUTTONDOWN and ev.button in (4, 5)):
                delta = ev.y if event == pygame.MOUSEWHEEL else (1 if ev.button == 4 else -1)
                args = [shift, delta * 120, x, y]
                handled = backend.dispatch_input(window, "onMouseWheel", args)
                focus = window.get("focusedLayer")
                if backend.input_visible(focus):
                    handled = backend.dispatch_input(focus, "onMouseWheel", args) or handled
                return handled

            captured = next((layer for layer in self._pointer_capture.values() if layer is not None), None)
            target = captured if backend.input_visible(captured) else None
            if event == pygame.MOUSEMOTION:
                backend.dispatch_input(window, "onMouseMove", [x, y, shift])
                # KRKRZ keeps hover and movement on the capture owner during a drag.
                if target is None:
                    target = backend.pointer_layer(window, x, y)
                self._set_pointer_hover(target)
                if backend.input_visible(target):
                    lx, ly = backend.local_pointer(target, x, y)
                    backend.dispatch_input(target, "onMouseMove", [lx, ly, shift])
                return False

            button = {1: 0, 3: 1, 2: 2, 6: 3, 7: 4}.get(ev.button)
            if button is None:
                return False
            pressed = event == pygame.MOUSEBUTTONDOWN
            double_click = False
            if button == 0:
                if pressed:
                    clicks = getattr(ev, "clicks", 1) or 0
                    self._left_double_click = clicks > 0 and clicks % 2 == 0
                    if self._left_double_click:
                        cx, cy = self._left_down_pos or (x, y)
                        backend.dispatch_input(window, "onDoubleClick", [cx, cy])
                        layer = backend.pointer_layer(window, cx, cy)
                        if backend.input_visible(layer):
                            lx, ly = backend.local_pointer(layer, cx, cy)
                            backend.dispatch_input(layer, "onDoubleClick", [lx, ly])
                    self._left_down_pos = (x, y)
                else:
                    double_click, self._left_double_click = self._left_double_click, False
                    if not double_click and not getattr(ev, "_krkr_cancel_mouse_click", False):
                        cx, cy = self._left_down_pos or (x, y)
                        backend.dispatch_input(window, "onClick", [cx, cy])
            name = "onMouseDown" if pressed else "onMouseUp"
            backend.dispatch_input(window, name, [x, y, button, shift])
            handled = False
            if pressed:
                if target is None:
                    target = backend.pointer_layer(window, x, y)
                self._set_pointer_hover(target)
                if backend.input_visible(target):
                    self._pointer_capture[button] = target
                    if target.get("focusable"):
                        backend.focus_layer(target)
            else:
                pointed = backend.pointer_layer(window, x, y)
                target = captured if captured is not None else pointed
                cancelled = button in self._pointer_capture and self._pointer_capture[button] is None
            if backend.input_visible(target):
                lx, ly = backend.local_pointer(target, x, y)
                handled = backend.dispatch_input(target, name, [lx, ly, button, shift]) or handled
            if pressed:
                backend.set_window_hint(window, None, "")
            if not pressed:
                self._pointer_capture.pop(button, None)
                if not any(layer is not None for layer in self._pointer_capture.values()):
                    self._set_pointer_hover(backend.pointer_layer(window, x, y))
                if button == 0 and (double_click or cancelled or (captured is not None and captured is not pointed)):
                    return True
            return button == 1 and handled

        def event(self, ev, x, y, st):
            import pygame_sdl2 as pygame

            # This root can receive the same event from both the scene and krkr_view.
            roots = getattr(ev, "_krkr_input_roots", None)
            if roots is None:
                roots = ev._krkr_input_roots = set()
            root_id = id(self)
            if root_id in roots:
                return None
            roots.add(root_id)
            keyboard = ev.type in (pygame.KEYDOWN, pygame.KEYUP)
            left = getattr(ev, "button", None) == 1
            left_down = left and ev.type == pygame.MOUSEBUTTONDOWN
            left_up = left and ev.type == pygame.MOUSEBUTTONUP
            consumed_on_press = left_up and self._left_dismiss_consumed
            if left_down or left_up:
                self._left_dismiss_consumed = False
            if self.kag is not None and self.kag.get("visible") and self._legacy_scroll_event(ev, x, y):
                raise renpy.IgnoreEvent()
            sx, sy, left, top = self._viewport_transform()
            x = math.floor((x - round(left)) / sx)
            y = math.floor((y - round(top)) / sy)
            # A click can complete [wt] in the native handler. It must not also
            # activate an old page's fallback hotspot as the page is committed.
            was_waiting_for_transition = self._waiting_for_transition()
            dismiss = not getattr(ev, "_krkr_cancel_mouse_click", False) and renpy.map_event(ev, "dismiss")
            check_dismiss = left_down or dismiss
            before = self._story_dismiss_state() if check_dismiss else None
            check_modal = check_dismiss and self.backend is not None
            modal_before = self.backend.modal_layer(self.kag) if check_modal else None
            try:
                handled = self._native_input(ev, x, y, getattr(ev, "_krkr_emulated_mouse", False))
            except renpy.game.QuitException:
                raise
            except Exception as exc:
                errors = krkr_state.setdefault("input_errors", [])
                if len(errors) < 8:
                    errors.append(repr(exc))
                handled = False
            native_advanced = check_dismiss and before != self._story_dismiss_state()
            modal = self.backend.modal_layer(self.kag) if check_modal else None
            modal_changed = modal is not modal_before
            if left_down:
                self._left_dismiss_consumed = handled or native_advanced or modal_changed
            # KAG commonly advances on press, and Ren'Py maps dismiss to release.
            # Keep the native release callbacks and skip a duplicate fallback click.
            if handled or (dismiss and (consumed_on_press or native_advanced or modal_changed)):
                raise renpy.IgnoreEvent()
            try:
                if dismiss:
                    try:
                        self.backend.log("CLICK_EV x=%r y=%r" % (int(x), int(y)))
                    except Exception:
                        pass
                    # Check the province mask for a map action first.
                    if not keyboard and self.backend is not None and not was_waiting_for_transition:
                        hit = (self.backend.hit_test(int(x), int(y))
                               if modal is None and self.kag is self.backend.main_window else None)
                        if hit is not None and self._exec_ma(*hit):
                            raise renpy.IgnoreEvent()
                        if hasattr(ev, "button") and self.kag is not None:
                            target = self.backend.pointer_layer(self.kag, int(x), int(y))
                            if target is not None:
                                lx, ly = self.backend.local_pointer(target, int(x), int(y))
                                if self.backend.dispatch_input(target, "onClick", [lx, ly]):
                                    raise renpy.IgnoreEvent()
                    # A modal's unhandled clicks must stay out of the story conductor.
                    if modal is not None:
                        raise renpy.IgnoreEvent()
                    # Release stale waits before dispatching another click.
                    _rel = 0
                    try:
                        _rel = krkr_release_stale_waits()
                    except Exception:
                        _rel = 0
                    try:
                        _cok = self.kag.get("conductor") if self.kag is not None else None
                        _wu = _cok.get("waitUntil") if _cok is not None else None
                        _keys = [str(k) for k in _wu.keys()] if _wu is not None else None
                        _tm_d = _cok.get("timer") if _cok is not None else None
                        self.backend.log(
                            "CLICK_DBG rel=%r status=%r keys=%r line=%r inproc=%r pend=%r ten=%r tint=%r" % (
                                _rel,
                                _cok.get("status") if _cok is not None else None,
                                _keys,
                                _cok.get("curLine") if _cok is not None else None,
                                _cok.get("inProcessing") if _cok is not None else None,
                                type(_cok.get("pending")).__name__ if _cok is not None and _cok.get("pending") is not None else None,
                                _tm_d.get("enabled") if _tm_d is not None else None,
                                _tm_d.get("interval") if _tm_d is not None else None))
                    except Exception:
                        pass
                    # Fall back to the conductor's click trigger.
                    conductor = (self.kag.get("conductor")
                                 if self.kag is not None else None)
                    interp = krkr_state.get("interp")
                    if conductor is not None and interp is not None:
                        fn = conductor.get("trigger")
                        if hasattr(fn, "call") and fn.call(interp, conductor, ["click"]):
                            raise renpy.IgnoreEvent()
            except (renpy.IgnoreEvent, renpy.game.QuitException):
                raise
            except Exception:
                pass
            if keyboard:
                raise renpy.IgnoreEvent()
            return None

    class KAGModalRoot(KAGRoot):
        def render(self, width, height, st, at):
            self._layer_redraw_pending = False
            viewport = (width, height)
            width, height = self._scene_extent(width, height)
            rv = renpy.Render(width, height)
            rv.xclipping = rv.yclipping = True
            if not window_has_draw_device(self.kag):
                self._drawn_images = ()
                return self._place_viewport(rv, *viewport)
            primary = _window_primary_layer(self.kag)

            def on_primary(layer):
                while layer is not None and layer is not NULL:
                    if layer is primary:
                        return True
                    layer = layer.get("parent")
                return False

            entries = (entry for entry in self._window_entries() if on_primary(entry["layer"]))
            images = {}
            drawn = self._draw_entries(rv, entries, 1.0, width, height, st, at, live=True, images=images)
            if drawn:
                self._update_legacy_drawer()
            self._drawn_images = tuple(images.values())
            self._place_text_input(rv)
            return self._place_viewport(rv, *viewport)


    def krkr_show_modal_window(window, backend):
        root = KAGModalRoot(window, backend.images, backend.texts, backend.rects, backend=backend)
        game_context = renpy.game.context()
        previous_window = krkr_state.get("modal_window")
        krkr_cancel_right_click()
        krkr_state["modal_window"] = window

        def show():
            try:
                renpy.call_screen("krkr_modal_window", root=root)
            finally:
                backend.retain_modal_audio(game_context, renpy.game.context())

        def discard_invalid_window():
            if not window.invalid:
                return
            for layer_id in layer_ids:
                backend.loaded.pop(layer_id, None)
                backend.images.pop(layer_id, None)
                backend.texts.pop(layer_id, None)
                backend.rects.pop(layer_id, None)

        try:
            renpy.invoke_in_new_context(show, _clear_layers=False)
        finally:
            krkr_state["modal_window"] = previous_window
            layer_ids = [id(entry["layer"]) for entry in root._window_entries()]
            root._prune_bitmap_images((), release_all=True)
            KAGRoot._LIVE.pop(id(root), None)
            backend.schedule(0, discard_invalid_window)


    def krkr_modal_window_tick(root):
        if root.kag.get("_closed") or root.kag.invalid:
            return True
        root.step_mouse_keys()
        renpy.redraw(root, 0)


    krkr_render_root = None

    def krkr_live_root():
        """Prefer the live backend root because rollback can restore a stale displayable."""
        try:
            be = krkr_state.get("backend")
            root = getattr(be, "root", None) if be is not None else None
            if root is not None:
                return root
        except Exception:
            pass
        return krkr_render_root


screen krkr_view():
    $ _krkr_root = krkr_live_root()
    if _krkr_root is not None:
        add _krkr_root
    $ _krkr_backend = krkr_state.get("backend")
    if _krkr_backend is not None and _krkr_backend.video and _krkr_backend.video["displayable"] is not None:
        add _krkr_backend.video["displayable"]
    if _krkr_backend is not None and getattr(_krkr_backend, "flash_canvas", None) is not None:
        add _krkr_backend.flash_canvas
    timer 0.02 repeat True action Function(krkr_tick, _update_screens=False)
    if renpy.variant("touch") and krkr_can_right_click():
        use krkr_touch_menu_button
    if _krkr_backend is not None:
        use krkr_legacy_windows(_krkr_backend.legacy_windows)

