"""Build the SQLite 3.50.4 desktop runtimes and install iOS and Web assets."""

import argparse
from hashlib import sha256
from pathlib import Path
import struct
import subprocess
import tempfile
from shutil import copy2
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1] / "sdk"
SOURCE_ARCHIVE_SHA256 = "1d3049dd0f830a025a53105fc79fd2ab9431aea99e137809d064d8ee8356b032"
WEB_ARCHIVE_SHA256 = "36f8ad58338ddfa09080ff921a1fe3566e33e5a88b97b650495a7f4a1c1497df"
WEB_PREFIX = "sqlite-wasm-3500400/jswasm/"
SQLITE_OPTIONS = (
    "-DSQLITE_THREADSAFE=1", "-DSQLITE_OMIT_LOAD_EXTENSION", "-DSQLITE_ENABLE_FTS3",
    "-DSQLITE_ENABLE_FTS5", "-DSQLITE_ENABLE_RTREE",
)
NATIVE_TARGETS = {
    "linux": ("linux-x86_64/librpkrkr_sqlite3.so", (
        ("x86_64-linux-gnu.2.17", ("-fPIC", "-s", "-Wl,-soname,librpkrkr_sqlite3.so", "-lm")),
    )),
    "windows": ("windows-x86_64/rpkrkr_sqlite3.dll", (
        ("x86_64-windows-gnu", ("-s", "-DSQLITE_API=__declspec(dllexport)")),
    )),
    "macos": ("mac-universal/librpkrkr_sqlite3.dylib", (
        ("x86_64-macos.10.10", ("-fPIC", "-Wl,-install_name,@rpath/librpkrkr_sqlite3.dylib")),
        ("aarch64-macos.11.0", ("-fPIC", "-Wl,-install_name,@rpath/librpkrkr_sqlite3.dylib")),
    )),
}


def build_native(zig, source, platform):
    relative, targets = NATIVE_TARGETS[platform]
    output = ROOT / "lib" / ("py3-" + relative)
    output.parent.mkdir(parents=True, exist_ok=True)
    # Build alongside the final path so replacing an earlier binary is atomic.
    with tempfile.TemporaryDirectory(dir=output.parent) as temporary:
        directory = Path(temporary)
        slices = []
        for target, flags in targets:
            library = directory / target / output.name
            library.parent.mkdir()
            subprocess.run([
                zig, "cc", "-target", target, "-shared", "-O2", *SQLITE_OPTIONS,
                str(source / "sqlite3.c"), *flags, "-o", str(library),
            ], check=True)
            slices.append(library)
        if len(slices) > 1:
            library = directory / output.name
            write_universal(slices, library)
        library.replace(output)


def write_universal(slices, output):
    # Apple fat headers are big-endian. Preserve the original signed Mach-O
    # slices and align their offsets to 16 KiB for Apple Silicon.
    data = [item.read_bytes() for item in slices]
    alignment = 1 << 14
    end = 8 + 20 * len(data)
    with output.open("wb") as stream:
        stream.write(struct.pack(">II", 0xCAFEBABE, len(data)))
        for content in data:
            magic, cpu, subtype = struct.unpack_from("<III", content)
            if magic != 0xFEEDFACF:
                raise ValueError("Expected a 64-bit Mach-O slice")
            start = (end + alignment - 1) & -alignment
            end = start + len(content)
            stream.write(struct.pack(">IIIII", cpu, subtype, start, len(content), 14))
        stream.seek(alignment)
        for content in data:
            stream.write(content)
            stream.seek((stream.tell() + alignment - 1) & -alignment)


def install_ios(archive):
    if sha256(archive.read_bytes()).hexdigest() != SOURCE_ARCHIVE_SHA256:
        raise ValueError("Expected the official SQLite sqlite-amalgamation-3500400.zip archive")
    destination = ROOT / "rpkrkr_sqlite/ios/sqlite-amalgamation-3500400.zip"
    destination.parent.mkdir(parents=True, exist_ok=True)
    if archive.resolve() != destination.resolve():
        copy2(archive, destination)


def install_web(archive):
    if sha256(archive.read_bytes()).hexdigest() != WEB_ARCHIVE_SHA256:
        raise ValueError("Expected the official SQLite sqlite-wasm-3500400.zip archive")

    with ZipFile(archive) as package:
        js = package.read(WEB_PREFIX + "sqlite3.mjs").decode("utf-8")
        wasm = package.read(WEB_PREFIX + "sqlite3.wasm")
    # Expose the official build's MEMFS so the bridge can copy databases without
    # passing an entire file through JSON or changing SQLite's VFS behavior.
    for before, after in (
        ("    readyPromiseResolve(Module);", "    Module.rpkrkrFilesystem = FS;\n    readyPromiseResolve(Module);"),
        ("      const s = EmscriptenModule.sqlite3;", "      const s = EmscriptenModule.sqlite3;\n"
         "      s.rpkrkrFilesystem = EmscriptenModule.rpkrkrFilesystem;"),
    ):
        if js.count(before) != 1:
            raise ValueError("Unexpected SQLite Web runtime source")
        js = js.replace(before, after)
    js = js.replace("'sqlite3.wasm'", "'rpkrkr-sqlite.wasm'")
    web = ROOT / "web"
    web.mkdir(parents=True, exist_ok=True)
    (web / "rpkrkr-sqlite-runtime.mjs").write_text(
        "// SQLite 3.50.4 official Web build with MEMFS exposed for rpkrkr.\n" + js, encoding="utf-8", newline="\n")
    (web / "rpkrkr-sqlite.wasm").write_bytes(wasm)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--amalgamation", type=Path, help="Extracted sqlite-amalgamation-3500400 directory")
    parser.add_argument("--zig", default="zig", help="Zig compiler executable (verified with 0.14.1)")
    parser.add_argument("--native", action="append", choices=NATIVE_TARGETS,
                        help="Native target to build; repeat to select multiple targets (default: linux)")
    parser.add_argument("--ios-archive", type=Path, help="Official sqlite-amalgamation-3500400.zip archive")
    parser.add_argument("--web-archive", type=Path, help="Official sqlite-wasm-3500400.zip archive")
    args = parser.parse_args()
    if not any((args.amalgamation, args.ios_archive, args.web_archive)):
        parser.error("Supply --amalgamation, --ios-archive or --web-archive")
    if args.native and not args.amalgamation:
        parser.error("--native requires --amalgamation")
    if args.amalgamation:
        source = args.amalgamation.resolve()
        with (source / "sqlite3.c").open("rb") as stream:
            header = stream.read(2048)
        if b'version 3.50.4' not in header:
            parser.error("Expected a SQLite 3.50.4 amalgamation")
        for platform in args.native or ["linux"]:
            build_native(args.zig, source, platform)
    if args.ios_archive:
        install_ios(args.ios_archive)
    if args.web_archive:
        install_web(args.web_archive)
