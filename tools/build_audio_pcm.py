"""Build the audio sample readers and PhaseVocoder kernels with Zig and the Android NDK.

Sources: xiph/ogg v1.3.5, xiph/vorbis v1.3.7, and
mackron/dr_libs at dfbebc36e7a17a0f9511798c1bd77d96f0e74413.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from shutil import copyfile, copytree
import subprocess
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

from build_sqlite_runtime import write_universal
from source_inputs import source_input, stage_web_bridge


ROOT = Path(__file__).resolve().parents[1]
SDK = ROOT / "sdk"
AUDIO_KERNELS = ("audio_pcm.c", "audio_vocoder.c", "audio_midi.c")
VORBIS_SOURCES = """
mdct smallft block envelope window lsp lpc analysis synthesis psy info floor1 floor0
res0 mapping0 registry codebook sharedbook lookup bitrate vorbisfile
""".split()
ANDROID_TARGETS = {
    "arm64-v8a": "aarch64-linux-android21",
    "armeabi-v7a": "armv7a-linux-androideabi21",
    "x86_64": "x86_64-linux-android21",
}
FUNCTIONS = """
close rate channels frames read web_open web_buffer web_free
vocoder_forward vocoder_overlap vocoder_finish midi_render
""".split()


def stage_bundled_sources(directory):
    vendored = ROOT / "third_party/audio"
    if vendored.is_dir():
        copytree(vendored, directory, dirs_exist_ok=True)
    else:
        with ZipFile(SDK / "rpkrkr_audio/audio-pcm-source.zip") as archive:
            archive.extractall(directory)


def stage_kernels(directory):
    for name in (*AUDIO_KERNELS, "tsf.h"):
        copyfile(ROOT / "tools" / name, directory / name)
    notice = source_input("third_party/audio/COPYING.TinySoundFont", "docs/tinysoundfont-license.txt")
    copyfile(notice, directory / "COPYING.TinySoundFont")


def stage_sources(directory, ogg, vorbis, dr_libs):
    def copy(source, relative):
        target = directory / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        copyfile(source, target)

    for path in (ogg / "include/ogg").glob("*.h"):
        copy(path, "include/ogg/" + path.name)
    for name in ("bitwise.c", "framing.c", "crctable.h"):
        copy(ogg / "src" / name, "ogg/" + name)
    # These fixed-width types cover every target supported by the SDK.
    (directory / "include/ogg/config_types.h").write_text(
        "#include <stdint.h>\n" + "".join(
            f"typedef {ctype}{bits}_t ogg_{ctype}{bits}_t;\n"
            for ctype in ("int", "uint") for bits in (16, 32, 64)
        ), encoding="ascii")
    for path in (vorbis / "include/vorbis").glob("*.h"):
        copy(path, "include/vorbis/" + path.name)
    for path in (vorbis / "lib").glob("*.h"):
        copy(path, "vorbis/" + path.name)
    for name in VORBIS_SOURCES:
        path = vorbis / "lib" / (name + ".c")
        copy(path, "vorbis/" + path.name)
    copy(dr_libs / "dr_mp3.h", "include/dr_mp3.h")
    copy(ogg / "COPYING", "COPYING.ogg")
    copy(vorbis / "COPYING", "COPYING.vorbis")
    copy(dr_libs / "LICENSE", "COPYING.dr_libs")


def build(args, directory):
    sdk = args.output
    sources = [*AUDIO_KERNELS, "ogg/bitwise.c", "ogg/framing.c",
               *("vorbis/" + name + ".c" for name in VORBIS_SOURCES)]
    flags = ["-O2", "-fvisibility=hidden", "-Iinclude", "-Ivorbis"]

    def compile_to(compiler, target, output, options):
        output.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run([*compiler, "--target=" + target, *flags, *sources, *options,
                        "-o", str(output)], cwd=directory, check=True)

    def native(target, output, *options):
        compile_to([args.zig, "cc"], target, output, ["-shared", *options])

    def windows():
        output = directory / "windows/rpkrkr_audio_pcm.dll"
        native("x86_64-windows-gnu", output, "-s")
        target = sdk / "lib/py3-windows-x86_64" / output.name
        target.parent.mkdir(parents=True, exist_ok=True)
        copyfile(output, target)

    def mac():
        output = sdk / "lib/py3-mac-universal/librpkrkr_audio_pcm.dylib"
        output.parent.mkdir(parents=True, exist_ok=True)
        slices = []
        for target in ("x86_64-macos.10.10", "aarch64-macos.11.0"):
            library = directory / target / output.name
            native(target, library, "-fPIC", "-Wl,-install_name,@rpath/" + output.name)
            slices.append(library)
        write_universal(slices, output)

    def web():
        exports = ["-Wl,--export=rpkrkr_pcm_" + name for name in FUNCTIONS]
        compile_to([args.zig, "cc"], "wasm32-wasi", sdk / "web/rpkrkr-audio-pcm.wasm",
                   ["-s", "-mexec-model=reactor", *exports])
        stage_web_bridge(sdk / "web", "rpkrkr-audio-pcm.mjs")

    def android(abi, target):
        name = "librpkrkr_audio_pcm.so"
        output = sdk / "rapt/prototype/renpyandroid/src/main/jniLibs" / abi / name
        compiler = args.android_clang.resolve()
        compile_to([str(compiler)], target, output, [
            "-shared", "-fPIC", "-Wl,-soname," + name, "-Wl,-z,max-page-size=16384", "-lm",
        ])
        subprocess.run([str(compiler.with_name(compiler.name.replace("clang", "llvm-strip"))),
                        "--strip-unneeded", str(output)], check=True)

    with ThreadPoolExecutor(max_workers=4) as pool:
        builds = [
            pool.submit(windows),
            pool.submit(native, "x86_64-linux-gnu.2.17", sdk / "lib/py3-linux-x86_64/librpkrkr_audio_pcm.so",
                        "-s", "-fPIC", "-Wl,-soname,librpkrkr_audio_pcm.so", "-lm"),
            pool.submit(mac), pool.submit(web),
        ]
        if args.android_clang:
            builds.extend(pool.submit(android, abi, target) for abi, target in ANDROID_TARGETS.items())
        for job in builds:
            job.result()

    # build_ios_runtime.py and the Renios source fallback use this bundle.
    archive = sdk / "rpkrkr_audio/audio-pcm-source.zip"
    archive.parent.mkdir(parents=True, exist_ok=True)
    notices = "\n\n".join(path.read_text(encoding="utf-8") for path in sorted(directory.glob("COPYING.*")))
    license_name = "rpkrkr-audio-licenses.txt"
    license_paths = [
        archive.parent, sdk / "web", sdk / "lib/py3-windows-x86_64",
        sdk / "lib/py3-linux-x86_64", sdk / "lib/py3-mac-universal",
    ]
    if args.android_clang:
        license_paths.extend(sdk / "rapt" / tree / "renpyandroid/src/main/assets" for tree in ("prototype", "project"))
    for path in license_paths:
        path.mkdir(parents=True, exist_ok=True)
        (path / license_name).write_text(notices, encoding="utf-8", newline="\n")
    with ZipFile(archive, "w", ZIP_DEFLATED) as bundle:
        for path in sorted(directory.rglob("*")):
            if path.suffix in (".c", ".h") or path.name.startswith("COPYING."):
                bundle.write(path, path.relative_to(directory).as_posix())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-archive", type=Path, help="Reuse the codec sources from a bundled audio-pcm-source.zip")
    parser.add_argument("--ogg", type=Path)
    parser.add_argument("--vorbis", type=Path)
    parser.add_argument("--dr-libs", type=Path)
    parser.add_argument("--output", type=Path, default=SDK, help="Output SDK root")
    parser.add_argument("--zig", default="zig")
    parser.add_argument("--android-clang", type=Path, help="Android NDK clang executable")
    args = parser.parse_args()
    codecs = (args.ogg, args.vorbis, args.dr_libs)
    if (args.source_archive and any(codecs)) or (any(codecs) and not all(codecs)):
        parser.error("provide --source-archive, all three codec paths, or neither to use bundled sources")
    args.output = args.output.resolve()
    with TemporaryDirectory(prefix="rpkrkr-audio-") as temp:
        directory = Path(temp)
        if args.source_archive:
            with ZipFile(args.source_archive) as archive:
                archive.extractall(directory)
        elif all(codecs):
            stage_sources(directory, *codecs)
        else:
            stage_bundled_sources(directory)
        stage_kernels(directory)
        build(args, directory)
