"""Locate a native build input in the full kit or in the source export."""

from pathlib import Path
from shutil import copyfile


ROOT = Path(__file__).resolve().parents[1]


def source_input(export_path, kit_path):
    exported = ROOT / export_path
    return exported if exported.exists() else ROOT / kit_path


def stage_web_bridge(directory, name):
    bridge = source_input("native/web/" + name, "sdk/web/" + name)
    target = directory / name
    if bridge.resolve() != target.resolve():
        copyfile(bridge, target)
