"""Append the original text input service and selected P3853 language resources."""
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import zipfile

from mmi_native import entry, volume
from mmi_ramdisk import DATA, LOCAL, copy_tree, record

TARGET = "mnt/misc1/hwr"
PACKS = {"ALL": ("generated", "mul", "en_US"),
         "ECE": ("it_IT", "en_GB", "de_DE", "audi_navigation/ECE_Latn", "audi_navigation/ECE")}


def resources(out):
    for directory in ("mnt", "mnt/misc1", TARGET, TARGET + "/audi_navigation"):
        record(out, directory, 0o40755)
    count = 0
    for region, folders in PACKS.items():
        root = DATA / f"esohwr.{region}_2.3.2/0"
        manifest = json.loads((root / "installer.txt").read_bytes())
        # Read the stock copy list as data. Ignore all installer actions.
        files = {f["Source"]: f for op in manifest["Operations"]
                 if op["Type"] == "Copy" and op["Destination"] == "/" + TARGET
                 for f in op["Files"]}
        for directory in folders:
            record(out, f"{TARGET}/{directory}", 0o40755)
            pattern = r"[\w.-]+"
            if directory == "audi_navigation/ECE":
                pattern = r"(?:IT-[\w.-]+|ECE-lk-navigation\.(?:street|poi))"
            selected = [s for s in files if re.fullmatch(directory + "/" + pattern + r"\.res", s)]
            if not selected or (root / directory).is_symlink():
                raise ValueError(f"Missing HWR resources for {directory}")
            for name in sorted(selected):
                path = root / name
                item = files[name]
                # The European street vocabulary alone takes over 64 MiB.
                if path.is_symlink() or path.stat().st_size != item["FileSize"] or item["FileSize"] > 80 << 20:
                    raise ValueError(f"Invalid HWR resource: {name}")
                data = path.read_bytes()
                size = 524288
                chunks = [hashlib.sha1(data[i:i + size]).hexdigest() for i in range(0, len(data), size)]
                if item["CheckSumSize"] != size or chunks != item["CheckSum"]:
                    raise ValueError(f"Invalid HWR checksum: {name}")
                record(out, f"{TARGET}/{name}", 0o100644, data)
                count += 1
    print(f"HWR resources verified: {count}", flush=True)


def add_probe(out):
    with tempfile.TemporaryDirectory(dir=LOCAL / "backend") as directory:
        work = Path(directory)
        subprocess.run(["bsdtar", "-xf", LOCAL / "backend/service.cpio",
                        "./app/lib/product-all.jar", "./app/lib/fw_combined.jar"], cwd=work, check=True)
        subprocess.run(["javac", "--release", "8", "-proc:none", "-cp", "app/lib/*", "-d", ".",
                        Path(__file__).with_name("InputProbe.java").resolve()], cwd=work, check=True)
        with zipfile.ZipFile(work / "input.jar", "w") as archive:
            archive.write(work / "InputProbe.class", "InputProbe.class")
        record(out, "app/lib/input.jar", 0o100644, (work / "input.jar").read_bytes())


def append(out, probe):
    with volume("opt_ivi", "opt_ivi", 0x8430FB32) as fs:
        record(out, "opt/hwr", 0o40755)
        copy_tree(out, fs, entry(fs, "hwr"), "opt/hwr")
    resources(out)
    if probe:
        add_probe(out)
    record(out, "TRAILER!!!", 0)


if __name__ == "__main__":
    with Path(sys.argv[1]).open("ab") as stream:
        append(stream, sys.argv[2] == "input")
