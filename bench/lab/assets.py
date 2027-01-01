"""Rebuild the read-only P3853 display resources from the local bench and stock archive."""
import hashlib
import json
import mmap
import os
from pathlib import Path
import stat
import sys
import tempfile

import libarchive
from kaitaistruct import KaitaiStream
from tffsmount.interface import TFFS

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "source/tools"))
from mmi_ramdisk import copy_tree, record
from mmi_web import index_files

OUT = ROOT / ".local-mmi/linux/assets"
HMI = "Data/HmiRes.UI_CL35_MIB3H_AU_ER_G4x_2201800PROD/0/hmi_ui_res.img"
HMI_SHA = "e25bf461aa935c29e0ed021e534ca2952d399b20fedc7e260ce0aad97ac4c67b"
MANAGER = "mcp/usr/bin/mcp_displaymanager"
MANAGER_SHA = "93a552861bdba98a9c093658c468452ae5d8ce6b475f3533a73fd10af0010a63"


def newc_entries(image):
    offset = 0
    while offset < len(image):
        if image[offset] == 0:
            offset += 1
            continue
        h = image[offset:offset+110]
        if len(h) != 110 or h[:6] not in (b"070701", b"070702"):
            raise ValueError(f"Bad newc header at {offset}")
        mode, size, namesize = (int(h[i:i+8], 16) for i in (14, 54, 94))
        if not 0 < namesize <= 4096:
            raise ValueError("Invalid newc path")
        name = image[offset+110:offset+109+namesize].decode().removeprefix("./")
        begin = (offset+110+namesize+3) & ~3
        offset = (begin+size+3) & ~3
        if begin+size > len(image) or ".." in name.split("/"):
            raise ValueError(f"Invalid entry at {begin}")
        if stat.S_ISREG(mode):
            yield name, begin, size


def extract_ui(target):
    archive, = (ROOT / "firmware-stock").glob("MHI3_ER_AU_P3853_*.7z")
    with libarchive.file_reader(str(archive)) as entries:
        for item in entries:
            if item.pathname.replace("\\", "/").endswith(HMI):
                digest = hashlib.sha256()
                with target.open("xb") as output:
                    for block in item.get_blocks():
                        digest.update(block)
                        output.write(block)
                if digest.hexdigest() != HMI_SHA:
                    raise ValueError("Unexpected UI volume")
                return
    raise FileNotFoundError(HMI)


def build():
    os.umask(0o077)
    OUT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=OUT) as tmp:
        tmp = Path(tmp)
        manager = tmp / "mcp_displaymanager"
        image = tmp / "ui.img"
        display = tmp / "display.cpio"
        with (ROOT / ".local-mmi/paired/radio.cpio").open("rb") as src, \
                mmap.mmap(src.fileno(), 0, access=mmap.ACCESS_READ) as data, display.open("xb") as out:
            entries = {name: (p, size) for name, p, size in newc_entries(data)}
            pos, size = entries[MANAGER]
            binary = data[pos:pos+size]
            if hashlib.sha256(binary).hexdigest() != MANAGER_SHA:
                raise ValueError("Unexpected DisplayManager")
            manager.write_bytes(binary)
            for name, (pos, size) in sorted(entries.items()):
                if name.startswith("ivi/opt/hmi/ui/app/"):
                    record(out, name[4:], 0o100444, data[pos:pos+size])
            extract_ui(image)
            with image.open("rb") as src_image:
                fs = TFFS(KaitaiStream(src_image))
                copy_tree(out, fs, fs.root, "mnt/hmi_ui_res")
            record(out, "TRAILER!!!", 0)
        with display.open("rb") as src:
            app = set()
            files = index_files(src, app)
            if "/index.html" not in app or len(files) < 6900:
                raise ValueError(f"Incomplete P3853 display ({len(files)}, {len(app)})")
            src.seek(0)
            digest = hashlib.file_digest(src, "sha256").hexdigest()
        info = dict(files=len(files), app=len(app), display=digest, manager=MANAGER_SHA, image=HMI_SHA)
        for item in (manager, display):
            item.chmod(0o400)
            item.replace(OUT / item.name)
        (OUT / "display.json").write_text(json.dumps(info, indent=2) + "\n")
        print(json.dumps(info))


if __name__ == "__main__":
    build()
