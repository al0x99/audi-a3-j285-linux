#!/usr/bin/env python3
"""Boot a one-use P3853 guest with stock ASI programs and no external network."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
import arm
import overlay
import smartphone
from asi_cell import offline_cell

BASE = arm.LOCAL / "paired/radio.cpio"
ROOT = smartphone.BUNDLE / "probes"
OBSERVER = Path(__file__).with_name("asi_observe.sh")
BOOT = b"""#!/bin/sh
[ -c /dev/null ] || /bin/busybox mknod /dev/null c 1 3
/bin/sh /asi-observe @program@ &
exec /init "$@"
"""


def command(image):
    cmd = arm.mmi_command(2, image)
    cmd[cmd.index("-netdev") + 1] = "hubport,id=private,hubid=0"
    cmd[-1] = cmd[-1].replace("rdinit=/init ", "rdinit=/phone-boot ")
    if ("rdinit=/phone-boot " not in cmd[-1] or "hostfwd" in " ".join(cmd)
            or cmd.count("-netdev") != 1 or cmd.count("-drive") != 1
            or "readonly=on" not in cmd[cmd.index("-drive") + 1]):
        raise ValueError("Unexpected laboratory command")
    return cmd


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("label", type=str)
    parser.add_argument("program", choices=["supervisor", *smartphone.PROCESSES])
    parser.add_argument("--ooc-sys", type=Path, help="Run the original SYS OOC in this offline guest before gal")
    args = parser.parse_args()
    offline_cell()
    if not re.fullmatch(r"[a-z0-9_-]{1,48}", args.label):
        parser.error("Use a short, lowercase run name")
    if args.ooc_sys and args.program != "gal":
        parser.error("The OOC study is limited to gal")
    os.umask(0o077)
    result = ROOT / args.label
    result.mkdir(parents=True, exist_ok=False)
    layer = smartphone.layer("/asi-boot") + overlay.pack([
        ("asi-boot", 0o100700, BOOT.replace(b"@program@", args.program.encode())),
        ("asi-observe", 0o100700, OBSERVER.read_bytes()), ("TRAILER!!!", 0, b"")])
    if args.ooc_sys:
        import asi_ooc
        layer += asi_ooc.layer(args.ooc_sys, result)
    with tempfile.TemporaryDirectory(prefix="tmp-", dir=ROOT) as folder:
        image = Path(folder) / "probe.cpio"
        shutil.copyfile(BASE, image)
        if arm.sha256(image) != "b73253e2ae054a04cfda8c927f17d082524d73564e4c1d1ed0279fd0b9c18370":
            raise ValueError("Unexpected base ramdisk")
        with image.open("ab") as out:
            out.write(layer)
        cmd = command(image)
        metadata = dict(program=args.program, start_utc=time.strftime("%FT%TZ", time.gmtime()),
                        command=cmd, sha256={str(x.name):arm.sha256(x) for x in
                            [Path(__file__), OBSERVER, Path(smartphone.__file__), smartphone.BUNDLE / "originals.cpio",
                             arm.LOCAL / "linux-jammy", arm.LOCAL / "paired/media.img", Path(cmd[0])]})
        metadata["sha256"]["overlay"] = hashlib.sha256(layer).hexdigest()
        meta = result / "run.json"
        meta.write_text(json.dumps(metadata, indent=2))
        with (result / "serial.log").open("xb") as log:
            start = time.monotonic()
            proc = subprocess.Popen(cmd, cwd=folder, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
            try:
                proc.wait(timeout=420)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=15)
                metadata.update(exit_code=proc.returncode, elapsed_s=round(time.monotonic()-start, 2))
                meta.write_text(json.dumps(metadata, indent=2))
        print(result, metadata["exit_code"], metadata["elapsed_s"])
        if proc.returncode or b"ASI done " not in (result / "serial.log").read_bytes():
            raise SystemExit("Incomplete guest run")


if __name__ == "__main__":
    main()
