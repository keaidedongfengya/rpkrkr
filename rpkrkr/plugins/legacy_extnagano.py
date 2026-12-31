"""Transition names exported by the third-party extNagano.dll."""

from . import PythonPlugin
from .tjs import TjsRuntimeError, to_int, to_str


_TRANSITIONS = (
    "3duniversal", "blurfade", "book", "flutter", "honeyturn", "imagewipe",
    "morphing", "multiripple", "rgbfade", "scanline", "spin", "zoomfade",
)
_PUSH_MODES = ("pushright", "pushleft", "pushup", "pushdown")
_RULE_MODES = ("3duniversal", "imagewipe", "morphing", "multiripple", "scanline")


class _Transition:
    def __init__(self, mode, duration, rule, reverse, direction, image_displayable):
        self.mode = mode
        self.duration = duration
        self.rule = rule
        self.reverse = reverse
        self.direction = direction
        self.image_displayable = image_displayable

    def displayable(self, old, new, origin):
        import renpy.display.transition as transition

        if self.mode in _RULE_MODES and self.rule:
            image = self.image_displayable(self.rule)
            # Preserve explicit Ren'Py images when a game storage is not found.
            if image is None:
                image = self.rule
            return transition.ImageDissolve(image, self.duration, reverse=self.reverse,
                                            old_widget=old, new_widget=new)
        if self.mode in ("book", "flutter", "honeyturn", "spin"):
            if self.mode == "book":
                return transition.CropMove(self.duration, "slideleft", old_widget=old, new_widget=new)
            if self.mode == "honeyturn":
                return transition.CropMove(self.duration, "slideright", old_widget=old, new_widget=new)
            return transition.PushMove(self.duration, self.direction, old_widget=old, new_widget=new)
        return transition.Dissolve(self.duration, old_widget=old, new_widget=new)


def _prepare(mode, destination, source, options, image_displayable):
    time = options("time")
    if time is None:
        raise TjsRuntimeError(mode + " transition requires time")
    duration_ms = to_int(time)
    if duration_ms <= 0:
        raise TjsRuntimeError(mode + " transition requires positive time")

    destination_size = tuple(to_int(destination.get(name)) for name in ("width", "height"))
    source_size = tuple(to_int(source.get(name)) for name in ("width", "height"))
    if destination_size != source_size or min(destination_size) <= 0:
        raise TjsRuntimeError(mode + " transition requires matching non-empty layer sizes")

    rule = options("rule")
    reverse = options("reverse")
    direction = options("dir")
    if direction is None:
        direction = 0
    direction = to_int(direction) if not isinstance(direction, str) else direction
    if isinstance(direction, int):
        direction = _PUSH_MODES[direction % len(_PUSH_MODES)]
    else:
        direction = to_str(direction).casefold()
        if direction not in _PUSH_MODES:
            raise TjsRuntimeError("Invalid " + mode + " direction")

    if rule is not None:
        rule = to_str(rule)
    return _Transition(mode, duration_ms / 1000.0, rule, bool(reverse), direction, image_displayable)


def install(context):
    for name in _TRANSITIONS:
        context.transition(name, lambda dst, src, options, mode=name:
                           _prepare(mode, dst, src, options, context.image_displayable))


PLUGINS = (PythonPlugin("extnagano.dll", install),)
