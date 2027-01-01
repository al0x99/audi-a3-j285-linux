#!/usr/bin/env python3
"""Read the USB capabilities of the paired P3853 guest. No device passthrough."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time

import arm
import asi_probe
from asi_cell import offline_cell
import overlay


PINS = {
    "linux-jammy": "75b6003ed539bc2cd916f2a4a16585e40017c36ac47902bc8cc7e2b1a35f6dea",
    "paired/radio.cpio": "b73253e2ae054a04cfda8c927f17d082524d73564e4c1d1ed0279fd0b9c18370",
    "paired/media.img": "2a25152ba1a3f9ca6ae7bbcf1a463f7b0efb130c61c4960c661aa9afbd73bfca",
    "qemu-arm/qemu-system-aarch64": "d189269bdb2906229bd03ae3d4aa074c6d0a6d14b258ffdd546cdc0878d5aecb",
}

BOOT = b"""#!/bin/sh
[ -c /dev/null ] || /bin/busybox mknod /dev/null c 1 3
/bin/sh /usb-observe &
exec /init "$@"
"""

OBSERVE = b"""#!/bin/sh
export PATH=/bin
bb=/bin/busybox
for i in $($bb seq 1 100); do
    [ -e /sys/class/block/sda ] && [ -f /tmp/servicemgrmibhigh.log ] && break
    $bb sleep 1
done
for i in 1 2; do
    $bb sleep 3
    read -r up rest </proc/uptime
    echo "USB pass=$i uptime=$up linux=$($bb uname -r)"
    for path in /sys/class/block/sda /sys/class/udc /sys/class/udc/dabr_udc.0 \
                /sys/class/usb_role /sys/devices/platform/dabr_udc.0/gadget/bhoststate \
                /sys/bus/usb/drivers/dabridge/bridgeport /sys/kernel/config/usb_gadget \
                /sys/module/usb_f_ncm /sys/module/libcomposite /sys/class/net/carplay0 \
                /opt/iap2/bin/iap2connectionmanager /opt/iap2/etc/extdevconfig.json; do
        if [ -e "$path" ]; then present=1; else present=0; fi
        echo "USB path=$path present=$present"
    done
    for item in /sys/class/udc/* /sys/class/usb_role/* /sys/bus/usb/devices/*/driver; do
        [ -e "$item" ] && echo "USB entry=$item driver=$($bb readlink "$item")"
    done
    for item in /sys/bus/usb/devices/*/idVendor; do
        [ -f "$item" ] || continue
        read -r vid <"$item"
        read -r pid <"${item%/*}/idProduct"
        echo "USB device=$vid:$pid"
    done
done
echo "USB done"
$bb poweroff -f
"""


def main():
    offline_cell()
    result = arm.LINUX / "qa" / "usb-role"
    result.mkdir(parents=True, exist_ok=False)
    for name, digest in PINS.items():
        if arm.sha256(arm.LOCAL / name) != digest:
            raise ValueError(f"Unexpected {name}")
    segment = overlay.pack([("phone-boot", 0o100700, BOOT), ("usb-observe", 0o100700, OBSERVE),
                            ("TRAILER!!!", 0, b"")])
    with tempfile.TemporaryDirectory(dir=result) as folder:
        image = Path(folder) / "probe.cpio"
        shutil.copyfile(asi_probe.BASE, image)
        with image.open("ab") as stream:
            stream.write(segment)
        command = asi_probe.command(image)
        if any(s in " ".join(command) for s in ("usb-host", "usb-redir", "usbip")):
            raise ValueError("This test requires a virtual USB stick only")
        devices = subprocess.check_output([command[0], "-device", "help"], text=True).splitlines()
        info = dict(cell=os.environ["A3_CELL"], host=socket.gethostname(), command=command, sha256=PINS,
                    start_utc=time.strftime("%FT%TZ", time.gmtime()), source=arm.sha256(Path(__file__)),
                    observer=hashlib.sha256(segment).hexdigest(),
                    usb_models=[s for s in devices if any(k in s.lower() for k in ("usb", "xhci", "udc", "dwc"))])
        log = result / "serial.log"
        start = time.monotonic()
        with log.open("xb") as out:
            proc = subprocess.Popen(command, cwd=folder, stdin=subprocess.DEVNULL, stdout=out,
                                    stderr=subprocess.STDOUT)
            try:
                proc.wait(timeout=210)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=15)
                info.update(pid=proc.pid, exit_code=proc.returncode, elapsed_s=round(time.monotonic() - start, 3))
                info["log_sha256"] = arm.sha256(log)
                (result / "run.json").write_text(json.dumps(info, indent=2) + "\n")
        rows = [s for s in log.read_text(errors="replace").splitlines() if s.startswith("USB ")]
        if (proc.returncode or not rows or rows[-1] != "USB done"
                or rows.count("USB path=/sys/class/block/sda present=1") != 2
                or sum(s.startswith("USB pass=") for s in rows) != 2):
            raise RuntimeError(f"Incomplete USB observation in {log}")
        print(json.dumps({k: info[k] for k in ("cell", "host", "pid", "start_utc", "exit_code")}))
        print("\n".join(dict.fromkeys(rows)))


if __name__ == "__main__":
    main()
