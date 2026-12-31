# Default Ren'Py overlay for games using the compatibility layer.

init 1000 python:
    # Generated Ren'Py projects register this overlay for all screen variants.
    config.overlay_screens[:] = [name for name in config.overlay_screens if name != "quick_menu"]

default persistent.krkr_touch_menu_position = (1.0, 0.0)

init python:
    from bisect import bisect_right as krkr_bisect_right
    from time import monotonic as krkr_ui_time

    def krkr_ui_language():
        # Projects generated before the explicit setting stored this in config.
        return globals().get("krkr_project_language", config.default_language)

    def krkr_ui_translate(message):
        return renpy.translate_string(message, language=krkr_ui_language())

    class KrkrNotice(str):
        """Notification text already translated into the project's language."""
        pass

    def krkr_ui_notify(message):
        renpy.notify(KrkrNotice(krkr_ui_translate(message)))

    # The overlay has its own font because a game can set its dialogue font
    # independently. Latin, Greek, Cyrillic, Arabic and Persian use DejaVu.
    krkr_ui_font = FontGroup()
    if renpy.loadable("SourceHanSansSC-Regular.otf"):
        for first, last in ((0x2E80, 0x9FFF), (0xAC00, 0xD7AF), (0xF900, 0xFAFF), (0xFF00, 0xFFEF)):
            krkr_ui_font.add("SourceHanSansSC-Regular.otf", first, last)
    krkr_ui_font.add("DejaVuSans.ttf", None, None)

    def krkr_ui_px(value):
        scale = min(config.screen_width / 640, config.screen_height / 480)
        return max(1, round(value * scale))

    def krkr_ui_back(screen_name, from_menu):
        actions = [Hide(screen_name)]
        if from_menu:
            actions.append(Show("krkr_menu"))
        return actions

    def _krkr_update_menu_cursor():
        storage = krkr_state.get("storage")
        if storage is not None and storage.supports_desktop_host():
            # A modal screen keeps pointer movement from reaching the game's window.
            # Keep the cursor visible while moving between the menu and its subpages.
            visible = renpy.get_screen(("krkr_menu", "krkr_settings", "krkr_window_menu",
                                        "save", "load", "krkr_history", "krkr_bookmark_confirm")) is not None
            storage.set_menu_cursor_active(visible)

    config.interact_callbacks.append(_krkr_update_menu_cursor)

    def krkr_ui_set_setting(key, value):
        # Function actions finish the calling interaction if they return a value.
        krkr_set_setting(key, value)

    def krkr_script_menu(path=()):
        from rpkrkr.tjs.menu import window_menu_entries

        interp = krkr_state.get("interp")
        return window_menu_entries(interp, krkr_state.get("kag"), path) if interp else ()

    def krkr_menu_caption(caption):
        import re

        text = caption.partition("\t")[0]
        text = re.sub(r"\s*\(&[^)]+\)", "", text)
        return re.sub(r"&&|&", lambda match: "&" if match.group() == "&&" else "", text)

    def krkr_select_menu_item(path):
        from rpkrkr.tjs.menu import activate_window_menu

        interp = krkr_state.get("interp")
        if interp is not None:
            activate_window_menu(interp, krkr_state.get("kag"), path)

    def krkr_legacy_literal(text):
        return text.replace("{", "{{")

    def krkr_legacy_font(face):
        backend = krkr_state.get("backend")
        if backend is not None:
            return backend.resolve_text_font(face)[0]
        if renpy.loadable(face, directory="fonts"):
            return face
        return gui.text_font

    def krkr_legacy_font_sample(text, face, size, max_width, file_font=False):
        storage = krkr_state.get("storage")
        if face and not file_font and storage is not None and storage.supports_windows_host():
            from rpkrkr.tjs.font_metrics import system_font_preview

            sample = system_font_preview(face, size, text, max_width, 0xe6edf3)
            if sample is not None:
                rgba, dimensions = sample
                return KAGBitmapImage(rgba, dimensions, False, False, "legacy_font_sample")
        return Text(krkr_legacy_literal(text), style="krkr_ui_text", substitute=False,
                    font=krkr_legacy_font(face) if face else krkr_ui_font, size=size)

    def krkr_legacy_pad_rect(pad):
        scale = min(config.screen_width / 640.0, config.screen_height / 480.0)
        width = min(config.screen_width, max(krkr_ui_px(160), round(pad.width * scale)))
        height = min(config.screen_height, max(krkr_ui_px(92), round(pad.height * scale)))
        left = max(0, min(config.screen_width - width, round(pad.left * scale)))
        top = max(0, min(config.screen_height - height, round(pad.top * scale)))
        return left, top, width, height, scale

    def krkr_legacy_move_pad(drags, dropped, serial, scale):
        backend = krkr_state.get("backend")
        if backend is not None and drags:
            panel = drags[0]
            backend.legacy_windows.move_pad(serial, round(panel.x / scale), round(panel.y / scale))

    def krkr_legacy_copy(text):
        renpy.put_clipboard_text(text)

    def krkr_legacy_save_pad(windows, serial):
        pad = windows.get_pad(serial)
        storage = krkr_state.get("storage")
        if pad is None or storage is None:
            return
        filters = ((krkr_ui_translate(_('TJS2 Script')), "*.tjs"), (krkr_ui_translate(_('All Files')), "*.*"))
        try:
            name = storage.save_pad_text(pad.fileName, pad.text, krkr_ui_translate(_("Save")), filters)
        except OSError as error:
            storage.log("Pad: %s" % error)
            krkr_ui_notify(_("Could not save the file."))
        else:
            if name is not None:
                pad.fileName = name

    class KrkrLegacyInputValue(InputValue, FieldEquality):
        equality_fields = ("target", "default")

        def __init__(self, target, default=False):
            self.target = target
            self.default = default

        def get_text(self):
            backend = krkr_state.get("backend")
            if backend is None:
                return ""
            windows = backend.legacy_windows
            if self.target == "console":
                return windows.console_input
            pad = windows.get_pad(self.target)
            return pad.text.replace("\r\n", "\n") if pad is not None else ""

        def set_text(self, text):
            backend = krkr_state.get("backend")
            if backend is None:
                return
            windows = backend.legacy_windows
            if self.target == "console":
                windows.console_input = text
            else:
                windows.edit_pad(self.target, text)

        def enter(self):
            if self.target == "console":
                backend = krkr_state.get("backend")
                if backend is not None:
                    backend.legacy_windows.submit_console()

    class KrkrLegacyPointerBlock(renpy.Displayable):
        def render(self, width, height, st, at):
            self.width, self.height = width, height
            return renpy.Render(width, height)

        def event(self, ev, x, y, st):
            import pygame_sdl2 as pygame

            if (ev.type in (pygame.MOUSEBUTTONDOWN, pygame.MOUSEBUTTONUP, pygame.MOUSEMOTION, pygame.MOUSEWHEEL)
                    and 0 <= x < self.width and 0 <= y < self.height):
                raise renpy.IgnoreEvent()

    class KrkrTouchMenu(renpy.Displayable, NoRollback):
        hold_seconds = 0.35
        animation_seconds = 0.14
        _overlay_fingers = None

        def __init__(self):
            label = krkr_ui_translate(_("Right Click"))
            super().__init__(alt=label)
            self.focusable = True
            self.button_size = (krkr_ui_px(64), krkr_ui_px(44))
            self.position = persistent.krkr_touch_menu_position
            self.origin = None
            self.press = None
            self.dragging = False
            self.cancelled = False
            self.zoom_from = self.zoom_to = 1.0
            self.zoom_started = 0.0
            self.face = Window(
                Text(label, style="krkr_ui_text", size=krkr_ui_px(24), align=(0.5, 0.5), substitute=False),
                style="default", background=Solid("#151f2ad9"),
                xminimum=krkr_ui_px(64), yminimum=krkr_ui_px(44),
                xpadding=krkr_ui_px(8), xfill=False, yfill=False,
            )

        def visit(self):
            return [self.face]

        def _zoom(self, now):
            fraction = min(1.0, (now - self.zoom_started) / self.animation_seconds)
            ease = fraction * fraction * (3.0 - 2.0 * fraction)
            return self.zoom_from + (self.zoom_to - self.zoom_from) * ease

        def _animate(self, zoom, now):
            self.zoom_from = self._zoom(now)
            self.zoom_to = zoom
            self.zoom_started = now
            renpy.redraw(self, 0)

        def render(self, width, height, st, at):
            margin = krkr_ui_px(12)
            available_width = max(1, width - 2 * margin)
            available_height = max(1, height - 2 * margin)
            image = renpy.render(self.face, available_width, available_height, st, at)
            bw, bh = self.button_size = image.get_size()
            self.travel = (max(0, width - bw - 2 * margin), max(0, height - bh - 2 * margin))
            self.origin = tuple(margin + round(ratio * span) for ratio, span in zip(self.position, self.travel))
            x, y = self.origin
            now = krkr_ui_time()
            zoom = self._zoom(now)
            if zoom != 1.0:
                image = renpy.render(Transform(self.face, zoom=zoom), available_width, available_height, st, at)
            iw, ih = image.get_size()
            rv = renpy.Render(width, height)
            rv.blit(image, (x + (bw - iw) // 2, y + (bh - ih) // 2))
            rv.add_focus(self, None, x, y, bw, bh)
            if now - self.zoom_started < self.animation_seconds:
                renpy.redraw(self, 0.016)
            return rv

        def per_interact(self):
            self.style.alt = krkr_ui_translate(_("Right Click"))
            if self.press is not None and not (self.dragging or self.cancelled):
                renpy.timeout(max(0.0, self.press[0] + self.hold_seconds - krkr_ui_time()))

        def _contains(self, x, y):
            if self.origin is None:
                return False
            bx, by = self.origin
            bw, bh = self.button_size
            return bx <= x < bx + bw and by <= y < by + bh

        def _right_click(self):
            backend = krkr_state.get("backend")
            root = getattr(backend, "root", None)
            if root is None:
                krkr_right_click()
            else:
                root.touch_right_click()

        def event(self, ev, x, y, st):
            import pygame_sdl2 as pygame

            # SDL also emits raw finger events. Keep these away from the game
            # for touches starting on the overlay. The mouse events handle the gesture.
            if ev.type in (pygame.FINGERDOWN, pygame.FINGERMOTION, pygame.FINGERUP):
                fingers = self._overlay_fingers
                if fingers is None:
                    fingers = self._overlay_fingers = set()
                finger = (ev.touch_id, ev.finger_id)
                if ev.type == pygame.FINGERDOWN:
                    fingers.discard(finger)
                    width, height = renpy.get_physical_size()
                    vx, vy = renpy.display.draw.translate_point(ev.x * width, ev.y * height)
                    if self._contains(vx, vy):
                        fingers.add(finger)
                if finger in fingers:
                    if ev.type == pygame.FINGERUP:
                        fingers.discard(finger)
                    raise renpy.IgnoreEvent()
                return

            now = krkr_ui_time()
            if ev.type == pygame.WINDOWFOCUSLOST:
                self._overlay_fingers = None
                if self.press is not None:
                    self.position = self.press[3]
                    self._finish(now)
                return
            primary = getattr(ev, "button", None) == 1
            if self.press is None:
                if ev.type == pygame.MOUSEBUTTONDOWN and primary and self._contains(x, y):
                    renpy.cancel_gesture()
                    self.press = (now, x, y, self.position)
                    renpy.timeout(self.hold_seconds)
                    raise renpy.IgnoreEvent()
                if ev.type == pygame.KEYDOWN and self.is_focused() and renpy.map_event(ev, "button_select"):
                    self._right_click()
                    raise renpy.IgnoreEvent()
                return

            started, start_x, start_y, start_pos = self.press
            dx, dy = x - start_x, y - start_y
            released = ev.type == pygame.MOUSEBUTTONUP and primary
            moved = ev.type == pygame.MOUSEMOTION
            valid_point = x >= 0 and y >= 0
            if self.dragging:
                if valid_point and (moved or released):
                    self._move(start_pos, dx, dy)
            elif not self.cancelled:
                if now - started >= self.hold_seconds:
                    self.dragging = True
                    self._animate(0.89, now)
                    if valid_point and (moved or released):
                        self._move(start_pos, dx, dy)
                elif (moved or released) and (not valid_point or max(abs(dx), abs(dy)) > krkr_ui_px(9)):
                    self.cancelled = True

            if released:
                tapped = not (self.dragging or self.cancelled)
                changed = self.dragging and self.position != start_pos
                self._finish(now)
                if changed:
                    persistent.krkr_touch_menu_position = self.position
                    renpy.save_persistent()
                if tapped:
                    self._right_click()
                raise renpy.IgnoreEvent()
            if moved or (ev.type == pygame.MOUSEBUTTONDOWN and primary):
                raise renpy.IgnoreEvent()

        def _move(self, start_pos, dx, dy):
            self.position = tuple(
                min(1.0, max(0.0, ratio + delta / span)) if span else ratio
                for ratio, delta, span in zip(start_pos, (dx, dy), self.travel)
            )
            renpy.redraw(self, 0)

        def _finish(self, now):
            self.press = None
            self.dragging = False
            self.cancelled = False
            self._animate(1.0, now)


style krkr_ui_text is gui_text:
    font krkr_ui_font
    color "#e6edf3"

style krkr_ui_heading is krkr_ui_text:
    color "#f5f8fb"
    bold True

style notify_text:
    font krkr_ui_font

style krkr_ui_muted is krkr_ui_text:
    color "#a9b8c7"

style krkr_ui_button is button:
    background Solid("#243343")
    hover_background Solid("#3c596e")
    insensitive_background Solid("#1c2834")
    padding (0, 0)

style krkr_ui_button_text is krkr_ui_text:
    idle_color "#e6edf3"
    hover_color "#ffffff"
    insensitive_color "#7d8b9a"
    align (0.5, 0.5)

style krkr_ui_primary_button is krkr_ui_button:
    background Solid("#9ce5d7")
    hover_background Solid("#c6f8ed")

style krkr_ui_primary_button_text is krkr_ui_button_text:
    idle_color "#102d2b"
    hover_color "#102d2b"
    bold True

style krkr_ui_vscrollbar is vscrollbar:
    base_bar Solid("#253444")
    thumb Solid("#697f92")
    hover_thumb Solid("#9ce5d7")
    unscrollable "hide"


screen quick_menu():
    pass


screen quick_menu():
    variant "touch"
    pass


screen krkr_legacy_input(options):
    modal True
    zorder 80
    default value = options.initial
    $ px = krkr_ui_px
    key "K_RETURN" action Return(value)
    key "K_KP_ENTER" action Return(value)
    use krkr_ui_panel(krkr_legacy_literal(options.caption), Return(None), width=470):
        text krkr_legacy_literal(options.prompt) style "krkr_ui_text" size px(16) substitute False
        frame:
            background Solid("#243343")
            padding (px(9), px(8))
            xfill True
            input value ScreenVariableInputValue("value", returnable=True) style "krkr_ui_text" size px(17) copypaste True exclude ""
        hbox:
            spacing px(8)
            textbutton krkr_ui_translate(_("OK")) substitute False style "krkr_ui_primary_button" padding (px(12), px(7)) action Return(value)
            textbutton krkr_ui_translate(_("Cancel")) substitute False style "krkr_ui_button" padding (px(12), px(7)) action Return(None)


init python:
    class KrkrDialogInputValue(InputValue):
        def __init__(self, dialog, control, active=True):
            self.dialog = dialog
            self.control = control
            self.default = active and dialog.focus_handle == control["handle"]

        def __eq__(self, other):
            return isinstance(other, KrkrDialogInputValue) and self.control is other.control

        def __hash__(self):
            return id(self.control)

        def get_text(self):
            return str(self.control["title"]).replace("\r\n", "\n")

        def set_text(self, value):
            self.dialog.activate_window()
            self.dialog.set_text(self.control, value, user=True)
            renpy.restart_interaction()

    class KrkrDialogColorValue(InputValue):
        default = False

        def __init__(self, dialog):
            self.dialog = dialog

        def __eq__(self, other):
            return isinstance(other, KrkrDialogColorValue) and self.dialog is other.dialog

        def __hash__(self):
            return id(self.dialog)

        def get_text(self):
            return self.dialog.hex_value

        def set_text(self, value):
            self.dialog.hex_value = value.upper()
            renpy.restart_interaction()

    def krkr_dialog_button(identifier):
        return krkr_ui_translate({
            1: _("OK"), 2: _("Cancel"), 3: _("Abort"), 4: _("Retry"), 5: _("Ignore"),
            6: _("Yes"), 7: _("No"), 10: _("Try Again"), 11: _("Continue"),
            0x3021: _("Apply"),
        }[identifier])

    def krkr_dialog_action(dialog, callback, *args):
        result = callback(*args)
        return None if dialog.modeless else result

    def krkr_drag_modeless(drags, drop, dialog):
        if drags:
            dialog.activate_window()
            dialog.move(drags[0].x, drags[0].y)

    class KrkrWin32OwnerDraw(renpy.Displayable):
        def __init__(self, dialog, control, index, fallback):
            super().__init__()
            self.dialog, self.control, self.index, self.fallback = dialog, control, index, fallback
            self.bounds = None

        def set_bounds(self, y, w, h):
            bounds = (y, w, h)
            if self.bounds != bounds:
                self.bounds = bounds
                renpy.display.render.invalidate(self)

        def render(self, width, height, st, at):
            dialog, control, index = self.dialog, self.control, self.index
            if self.bounds is None:
                w = krkr_ui_px(max(1, control["cx"] * 2))
                h = krkr_ui_px(control["row_height"] if index >= 0 else max(1, control["cy"] * 2))
                y = (index - control["top"]) * h if index >= 0 else 0
            else:
                y, w, h = self.bounds
            if dialog.result is not None or index >= len(control["entries"]):
                return renpy.Render(w, h)
            handled, operations = dialog.paint(control, index, 0, y, w, h, control["handle"] == dialog.focus)
            result = renpy.Render(w, h)
            if not handled:
                result.blit(renpy.render(self.fallback, w, h, st, at), (3, 0))
            for image, dx, dy in operations:
                krkr_win32_blit(result, image, dx, dy, w, h, st, at)
            return result

    class KrkrWin32VariableList(renpy.display.viewport.Viewport):
        def __init__(self, dialog, control, width, height):
            super().__init__(mousewheel="change", draggable=True, xysize=(width, height))
            self.control = control
            self.scroll_revision = -1
            self.starts = [0]
            self.painters = []
            for index, (entry, height) in enumerate(zip(control["entries"], control["row_heights"])):
                h = krkr_ui_px(height)
                self.starts.append(self.starts[-1] + h)
                caption = Text(krkr_legacy_literal(entry), style="krkr_ui_text", size=krkr_ui_px(14), substitute=False)
                painter = KrkrWin32OwnerDraw(dialog, control, index, caption)
                self.painters.append(painter)
                selected = index in control["selected"] if control["style"] & 0x808 else index == control["selection"]
                self.add(renpy.display.behavior.Button(
                    painter, style="krkr_ui_button", alt=entry or str(index), padding=(0, 0),
                    xysize=(width, h), sensitive=control["enabled"], selected=selected,
                    action=Function(krkr_dialog_action, dialog, dialog.click, control["handle"], index)))

        def render(self, width, height, st, at):
            self.width, self.height = width, height
            starts, control = self.starts, self.control
            if control["scroll_revision"] != self.scroll_revision:
                self.scroll_revision = control["scroll_revision"]
                top = min(control["top"], len(starts) - 2)
                self.yoffset = starts[top] + min(control["scroll_inset"], starts[top + 1] - starts[top] - 1)
            # Like LB_SETTOPINDEX, allow the last entry to be the first one shown.
            _, dy, width, height = self.update_offsets(width, max(starts[-1], starts[-2] + height), st)
            top = max(0, min(len(self.children) - 1, krkr_bisect_right(starts, -dy) - 1))
            control["top"], control["scroll_inset"] = top, -dy - starts[top]
            self.offsets = [(0, y + dy) for y in starts[:-1]]
            output = renpy.Render(width, height)
            for index in range(top, len(self.children)):
                y = starts[index] + dy
                if y >= height:
                    break
                h = starts[index + 1] - starts[index]
                self.painters[index].set_bounds(y, width, h)
                output.blit(renpy.render(self.children[index], width, h, st, at), (0, y))
            output = output.subsurface((0, 0, width, height), focus=True)
            output.add_focus(self, renpy.Render.NO_MOUSE_FOCUS, 0, 0, width, height)
            return output

    def krkr_win32_bitmap(image):
        return KAGBitmapImage(image.rgba, (image.width, image.height), False, True, None)

    def krkr_win32_blit(result, image, x, y, w, h, st, at):
        left, top = max(0, x), max(0, y)
        right, bottom = min(w, x + image.width), min(h, y + image.height)
        if left < right and top < bottom:
            source = renpy.render(krkr_win32_bitmap(image), image.width, image.height, st, at)
            crop = (left - x, top - y, right - left, bottom - top)
            result.blit(source.subsurface(crop), (left, top))


screen krkr_win32_dialog(dialog):
    modal True
    zorder 90
    $ px = krkr_ui_px
    $ content_width = max(96, dialog.header["cx"] * 2)
    key ["K_RETURN", "K_KP_ENTER"] action Function(dialog.default_command)
    if dialog.result is not None:
        timer 0.01 action Return(dialog.result)
    $ caption = krkr_ui_translate(_("Choose Color")) if dialog.palette is not None else krkr_legacy_literal(str(dialog.header["title"]))
    use krkr_ui_panel(caption, Function(dialog.cancel), pixel_width=min(config.screen_width, px(max(content_width + 42, 270)))):
        if dialog.tabs:
            use krkr_win32_tabs(dialog, min(px(max(content_width, 226)), max(px(32), config.screen_width - px(44))))
            use krkr_win32_template(dialog.current_page, 166)
        elif dialog.palette is not None:
            use krkr_win32_colors(dialog)
        elif dialog.buttons:
            viewport:
                xfill True
                ymaximum px(245)
                mousewheel True
                draggable True
                scrollbars "vertical"
                vscrollbar_unscrollable "hide"
                text krkr_legacy_literal(dialog.message) style "krkr_ui_text" size px(16) substitute False
        else:
            use krkr_win32_template(dialog, 100)
        if dialog.buttons:
            hbox:
                spacing px(8)
                for identifier in dialog.buttons:
                    textbutton (krkr_ui_translate(_("Close")) if dialog.tabs and dialog.cancel_to_close and identifier == 1 else krkr_dialog_button(identifier)):
                        substitute False
                        style ("krkr_ui_primary_button" if identifier == dialog.default_id else "krkr_ui_button")
                        padding (px(6), px(7))
                        sensitive (not dialog.tabs or (bool(dialog.changed) if identifier == 0x3021 else not dialog.cancel_to_close if identifier == 2 else True))
                        action Function(krkr_dialog_action, dialog, dialog.command, identifier)


screen krkr_win32_colors(dialog):
    $ px = krkr_ui_px
    for colors, custom in ((dialog.STANDARD_COLORS, False), (dialog.palette, True)):
        grid 8 2:
            spacing px(4)
            for index, color in enumerate(colors):
                $ swatch = "#{:06X}".format(color)
                button:
                    xysize (px(30), px(22))
                    padding (px(2), px(2))
                    background Solid("#c5cdd6" if custom and index == dialog.palette_index else "#42576e")
                    hover_background Solid("#ffffff")
                    alt swatch
                    action Function(dialog.select_color, color, index if custom else None)
                    add Solid(swatch)
    hbox:
        spacing px(8)
        add Solid("#{:06X}".format(dialog.rgb or 0)) xysize (px(26), px(23))
        if dialog.custom_open:
            $ edit_value = KrkrDialogColorValue(dialog)
            fixed:
                xysize (px(92), px(24))
                add Solid("#243343")
                button:
                    id "krkr_win32_rgb"
                    xfill True
                    yfill True
                    background None
                    alt "RGB"
                    action edit_value.Enable()
                input value edit_value style "krkr_ui_text" size px(15) length 6 allow "0123456789ABCDEFabcdef" action Function(dialog.default_command)
            textbutton krkr_ui_translate(_("Add to Palette")) substitute False style "krkr_ui_button" text_size px(14) action Function(dialog.add_color)
        elif dialog.custom_allowed:
            textbutton krkr_ui_translate(_("Custom Color")) substitute False style "krkr_ui_button" text_size px(14) action Function(dialog.open_custom)


screen krkr_win32_tabs(dialog, width):
    $ px = krkr_ui_px
    $ tab_widths = [px(max(68, 17 * len(caption) + 14)) for caption in dialog.tabs]
    viewport:
        xysize (width, px(35))
        child_size (sum(tab_widths), px(35))
        draggable True
        hbox:
            for index, caption in enumerate(dialog.tabs):
                textbutton krkr_legacy_literal(caption):
                    alt caption
                    substitute False
                    style "krkr_ui_button"
                    text_size px(14)
                    padding (px(6), 0)
                    xsize tab_widths[index]
                    selected (index == dialog.selected)
                    action Function(krkr_dialog_action, dialog, dialog.select_tab, index)


screen krkr_win32_template(dialog, reserve, active=True, limit=None):
    $ px = krkr_ui_px
    $ content_width = max(96, dialog.header["cx"] * 2)
    $ content_height = max(24, dialog.header["cy"] * 2)
    if dialog.visible:
        krkr_win32_client_viewport:
            xysize (min(px(content_width), max(px(32), config.screen_width - px(44))), min(px(content_height), limit or max(px(32), config.screen_height - px(reserve))))
            child_size (px(content_width), px(content_height))
            fixed:
                xsize px(content_width)
                ysize px(content_height)
                for control in dialog.items:
                    if control["style"] & 0x10000000:
                        use krkr_win32_control(dialog, control, active)


screen krkr_win32_modeless(dialog, active):
    $ px = krkr_ui_px
    $ page = dialog.current_page if dialog.tabs else dialog
    $ w = min(config.screen_width, px(max(210, dialog.header["cx"] * 2 + 20)))
    $ client_h = min(px(max(24, page.header["cy"] * 2)), max(px(32), config.screen_height - px(135 if dialog.tabs else 54)))
    $ h = client_h + px(34 if not dialog.tabs else 102)
    $ pos_x, pos_y = dialog.position or ((config.screen_width - w) // 2, (config.screen_height - h) // 2)
    $ pos_x = min(max(0, pos_x), max(0, config.screen_width - w))
    $ pos_y = min(max(0, pos_y), max(0, config.screen_height - px(29)))
    fixed:
        pos (pos_x, pos_y)
        xysize (w, h)
        add KrkrLegacyPointerBlock()
    drag:
        drag_name ("krkr_win32_%d" % dialog.window)
        drag_handle (0, 0, w - px(66), px(29))
        dragged (lambda drags, dropped, target=dialog: krkr_drag_modeless(drags, dropped, target))
        clicked Function(dialog.activate_window)
        drag_raise False
        droppable False
        xpos pos_x
        ypos pos_y
        frame:
            xysize (w, h)
            padding (px(7), px(4))
            background Solid("#151f2a")
            vbox:
                fixed:
                    ysize px(29)
                    text krkr_legacy_literal(str(dialog.header["title"])) style "krkr_ui_heading" size px(15) substitute False yalign 0.5 xmaximum max(1, w - px(86))
                    textbutton krkr_ui_translate(_("Close")):
                        id ("krkr_close_modeless_%d" % dialog.window)
                        style "krkr_ui_button"
                        text_size px(13)
                        xalign 1.0
                        xsize px(58)
                        ysize px(26)
                        action Function(krkr_dialog_action, dialog, dialog.cancel)
                if dialog.tabs:
                    use krkr_win32_tabs(dialog, w - px(16))
                use krkr_win32_template(page, 142 if dialog.tabs else 58, active, client_h)
                if dialog.tabs:
                    hbox:
                        spacing px(7)
                        for identifier in dialog.buttons:
                            textbutton krkr_dialog_button(identifier):
                                style "krkr_ui_button"
                                text_size px(14)
                                sensitive (bool(dialog.changed) if identifier == 0x3021 else not dialog.cancel_to_close if identifier == 2 else True)
                                action Function(krkr_dialog_action, dialog, dialog.command, identifier)


screen krkr_win32_control(dialog, control, active):
    $ px = krkr_ui_px
    $ title = krkr_legacy_literal(str(control["title"]))
    $ kind = control["kind"]
    $ style_bits = control["style"]
    $ mode = style_bits & 15
    $ x = px(abs(control["x"]) * 2) * (1 if control["x"] > 0 else -1) if control["x"] else 0
    $ y = px(abs(control["y"]) * 2) * (1 if control["y"] > 0 else -1) if control["y"] else 0
    fixed:
        pos (x, y)
        xysize (px(max(1, control["cx"] * 2)), px(max(1, control["cy"] * 2)))
        clipping True
        if kind == "static" and control["bitmap"] is not None:
            add krkr_win32_bitmap(control["bitmap"]) align ((0.5, 0.5) if style_bits & 0x200 else (0.0, 0.0))
        elif kind == "static" or (kind == "button" and mode == 7):
            text title:
                substitute False
                style "krkr_ui_text"
                size px(14)
                xfill True
                text_align (0.5 if style_bits & 31 == 1 and kind == "static" else 1.0 if style_bits & 31 == 2 and kind == "static" else 0.0)
        elif kind == "button" and (mode == 11 or control["bitmap"] is not None):
            button:
                id ("krkr_win32_button_%s" % control["id"])
                alt str(control["title"])
                style "krkr_ui_button"
                padding (0, 0)
                xfill True
                yfill True
                sensitive control["enabled"]
                action Function(krkr_dialog_action, dialog, dialog.click, control["handle"])
                if mode == 11:
                    add KrkrWin32OwnerDraw(dialog, control, -1, Text(title, style="krkr_ui_text", size=px(14), substitute=False))
                else:
                    add krkr_win32_bitmap(control["bitmap"]) align (0.5, 0.5)
        elif kind == "button":
            $ checked = ("[-] " if control["check"] == 2 else "[x] " if control["check"] else "[ ] ") if mode in (2, 3, 5, 6) else ("(*) " if control["check"] else "( ) ") if mode in (4, 9) else ""
            textbutton checked + title:
                id ("krkr_win32_button_%s" % control["id"])
                alt str(control["title"])
                substitute False
                style ("krkr_ui_primary_button" if mode == 1 else "krkr_ui_button")
                padding (px(3), 0)
                text_size px(14)
                xfill True
                yfill True
                sensitive control["enabled"]
                action Function(krkr_dialog_action, dialog, dialog.click, control["handle"])
        elif kind == "edit":
            $ edit_value = KrkrDialogInputValue(dialog, control, active)
            add Solid("#243343")
            if control["enabled"] and not control["readonly"]:
                button:
                    id ("krkr_win32_edit_%s" % control["id"])
                    xfill True
                    yfill True
                    background None
                    alt str(control["id"])
                    action [Function(dialog.activate_window), edit_value.Enable()]
                input:
                    value edit_value
                    style "krkr_ui_text"
                    size px(15)
                    xoffset px(3)
                    xmaximum px(max(1, control["cx"] * 2 - 6))
                    copypaste True
                    exclude ""
                    multiline bool(style_bits & 4)
                    action (None if style_bits & 4 else Function(krkr_dialog_action, dialog, dialog.default_command))
            else:
                text title style "krkr_ui_text" size px(15) substitute False
        elif control["entries"] and control["row_heights"] is not None:
            add Solid("#243343")
            add KrkrWin32VariableList(dialog, control, px(max(1, control["cx"] * 2)), px(max(1, control["cy"] * 2)))
        elif control["entries"]:
            add Solid("#243343")
            $ list_width = px(max(1, control["cx"] * 2))
            $ list_height = px(max(1, control["cy"] * 2))
            $ row_height = px(control["row_height"])
            vpgrid:
                cols 1
                xysize (list_width, list_height)
                yinitial (row_height * control["top"])
                mousewheel "change"
                draggable True
                for index, entry in enumerate(control["entries"]):
                    if kind == "listbox" and style_bits & 0x10:
                        button:
                            alt entry or str(index)
                            style "krkr_ui_button"
                            padding (0, 0)
                            xysize (list_width, row_height)
                            sensitive control["enabled"]
                            selected (index in control["selected"] if style_bits & 0x808 else index == control["selection"])
                            action Function(krkr_dialog_action, dialog, dialog.click, control["handle"], index)
                            add KrkrWin32OwnerDraw(dialog, control, index, Text(krkr_legacy_literal(entry), style="krkr_ui_text", size=px(14), substitute=False))
                    else:
                        textbutton krkr_legacy_literal(entry):
                            alt entry
                            substitute False
                            style "krkr_ui_button"
                            text_size px(14)
                            padding (px(3), 0)
                            xysize (list_width, row_height)
                            sensitive control["enabled"]
                            selected (index in control["selected"] if kind == "listbox" and style_bits & 0x808 else index == control["selection"])
                            action Function(krkr_dialog_action, dialog, dialog.click, control["handle"], index)


screen krkr_legacy_font_select(options, fonts):
    modal True
    zorder 80
    default selected = next((face for face in fonts if face.casefold() == options.face.casefold()), None)
    $ px = krkr_ui_px
    use krkr_ui_panel(krkr_legacy_literal(options.caption), Return(None), width=480):
        text krkr_legacy_literal(options.prompt) style "krkr_ui_text" size px(16) substitute False
        viewport:
            xfill True
            ysize px(220)
            scrollbars "vertical"
            vscrollbar_xsize px(9)
            vscrollbar_unscrollable "hide"
            mousewheel True
            draggable True
            vbox:
                xfill True
                for face in fonts:
                    button:
                        style "krkr_ui_button"
                        padding (px(8), px(5))
                        xfill True
                        alt face
                        selected (face == selected)
                        action SetScreenVariable("selected", face)
                        add krkr_legacy_font_sample(face, face if options.flags & 256 else "", px(15), px(420), options.face_is_file)
        add krkr_legacy_font_sample(options.sample, selected or options.face, px(18), px(446), options.face_is_file)
        hbox:
            spacing px(8)
            textbutton krkr_ui_translate(_("OK")) substitute False style "krkr_ui_primary_button" padding (px(12), px(7)) action Return(selected) sensitive (selected is not None)
            textbutton krkr_ui_translate(_("Cancel")) substitute False style "krkr_ui_button" padding (px(12), px(7)) action Return(None)
    key ["K_RETURN", "K_KP_ENTER"] action (Return(selected) if selected is not None else NullAction())


screen krkr_legacy_menu_popup(options):
    modal True
    zorder 85
    default branches = ()
    $ px = krkr_ui_px
    $ items = branches[-1] if branches else options.entries
    $ width = min(config.screen_width, px(254))
    $ height = min(config.screen_height, max(px(28), len(items) * px(31) + px(8)))
    $ xshift = width if options.flags & 8 else (width // 2 if options.flags & 4 else 0)
    $ yshift = height if options.flags & 32 else (height // 2 if options.flags & 16 else 0)
    key "K_ESCAPE" action Return(0)
    key "mouseup_3" action Return(0)
    button:
        xfill True
        yfill True
        background None
        action Return(0)
    frame:
        background Solid("#151f2a")
        padding (px(4), px(4))
        xpos max(0, min(config.screen_width - width, options.x - xshift))
        ypos max(0, min(config.screen_height - height, options.y - yshift))
        xsize width
        ysize height
        viewport:
            xfill True
            yfill True
            mousewheel True
            scrollbars ("vertical" if height < len(items) * px(31) else None)
            vscrollbar_xsize px(9)
            vbox:
                xfill True
                for entry in items:
                    if entry.caption == "-":
                        add Solid("#344755") xsize (width - px(8)) ysize px(1)
                    else:
                        $ caption, tab, shortcut = entry.caption.partition("\t")
                        $ label = ("✓ " if entry.checked else "") + krkr_menu_caption(caption)
                        $ suffix = " ›" if entry.children else ("    " + shortcut if tab else "")
                        $ choose = SetScreenVariable("branches", branches + (entry.children,)) if entry.children else Return(entry.command)
                        textbutton krkr_legacy_literal(label + suffix):
                            substitute False
                            style "krkr_ui_button"
                            text_size px(14)
                            text_xalign 0.0
                            padding (px(6), px(4))
                            yminimum px(30)
                            xfill True
                            sensitive entry.enabled
                            action choose
                            alternate (choose if options.flags & 2 else None)


screen krkr_legacy_windows(windows):
    $ pads = windows.visible_pads()
    $ console_visible = windows.debug_visible("console")
    $ controller_visible = windows.debug_visible("controller")
    if windows.debug_enabled:
        key "shift_K_F1" action Function(windows.toggle_debug, "controller", _update_screens=False)
        key "shift_K_F4" action Function(windows.toggle_debug, "console", _update_screens=False)
    for pad in pads:
        use krkr_legacy_pad(windows, pad, pad is pads[-1] and not console_visible) id pad.serial
    $ dialog_storage = krkr_state.get("storage")
    if dialog_storage is not None:
        $ modeless_dialogs = [dialog for dialog in dialog_storage.portable_dialog_windows if dialog.visible]
        for dialog in modeless_dialogs:
            use krkr_win32_modeless(dialog, dialog is modeless_dialogs[-1]) id dialog.window
    if console_visible:
        use krkr_legacy_debug_console(windows)
    if controller_visible:
        use krkr_legacy_debug_controller(windows)


screen krkr_legacy_pad(windows, pad, default_input):
    $ px = krkr_ui_px
    $ left, top, width, height, scale = krkr_legacy_pad_rect(pad)
    $ title_height = px(29) if pad.borderStyle else 0
    $ status_height = px(22) if pad.showStatusBar else 0
    $ inset = px(2) if pad.borderStyle else 0
    $ text_color = "#%06x" % (pad.fontColor & 0xffffff)
    $ text_style = dict(font=krkr_legacy_font(pad.fontFace), size=px(max(1, min(192, pad.fontHeight))), color=text_color,
                        bold=bool(pad.fontBold), italic=bool(pad.fontItalic), underline=bool(pad.fontUnderline),
                        strikethrough=bool(pad.fontStrikeOut), layout=("greedy" if pad.wordWrap else "nobreak"))
    $ editor = KrkrLegacyInputValue(pad.serial, default_input and not pad.readOnly)
    $ bars = {1: "horizontal", 2: "vertical", 3: "both"}.get(pad.showScrollBars)
    $ storage = krkr_state.get("storage")
    $ can_save = storage is not None and storage.supports_desktop_host()
    drag:
        drag_name ("krkr_pad_%d_%d_%d" % (pad.serial, left, top))
        draggable bool(title_height)
        droppable False
        drag_handle (0, 0, 1.0, title_height)
        dragged (lambda drags, dropped: krkr_legacy_move_pad(drags, dropped, pad.serial, scale))
        xpos left
        ypos top
        fixed:
            xysize (width, height)
            at Transform(alpha=pad.opacity / 255.0)
            add Solid("#344755")
            add KrkrLegacyPointerBlock()
            if title_height:
                fixed:
                    ysize title_height
                    text krkr_legacy_literal(pad.title) style "krkr_ui_heading" size px(14) substitute False yalign 0.5 xpos px(6) xmaximum (width - px(62 if not can_save else 116)) layout "nobreak"
                    hbox:
                        xalign 1.0
                        if can_save:
                            textbutton krkr_ui_translate(_("Save")) substitute False style "krkr_ui_button" text_size px(13) xsize px(55) ysize title_height action Function(krkr_legacy_save_pad, windows, pad.serial)
                        textbutton krkr_ui_translate(_("Close")) substitute False style "krkr_ui_button" text_size px(13) xsize px(55) ysize title_height action Function(windows.close_pad, pad.serial, _update_screens=False)
            frame:
                background Solid("#%06x" % (pad.color & 0xffffff))
                padding (px(5), px(3))
                xpos inset
                ypos (title_height + inset)
                xysize (width - 2 * inset, height - title_height - status_height - 2 * inset)
                viewport:
                    mousewheel True
                    scrollbars bars
                    vscrollbar_xsize px(9)
                    scrollbar_ysize px(9)
                    xfill True
                    yfill True
                    if pad.readOnly:
                        text krkr_legacy_literal(pad.text.replace("\r\n", "\n")) substitute False properties text_style
                    else:
                        krkr_pad_input:
                            id ("krkr_pad_input", pad.serial, pad.text_revision)
                            value editor
                            exclude ""
                            length 10000000
                            multiline True
                            copypaste True
                            properties text_style
            if status_height:
                hbox:
                    yalign 1.0
                    ysize status_height
                    xfill True
                    text krkr_legacy_literal(pad.statusText) style "krkr_ui_text" size px(13) substitute False xfill True yalign 0.5 xoffset px(6)
                    if not pad.readOnly and not default_input:
                        textbutton krkr_ui_translate(_("Edit")) substitute False style "krkr_ui_button" text_size px(12) xsize px(48) action editor.Enable()
                    textbutton krkr_ui_translate(_("Copy")) substitute False style "krkr_ui_button" text_size px(12) xsize px(48) action Function(krkr_legacy_copy, pad.text)


screen krkr_legacy_debug_console(windows):
    $ px = krkr_ui_px
    $ log = windows.get_log()
    $ editor = KrkrLegacyInputValue("console", True)
    $ bounds = windows.console_rect
    frame:
        background Solid("#151f2af2")
        padding (px(8), px(7))
        if bounds is None:
            xalign 0.5
            yalign 1.0
            xsize min(config.screen_width, px(625))
        else:
            pos (bounds[0], bounds[1])
            xsize bounds[2]
        has fixed
        xfill True
        yfit True
        add KrkrLegacyPointerBlock()
        vbox:
            spacing px(5)
            hbox:
                xfill True
                text krkr_ui_translate(_("Debug Console")) substitute False style "krkr_ui_heading" size px(16) xfill True
                textbutton krkr_ui_translate(_("Copy Log")) substitute False style "krkr_ui_button" text_size px(13) padding (px(6), px(2)) action Function(krkr_legacy_copy, log)
                textbutton krkr_ui_translate(_("Close")) substitute False style "krkr_ui_button" text_size px(13) padding (px(6), px(2)) action Function(windows.set_debug_visible, "console", False, _update_screens=False)
            viewport:
                xfill True
                ysize (px(150) if bounds is None else max(px(30), bounds[3] - px(76)))
                mousewheel True
                scrollbars "vertical"
                vscrollbar_xsize px(9)
                yinitial 1.0
                text krkr_legacy_literal(log.replace("\r\n", "\n")) style "krkr_ui_text" substitute False size px(12)
            hbox:
                xfill True
                input:
                    id ("krkr_console_input", windows.console_revision)
                    value editor
                    style "krkr_ui_text"
                    size px(15)
                    xfill True
                    copypaste True
                    exclude ""
                textbutton krkr_ui_translate(_("Run")) substitute False style "krkr_ui_primary_button" text_size px(13) padding (px(8), px(4)) action Function(windows.submit_console)


screen krkr_legacy_debug_controller(windows):
    $ px = krkr_ui_px
    frame:
        background Solid("#151f2af2")
        padding (px(10), px(7))
        xalign 1.0
        yalign 0.0
        has fixed
        xfit True
        yfit True
        add KrkrLegacyPointerBlock()
        vbox:
            spacing px(6)
            text krkr_ui_translate(_("Debug Controller")) substitute False style "krkr_ui_heading" size px(16)
            textbutton krkr_ui_translate(_("Console")) substitute False style "krkr_ui_button" xfill True padding (px(8), px(4)) action Function(windows.toggle_debug, "console", _update_screens=False)
            textbutton krkr_ui_translate(_("Close")) substitute False style "krkr_ui_button" xfill True padding (px(8), px(4)) action Function(windows.set_debug_visible, "controller", False, _update_screens=False)


screen krkr_touch_menu_button():
    default control = KrkrTouchMenu()
    add control id "krkr_touch_menu"


screen krkr_window_menu(path=(), titles=(), from_menu=True):
    modal True
    zorder 40
    $ px = krkr_ui_px
    $ items = krkr_script_menu(path)
    $ close = Hide("krkr_window_menu")
    if path:
        $ back = Show("krkr_window_menu", path=path[:-1], titles=titles[:-1], from_menu=from_menu)
    else:
        $ back = krkr_ui_back("krkr_window_menu", from_menu)
    $ title = titles[-1].replace("{", "{{") if titles else krkr_ui_translate(_("Window Menu"))
    $ close_label = krkr_ui_translate(_("Return")) if path or from_menu else krkr_ui_translate(_("Close"))

    use krkr_ui_panel(title, back, width=420, docked=True, close_label=close_label):
        if items:
            viewport:
                style_prefix "krkr_ui"
                xfill True
                ysize min(px(320), len(items) * px(39))
                scrollbars "vertical"
                vscrollbar_xsize px(7)
                mousewheel True
                draggable True
                pagekeys True

                vbox:
                    spacing px(3)
                    for key, caption, enabled, checked, branch in items:
                        if caption == "-":
                            add Solid("#344755") ysize px(1)
                        else:
                            $ name = krkr_menu_caption(caption)
                            $ suffix = " ›" if branch else ""
                            textbutton (("✓ " if checked else "") + krkr_legacy_literal(name) + suffix):
                                substitute False
                                style "krkr_ui_button"
                                xfill True
                                yminimum px(36)
                                padding (px(10), px(5))
                                text_xalign 0.0
                                text_size px(15)
                                sensitive enabled
                                action (Show("krkr_window_menu", path=path + (key,), titles=titles + (name,), from_menu=from_menu) if branch
                                        else [close, Function(krkr_select_menu_item, path + (key,))])
        else:
            text krkr_ui_translate(_("No available items")) substitute False style "krkr_ui_muted" size px(16)


screen krkr_ui_panel(title, close_action, width=540, docked=False, close_label=None, pixel_width=None, right_click_close=None):
    $ px = krkr_ui_px
    key "K_ESCAPE" action close_action
    key "mouseup_3" action (close_action if right_click_close is None else right_click_close)
    add Solid("#090e16a6")

    frame:
        background Solid("#344755")
        padding (px(1), px(1))
        xsize (px(width) if pixel_width is None else pixel_width)
        xalign (1.0 if docked else 0.5)
        xoffset (-px(24) if docked else 0)
        yalign 0.5

        frame:
            background Solid("#151f2a")
            padding (px(16), px(14))
            xfill True

            vbox:
                spacing px(12)

                fixed:
                    xfill True
                    ysize px(36)
                    text title:
                        id "krkr_panel_title"
                        style "krkr_ui_heading"
                        size px(20)
                        yalign 0.5
                        xmaximum (int(pixel_width or px(width)) - px(128 if close_label else 34))
                        substitute False
                    if close_label:
                        textbutton close_label:
                            substitute False
                            style "krkr_ui_button"
                            xalign 1.0
                            yalign 0.5
                            xminimum px(56)
                            xmaximum px(90)
                            yminimum px(32)
                            padding (px(6), px(2))
                            text_size px(14)
                            action close_action

                add Solid("#344755") ysize px(1)
                transclude


screen krkr_version_info(information):
    modal True
    zorder 45
    $ px = krkr_ui_px
    use krkr_ui_panel(krkr_ui_translate(_("Version Information")), Hide("krkr_version_info"), width=460, close_label=krkr_ui_translate(_("Close"))):
        text information.replace("{", "{{"):
            style "krkr_ui_text"
            size px(16)
            substitute False
        text ("Ren'Py " + renpy.version_only):
            style "krkr_ui_muted"
            size px(14)


screen krkr_modal_window(root):
    modal True
    zorder 50
    $ px = krkr_ui_px
    $ width = max(1, int(root.kag.get("width") or 320))
    $ height = max(1, int(root.kag.get("height") or 240))
    $ border = px(1)
    $ bar_height = px(16)
    $ frame_width = width + 2 * border
    $ frame_height = height + bar_height + 2 * border
    $ zoom = min(1.0, config.screen_width / frame_width, config.screen_height / frame_height)
    $ close_width = min(width, px(19))
    $ title_width = width - close_width - px(8)
    $ title = str(root.kag.get("title") or "").replace("{", "{{")

    fixed:
        xysize (frame_width, frame_height)
        at Transform(zoom=zoom, align=(0.5, 0.5))

        add Solid("#344755") xysize (frame_width, border)
        add Solid("#344755") xysize (border, frame_height)
        add Solid("#344755") xalign 1.0 xysize (border, frame_height)
        add Solid("#344755") yalign 1.0 xysize (frame_width, border)

        fixed:
            pos (border, border)
            xysize (width, bar_height)
            add Solid("#1c2936")
            if title and title_width > 0:
                text title:
                    style "krkr_ui_text"
                    xpos px(4)
                    yalign 0.5
                    size px(11)
                    layout "nobreak"
                    substitute False
                    at Transform(crop=(0, 0, title_width, bar_height))
            textbutton "×":
                style "krkr_ui_button"
                background None
                xalign 1.0
                xysize (close_width, bar_height)
                text_size px(13)
                alt krkr_ui_translate(_("Close"))
                action Function(root.backend.request_window_close, root.kag)

        fixed:
            pos (border, border + bar_height)
            xysize (width, height)
            add root

    timer 0.03 repeat True action Function(krkr_modal_window_tick, root, _update_screens=False)


screen krkr_menu():
    modal True
    zorder 40
    $ px = krkr_ui_px
    $ close = Hide("krkr_menu")

    use krkr_ui_panel(krkr_ui_translate(_("Game Menu")), close, width=276, docked=True, right_click_close=Function(krkr_close_right_click_menu, _update_screens=False)):
        vbox:
            spacing px(7)

            textbutton krkr_ui_translate(_("Resume")):
                substitute False
                style "krkr_ui_primary_button"
                xfill True
                ysize px(44)
                text_size px(18)
                action close

            null height px(3)

            for label, target, enabled in (
                (krkr_ui_translate(_("Save Progress")), "save", krkr_can_save()),
                (krkr_ui_translate(_("Load Progress")), "load", krkr_can_load()),
                (krkr_ui_translate(_("Settings")), "krkr_settings", True),
                (krkr_ui_translate(_("History")), "krkr_history", krkr_can_show_history()),
            ):
                textbutton label:
                    substitute False
                    style "krkr_ui_button"
                    xfill True
                    ysize px(42)
                    xpadding px(14)
                    text_xalign (1.0 if krkr_ui_language() in ("arabic", "persian") else 0.0)
                    text_size px(16)
                    sensitive enabled
                    action [close, Show(target, from_menu=True)]

            if krkr_script_menu():
                textbutton krkr_ui_translate(_("Window Menu")):
                    substitute False
                    style "krkr_ui_button"
                    xfill True
                    ysize px(42)
                    xpadding px(14)
                    text_xalign (1.0 if krkr_ui_language() in ("arabic", "persian") else 0.0)
                    text_size px(16)
                    action [close, Show("krkr_window_menu")]


screen krkr_bookmarks(mode="save", from_menu=False):
    $ px = krkr_ui_px
    $ saving = mode == "save"
    $ title = krkr_ui_translate(_("Save Progress")) if saving else krkr_ui_translate(_("Load Progress"))
    $ can_use = krkr_can_save() if saving else krkr_can_load()
    $ back = krkr_ui_back(mode, from_menu)
    $ slots = krkr_slot_info() if can_use else []

    use krkr_ui_panel(title, back, close_label=krkr_ui_translate(_("Return"))):
        if not can_use:
            text (krkr_ui_translate(_("You cannot save right now.")) if saving else krkr_ui_translate(_("You cannot load right now."))):
                substitute False
                style "krkr_ui_text"
                size px(16)
                ysize px(64)
        elif not slots:
            text krkr_ui_translate(_("No save slots")) substitute False style "krkr_ui_muted" size px(16) ysize px(64)
        else:
            viewport:
                style_prefix "krkr_ui"
                xfill True
                ysize min(px(320), len(slots) * px(48) + (len(slots) - 1) * px(6))
                scrollbars "vertical"
                vscrollbar_xsize px(7)
                mousewheel True
                draggable True
                pagekeys True

                vbox:
                    spacing px(6)
                    for number, name, date, occupied in slots:
                        $ caption = " ".join(name.split()) if name else ""
                        $ caption = caption or (krkr_ui_translate(_("Untitled")) if occupied else krkr_ui_translate(_("Empty Slot")))
                        $ caption = (caption[:23] + "…" if len(caption) > 24 else caption).replace("{", "{{")

                        button:
                            id ("krkr_%s_%d" % (mode, number))
                            style "krkr_ui_button"
                            xfill True
                            ysize px(48)
                            sensitive (saving or occupied)
                            action Function(krkr_request_bookmark, mode, number)

                            fixed:
                                xfill True
                                yfill True
                                text ("%02d" % (number + 1)):
                                    style "krkr_ui_muted"
                                    size px(15)
                                    xpos px(12)
                                    yalign 0.5
                                vbox:
                                    xpos px(52)
                                    yalign 0.5
                                    text caption:
                                        style ("krkr_ui_text" if occupied else "krkr_ui_muted")
                                        substitute False
                                        size px(16)
                                    if date:
                                        text date style "krkr_ui_muted" size px(12)


screen save(from_menu=False):
    modal True
    zorder 40
    use krkr_bookmarks("save", from_menu)


screen load(from_menu=False):
    modal True
    zorder 40
    use krkr_bookmarks("load", from_menu)


screen krkr_bookmark_confirm(message, yes_action, no_action, title):
    modal True
    zorder 200
    $ px = krkr_ui_px

    use krkr_ui_panel(title, no_action, width=400):
        text message substitute False style "krkr_ui_text" size px(16)
        hbox:
            xalign 1.0
            spacing px(8)
            textbutton krkr_ui_translate(_("Cancel")):
                substitute False
                style "krkr_ui_button"
                xysize (px(76), px(36))
                text_size px(16)
                default_focus True
                action no_action
            textbutton krkr_ui_translate(_("Confirm")):
                substitute False
                style "krkr_ui_primary_button"
                xysize (px(76), px(36))
                text_size px(16)
                action yes_action


screen krkr_settings(from_menu=False):
    modal True
    zorder 40
    $ px = krkr_ui_px
    $ values = krkr_settings()
    $ back = krkr_ui_back("krkr_settings", from_menu)

    use krkr_ui_panel(krkr_ui_translate(_("Settings")), back, close_label=krkr_ui_translate(_("Return"))):
        vbox:
            spacing px(12)

            for key, label, initial, minimum, maximum, steps in (
                ("userChSpeed", krkr_ui_translate(_("Delay per Character")), 70, 1, 255, (-20, -5, 5, 20)),
                ("autoModeLineWait", krkr_ui_translate(_("Auto-Forward Line Delay")), 300, 0, 2000, (-100, 100)),
                ("autoModePageWait", krkr_ui_translate(_("Auto-Forward Page Delay")), 1000, 0, 4000, (-200, 200)),
            ):
                $ current = values.get(key, initial)
                frame:
                    background Solid("#1c2936")
                    padding (px(12), px(9))
                    xfill True

                    vbox:
                        spacing px(6)

                        hbox:
                            spacing px(8)
                            text label substitute False style "krkr_ui_text" size px(16) xminimum px(278) xmaximum px(290) yalign 0.5
                            text (krkr_ui_translate(_("%d ms")) % current):
                                substitute False
                                style "krkr_ui_muted"
                                size px(14)
                                yalign 0.5

                        hbox:
                            spacing px(6)
                            for step in steps:
                                $ value = max(minimum, min(maximum, current + step))
                                textbutton ("%+d" % step):
                                    style "krkr_ui_button"
                                    xysize (px(62), px(32))
                                    text_size px(14)
                                    sensitive (value != current)
                                    action Function(krkr_ui_set_setting, key, value)
                            textbutton krkr_ui_translate(_("Restore Default")):
                                substitute False
                                style "krkr_ui_button"
                                xysize (px(103), px(32))
                                text_size px(13)
                                sensitive (initial != current)
                                action Function(krkr_ui_set_setting, key, initial)


screen krkr_history(from_menu=False):
    modal True
    zorder 40
    $ px = krkr_ui_px
    $ back = krkr_ui_back("krkr_history", from_menu)
    $ lines = krkr_history_entries()

    use krkr_ui_panel(krkr_ui_translate(_("History")), back, close_label=krkr_ui_translate(_("Return"))):
        if lines:
            viewport:
                style_prefix "krkr_ui"
                xfill True
                ysize px(272)
                scrollbars "vertical"
                vscrollbar_xsize px(7)
                mousewheel True
                draggable True
                pagekeys True
                yinitial 1.0

                vbox:
                    spacing px(8)
                    for line in lines:
                        frame:
                            xfill True
                            padding (px(12), px(9))
                            background Solid("#1c2936")
                            text line.replace("{", "{{"):
                                style "krkr_ui_text"
                                substitute False
                                size px(16)

            textbutton krkr_ui_translate(_("Clear History")):
                substitute False
                style "krkr_ui_button"
                xalign 1.0
                xysize (px(88), px(32))
                text_size px(14)
                action Function(krkr_history_clear)
        else:
            text krkr_ui_translate(_("No history yet")) substitute False style "krkr_ui_muted" size px(16) ysize px(64)
