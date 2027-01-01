"""Build a disposable QEMU initramfs from the extracted P3853 IVI images."""
import os
import zlib
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "firmware-extracted/Data"
LOCAL = ROOT / ".local-mmi"
IMAGES = Path(os.environ.get("MMI_IMAGES", "/tmp"))


def record(out, name, mode, data=b"", uid=0, gid=0):
    # Linux newc, one inode per entry. Never materialize guest links on the Mac.
    name = name.encode() + b"\0"
    fields = (out.tell() // 4 + 1, mode, uid, gid, 1, 0, len(data),
              0, 0, 0, 0, len(name), 0)
    out.write(b"070701" + b"".join(b"%08x" % x for x in fields) + name)
    out.write(b"\0" * (-out.tell() % 4))
    out.write(data)
    out.write(b"\0" * (-out.tell() % 4))


def copy_tree(out, fs, directory, parent):
    for name, entry in fs.read_dir(directory):
        if name in (".", "..", "$TFFS_Indirect_Inodes"):
            continue
        if not name or "/" in name or "\0" in name:
            raise ValueError("Invalid image entry")
        path = f"{parent}/{name}" if parent else name
        if path in {"init", "etc/init.d", "etc/rc.d", "etc/ssh", "etc/shadow",
                    "etc/gshadow", "usr/sbin/sshd", "etc/dropbear", "home/root/.ssh"}:
            continue
        if parent == "opt" and name not in ("hmi", "java", "esofw", "browser"):
            continue
        if entry.is_dir:
            data = b""
        elif entry.type.is_symlink:
            data = fs.read_link(entry)
        elif entry.type.is_regular:
            data = fs.read_file(entry)
        else:
            continue
        record(out, path, entry.type.mode & ~0o6000, data, entry.uid, entry.gid)
        if entry.is_dir:
            copy_tree(out, fs, entry, path)


def build(out):
    from kaitaistruct import KaitaiStream
    from tffsmount.interface import TFFS

    volumes = [
        ("root_ivi", "ivi_root", 0x7F5FCFCA, ""),
        ("opt_ivi", "opt_ivi", 0x8430FB32, "opt"),
    ]
    if (IMAGES / "sys_root.img").is_file():
        volumes.append(("root_sys", "sys_root", 0xF9C6500D, "opt/persistence"))
    for kind, stem, expected, parent in volumes:
        # Match the stock archive entries, including their original SWUP headers.
        with next(DATA.glob(f"MMX3.fs_{kind}_*/9/{stem}_C3.img.swup")).open("rb") as src:
            crc = zlib.crc32(src.read(128))
        with (IMAGES / (stem + ".img")).open("rb") as src:
            for chunk in iter(lambda: src.read(1024 * 1024), b""):
                crc = zlib.crc32(chunk, crc)
            if crc != expected:
                raise ValueError(f"{stem}: unexpected P3853 image")
            src.seek(0)
            fs = TFFS(KaitaiStream(src))
            if kind == "root_sys":
                record(out, parent, 0o40755)
                for path in ("usr/bin/persistenceTNG_mibhigh", "etc/eso/persistence.json"):
                    source = PurePosixPath(path)
                    entry = fs.get_dir_entry_from_path(source)
                    if entry is None or not entry.type.is_regular:
                        raise FileNotFoundError(path)
                    record(out, f"{parent}/{source.name}", entry.type.mode & ~0o6000,
                           fs.read_file(entry), entry.uid, entry.gid)
                continue
            copy_tree(out, fs, fs.root, parent)
            if kind == "opt_ivi":
                for path in ("audio", "audio/bin", "audio/bin/audioProc", "audio/etc",
                             "audio/etc/audio.json", "audio/share", "audio/share/Wavefiles"):
                    entry = fs.get_dir_entry_from_path(PurePosixPath(path))
                    if entry is None:
                        raise FileNotFoundError(path)
                    data = fs.read_file(entry) if entry.type.is_regular else b""
                    record(out, "opt/" + path, entry.type.mode & ~0o6000, data, entry.uid, entry.gid)
                    if path == "audio/share/Wavefiles":
                        copy_tree(out, fs, entry, "opt/" + path)
    with next(DATA.glob("HmiRes.UI_*/0/hmi_ui_res.img")).open("rb") as src:
        fs = TFFS(KaitaiStream(src))
        copy_tree(out, fs, fs.root, "mnt/hmi_ui_res")
    record(out, "init", 0o100755, Path(__file__).with_name("mmi_init.sh").read_bytes())
    record(out, "TRAILER!!!", 0)


if __name__ == "__main__":
    os.umask(0o077)
    LOCAL.mkdir(exist_ok=True)
    tmp = LOCAL / "ivi.cpio.tmp"
    try:
        with tmp.open("wb") as out:
            build(out)
        tmp.replace(LOCAL / "ivi.cpio")
    finally:
        tmp.unlink(missing_ok=True)
