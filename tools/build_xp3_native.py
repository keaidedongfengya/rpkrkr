"""Build the optional desktop XP3 decoder with Zig."""

import argparse
from pathlib import Path
from shutil import copyfile
import subprocess
from tempfile import TemporaryDirectory

from .build_sqlite_runtime import write_universal


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "tools/xp3_native.c"
UTILS = ROOT / "rpkrkr/utils"
LAUNCHER_UTILS = ROOT / "sdk/launcher/game/python-packages/rpkrkr/utils"
TARGETS = {
    "windows": ("rpkrkr_xp3.dll", ("x86_64-windows-gnu",), ("-s",)),
    "linux": ("librpkrkr_xp3.so", ("x86_64-linux-gnu.2.17",),
              ("-fPIC", "-s", "-Wl,-soname,librpkrkr_xp3.so")),
    "macos": ("librpkrkr_xp3.dylib", ("x86_64-macos.10.10", "aarch64-macos.11.0"),
              ("-fPIC", "-Wl,-install_name,@rpath/librpkrkr_xp3.dylib")),
}


def build(zig, output, system):
    name, targets, flags = TARGETS[system]
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="rpkrkr-xp3-", dir=output) as temp:
        directory = Path(temp)
        slices = []
        for target in targets:
            library = directory / (target + Path(name).suffix)
            subprocess.run([zig, "cc", "-target", target, "-shared", "-std=c11", "-O3",
                            "-Wall", "-Wextra", "-Werror", "-fvisibility=hidden", *flags,
                            str(SOURCE), "-o", str(library)], check=True)
            slices.append(library)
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
    parser.add_argument("--install-launcher", action="store_true", help="Update the SDK import tools")
    args = parser.parse_args()
    if args.install_launcher and not LAUNCHER_UTILS.is_dir():
        parser.error(f"SDK launcher directory is missing: {LAUNCHER_UTILS}")
    for system in dict.fromkeys(args.native or TARGETS):
        library = build(args.zig, args.output, system)
        if args.install_launcher:
            target = LAUNCHER_UTILS / library.name
            if library.resolve() != target.resolve():
                copyfile(library, target)
        print(library, flush=True)
    if args.install_launcher:
        for name in ("xp3.py", "_xp3_native.py"):
            copyfile(UTILS / name, LAUNCHER_UTILS / name)


if __name__ == "__main__":
    main()
