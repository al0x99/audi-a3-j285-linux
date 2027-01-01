"""Operating boundary for ASI cold boots and synthetic display exercises."""
import os
from pathlib import Path
import re
import socket


def offline_cell():
    name = os.environ.get("A3_CELL", "")
    cwd = str(Path.cwd())
    mounts = Path("/proc/self/mountinfo").read_text().splitlines()
    if not re.fullmatch(r"ASI[0-9]{2,6}", name) or not any(
            row.split()[4] == cwd and f" - overlay a3-{name} " in row for row in mounts):
        raise RuntimeError("Run via lab/cell exec in a fresh ASIxx overlay")
    if {n for _, n in socket.if_nameindex()} != {"lo"}:
        raise RuntimeError("Only loopback is allowed")
    os.umask(0o077)
