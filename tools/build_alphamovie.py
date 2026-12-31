"""Build the SDK AlphaMovie decoder for desktop, Android, Web and iOS."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile

from build_sqlite_runtime import write_universal
from source_inputs import source_input, stage_web_bridge


ROOT = Path(__file__).resolve().parents[1]
SDK = ROOT / "sdk"
SOURCE = ROOT / "tools" / "alphamovie_decoder.c"
HEADER = ROOT / "tools" / "alphamovie_decoder.h"
NOTICE = source_input("third_party/alphamovie/alphamovie-third-party-notices.txt",
                      "docs/alphamovie-third-party-notices.txt")

DESKTOP_TARGETS = {
    "windows": (
        "x86_64-windows-gnu",
        "rpkrkr_alphamovie.dll",
        "windows-x86_64",
        ("-shared", "-s"),
    ),
    "linux": (
        "x86_64-linux-gnu.2.17",
        "librpkrkr_alphamovie.so",
        "linux-x86_64",
        ("-shared", "-fPIC", "-s", "-Wl,-soname,librpkrkr_alphamovie.so"),
    ),
}
MAC_TARGETS = (
    ("x86_64-macos.10.10", ("-shared", "-fPIC", "-Wl,-install_name,@rpath/librpkrkr_alphamovie.dylib")),
    ("aarch64-macos.11.0", ("-shared", "-fPIC", "-Wl,-install_name,@rpath/librpkrkr_alphamovie.dylib")),
)
ANDROID_TARGETS = {
    "arm64-v8a": "aarch64-linux-android21",
    "armeabi-v7a": "armv7a-linux-androideabi21",
    "x86_64": "x86_64-linux-android21",
}
IOS_TARGETS = {
    "iphoneos": ("aarch64-ios.15.0",),
    "iphonesimulator": ("aarch64-ios.15.0-simulator", "x86_64-ios.15.0-simulator"),
}
EXPORTS = ("open", "close", "get_info", "get_packet", "decode_packet", "error_text")


def compile_library(zig, target, source, flags, output):
    output.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([
        zig, "cc", "-target", target, "-O2", "-fvisibility=hidden",
        "-I", str(HEADER.parent), str(source), *flags, "-o", str(output),
    ], check=True)


def build_desktop(zig, platform):
    if platform == "macos":
        filename = "librpkrkr_alphamovie.dylib"
        output = SDK / "lib" / "py3-mac-universal" / filename
        targets = MAC_TARGETS
    else:
        target, filename, directory, flags = DESKTOP_TARGETS[platform]
        output = SDK / "lib" / ("py3-" + directory) / filename
        targets = ((target, flags),)

    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rpkrkr-alphamovie-", dir=output.parent) as temp:
        directory = Path(temp)
        slices = []
        for target, flags in targets:
            library = directory / target / filename
            library.parent.mkdir(parents=True)
            compile_library(zig, target, SOURCE, flags, library)
            slices.append(library)
        built = directory / filename
        if len(slices) == 1:
            shutil.copyfile(slices[0], built)
        else:
            write_universal(slices, built)
        shutil.copyfile(built, output)
    shutil.copyfile(NOTICE, output.parent / "rpkrkr-alphamovie-notices.txt")


def build_android(clang):
    clang = clang.resolve()
    for abi, target in ANDROID_TARGETS.items():
        filename = "librpkrkr_alphamovie.so"
        flags = (
            "-shared", "-fPIC", "-Wl,-soname," + filename,
            "-Wl,-z,max-page-size=16384",
        )
        output = SDK / "rapt/prototype/renpyandroid/src/main/jniLibs" / abi / filename
        output.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run([
            str(clang), "--target=" + target, "-O2", "-fvisibility=hidden",
            "-I", str(HEADER.parent), str(SOURCE), *flags, "-o", str(output),
        ], check=True)
        for tree in ("prototype", "project"):
            destination = SDK / "rapt" / tree / "renpyandroid/src/main/jniLibs" / abi / filename
            if destination != output:
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(output, destination)
        for tree in ("prototype", "project"):
            assets = SDK / "rapt" / tree / "renpyandroid/src/main/assets/rpkrkr-alphamovie-notices.txt"
            assets.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(NOTICE, assets)


def package_ios_sources():
    archive = SDK / "rpkrkr_alphamovie/ios/alphamovie-decoder-source.zip"
    archive.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rpkrkr-alphamovie-ios-") as temp:
        temp_path = Path(temp)
        shutil.copyfile(SOURCE, temp_path / SOURCE.name)
        shutil.copyfile(HEADER, temp_path / HEADER.name)
        shutil.copyfile(NOTICE, temp_path / NOTICE.name)
        shutil.make_archive(str(archive.with_suffix("")), "zip", temp_path)


def build_web(zig):
    output = SDK / "web/rpkrkr-alphamovie.wasm"
    exports = ["-Wl,--export=rpkrkr_amv_" + symbol for symbol in EXPORTS]
    compile_library(zig, "wasm32-wasi", SOURCE, [
        "-mexec-model=reactor", "-s", "-Wl,--export=malloc", "-Wl,--export=free", *exports,
    ], output)
    stage_web_bridge(output.parent, "rpkrkr-alphamovie.mjs")
    shutil.copyfile(NOTICE, output.parent / "rpkrkr-alphamovie-notices.txt")


def write_ios_universal(slices, architecture_objects, output):
    contents = [item.read_bytes() for item in slices]
    headers = [item.read_bytes() for item in architecture_objects]
    alignment = 1 << 14
    end = 8 + 20 * len(contents)
    with output.open("wb") as archive:
        archive.write(struct.pack(">II", 0xCAFEBABE, len(contents)))
        for content, header in zip(contents, headers, strict=True):
            magic, cpu, subtype = struct.unpack_from("<III", header)
            if magic != 0xFEEDFACF:
                raise ValueError("Expected a 64-bit iOS Mach-O object")
            start = (end + alignment - 1) & -alignment
            end = start + len(content)
            archive.write(struct.pack(">IIIII", cpu, subtype, start, len(content), 14))
        archive.seek(alignment)
        for content in contents:
            archive.write(content)
            archive.seek((archive.tell() + alignment - 1) & -alignment)


def build_ios(zig):
    output = SDK / "rpkrkr_alphamovie/ios"
    filename = "librpkrkr_alphamovie.a"
    for stale in ("iphoneos-arm64", "iphonesimulator-arm64", "iphonesimulator-x86_64"):
        shutil.rmtree(output / stale, ignore_errors=True)
    with tempfile.TemporaryDirectory(prefix="rpkrkr-amv-ios-") as temp:
        directory = Path(temp)
        for platform, targets in IOS_TARGETS.items():
            slices = []
            objects = []
            for target in targets:
                obj = directory / target / "alphamovie_decoder.o"
                compile_library(zig, target, SOURCE, ["-ffreestanding", "-c"], obj)
                archive = obj.with_name(filename)
                subprocess.run([zig, "ar", "rcs", str(archive), str(obj)], check=True)
                slices.append(archive)
                objects.append(obj)
            library = output / platform / filename
            library.parent.mkdir(parents=True, exist_ok=True)
            if len(slices) == 1:
                shutil.copyfile(slices[0], library)
            else:
                write_ios_universal(slices, objects, library)
    shutil.copyfile(NOTICE, output / "rpkrkr-alphamovie-notices.txt")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--zig", default="zig", help="Zig compiler 0.14 or newer")
    parser.add_argument("--native", action="append", choices=(*DESKTOP_TARGETS, "macos", "web", "ios"),
                        help="Target to build; may be repeated, defaults to desktop, Web and iOS")
    parser.add_argument("--android-clang", type=Path, help="Android NDK clang executable")
    args = parser.parse_args()

    targets = args.native or ("windows", "linux", "macos", "web", "ios")
    builders = {"web": build_web, "ios": build_ios}
    with ThreadPoolExecutor(max_workers=min(3, len(targets))) as pool:
        jobs = [pool.submit(builders[platform], args.zig) if platform in builders
                else pool.submit(build_desktop, args.zig, platform) for platform in dict.fromkeys(targets)]
        for job in jobs:
            job.result()
    if args.android_clang:
        build_android(args.android_clang)
    package_ios_sources()


if __name__ == "__main__":
    main()
