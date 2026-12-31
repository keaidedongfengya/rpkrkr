"""WaveSoundBuffer extensions provided by getSample.dll."""

from array import array
from sys import byteorder
from weakref import WeakKeyDictionary

from . import PythonPlugin
from .tjs import TjsRuntimeError, krkr_int32, to_int
from .legacy_parsers import require


def install(context):
    tjs = context.tjs
    defaults = [100, 0]
    settings = WeakKeyDictionary()

    def samples(sound, count, ahead=None):
        if count <= 0:
            return ()
        buffer = bytearray(count * 2)
        method = tjs.get_member(sound, "getVisBuffer")
        with context.scoped_pcm_buffer(buffer) as handle:
            arguments = [handle, count, 1]
            if ahead is not None:
                arguments.append(ahead)
            actual = to_int(tjs.call_function(method, sound, arguments))
        if not 0 <= actual <= count:
            actual = count
        result = array("h")
        result.frombytes(memoryview(buffer)[:actual * 2])
        if byteorder != "little":
            result.byteswap()
        return result

    def get_sample(sound, args):
        count = krkr_int32(args[0]) if args else 100
        if count <= 0:
            return None
        total = used = 0
        for sample in samples(sound, count):
            if sample >= 0:
                total += sample
                used += 1
        return total // used if used else 0

    def parameters(sound):
        if sound not in settings:
            tjs.set_member(sound, "useVisBuffer", 1)
            settings[sound] = defaults.copy()
        return settings[sound]

    def peak(sound, args):
        count, ahead = parameters(sound)
        level = max(map(abs, samples(sound, count, ahead)), default=0) / 32768.0
        return level * level

    def set_parameter(values, index, args):
        value = krkr_int32(args[0])
        if index == 0 and value < 0:
            raise TjsRuntimeError("Sample count cannot be negative")
        values[index] = value

    def set_default(index, name, args):
        require(args, 1, "WaveSoundBuffer." + name)
        set_parameter(defaults, index, args)

    context.method("WaveSoundBuffer.getSample", get_sample, without_result=lambda sound, args: None)
    context.property("WaveSoundBuffer.sampleValue", peak)
    for index, (field, method) in enumerate((("sampleCount", "setDefaultCounts"), ("sampleAhead", "setDefaultAheads"))):
        context.property("WaveSoundBuffer." + field,
                         lambda sound, args, i=index: parameters(sound)[i],
                         lambda sound, args, i=index: set_parameter(parameters(sound), i, args))
        context.method("WaveSoundBuffer." + method,
                       lambda sound, args, i=index, name=method: set_default(i, name, args), static=True)


PLUGINS = (PythonPlugin("getsample.dll", install),)
