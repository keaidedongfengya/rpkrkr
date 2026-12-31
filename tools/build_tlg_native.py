"""Cross-compile and optionally install the desktop-only TLG decoder."""

import argparse
from pathlib import Path
from shutil import copyfile
import subprocess
from tempfile import TemporaryDirectory

from .build_sqlite_runtime import write_universal


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "tools/tlg_native.c"
UTILS = ROOT / "rpkrkr/utils"
LAUNCHER_UTILS = ROOT / "sdk/launcher/game/python-packages/rpkrkr/utils"
TARGETS = {
    "windows": ("rpkrkr_tlg.dll", (("x86_64-windows-gnu", ("-s",)),)),
    "linux": ("librpkrkr_tlg.so", (
        ("x86_64-linux-gnu.2.17", ("-fPIC", "-s", "-Wl,-soname,librpkrkr_tlg.so")),
    )),
    "macos": ("librpkrkr_tlg.dylib", (
        ("x86_64-macos.10.10", ("-fPIC", "-Wl,-install_name,@rpath/librpkrkr_tlg.dylib")),
        ("aarch64-macos.11.0", ("-fPIC", "-Wl,-install_name,@rpath/librpkrkr_tlg.dylib")),
    )),
}


def build(zig, output, system):
    name, targets = TARGETS[system]
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="rpkrkr-tlg-", dir=output) as temp:
        directory = Path(temp)
        slices = []
        for target, flags in targets:
            lib = directory / (target + Path(name).suffix)
            subprocess.run([zig, "cc", "-target", target, "-shared", "-std=c11", "-O3",
                            "-Wall", "-Wextra", "-Werror", "-fvisibility=hidden",
                            *flags, str(SOURCE), "-o", str(lib)], check=True)
            slices.append(lib)
        final = slices[0]
        if len(slices) > 1:
            final = directory / name
            write_universal(slices, final)
        final.replace(output / name)
    return output / name


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--zig", default="zig", help="Zig executable (tested with 0.14.1)")
    parser.add_argument("--native", action="append", choices=TARGETS,
                        help="Build a selected desktop platform, repeatable (default: all three)")
    parser.add_argument("--output", type=Path, default=UTILS)
    parser.add_argument("--install-launcher", action="store_true",
                        help="Also update the decoder and libraries in the kit's SDK launcher")
    args = parser.parse_args()
    if args.install_launcher and not LAUNCHER_UTILS.is_dir():
        parser.error(f"SDK launcher decoder directory is missing: {LAUNCHER_UTILS}")
    for system in dict.fromkeys(args.native or TARGETS):
        lib = build(args.zig, args.output, system)
        if args.install_launcher:
            target = LAUNCHER_UTILS / lib.name
            if lib.resolve() != target.resolve():
                copyfile(lib, target)
        print(lib, flush=True)
    if args.install_launcher:
        for name in ("tlg.py", "_tlg_native.py", "rpkrkr-tlg-notices.txt"):
            copyfile(UTILS / name, LAUNCHER_UTILS / name)


if __name__ == "__main__":
    main()
