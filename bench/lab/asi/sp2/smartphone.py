#!/usr/bin/env python3
"""Build a private, cold-boot ASI layer from the user's unmodified P3853.

Skip the ssl directory. Keep only the three original ASI process entries
in the lab configuration. No phone, licence or authenticator is simulated.
"""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import tempfile

from bench import LINUX, LOCAL, sha256
import overlay

BUNDLE = LINUX / "smartphone"
SEGMENT = "66777e652ffe28eba61cf7c765278060b3002ce1c920ab6d66ab0e5199404db7"
SETTINGS = "d89d1331ff574ecc1e811d40bf89438813956ef5a07db4f90f04d6c61dca859b"
VOLUMES = {"opt_ivi": "d3e076a8724a5d8c895ff70524161cf917389283260b714e72ba54b495e05713",
           "ivi_root": "142599274c7b4b86e552b960d0d0ca0893a3b41e3380cd4bf140f200b9b864f8"}
BODIES = {"opt_ivi": "07bb55ef296bbda47e97843944a0d6e62406552bb46ec2e3e5c1e64207a0f4ad",
          "ivi_root": "5291fa166af78eae3faa1cd04ee74c5a46c7132b019ed4ad86f15b8eed59dd4f"}
PROGRAMS = {
    "ivi/opt/smartphone_integration/bin/smartphone_integrator":
        "96fcb07f77d16e4d9f384d5e303516319e9870ebe08a2060b2959946802ca130",
    "ivi/opt/smartphone_integration/bin/dio_manager":
        "0d22e6588a4864cde9a7829f06f7ca95f2ca805ede9abec7bdd6a84a7be8cffe",
    "ivi/opt/smartphone_integration/bin/gal":
        "7ea922e20bfde0bc6752f60b00b695761ead40fa7a5015c38dfc860d207c44f9"}
# IVI assigns 375 to iap2connectionmanager. The PC bench already uses that
# number for scon_audioProc. Only the three matching ASI IDs belong here.
PROFILES = {"smartphone_integrator": "smartphone", "gal": "androidauto", "dio_manager": "carplay"}
PROCESSES = tuple(PROFILES)
# Folders already in the paired ramdisk, outside the root that the original supervisor uses.
SHARED = ("iap2", "cinemo")


def clean(text):
    """The configuration files of the firmware allow comments."""
    return json.loads(re.sub(r'("(?:\\.|[^"\\])*")|(?:#[^\n]*|//[^\n]*|/\*[\s\S]*?\*/)', lambda m: m[1] or "", text))


class Volume:
    def __init__(self, path):
        from kaitaistruct import KaitaiStream
        from tffsmount.interface import TFFS
        self.fs = TFFS(KaitaiStream(path.open("rb")))

    def read(self, path):
        entry = self.fs.get_dir_entry_from_path(PurePosixPath(path))
        if entry is None or not entry.type.is_regular:
            raise FileNotFoundError(path)
        return self.fs.read_file(entry)

    def tree(self, path):
        for name, entry in self.fs.read_dir(self.fs.get_dir_entry_from_path(PurePosixPath(path))):
            if name in (".", "..", "$TFFS_Indirect_Inodes", "ssl") or name.endswith(".test"):
                continue
            if entry.is_dir:
                yield f"{path}/{name}", 0o40755, b""
                yield from self.tree(f"{path}/{name}")
            elif entry.type.is_regular:
                yield f"{path}/{name}", 0o100000 | entry.type.mode & 0o755, self.fs.read_file(entry)


def volumes(archive, folder):
    if archive.is_dir():
        images = [archive / f"9_{name}_C3.img" for name in BODIES]
        if any(sha256(img) != expected for img, expected in zip(images, BODIES.values())):
            raise ValueError("Unexpected extracted C3 volume")
        return tuple(map(Volume, images))
    import libarchive
    pattern = re.compile(r"Data/MMX3\.fs_(?:opt|root)_ivi_[^/]*/9/(opt_ivi|ivi_root)_C3\.img\.swup")
    with libarchive.file_reader(str(archive)) as entries:
        for item in entries:
            match = pattern.fullmatch(item.pathname)
            if not match:
                continue
            digest, header = hashlib.sha256(), 128
            with (folder / match[1]).open("xb") as out:
                for block in item.get_blocks(1 << 20):
                    digest.update(block)
                    out.write(block[header:])
                    header = max(0, header - len(block))
            if digest.hexdigest() != VOLUMES[match[1]]:
                raise ValueError(f"Unexpected P3853 volume {match[1]}")
    return Volume(folder / "opt_ivi"), Volume(folder / "ivi_root")


def laboratory(framework, passwd, group):
    """Configuration of the laboratory: names and values from the original files, one common node."""
    from assets import newc_entries
    import mmap
    base = {}
    with (LOCAL / "paired/radio.cpio").open("rb") as src, mmap.mmap(src.fileno(), 0, access=mmap.ACCESS_READ) as ram:
        for path, start, size in newc_entries(ram):
            if path in ("app/framework-native.json", "app/config/tracing.json", "etc/passwd", "etc/group"):
                base[path] = ram[start:start + size].decode()
    bench = json.loads(base["app/framework-native.json"])
    original = {p["name"]: p for p in framework["procs"]}
    for name in PROCESSES:
        process = dict(original[name], node="mmx")
        process["transport"] = {"comm": {"mmx": process["transport"]["comm"]["ivi"]}}
        kept = [p for p in bench["procs"] if p["id"] == process["id"]]
        if any(p["name"] != name for p in kept):
            raise ValueError(f"Process number {process['id']} belongs to {kept[0]['name']}")
        bench["procs"] = [p for p in bench["procs"] if p["id"] != process["id"]] + [process]
    # Same console output that mmi_native.sh enables for KombiSync. Nothing else changes in the log.
    console = "".join(
        f'"{name}":{{"enabled":true,"levels":{{"channel":{{"*":"info"}}}},"backends":{{"ConsoleBackend":'
        f'{{"enabled":true,"levels":{{"channel":{{"*":"info"}}}}}}}}}},\n' for name in PROCESSES)
    tracing, found = re.subn(r'\t\t"smartphone_integrator": \{.*?\n\t\t\},\n', lambda m: console,
                             base["app/config/tracing.json"], count=1, flags=re.S)
    if found != 1:
        raise ValueError("Unexpected tracing configuration")
    clean(tracing)
    accounts = "".join(line + "\n" for line in passwd.splitlines()
                       if line.split(":")[0] in ("smartphone", "gal", "carplay", "iap2"))
    groups = "".join(line + "\n" for line in group.splitlines()
                     if line.split(":")[0] in ("logbuf", "smartphone", "gal", "carplay", "iap2"))
    return dict(framework=json.dumps(bench), tracing=tracing, accounts=accounts, groups=groups,
                passwd=base["etc/passwd"] + accounts, group=base["etc/group"] + groups)


# PID 1 shares two folders with the root of the original supervisor, then hands off as before.
BOOT = b"""#!/bin/sh
for name in iap2 cinemo; do /bin/busybox mount -o bind /opt/$name /ivi/opt/$name; done
exec @next@ "$@"
"""


def prepare(archive):
    BUNDLE.mkdir(mode=0o700, parents=True)
    with tempfile.TemporaryDirectory(prefix="volumes-", dir=BUNDLE) as temp:
        opt, root = volumes(archive, Path(temp))
        files = [("ivi/opt", 0o40755, b""), *((f"ivi/opt/{name}", 0o40755, b"") for name in SHARED)]
        for folder in ("smartphone_integration", "opus"):
            files.append((f"ivi/opt/{folder}", 0o40755, b""))
            files += [("ivi/opt/" + path, mode, data) for path, mode, data in opt.tree(folder)]
        for name, profile in PROFILES.items():
            files += [(f"ivi/etc/enforcer/{name}.json", 0o100644, root.read(f"etc/enforcer/{name}.json")),
                      (f"ivi/etc/enforcer/apparmor/{profile}", 0o100644, root.read(f"etc/enforcer/apparmor/{profile}"))]
        config = laboratory(clean(root.read("etc/eso/framework.json").decode()),
                            root.read("etc/passwd").decode(), root.read("etc/group").decode())
    digests = {path: hashlib.sha256(data).hexdigest() for path, mode, data in files if mode & 0o100000}
    for path, expected in PROGRAMS.items():
        if digests[path] != expected:
            raise ValueError(f"Unexpected original program {path}")
    payload = overlay.pack(files)
    settings = json.dumps(config).encode()
    if hashlib.sha256(payload).hexdigest() != SEGMENT or hashlib.sha256(settings).hexdigest() != SETTINGS:
        raise ValueError("Unexpected ASI segment or lab profile")
    (BUNDLE / "originals.cpio").write_bytes(payload)
    (BUNDLE / "laboratory.json").write_bytes(settings)
    (BUNDLE / "manifest.json").write_text(json.dumps(dict(
        bundle=sha256(BUNDLE / "originals.cpio"), files=digests), indent=1))
    print(f"{len(digests)} original files, {(BUNDLE / 'originals.cpio').stat().st_size} bytes, in {BUNDLE}")


def bundle():
    """The verified segment with the original files and the laboratory configuration."""
    if not (BUNDLE / "manifest.json").is_file():
        raise FileNotFoundError("Run lab/smartphone.py firmware-stock/MHI3_ER_AU_P3853_*.7z first")
    manifest = json.loads((BUNDLE / "manifest.json").read_text())
    data = (BUNDLE / "originals.cpio").read_bytes()
    settings = (BUNDLE / "laboratory.json").read_bytes()
    if (hashlib.sha256(data).hexdigest() != SEGMENT or manifest["bundle"] != SEGMENT
            or hashlib.sha256(settings).hexdigest() != SETTINGS):
        raise ValueError("The smartphone bundle changed, prepare it again")
    return data, json.loads(settings)


def layer(following):
    """Ramdisk segment for a cold boot with rdinit=/phone-boot."""
    data, config = bundle()
    return data + overlay.pack([
        ("app/framework-native.json", 0o100644, config["framework"].encode()),
        ("app/config/tracing.json", 0o100644, config["tracing"].encode()),
        ("etc/passwd", 0o100644, config["passwd"].encode()), ("etc/group", 0o100644, config["group"].encode()),
        ("phone-boot", 0o100700, BOOT.replace(b"@next@", following.encode())), ("TRAILER!!!", 0, b"")])


if __name__ == "__main__":
    from asi_cell import offline_cell
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path, help="Local P3853 archive or SP2 C3 volume directory")
    args = parser.parse_args()
    offline_cell()
    if BUNDLE.exists():
        parser.error("Use a fresh private cell for the cold-boot probes")
    if not args.archive.is_dir() and sha256(args.archive) != "120190042574d7456f05ce0d2af499062723bf6d58837dc359ee52f9f84cfcbb":
        parser.error("Unexpected P3853 archive")
    prepare(args.archive)
