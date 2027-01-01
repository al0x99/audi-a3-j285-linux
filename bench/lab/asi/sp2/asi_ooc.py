"""Install the stock P3853 SYS OOC in its own root inside the private guest."""
import hashlib
import json
from pathlib import Path, PurePosixPath
import re

from bench import sha256
import overlay
import smartphone

SYS_BODY = "91c660da87b2042ce691d20b6b394c4616fd3e0bd529ea4f300fae746e6676ab"
OOC = "04fcedddee282eb7164f057cb993a37c48b8be79733a3692e802c488e1a2cd48"
SCRIPT = Path(__file__).with_suffix(".sh")


def layer(image, result):
    if sha256(image) != SYS_BODY:
        raise ValueError("Expected the extracted P3853 C3 SYS root")
    volume = smartphone.Volume(image)
    ooc = volume.read("usr/bin/ooc")
    if hashlib.sha256(ooc).hexdigest() != OOC:
        raise ValueError("Unexpected SYS application")
    stock = smartphone.clean(volume.read("etc/eso/framework.json").decode())
    _, config = smartphone.bundle()
    lab = json.loads(config["framework"])
    row, = (r for r in lab["procs"] if r["id"] == 101)
    entry, = (r for r in stock["procs"] if r["id"] == 101)
    if row["name"] != "ooc" or row["exec"] is not None or entry["name"] != "ooc" or entry["node"] != "sys":
        raise ValueError("Expected the unused OOC route and SYS provider")
    # Keep the application ID, name and SYS local endpoint on the lab's single node.
    row.update(node="mmx", transport={"comm": {"mmx": entry["transport"]["comm"]["sys"]}})
    framework = json.dumps(lab).encode()
    tracing = smartphone.clean(config["tracing"])
    tracing["client"]["ooc"] = tracing["client"]["gal"]
    files = [("app/framework-native.json", 0o100644, framework),
             ("asi-ooc", 0o100700, SCRIPT.read_bytes()),
             ("asys", 0o40755, b"")]
    for folder in ("usr", "usr/bin", "gpl", "etc", "etc/eso", "etc/enforcer", "etc/enforcer/apparmor"):
        files.append(("asys/" + folder, 0o40755, b""))
    # Same loader and libraries as on the SYS node. Copy the original launcher
    # profiles as opaque files. The ASI guest and all binaries remain unchanged.
    for folder in ("lib", "usr/lib", "gpl/lib"):
        files.append(("asys/" + folder, 0o40755, b""))
        fs = volume.fs
        for name, item in fs.read_dir(fs.get_dir_entry_from_path(PurePosixPath(folder))):
            if not re.fullmatch(r"(?:lib|ld-)[a-zA-Z0-9.+_-]+", name):
                continue
            path = f"asys/{folder}/{name}"
            if item.type.is_regular:
                files.append((path, 0o100755, fs.read_file(item)))
            elif item.type.is_symlink:
                files.append((path, 0o120777, fs.read_link(item)))
    for path in ("usr/bin/enforcer", "usr/bin/ooc", "etc/ld.so.cache", "etc/ld.so.conf", "etc/passwd",
                 "etc/group", "etc/enforcer/ooc.json", "etc/enforcer/apparmor/ooc"):
        files.append(("asys/" + path, 0o100755 if path.startswith("usr/") else 0o100644, volume.read(path)))
    files += [("asys/etc/eso/framework.json", 0o100644, framework),
              ("asys/etc/eso/tracing.json", 0o100644, json.dumps(tracing).encode()),
              ("TRAILER!!!", 0, b"")]
    data = overlay.pack(files)
    (result / "ooc.json").write_text(json.dumps(dict(
        sys_body=SYS_BODY, ooc=OOC, script=sha256(SCRIPT), builder=sha256(Path(__file__)),
        route=row, entries=len(files), layer=hashlib.sha256(data).hexdigest()), indent=2))
    return data
