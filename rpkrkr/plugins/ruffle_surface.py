"""Draw and route input to the Flash overlays produced by the Linux player."""

from io import BytesIO


def create_flash_canvas():
    from renpy import display, exports as renpy, pygame

    pointer_events = {pygame.MOUSEMOTION, pygame.MOUSEBUTTONDOWN, pygame.MOUSEBUTTONUP, pygame.MOUSEWHEEL}
    buttons = {1: ("left", 1), 2: ("middle", 4), 3: ("right", 2)}
    keys = {
        pygame.K_BACKSPACE: ("Backspace", 8), pygame.K_TAB: ("Tab", 9), pygame.K_RETURN: ("Enter", 13),
        pygame.K_ESCAPE: ("Escape", 27), pygame.K_PAGEUP: ("PageUp", 33),
        pygame.K_PAGEDOWN: ("PageDown", 34), pygame.K_END: ("End", 35), pygame.K_HOME: ("Home", 36),
        pygame.K_LEFT: ("ArrowLeft", 37), pygame.K_UP: ("ArrowUp", 38),
        pygame.K_RIGHT: ("ArrowRight", 39), pygame.K_DOWN: ("ArrowDown", 40),
        pygame.K_INSERT: ("Insert", 45), pygame.K_DELETE: ("Delete", 46), pygame.K_SPACE: (" ", 32),
        pygame.K_LSHIFT: ("Shift", 16), pygame.K_RSHIFT: ("Shift", 16),
        pygame.K_LCTRL: ("Control", 17), pygame.K_RCTRL: ("Control", 17),
        pygame.K_LALT: ("Alt", 18), pygame.K_RALT: ("Alt", 18),
    }
    modifiers = ((pygame.KMOD_ALT, 1), (pygame.KMOD_CTRL, 2), (pygame.KMOD_GUI, 4), (pygame.KMOD_SHIFT, 8))

    class FlashCanvas(renpy.Displayable):
        def __init__(self):
            super().__init__()
            self.players = []
            self.focus = None
            self.capture = None
            self.hover = None
            self.buttons = 0

        def add(self, player):
            self.players.append(player)
            renpy.restart_interaction()

        def remove(self, player):
            if player in self.players:
                self.players.remove(player)
                self.redraw()
            if self.focus is player:
                self.focus = None
            if self.capture is player:
                self.capture = None
                self.buttons = 0
            if self.hover is player:
                self.hover = None

        def redraw(self):
            renpy.redraw(self, 0)

        @staticmethod
        def decode(data):
            return display.pgrender.load_image(BytesIO(data), "flash-frame.png")

        def render(self, width, height, st, at):
            rendered = renpy.Render(width, height)
            for player in self.players:
                if player.surface is not None and player.geometry is not None:
                    x, y, w, h, _, _, visible = player.geometry
                    if visible and w > 0 and h > 0:
                        surface = player.surface
                        if surface.get_size() != (w, h):
                            surface = display.pgrender.transform_scale(surface, (w, h))
                        rendered.blit(surface, (x, y))
            return rendered

        @staticmethod
        def visible(player):
            return (player is not None and player.geometry is not None and player.geometry[-1]
                    and min(player.geometry[2:4]) > 0)

        def target(self, x, y):
            for player in reversed(self.players):
                if self.visible(player):
                    left, top, w, h, *_ = player.geometry
                    if left <= x < left + w and top <= y < top + h:
                        return player
            return None

        def event(self, event, x, y, st):
            if not self.players:
                return None
            flags = getattr(event, "mod", None)
            if flags is None:
                flags = pygame.key.get_mods()
            mods = sum(mask for flag, mask in modifiers if flags & flag)
            if event.type in pointer_events:
                if self.pointer(event, x, y, mods):
                    raise renpy.IgnoreEvent()
            elif self.visible(self.focus):
                if event.type in (pygame.KEYDOWN, pygame.KEYUP) and self.key(event, mods):
                    raise renpy.IgnoreEvent()
                if event.type == pygame.TEXTINPUT and event.text:
                    self.focus.input("insertText", text=event.text)
                    raise renpy.IgnoreEvent()
            return None

        def pointer(self, event, x, y, mods):
            aimed = self.target(x, y)
            if not self.visible(self.capture):
                self.capture = None
                self.buttons = 0
            player = self.capture or aimed
            if event.type == pygame.MOUSEBUTTONDOWN:
                self.focus = player
            if event.type == pygame.MOUSEMOTION and self.hover is not player:
                if self.visible(self.hover):
                    left, top, *_ = self.hover.geometry
                    self.hover.input("dispatchMouseEvent", type="mouseMoved", x=x - left, y=y - top,
                                     modifiers=mods, buttons=0)
                self.hover = player
            if player is None:
                return False
            left, top, *_ = player.geometry
            args = {"x": x - left, "y": y - top, "modifiers": mods, "buttons": self.buttons}
            if event.type == pygame.MOUSEMOTION:
                player.input("dispatchMouseEvent", type="mouseMoved", **args)
            elif event.type == pygame.MOUSEWHEEL:
                player.input("dispatchMouseEvent", type="mouseWheel", deltaX=-event.x * 40, deltaY=-event.y * 40,
                             **args)
            else:
                button = buttons.get(event.button)
                if button is None:
                    return False
                name, mask = button
                pressed = event.type == pygame.MOUSEBUTTONDOWN
                if pressed:
                    self.capture = player
                    self.buttons |= mask
                else:
                    self.buttons &= ~mask
                    if not self.buttons:
                        self.capture = None
                args["buttons"] = self.buttons
                player.input("dispatchMouseEvent", type="mousePressed" if pressed else "mouseReleased",
                             button=name, clickCount=getattr(event, "clicks", 1), **args)
            return True

        def key(self, event, mods):
            special = keys.get(event.key)
            pressed = event.type == pygame.KEYDOWN
            text = ""
            if special is not None:
                key, vk = special
            elif pygame.K_F1 <= event.key <= pygame.K_F12:
                vk = 112 + event.key - pygame.K_F1
                key = "F" + str(vk - 111)
            elif 32 <= event.key <= 126:
                key = getattr(event, "unicode", None) or chr(event.key)
                vk = ord(chr(event.key).upper())
                if pressed and len(key) == 1 and key.isprintable() and not mods & 7:
                    text = key
            else:
                return False
            self.focus.input("dispatchKeyEvent", type=("keyDown" if text else "rawKeyDown") if pressed else "keyUp",
                             key=key, windowsVirtualKeyCode=vk, modifiers=mods, text=text)
            return True

    return FlashCanvas()
