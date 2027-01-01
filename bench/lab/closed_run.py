"""Locate a saved cell run without relying on a mounted overlay."""
import os
from pathlib import Path
import re
import stat


CELLS = Path(__file__).resolve().parents[2] / "audi-a3-cells"
STORAGE = Path(os.environ.get("BENCH_STORAGE", "/mnt/bench"))


def directory(cell: str, run: str) -> Path:
    if not re.fullmatch(r"[A-Z][A-Z0-9]{1,11}", cell) or not re.fullmatch(r"L[0-9]+", run):
        raise ValueError("Invalid cell or run name")
    suffix = Path(cell) / "upper/.local-mmi/linux/runs" / run
    root = CELLS / suffix
    if root.parent.resolve(strict=True) != root.parent:
        raise ValueError("Unexpected cell directory link")
    if root.is_symlink():
        # A link must identify the same cell and run, even when two runs have identical files.
        target = root.readlink()
        parts = target.relative_to(STORAGE / "audi-a3").parts
        if (len(parts) != 8 or not re.fullmatch(r"archive-[0-9]{8}", parts[0])
                or parts[1] != "cells" or parts[2:] != suffix.parts
                or root.resolve(strict=True) != target or not STORAGE.is_mount()):
            raise ValueError("Unexpected cell archive destination")
        root = target
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("Expected a private run directory")
    return root
