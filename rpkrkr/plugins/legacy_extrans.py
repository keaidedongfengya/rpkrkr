"""KiriKiri 2 extrans effects on the two Ren'Py transition snapshots."""

from dataclasses import dataclass
from math import ceil, isfinite, pi, sin, tan
from struct import pack, unpack

from . import PythonPlugin
from .tjs import TjsRuntimeError, to_int, to_num
from .extrans_geometry import _RIPPLE_XY, _float32, _ripple_waveform, _rotation_vertices
from .legacy_extrans_software import _OPACITY_ROUND_DOWN


_MODES = ("wave", "mosaic", "turn", "rotatezoom", "rotatevanish", "rotateswap", "ripple")
_SHADER = "rpkrkr.extrans"
_VARIABLES = """
    uniform sampler2D tex0;
    uniform sampler2D tex1;
    uniform vec2 u_ex_canvas;
    uniform vec2 u_ex_origin;
    uniform vec2 u_ex_size;
    uniform float u_ex_mode;
    uniform float u_ex_blend;
    uniform float u_ex_layer_type;
    uniform float u_ex_raw;
    uniform vec4 u_ex_effect;
    uniform vec4 u_ex_color;
    uniform vec4 u_ex_first;
    uniform vec4 u_ex_second;
    uniform vec4 u_ex_centers;
    in vec2 a_tex_coord;
    out vec2 v_tex_coord;
"""
def _ripple_shader_constants():
    def threshold(index):
        angle = tan(index * pi / 64)
        bits = unpack("=I", pack("=f", angle))[0]
        if _float32(angle) < angle:
            bits += 1
        return repr(unpack("=f", pack("=I", bits))[0])

    waves = ", ".join(str(n) for width in (16, 32, 64, 128) for n in _ripple_waveform(width))
    offsets = ", ".join("ivec2(%d, %d)" % point for point in _RIPPLE_XY)
    tangents = ", ".join(map(threshold, range(32)))
    round_down = " || ".join("index == %d" % key for key in sorted(_OPACITY_ROUND_DOWN))
    return (f"const int krkr_waves[240] = int[240]({waves});\n"
            f"const ivec2 krkr_offsets[32] = ivec2[32]({offsets});\n"
            f"const float krkr_tangents[32] = float[32]({tangents});\n"
            f"bool krkr_round_down(int index) {{ return {round_down}; }}\n")


_FUNCTIONS = _ripple_shader_constants() + """
    vec4 krkr_sample(sampler2D source, vec2 p) {
        ivec2 size = textureSize(source, 0);
        vec2 uv = (u_ex_origin + floor(p) + 0.5) / u_ex_canvas;
        vec4 color = texelFetch(source, clamp(ivec2(uv * vec2(size)), ivec2(0), size - 1), 0);
        if (u_ex_raw == 0.0 && u_ex_layer_type != 12.0 && color.a > 0.0) color.rgb /= color.a;
        return floor(clamp(color, 0.0, 1.0) * 255.0 + 0.5);
    }
    bool krkr_inside(vec2 p) {
        return all(greaterThanEqual(p, vec2(0.0))) && all(lessThan(p, u_ex_size));
    }
    vec4 krkr_blend_bytes(vec4 a, vec4 b, float ratio) {
        return a + floor((b - a) * ratio);
    }
    vec4 krkr_blend_straight(vec2 p) {
        return krkr_blend_bytes(krkr_sample(tex0, p), krkr_sample(tex1, p), u_ex_blend);
    }
    vec4 krkr_blend_wave(vec2 p) {
        if (u_ex_layer_type != 2.0) return krkr_blend_straight(p);
        vec4 a = krkr_sample(tex0, p);
        vec4 b = krkr_sample(tex1, p);
        int ratio = int(u_ex_blend * 256.0);
        if (ratio > 127) ++ratio;
        int da = int(a.a) * (256 - ratio) >> 8;
        int sa = int(b.a) * ratio >> 8;
        int weight = da == 0 ? 255 : (65025 * sa) / (255 * (sa + da) - sa * da);
        if (krkr_round_down(sa * 256 + da)) --weight;
        return a + floor((b - a) * vec4(vec3(weight), float(ratio)) / 256.0);
    }
    int krkr_edge(int row, int x, int y, int first) {
        return row <= y ? (y == 0 ? first : x * row / y)
            : x + (63 - x) * (row - y) / (63 - y);
    }
    vec4 krkr_turn(vec2 p) {
        ivec2 tile = ivec2(p) / 64;
        int n = clamp(int(u_ex_effect.x) - 2 * (tile.x - tile.y), 0, 63);
        if (n == 0) return krkr_sample(tex0, p);
        if (n == 63) return krkr_sample(tex1, p);
        int q = n < 32 ? n : 63 - n;
        q = q * q / 31;
        int d = int(sin(float(q) * 3.14159265358979 / 64.0) * 4.0);
        ivec2 a = n < 32 ? ivec2(q - d, 63 - q - d) : ivec2(q + d, 63 - q + d);
        ivec2 b = 63 - a;
        ivec2 local = ivec2(p) % 64;
        int y = local.y;
        int l = krkr_edge(y, a.x, a.y, 0);
        int r = max(l, krkr_edge(y, b.x, b.y, 63));
        if (local.x < l || local.x > r) return u_ex_color;
        ivec2 start = y <= a.y ? ivec2(0, 63 * y / max(1, a.y))
            : ivec2(63 * (y - a.y) / (63 - a.y), 63);
        ivec2 end = y <= b.y ? ivec2(b.y == 0 ? 63 : 63 * y / b.y, 0)
            : ivec2(63, 63 * (y - b.y) / (63 - b.y));
        ivec2 step = (end - start) * 65536 / max(1, r - l);
        ivec2 sample_pos = tile * 64 + start + ((local.x - l) * step >> 16);
        int width = int(u_ex_size.x);
        int index = sample_pos.y * width + sample_pos.x;
        if (index < 0) return u_ex_color;
        vec2 source = vec2(index % width, index / width);
        if (!krkr_inside(source)) return u_ex_color;
        if (n >= 32) return krkr_sample(tex1, source);
        vec4 color = krkr_sample(tex0, source);
        float g = float(abs(n - 8));
        float gloss = g == 0.0 ? 192.0 : (g == 1.0 ? 128.0 : clamp(144.0 - 32.0 * g, 0.0, 80.0));
        if (gloss == 0.0) return color;
        return krkr_blend_bytes(color,
            vec4(255.0, 255.0, 255.0, u_ex_layer_type == 1.0 ? 255.0 : 0.0), gloss / 256.0);
    }
    ivec3 krkr_rotate_edge(ivec2 points[4], int top, int bottom, int start_y, int y, int direction) {
        int a = top;
        int b = (a + direction) & 3;
        for (int i = 0; i < 3; ++i) {
            if (b == bottom || (points[b].y >= y && points[b].y != start_y)) break;
            a = b;
            b = (b + direction) & 3;
        }
        ivec2 size = ivec2(u_ex_size) * 65536;
        ivec2 corners[4] = ivec2[4](ivec2(0), ivec2(size.x - 1, 0), size - 1, ivec2(0, size.y - 1));
        int lines = points[b].y - points[a].y + 1;
        int offset = y - points[a].y;
        int dx = (points[b].x - points[a].x) * 65536 / lines;
        ivec2 src = corners[a];
        if (src.x != corners[b].x) src.x += (src.x == 0 ? size.x : -size.x) / lines * offset;
        if (src.y != corners[b].y) src.y += (src.y == 0 ? size.y : -size.y) / lines * offset;
        return ivec3(points[a].x + ((dx * offset) >> 16), src);
    }
    vec2 krkr_rotate(vec2 p, vec4 top_corners, vec2 bottom_left) {
        ivec2 a = ivec2(top_corners.xy);
        ivec2 b = ivec2(top_corners.zw);
        ivec2 d = ivec2(bottom_left);
        ivec2 points[4] = ivec2[4](a, b, b - a + d, d);
        int top = 0;
        int bottom = 0;
        for (int i = 1; i < 4; ++i) {
            if (points[i].y < points[top].y) top = i;
            if (points[i].y > points[bottom].y) bottom = i;
        }
        int y = int(p.y);
        int start_y = max(0, points[top].y);
        if (y < start_y || y > points[bottom].y) return vec2(-1.0);
        ivec3 left = krkr_rotate_edge(points, top, bottom, start_y, y, -1);
        ivec3 right = krkr_rotate_edge(points, top, bottom, start_y, y, 1);
        if (left.x > right.x) {
            ivec3 tmp = left;
            left = right;
            right = tmp;
        }
        int x = int(p.x);
        if (x < left.x || x > right.x) return vec2(-1.0);
        ivec2 step = (right.yz - left.yz + 1) / (right.x - left.x + 1);
        return vec2((left.yz + step * (x - left.x)) >> 16);
    }
    vec4 krkr_extrans(vec2 p) {
        if (u_ex_mode == -1.0) return krkr_sample(tex1, p);
        if (!krkr_inside(p)) return krkr_sample(tex0, p);
        if (u_ex_mode == 0.0) {
            float shift = sin((p.y - floor(u_ex_size.y / 2.0)) * u_ex_effect.y) * u_ex_effect.x;
            p.x -= sign(shift) * floor(abs(shift));
            return krkr_inside(p) ? krkr_blend_wave(p) : u_ex_color;
        }
        if (u_ex_mode == 1.0) {
            int block = int(u_ex_effect.x);
            ivec2 origin = ivec2(u_ex_effect.yz);
            ivec2 source = (ivec2(p) - origin) / block * block + origin + block / 2;
            return krkr_blend_straight(clamp(vec2(source), vec2(0.0), u_ex_size - 1.0));
        }
        if (u_ex_mode == 2.0) return krkr_turn(p);
        if (u_ex_mode == 6.0) {
            vec2 center = u_ex_centers.xy;
            vec2 offset = p + 0.5 - center;
            vec2 delta = abs(offset) * vec2(1.0, u_ex_effect.w);
            float slope = delta.x / delta.y;
            int dir = 0;
            int end = 32;
            for (int i = 0; i < 5; ++i) {
                int middle = (dir + end) / 2;
                if (slope >= krkr_tangents[middle]) dir = middle;
                else end = middle;
            }
            int period = int(u_ex_effect.z);
            int cycle = (int(length(delta)) + int(u_ex_effect.y)) % period;
            int drift = krkr_waves[period - 16 + cycle] * int(u_ex_effect.x * 1024.0) >> 10;
            vec2 movement = vec2(krkr_offsets[dir] * drift >> 22);
            vec2 source = p - sign(offset) * movement;
            source = abs(source);
            source = min(source, 2.0 * u_ex_size - source - 1.0);
            if (u_ex_layer_type != 2.0 && u_ex_layer_type != 12.0) return krkr_blend_straight(source);
            float margin = float((int(u_ex_effect.x) + 2) & ~1);
            if (any(lessThan(p, vec2(margin))) || any(greaterThanEqual(p, u_ex_size - margin))) {
                return vec4(krkr_blend_straight(source).rgb, 0.0);
            }
            vec4 a = krkr_sample(tex0, source);
            vec4 b = krkr_sample(tex1, source);
            return max(vec4(0.0), a + 2.0 * floor((b - a) * (u_ex_blend * 0.5)));
        }
        if (u_ex_mode == 4.0 || (u_ex_mode == 5.0 && u_ex_blend < 0.5)) {
            vec2 source1 = krkr_rotate(p, u_ex_first, u_ex_centers.xy);
            if (krkr_inside(source1)) return krkr_sample(tex0, source1);
            vec2 source2 = u_ex_mode == 4.0 ? p : krkr_rotate(p, u_ex_second, u_ex_centers.zw);
            if (krkr_inside(source2)) return krkr_sample(tex1, source2);
        } else {
            vec2 source2 = krkr_rotate(p, u_ex_second, u_ex_centers.zw);
            if (krkr_inside(source2)) return krkr_sample(tex1, source2);
            vec2 source1 = u_ex_mode == 3.0 ? p : krkr_rotate(p, u_ex_first, u_ex_centers.xy);
            if (krkr_inside(source1)) return krkr_sample(tex0, source1);
        }
        return u_ex_color;
    }
"""
def _color(color, layer_type):
    alpha = (color >> 24) & 255 if layer_type in (2, 12) else 255
    return tuple((color >> shift) & 255 for shift in (16, 8, 0)) + (alpha,)


def _ease(progress, acceleration):
    if acceleration > 0:
        return progress ** acceleration
    if acceleration < 0:
        return 1 - (1 - progress) ** -acceleration
    return progress


@dataclass(frozen=True)
class _Effect:
    mode: str
    millis: int
    size: tuple
    layer_type: int
    settings: dict

    @property
    def duration(self):
        return self.millis / 1000

    def uniforms(self, seconds):
        tick = min(self.millis, max(0, int(seconds * 1000)))
        progress = tick / self.millis
        blend = (tick * 255 // self.millis) / 256
        mode, settings = self.mode, self.settings
        w, h = self.size
        half = self.millis // 2
        ramp = tick if tick < half else self.millis - tick
        color = _color(0, self.layer_type)
        effect = centers = first = second = (0.0, 0.0, 0.0, 0.0)
        if mode == "wave":
            envelope = sin(pi / 2 * ramp / half)
            phase = (envelope, 1 - progress, progress)[settings["wavetype"]]
            effect = (int(settings["maxh"] * envelope), settings["maxomega"] * phase, 0, 0)
            bg1, bg2 = settings["bgcolor1"], settings["bgcolor2"]
            ratio = int(blend * 256)
            mixed = 0
            for shift in (0, 8, 16, 24):
                a, b = bg1 >> shift & 255, bg2 >> shift & 255
                mixed |= (a + ((b - a) * ratio >> 8)) << shift
            color = _color(mixed, self.layer_type)
        elif mode == "mosaic":
            block = max(1, 2 + int((settings["maxsize"] - 2) * ramp / half))
            effect = (block, -(-int((w - block) / 2) % block), -(-int((h - block) / 2) % block), 0)
        elif mode == "turn":
            cols, rows = ceil(w / 64), ceil(h / 64)
            effect = (tick * (64 + 2 * (cols + rows)) // self.millis - rows * 2, 0, 0, 0)
            color = _color(settings["bgcolor"], self.layer_type)
        elif mode == "ripple":
            width = settings["rwidth"]
            step = int(settings["speed"] * tick * width / (2 * pi * 1000))
            phase = width - max(0, step % width if step >= 0 else -(-step % width)) - 1
            drift = min(settings["maxdrift"] * 4 - 1, int(sin(pi * progress) * settings["maxdrift"] * 4))
            effect = (max(0, drift) / 4, phase, width, settings["roundness"])
            centers = (settings["centerx"], settings["centery"], 0, 0)
        elif mode == "rotateswap":
            cx, cy = w // 2, h // 2
            progress = _float32(progress)
            native_pi = 3.14159265368979
            twist = _float32(settings["twist"] * native_pi * 2)
            old_phase, new_phase = _float32(progress ** 2), _float32(1 - (1 - progress) ** 2)
            old_scale = _float32(1 - old_phase)
            old_pos = (int(-cx * old_phase + cx + sin(native_pi * old_phase) * cx * 1.5),
                       int(-cy * old_phase + cy))
            new_pos = (int((cx - (w - 1)) * new_phase + (w - 1) - sin(native_pi * new_phase) * cx * 1.5),
                       int((cy - (h - 1)) * new_phase + (h - 1)))
            p, q, r = _rotation_vertices(self.size, twist * old_phase, old_scale, (cx, cy), old_pos, old_scale)
            u, v, s = _rotation_vertices(self.size, twist * (new_phase - 1), new_phase, (cx, cy), new_pos, new_phase)
            first, second, centers = (*p, *q), (*u, *v), (*r, *s)
            color = _color(settings["bgcolor"], self.layer_type)
            blend = float(tick >= half)
        else:
            center = (w // 2, h // 2)
            progress = _float32(progress)
            zoom = _float32(_ease(progress, settings["accel"]))
            angle = 2 * 3.14159265368979 * settings["twist"] * _float32(_ease(progress, settings["twistaccel"]))
            pivot = tuple(int(anchor + (target - anchor) * zoom)
                          for anchor, target in zip((settings["centerx"], settings["centery"]), center))
            factor = settings["factor"] if mode == "rotatezoom" else 1
            final = 1 if mode == "rotatezoom" else 0
            scale = _float32(factor + (final - factor) * zoom)
            p, q, r = _rotation_vertices(self.size, angle, scale, pivot, center)
            if mode == "rotatezoom":
                first, second, centers = (0, 0, w - 1, 0), (*p, *q), (0, h - 1, *r)
            else:
                first, second, centers = (*p, *q), (0, 0, w - 1, 0), (*r, 0, h - 1)
        return {"size": self.size, "mode": float(_MODES.index(mode)), "blend": blend, "effect": effect,
                "layer_type": float(self.layer_type),
                "color": color, "first": first, "second": second, "centers": centers}

    def bitmap_displayable(self, old, new, raw):
        return self.displayable(old, new, (0, 0), raw=raw)

    def displayable(self, old, new, origin, *, raw=None):
        from renpy import exports as renpy

        effect = self

        class Transition(renpy.Displayable):
            software_frames = None

            def visit(self):
                return [old, new, *raw] if raw is not None else [old, new]

            def render(self, width, height, st, at):
                if raw is not None:
                    width, height = effect.size
                finished = st >= effect.duration
                models = renpy.display.render.models
                if finished and (raw is None or not models):
                    return renpy.render(new, width, height, st, at)
                if not models:
                    return self.render_software(width, height, st, at)
                _register_shader(renpy)
                rv = renpy.Render(width, height)
                rv.mesh = True
                rv.add_shader(_SHADER)
                rv.add_property("nearest", True)
                first, second = raw if raw is not None else (old, new)
                rv.blit(renpy.render(first, width, height, st, at), (0, 0), focus=False, main=False)
                rv.blit(renpy.render(second, width, height, st, at), (0, 0))
                uniforms = effect.uniforms(st)
                if finished:
                    uniforms["mode"] = -1.0
                for name, value in uniforms.items():
                    rv.add_uniform("u_ex_" + name, tuple(map(float, value)) if isinstance(value, tuple) else value)
                rv.add_uniform("u_ex_canvas", (float(width), float(height)))
                rv.add_uniform("u_ex_origin", tuple(map(float, origin)))
                rv.add_uniform("u_ex_raw", float(raw is not None))
                if not finished:
                    renpy.redraw(self, 0)
                return _filter_raster(renpy, rv, width, height)

            def render_software(self, width, height, st, at):
                from ..tjs.layer_pixels import straight_alpha_rgba

                size = width, height
                pixels = self.software_frame(width, height, st, at)
                if effect.layer_type == 12:
                    pixels = straight_alpha_rgba(pixels, *size)
                surface = renpy.display.pgrender.surface(size, True)
                surface.from_data(pixels)
                rv = renpy.Render(width, height)
                rv.blit(surface, (0, 0))
                renpy.redraw(self, 0)
                return rv

            def software_frame(self, width, height, st, at):
                from ..tjs.layer_pixels import LayerPixels
                from .legacy_extrans_software import _rgba_bytes, render_pixels, rgba_words

                if raw is not None and st >= effect.duration:
                    return raw[1].rgba

                size = width, height
                frames = self.software_frames
                if frames is None or frames[0] != size:
                    if raw is not None:
                        frames = (size, *(rgba_words(image.rgba) for image in raw))
                    else:
                        originals = (renpy.render(widget, width, height, st, at).render_to_texture(True)
                                     for widget in (old, new))
                        buffers = [LayerPixels.from_surface(surface) for surface in originals]
                        if effect.layer_type == 12:
                            for buf in buffers:
                                buf.convert_alpha(additive=True)
                        frames = (size, *(rgba_words(buf.data) for buf in buffers))
                    self.software_frames = frames
                if st >= effect.duration:
                    return _rgba_bytes(frames[2][:])
                return render_pixels(effect, effect.uniforms(st), *frames[1:], size, tuple(map(int, origin)))

        return Transition()


def _filter_raster(renpy, frame, width, height):
    # The native draw device scales a completed bitmap. At fractional window
    # sizes, filtering the effect's inputs would change its sampling geometry.
    physical_width, physical_height = renpy.get_physical_size()
    scale = min(physical_width / renpy.config.screen_width,
                physical_height / renpy.config.screen_height)
    if scale.is_integer():
        return frame
    output = renpy.Render(width, height)
    output.mesh = True
    output.add_shader("renpy.texture")
    output.add_property("drawable_resolution", False)
    output.add_property("nearest", False)
    output.blit(frame, (0, 0))
    return output


def _register_shader(renpy):
    from renpy.gl2.gl2shadercache import shader_part

    if _SHADER not in shader_part:
        renpy.register_shader(_SHADER, glsl=300, variables=_VARIABLES,
                              vertex_200="v_tex_coord = a_tex_coord;",
                              fragment_functions=_FUNCTIONS,
                              fragment_200="""
                                  vec2 p = floor(v_tex_coord * u_ex_canvas) - u_ex_origin;
                                  vec4 color = krkr_extrans(p);
                                  if (u_ex_layer_type != 12.0) color.rgb = floor(color.rgb * color.a / 255.0 + 0.5);
                                  fragment_color = color / 255.0;
                              """)


def _prepare(mode, dst, src, options):
    time = options("time")
    if time is None:
        raise TjsRuntimeError(mode + " transition requires time")
    size = tuple(to_int(dst.get(key)) for key in ("width", "height"))
    if size != tuple(to_int(src.get(key)) for key in ("width", "height")) or min(size) <= 0:
        raise TjsRuntimeError(mode + " transition requires matching non-empty layer sizes")
    w, h = size
    defaults = {
        "wave": dict(maxh=50, maxomega=0.2, bgcolor1=0, bgcolor2=0, wavetype=0),
        "mosaic": dict(maxsize=30),
        "turn": dict(bgcolor=0),
        "rotateswap": dict(bgcolor=0, twist=1.0),
        "rotatezoom": dict(centerx=w // 2, centery=h // 2, factor=1.0, accel=0.0,
                           twist=2.0, twistaccel=-2.0),
        "rotatevanish": dict(centerx=w // 2, centery=h // 2, accel=2.0, twist=2.0, twistaccel=2.0),
        "ripple": dict(centerx=w // 2, centery=h // 2, rwidth=128, roundness=1.0, speed=6.0, maxdrift=24),
    }
    settings = defaults[mode]
    for key, default in settings.items():
        value = options(key)
        if value is not None:
            settings[key] = to_int(value) if isinstance(default, int) else to_num(value)
            if not isfinite(settings[key]):
                raise TjsRuntimeError("Invalid transition option: " + key)
    if mode == "ripple":
        if not (0 <= settings["centerx"] < w and 0 <= settings["centery"] < h):
            raise TjsRuntimeError("centerx and centery cannot be out of the image")
        if settings["rwidth"] not in (16, 32, 64, 128):
            raise TjsRuntimeError("rwidth must be 16, 32, 64 or 128")
        if settings["roundness"] <= 0:
            raise TjsRuntimeError("roundness must be positive")
        if not 0 <= settings["maxdrift"] < min(w, h, 128):
            raise TjsRuntimeError("maxdrift must be nonnegative and smaller than both image dimensions and 128")
    if mode == "wave" and settings["wavetype"] not in (0, 1, 2):
        settings["wavetype"] = 0
    return _Effect(mode, max(2, to_int(time)), size, to_int(dst.get("type")), settings)


def install(context):
    for name in _MODES:
        context.transition(name, lambda dst, src, options, mode=name: _prepare(mode, dst, src, options))


PLUGINS = (PythonPlugin("extrans.dll", install),)
