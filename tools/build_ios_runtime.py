"""Cross-compile the SDK's PCM and SQLite static libraries for iOS."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from json import loads
from pathlib import Path
from shutil import copyfile, which
from subprocess import check_output, run
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from build_alphamovie import IOS_TARGETS, write_ios_universal
from build_audio_pcm import AUDIO_KERNELS, VORBIS_SOURCES, stage_bundled_sources, stage_kernels
from build_sqlite_runtime import SOURCE_ARCHIVE_SHA256
from source_inputs import source_input


ROOT = Path(__file__).resolve().parents[1]
SDK = ROOT / "sdk"
AUDIO_SOURCES = (*AUDIO_KERNELS, "ogg/bitwise.c", "ogg/framing.c",
                 *("vorbis/" + name + ".c" for name in VORBIS_SOURCES))
COMPONENTS = {
    "audio": ("rpkrkr_audio/ios", "librpkrkr_audio_pcm.a", AUDIO_SOURCES, ("-Iinclude", "-Ivorbis")),
    # Explicitly select SQLite's iOS default. gethostuuid is unavailable here.
    "sqlite": ("rpkrkr_sqlite/ios", "librpkrkr_sqlite3.a", ("sqlite_bridge.c",), ("-DHAVE_GETHOSTUUID=0",)),
}


def stage_sources(component, directory):
    if component == "audio":
        stage_bundled_sources(directory)
        stage_kernels(directory)
    else:
        archive_path = source_input("third_party/sqlite/sqlite-amalgamation-3500400.zip",
                                    "sdk/rpkrkr_sqlite/ios/sqlite-amalgamation-3500400.zip")
        if sha256(archive_path.read_bytes()).hexdigest() != SOURCE_ARCHIVE_SHA256:
            raise ValueError("Expected the SDK's pinned SQLite 3.50.4 amalgamation")
        with ZipFile(archive_path) as archive:
            (directory / "RPKRSQLite3.c").write_bytes(
                archive.read("sqlite-amalgamation-3500400/sqlite3.c"))
        # The same bridge also serves the source fallback. Keeping the
        # amalgamation in this translation unit makes all SQLite APIs private.
        copyfile(source_input("native/ios/RPKRSQLite.inc", "sdk/rpkrkr_sqlite/ios/RPKRSQLite.inc"),
                 directory / "sqlite_bridge.c")


def build_slice(zig, headers, target, source_dir, build_dir, library, sources, flags):
    build_dir.mkdir()
    objects = []
    # Zig 0.14's implicit simulator CPU flags disagree with Clang's arm64
    # defaults for NEON intrinsics. M1 is the first Apple Silicon simulator host.
    cpu = ("-mcpu=apple_m1",) if target.startswith("aarch64-") and target.endswith("-simulator") else ()
    for source in sources:
        obj = build_dir / (Path(source).stem + ".o")
        run([zig, "cc", "-target", target, *cpu, "-O2", "-g0", "-fvisibility=hidden", "-ffreestanding",
             "-fbuiltin", "-isystem", str(headers), *flags, "-c", source, "-o", str(obj)],
            cwd=source_dir, check=True)
        objects.append(obj)
    archive = build_dir / library
    run([zig, "ar", "rcs", str(archive), *map(str, objects)], check=True)
    return archive, objects[0]


def build_component(zig, headers, output, component):
    relative, library, sources, flags = COMPONENTS[component]
    output = output / relative
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="rpkrkr-ios-", dir=output) as temp:
        directory = Path(temp)
        source_dir = directory / "source"
        source_dir.mkdir()
        stage_sources(component, source_dir)
        with ThreadPoolExecutor(max_workers=3) as pool:
            slices = {
                target: pool.submit(build_slice, zig, headers, target, source_dir,
                                    directory / target, library, sources, flags)
                for targets in IOS_TARGETS.values() for target in targets
            }
            for future in slices.values():
                future.result()
        ready = {}
        for platform, targets in IOS_TARGETS.items():
            archives, objects = zip(*(slices[target].result() for target in targets), strict=True)
            built = archives[0]
            if len(archives) > 1:
                built = directory / library
                write_ios_universal(archives, objects, built)
            ready[platform] = built
        for platform, built in ready.items():
            target = output / platform / library
            target.parent.mkdir(parents=True, exist_ok=True)
            built.replace(target)
            print(target, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--zig", default="zig", help="Zig executable (tested with 0.14.1)")
    parser.add_argument("--output", type=Path, default=SDK, help="Root of the SDK output layout")
    parser.add_argument("--component", choices=COMPONENTS, action="append",
                        help="Component to build, repeatable (default: both)")
    args = parser.parse_args()
    zig = which(args.zig)
    if not zig:
        parser.error("Zig executable not found")
    zig = str(Path(zig).resolve())
    env = loads(check_output([zig, "env"], encoding="utf-8"))
    headers = Path(env["lib_dir"]).resolve() / "libc/include/any-macos-any"
    for component in dict.fromkeys(args.component or COMPONENTS):
        build_component(zig, headers, args.output.resolve(), component)


if __name__ == "__main__":
    main()
