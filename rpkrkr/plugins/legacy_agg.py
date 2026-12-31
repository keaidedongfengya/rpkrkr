"""AGGPrimitive layer transforms and SVG rendering."""

import math
import xml.etree.ElementTree as ET
from weakref import WeakSet, ref

from . import PythonPlugin
from .tjs import NativeClass, NativeFunction, TjsRuntimeError, to_num, to_str
from .agg_svg_geometry import _PATH, _number, svg_center
from .agg_svg_raster import rasterize_svg
from .legacy_layer import _layer_pixels
from .legacy_parsers import require


_SVG_NS = "http://www.w3.org/2000/svg"
_SVG_SHAPES = {"g": (), "path": ("d",), "rect": ("x", "y", "width", "height"),
               "line": ("x1", "y1", "x2", "y2"), "polyline": ("points",), "polygon": ("points",)}
_SVG_PAINT = {"fill", "fill-rule", "fill-opacity", "stroke", "stroke-opacity", "stroke-width",
              "stroke-linecap", "stroke-linejoin", "stroke-miterlimit", "transform"}


def _agg_svg_tree(root):
    """Build the shapes and groups understood by the original AGG SVG parser."""
    result = ET.Element("g")

    def convert(node, parent):
        tag = node.tag.removeprefix("{" + _SVG_NS + "}")
        shape = _SVG_SHAPES.get(tag)
        if shape is not None:
            attrs = {key: val for key, val in node.attrib.items() if key in _SVG_PAINT or key in shape}
            for declaration in node.get("style", "").split(";"):
                key, separator, value = declaration.partition(":")
                if separator and key.strip() in _SVG_PAINT:
                    attrs[key.strip()] = value.strip()
            for key in ("fill", "stroke"):
                if key in attrs:
                    value = attrs[key].strip()
                    attrs[key] = "none" if value == "none" else "#%02x%02x%02x" % _svg_rgb(value)
            if tag == "rect":
                for key in ("width", "height"):
                    dimension = _number(attrs.get(key, "0"))
                    if dimension < 0:
                        raise TjsRuntimeError("parse_rect: Invalid %s: %f" % (key, dimension))
            if tag == "path" and any(token in ("a", "A") for token in _PATH.findall(attrs.get("d", ""))):
                raise TjsRuntimeError("parse_path: Command A: NOT IMPLEMENTED YET")
            parent = ET.SubElement(parent, tag, attrs)
        for child in node:
            convert(child, parent)

    convert(root, result)
    return result


def _transform(node, cx, cy):
    return ("translate(%s,%s) rotate(%s) scale(%s) translate(%s,%s)"
            % (cx + node["x"], cy + node["y"], node["rotate"], node["scale"], -cx, -cy))


def _svg_rgb(value):
    value = value.strip()
    if value.startswith("#"):
        try:
            color = int(value[1:], 16)
        except ValueError:
            color = 0
        return color >> 16 & 255, color >> 8 & 255, color & 255
    if not value.isalpha() or not value.islower():
        raise TjsRuntimeError("parse_color: Invalid color name '%s'" % value)
    # The SDL color table uses X11 values for some names shared with SVG.
    aliases = {"green": (0, 128, 0), "gray": (128, 128, 128), "grey": (128, 128, 128),
               "maroon": (128, 0, 0), "purple": (128, 0, 128)}
    if value in aliases:
        return aliases[value]
    try:
        from pygame_sdl2 import Color

        return tuple(Color(value))[:3]
    except (ValueError, ImportError) as error:
        raise TjsRuntimeError("parse_color: Invalid color name '%s'" % value) from error


def install(context):
    tjs = context.tjs
    layers = WeakSet()
    cls = NativeClass("AGGPrimitive")

    def redraw(layer):
        if layer is not None and not layer.invalid:
            state_for(layer)["dirty"] = True
            tjs.set_member(layer, "callOnPaint", True)
            tjs.invoke(tjs.get_member(layer, "update"), layer, [])

    def paint(layer, args):
        state = layer.get("_agg_state")
        original = state["original"]
        result = None
        if hasattr(original, "call"):
            result = tjs.invoke(original, layer, args)
        if layer.invalid or not state["dirty"]:
            return result
        state["dirty"] = False
        pixels = _layer_pixels(context, layer)
        width, height = pixels.width, pixels.height
        group = ET.Element("g", transform=_transform(state, width / 2, height / 2))
        primitives = []
        for reference in state["primitives"]:
            node = reference()
            if node is None or node.invalid:
                continue
            primitives.append(reference)
            source = node.get("_agg_svg")
            if source is not None:
                transform = _transform(node.props, *node.get("_agg_center"))
                primitive = ET.SubElement(group, "g", transform=transform)
                primitive.append(source)
        state["primitives"] = primitives
        pixels.replace_data(rasterize_svg(group, width, height, _svg_rgb))
        context.layer_publish_pixels(layer, pixels)
        return result

    paint_callback = NativeFunction("AGG onPaint", context.callback(paint))

    def state_for(layer):
        state = layer.get("_agg_state")
        if state is None:
            original = tjs.get_member(layer, "onPaint")
            state = dict(x=0.0, y=0.0, rotate=0.0, scale=1.0, primitives=[], dirty=False,
                         original=original, own_callback="onPaint" in layer.props,
                         original_own=layer.props.get("onPaint"))
            layers.add(layer)
            layer.set("_agg_state", state)
            layer.set("onPaint", paint_callback)
        return state

    def number(value):
        result = to_num(value)
        if not math.isfinite(result):
            raise TjsRuntimeError("Invalid AGG transform value")
        return result

    def construct(node, args):
        require(args, 2, "AGGPrimitive")
        layer, kind = args[0], to_str(args[1])
        _layer_pixels(context, layer)
        if kind not in ("SVG", "Basic"):
            raise TjsRuntimeError("failed to create " + kind)
        if kind == "SVG" and len(args) > 2:
            name = to_str(args[2])
            try:
                data = context.storage.storage_read(context.storage.find_storage(name) or name)
                svg = ET.fromstring(data)
            except (OSError, KeyError, ET.ParseError, ValueError) as error:
                raise TjsRuntimeError("cannot open : " + name) from error
            svg = _agg_svg_tree(svg)
            node.set("_agg_svg", svg)
            node.set("_agg_center", svg_center(svg))
        if kind == "Basic":
            node.set("load", NativeFunction("load", lambda this, args: require(args, 1, "AGGPrimitive.load")))
        node.props.update(x=0.0, y=0.0, rotate=1.0, scale=1.0)
        node.set("_agg_layer", ref(layer))
        primitive = ref(node, lambda reference, layer_ref=ref(layer): remove(layer_ref(), reference))
        state_for(layer)["primitives"].append(primitive)
        tjs.on_invalidate(node, lambda target: remove(target.get("_agg_layer")(), primitive))
        redraw(layer)

    def remove(layer, primitive):
        if layer is not None and not layer.invalid:
            state = layer.get("_agg_state")
            if state is not None and primitive in state["primitives"]:
                state["primitives"].remove(primitive)
                if primitive() is not None:
                    redraw(layer)
                else:
                    context.schedule(0, lambda: redraw(layer) if layer.get("_agg_state") is state else None)

    def set_pos(this, args, is_layer):
        require(args, 2, "AGG setPos")
        x, y = map(number, args[:2])
        state = state_for(this) if is_layer else this.props
        state.update(x=x, y=y)
        redraw(this if is_layer else this.get("_agg_layer")())

    def set_value(this, args, key, is_layer):
        state = state_for(this) if is_layer else this.props
        state[key] = number(args[0])
        redraw(this if is_layer else this.get("_agg_layer")())

    cls.methods["AGGPrimitive"] = NativeFunction("AGGPrimitive", construct)
    cls.methods["setPos"] = NativeFunction("setPos", lambda this, args: set_pos(this, args, False))
    context.method("Layer.aggSetPos", lambda this, args: set_pos(this, args, True))
    for key in ("x", "y", "rotate", "scale"):
        cls.properties[key] = (NativeFunction("(getter)", lambda this, args, k=key: this.get(k)),
                               NativeFunction("(setter)", lambda this, args, k=key: set_value(this, args, k, False)))
        context.property("Layer.agg" + key.capitalize(),
                         lambda this, args, k=key: state_for(this)[k],
                         lambda this, args, k=key: set_value(this, args, k, True))
    context.export("AGGPrimitive", cls)

    def uninstall():
        if any(not node.invalid for layer in layers for reference in layer.get("_agg_state")["primitives"]
               if (node := reference()) is not None):
            return False
        for layer in tuple(layers):
            state = layer.get("_agg_state")
            if not layer.invalid and layer.props.get("onPaint") is paint_callback:
                if state["own_callback"]:
                    layer.set("onPaint", state["original_own"])
                else:
                    layer.delete("onPaint")
            layer.delete("_agg_state")
        layers.clear()
        return True

    return uninstall


PLUGINS = (PythonPlugin("agg.dll", install),)
