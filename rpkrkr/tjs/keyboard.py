"""Translate SDL keyboard events to KiriKiri virtual-key codes."""

from functools import lru_cache


# KiriKiri Window events receive the generic Windows modifier key codes.
MODIFIER_KEYS = {160: 16, 161: 16, 162: 17, 163: 17, 164: 18, 165: 18}

_KEY_GROUPS = {
    3: 'CANCEL BREAK', 8: 'BACKSPACE KP_BACKSPACE', 9: 'TAB KP_TAB LEFT_TAB',
    12: 'CLEAR CLEARAGAIN KP_CLEAR KP_CLEARENTRY', 13: 'RETURN RETURN2 KP_ENTER',
    19: 'PAUSE', 20: 'CAPSLOCK', 27: 'ESCAPE', 32: 'SPACE KP_SPACE',
    33: 'PAGEUP PRIOR', 34: 'PAGEDOWN', 35: 'END', 36: 'HOME',
    37: 'LEFT', 38: 'UP', 39: 'RIGHT', 40: 'DOWN', 41: 'SELECT',
    43: 'EXECUTE', 44: 'PRINTSCREEN PRINT SYSREQ', 45: 'INSERT', 46: 'DELETE',
    47: 'HELP', 91: 'LGUI LMETA', 92: 'RGUI RMETA', 93: 'APPLICATION MENU',
    95: 'SLEEP', 106: 'KP_MULTIPLY', 107: 'KP_PLUS', 108: 'KP_COMMA SEPARATOR',
    109: 'KP_MINUS', 110: 'KP_PERIOD DECIMALSEPARATOR', 111: 'KP_DIVIDE',
    144: 'NUMLOCKCLEAR NUMLOCK', 145: 'SCROLLLOCK', 146: 'KP_EQUALS KP_EQUALSAS400',
    160: 'LSHIFT', 161: 'RSHIFT', 162: 'LCTRL', 163: 'RCTRL', 164: 'LALT', 165: 'RALT MODE',
    166: 'AC_BACK', 167: 'AC_FORWARD', 168: 'AC_REFRESH', 169: 'AC_STOP',
    170: 'AC_SEARCH', 171: 'AC_BOOKMARKS', 172: 'AC_HOME',
    173: 'MUTE AUDIOMUTE', 174: 'VOLUMEDOWN', 175: 'VOLUMEUP',
    176: 'MEDIA_NEXT_TRACK AUDIONEXT', 177: 'MEDIA_PREVIOUS_TRACK AUDIOPREV',
    178: 'MEDIA_STOP AUDIOSTOP', 179: 'MEDIA_PLAY_PAUSE MEDIA_PLAY MEDIA_PAUSE AUDIOPLAY',
    180: 'MAIL', 181: 'MEDIA_SELECT MEDIASELECT', 182: 'APP1', 183: 'APP2 CALCULATOR',
    186: 'SEMICOLON COLON', 187: 'EQUALS PLUS', 188: 'COMMA LESS', 189: 'MINUS UNDERSCORE',
    190: 'PERIOD GREATER', 191: 'SLASH QUESTION', 192: 'BACKQUOTE TILDE',
    219: 'LEFTBRACKET LEFTBRACE', 220: 'BACKSLASH PIPE', 221: 'RIGHTBRACKET RIGHTBRACE',
    222: 'QUOTE APOSTROPHE QUOTEDBL DOUBLEQUOTE', 226: 'NONUSBACKSLASH',
    247: 'CRSEL', 248: 'EXSEL',
}

# SDL scancodes for international keys that may report an unknown keycode.
_INTERNATIONAL = {100: 226, 135: 226, 136: 21, 137: 220, 138: 28, 139: 29,
                  144: 21, 145: 25, 146: 21, 147: 21}
_KEYPAD_NAVIGATION = (45, 35, 40, 34, 37, 12, 39, 36, 38, 33)
_SHIFTED_DIGITS = dict(zip(')!@#$%^&*(', range(48, 58)))


@lru_cache(maxsize=4)
def _keycodes(pygame):
    entries = {name: code for code, names in _KEY_GROUPS.items() for name in names.split()}
    entries.update({f'F{i}': 111 + i for i in range(1, 25)})
    entries.update({f'KP_{i}': 96 + i for i in range(10)})
    entries.update({f'KP{i}': 96 + i for i in range(10)})
    return {value: code for name, code in entries.items()
            if (value := getattr(pygame, 'K_' + name, None)) not in (None, 0)}


def virtual_key(pygame, key, scancode=0, modifiers=0):
    """Return the VK, or a codespace disjoint from KiriKiri VK/pad codes."""
    if scancode in _INTERNATIONAL:
        return _INTERNATIONAL[scancode]
    code = _keycodes(pygame).get(key)
    if code is not None:
        if not modifiers & pygame.KMOD_NUM:
            if 96 <= code <= 105:
                return _KEYPAD_NAVIGATION[code - 96]
            if code == 110:
                return 46
        return code
    if 97 <= key <= 122:
        return key - 32
    if 48 <= key <= 57 or 65 <= key <= 90:
        return key
    if 0 < key < 128 and chr(key) in _SHIFTED_DIGITS:
        return _SHIFTED_DIGITS[chr(key)]
    # Nonstandard keys still reach the script instead of leaking to Ren'Py.
    # Prefer the physical code so its identity doesn't depend on the layout.
    return 0x10000 + scancode if scancode else (0x40000000 | (key & 0x1fffffff)) if key else 0


def disable_host_keyboard_shortcuts(config, default_actions):
    """Keep mouse, gesture and controller shortcuts and in-game dialog bindings."""
    names = set(default_actions) | {'skip', 'stop_skipping', 'inspector', 'full_inspector'}

    def keep(binding):
        return binding.startswith(('mousedown_', 'mouseup_', 'joy_', 'pad_', 'gesture_'))

    for keymap in (config.keymap, config.default_keymap):
        for name in names:
            if name in keymap:
                bindings = keymap[name]
                if bindings is None:
                    continue
                if isinstance(bindings, str):
                    bindings = (bindings,)
                keymap[name] = [binding for binding in bindings if isinstance(binding, str) and keep(binding)]
