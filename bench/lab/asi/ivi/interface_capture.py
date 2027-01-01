"""Preserve original A1 controls together with FPK state in a single C3 interface run."""

import argparse
import json
import os
import socket
import time
from pathlib import Path

import menus
from interface_bench import profile
from PIL import Image


def capture(run):
    if socket.if_nameindex() != [(1, "lo")]:
        raise RuntimeError("Run inside a private bench cell with loopback only")
    owner = menus.load(menus.ACTIVE)
    root = Path(owner["root"])
    directory = menus.LINUX / "runs" / run
    if (
        owner["run"] != run
        or root.parent != directory
        or not root.name.startswith("vm-")
        or root.resolve(strict=True) != root
    ):
        raise ValueError("Expected the active bench run")
    controls = directory / "controls"
    controls.mkdir(exist_ok=True)
    if controls.resolve() != controls or any(controls.glob("sample-*")):
        raise FileExistsError("Use a fresh controls directory")
    menus.load_pair_reader()
    seen = set()
    started = menus.now()
    while menus.ACTIVE.is_file() and menus.now() - started < 360_000_000:
        if menus.load(menus.ACTIVE) != owner:
            raise RuntimeError("Run changed during capture")
        browser = menus.load(directory / "browser.json")
        if browser["run"] != run or browser["source"] != profile():
            raise RuntimeError("Unexpected BrowserFpk source")
        if not browser["running"]:
            break
        if browser["active"] != "Audio" or browser.get("menu_waiting"):
            time.sleep(0.35)
            continue
        fpk = menus.load(root / "fpk.json")
        control, raw = menus.capture(root, started, None)
        if (
            control
            and menus.paired(fpk, "Audio", menus.now())
            and control["meta"]["sha256"] not in seen
        ):
            control.update(fpk=fpk, browser_screen=browser["screen"])
            path = controls / f"sample-{control['meta']['frame']:06}"
            with path.with_suffix(".png").open("xb") as out:
                Image.frombytes("RGB", (1920, 720), raw, "raw", "BGRX").save(
                    out, "PNG", compress_level=1
                )
            with path.with_suffix(".json").open("x") as out:
                json.dump(control, out)
            seen.add(control["meta"]["sha256"])
            if len(seen) == 120:
                break
        time.sleep(0.68)
    print(f"{run}: saved {len(seen)} distinct Audio samples for offline verification")
    return len(seen)


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("run", metavar="L123")
    raise SystemExit(not capture(parser.parse_args().run))
