"""Build the optional TJS native kernels for the Ren'Py SDK."""

import argparse
from json import loads
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from build_alphamovie import ANDROID_TARGETS, IOS_TARGETS, write_ios_universal
from build_sqlite_runtime import write_universal
from source_inputs import stage_web_bridge


ROOT = Path(__file__).resolve().parents[1]
SOURCES = (
    ROOT / "tools/tjs_native.c",
    ROOT / "tools/tjs_source.c",
    ROOT / "tools/tjs_eval_runtime.c",
    ROOT / "tools/tjs_vm.c",
)
HOST_SOURCES = (*SOURCES, ROOT / "tools/tjs_vm_host.c")
LIBRARY = "librpkrkr_tjs"
FLAGS = ("-std=c11", "-O3", "-ffp-contract=off", "-fvisibility=hidden", "-Wall", "-Wextra", "-Werror")
DESKTOP_TARGETS = {
    "windows": ("lib/py3-windows-x86_64/rpkrkr_tjs.dll", (
        ("x86_64-windows-gnu", ("-s",)),
    )),
    "linux": (f"lib/py3-linux-x86_64/{LIBRARY}.so", (
        ("x86_64-linux-gnu.2.17", ("-fPIC", "-s", f"-Wl,-soname,{LIBRARY}.so", "-lm")),
    )),
    "macos": (f"lib/py3-mac-universal/{LIBRARY}.dylib", (
        ("x86_64-macos.10.10", ("-fPIC", f"-Wl,-install_name,@rpath/{LIBRARY}.dylib")),
        ("aarch64-macos.11.0", ("-fPIC", f"-Wl,-install_name,@rpath/{LIBRARY}.dylib")),
    )),
}


def compile_c(compiler, sources, flags, output):
    subprocess.run([*compiler, *FLAGS, *sources, *flags, "-o", str(output)], check=True)


def build_desktop(zig, root, platform):
    relative, targets = DESKTOP_TARGETS[platform]
    output = root / relative
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="rpkrkr-tjs-", dir=output.parent) as temp:
        directory = Path(temp)
        slices = []
        for target, flags in targets:
            library = directory / (target + output.suffix)
            compile_c([zig, "cc", "-target", target], HOST_SOURCES, ["-shared", *flags], library)
            slices.append(library)
        library = slices[0]
        if len(slices) > 1:
            library = directory / output.name
            write_universal(slices, library)
        library.replace(output)


def build_android(clang, root):
    native = root / "rapt/prototype/renpyandroid/src/main/jniLibs"
    for abi, target in ANDROID_TARGETS.items():
        output = native / abi / (LIBRARY + ".so")
        output.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="rpkrkr-tjs-", dir=output.parent) as temp:
            library = Path(temp) / output.name
            compile_c([str(clang), "--target=" + target], HOST_SOURCES, [
                "-shared", "-fPIC", "-Wl,-soname," + output.name, "-Wl,-z,max-page-size=16384", "-lm",
            ], library)
            library.replace(output)


def build_ios(zig, root):
    zig_env = loads(subprocess.check_output([zig, "env"], encoding="utf-8"))
    headers = Path(zig_env["lib_dir"]) / "libc/include/any-macos-any"
    flags = ("-ffreestanding", "-fbuiltin", "-isystem", headers, "-c")
    for platform, targets in IOS_TARGETS.items():
        output = root / "rpkrkr_tjs/ios" / platform / (LIBRARY + ".a")
        output.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="rpkrkr-tjs-", dir=output.parent) as temp:
            directory = Path(temp)
            slice_headers = []
            slices = []
            for target in targets:
                target_dir = directory / target
                target_dir.mkdir()
                objects = []
                for source in HOST_SOURCES:
                    obj = target_dir / (source.stem + ".o")
                    compile_c([zig, "cc", "-target", target], (source,), flags, obj)
                    objects.append(obj)
                library = target_dir / output.name
                subprocess.run([zig, "ar", "rcs", str(library), *objects], check=True)
                slice_headers.append(objects[0])
                slices.append(library)
            library = slices[0]
            if len(slices) > 1:
                library = directory / output.name
                write_ios_universal(slices, slice_headers, library)
            library.replace(output)


def build_web(zig, root):
    output = root / "web/rpkrkr-tjs.wasm"
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="rpkrkr-tjs-", dir=output.parent) as temp:
        library = Path(temp) / output.name
        compile_c([zig, "cc", "-target", "wasm32-wasi"], SOURCES, [
            "-mexec-model=reactor", "-s", "-Wl,--export-dynamic", "-Wl,--export=malloc", "-Wl,--export=free",
        ], library)
        library.replace(output)
    stage_web_bridge(output.parent, "rpkrkr-tjs.mjs")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--zig", default="zig", help="Zig compiler executable (verified with 0.14.1)")
    parser.add_argument("--output", type=Path, default=ROOT / "sdk", help="Root of the SDK output layout")
    parser.add_argument("--native", choices=(*DESKTOP_TARGETS, "ios", "web"), action="append",
                        help="Target to build, repeatable (default: desktop, iOS and Web)")
    parser.add_argument("--android-clang", type=Path,
                        help="Build Android using this NDK clang executable (alone unless --native is given)")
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
