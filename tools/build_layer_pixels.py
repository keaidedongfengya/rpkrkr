"""Build the optional RGBA layer kernels for the Ren'Py SDK."""

import argparse
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from build_alphamovie import ANDROID_TARGETS, IOS_TARGETS, write_ios_universal
from build_sqlite_runtime import write_universal
from source_inputs import stage_web_bridge


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "tools/layer_pixels.c"
UNIX_NAME = "librpkrkr_layer_pixels"
FLAGS = ("-std=c11", "-O3", "-ffp-contract=off", "-fvisibility=hidden", "-Wall", "-Wextra", "-Werror")
WEB_EXPORTS = ("abi", "rgb", "opaque_over", "alpha", "additive", "nearest", "box_blur",
               "affine", "photoshop", "photoshop_soft_light", "grayscale", "gamma", "fill",
               "mask", "box_blur_workspace", "bilinear", "over", "weighted", "glyph_paint", "glyph_shadow",
               "alpha_box_u8", "png_unfilter", "bmp_dither",
               "layer_alpha_over_fixed", "convert_alpha", "flip_horizontal", "nine_patch", "straight_alpha_for_blit",
               "mapped_lerp",
               "extrans_spans", "extrans_ripple", "color_key", "diff_rgba", "fast_shrink", "lightness_rgb", "stretch_copy_aa", "perspective_spans", "shrink_copy", "modulate_rgba", "btoa_rect", "ooze_color", "draw_bitmap_rgba", "weighted_resample")
DESKTOP_TARGETS = {
    "windows": ("lib/py3-windows-x86_64/rpkrkr_layer_pixels.dll", (
        ("x86_64-windows-gnu", ("-s",)),
    )),
    "linux": (f"lib/py3-linux-x86_64/{UNIX_NAME}.so", (
        ("x86_64-linux-gnu.2.17", ("-fPIC", "-s", f"-Wl,-soname,{UNIX_NAME}.so")),
    )),
    "macos": (f"lib/py3-mac-universal/{UNIX_NAME}.dylib", (
        ("x86_64-macos.10.10", ("-fPIC", f"-Wl,-install_name,@rpath/{UNIX_NAME}.dylib")),
        ("aarch64-macos.11.0", ("-fPIC", f"-Wl,-install_name,@rpath/{UNIX_NAME}.dylib")),
    )),
}


def compile_c(compiler, flags, output):
    subprocess.run([*compiler, *FLAGS, str(SOURCE), *flags, "-o", str(output)], check=True)


def build_desktop(zig, root, platform):
    relative, targets = DESKTOP_TARGETS[platform]
    output = root / relative
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="rpkrkr-pixels-", dir=output.parent) as temp:
        directory = Path(temp)
        slices = []
        for target, flags in targets:
            library = directory / (target + output.suffix)
            compile_c([zig, "cc", "-target", target], ["-shared", *flags], library)
            slices.append(library)
        library = slices[0]
        if len(slices) > 1:
            library = directory / output.name
            write_universal(slices, library)
        library.replace(output)


def build_android(clang, root):
    for abi, target in ANDROID_TARGETS.items():
        output = root / "rapt/prototype/renpyandroid/src/main/jniLibs" / abi / (UNIX_NAME + ".so")
        output.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="rpkrkr-pixels-", dir=output.parent) as temp:
            library = Path(temp) / output.name
            compile_c([str(clang), "--target=" + target], [
                "-shared", "-fPIC", "-Wl,-soname," + output.name, "-Wl,-z,max-page-size=16384",
            ], library)
            library.replace(output)


def build_web(zig, root):
    output = root / "web/rpkrkr-layer-pixels.wasm"
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="rpkrkr-pixels-", dir=output.parent) as temp:
        library = Path(temp) / output.name
        exports = ["-Wl,--export=rpkrkr_pixels_" + name for name in WEB_EXPORTS]
        compile_c([zig, "cc", "-target", "wasm32-wasi"], [
            "-mexec-model=reactor", "-s", "-Wl,--export=malloc", "-Wl,--export=free", *exports,
        ], library)
        library.replace(output)
    stage_web_bridge(output.parent, "rpkrkr-layer-pixels.mjs")


def build_ios(zig, root):
    for platform, targets in IOS_TARGETS.items():
        output = root / "rpkrkr_layer_pixels/ios" / platform / (UNIX_NAME + ".a")
        output.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="rpkrkr-pixels-", dir=output.parent) as temp:
            directory = Path(temp)
            slices = []
            objects = []
            for target in targets:
                obj = directory / (target + ".o")
                compile_c([zig, "cc", "-target", target], ["-ffreestanding", "-fbuiltin", "-c"], obj)
                library = obj.with_suffix(".a")
                subprocess.run([zig, "ar", "rcs", str(library), str(obj)], check=True)
                objects.append(obj)
                slices.append(library)
            library = slices[0]
            if len(slices) > 1:
                library = directory / output.name
                write_ios_universal(slices, objects, library)
            library.replace(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--zig", default="zig", help="Zig compiler executable (verified with 0.14.1)")
    parser.add_argument("--output", type=Path, default=ROOT / "sdk", help="Root of the SDK output layout")
    parser.add_argument("--native", choices=(*DESKTOP_TARGETS, "ios", "web"), action="append",
                        help="Target to build, repeatable (default: desktop, iOS and Web)")
    parser.add_argument("--android-clang", type=Path, help="Also build Android using this NDK clang executable")
    args = parser.parse_args()
    targets = args.native or (() if args.android_clang else (*DESKTOP_TARGETS, "ios", "web"))
    for platform in dict.fromkeys(targets):
        if platform == "ios":
            build_ios(args.zig, args.output)
        elif platform == "web":
            build_web(args.zig, args.output)
        else:
            build_desktop(args.zig, args.output, platform)
    if args.android_clang:
        build_android(args.android_clang.resolve(), args.output)


if __name__ == "__main__":
    main()
