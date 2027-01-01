"""Read-only comparison of P3853 SYS startup with the archived ASI101 guest."""
from functools import lru_cache
import mmap
import os
from pathlib import PurePosixPath
import posixpath
import re
import subprocess

from asi_ooc import SYS_BODY
from assets import newc_entries
from bench import sha256
from smartphone import BODIES, Volume, clean


def check_libraries(volume):
    """Resolve DT_NEEDED by name in the three SYS library directories copied by ASI101."""
    fs = volume.fs
    dirs = volume.read("etc/ld.so.conf").decode().split()
    if dirs != ["/lib", "/usr/lib", "/gpl/lib"]:
        raise ValueError("Unexpected SYS search path")

    def resolve(name):
        for folder in dirs:
            path = posixpath.join(folder, name)
            entry = fs.get_dir_entry_from_path(PurePosixPath(path.lstrip("/")))
            if not entry:
                continue
            while entry.type.is_symlink:
                link = fs.read_link(entry).decode()
                path = posixpath.normpath(posixpath.join(posixpath.dirname(path), link))
                entry = fs.get_dir_entry_from_path(PurePosixPath(path.lstrip("/")))
            if entry.type.is_regular and posixpath.dirname(path) in dirs:
                return path.lstrip("/")
        raise ValueError(f"Unresolved SYS dependency {name}")

    @lru_cache(maxsize=None)
    def dynamic(path):
        blob = volume.read(path)
        fd = os.memfd_create("asi-sys")
        try:
            if os.write(fd, blob) != len(blob):
                raise IOError(path)
            text = subprocess.check_output(["readelf", "-l", "-d", f"/proc/self/fd/{fd}"],
                                           text=True, pass_fds=(fd,), env=dict(os.environ, LC_ALL="C"))
        finally:
            os.close(fd)
        return text

    for app, count in (("enforcer", 13), ("ooc", 38)):
        todo, libs = ["usr/bin/" + app], set()
        loader = re.search(r"Requesting program interpreter:\s*([^\]]+)", dynamic(todo[0]))
        if not loader or resolve(loader[1]) != "gpl/lib/ld-2.26.so":
            raise ValueError(f"Unexpected {app} loader")
        while todo:
            for name in re.findall(r"\(NEEDED\).*?\[(.*?)\]", dynamic(todo.pop())):
                if name not in libs:
                    todo.append(resolve(name))
                    libs.add(name)
        if len(libs) != count:
            raise ValueError(f"Unexpected {app} dependency count")
        print(f"SYS {app}: {loader[1]} -> /gpl/lib/ld-2.26.so, {len(libs)} ELF dependencies resolved by name.")


def inspect(volumes, base, kernel_hash):
    sys_path = volumes / "9_sys_root_C3.img"
    ivi_path = volumes / "9_ivi_root_C3.img"
    kernel, ramdisk = base / "linux-jammy", base / "paired/radio.cpio"
    if sha256(sys_path) != SYS_BODY or sha256(ivi_path) != BODIES["ivi_root"]:
        raise ValueError("Expected the original extracted P3853 C3 volumes")
    if (sha256(kernel) != kernel_hash or
            sha256(ramdisk) != "b73253e2ae054a04cfda8c927f17d082524d73564e4c1d1ed0279fd0b9c18370"):
        raise ValueError("Unexpected ASI101 kernel or base ramdisk")
    system, ivi = Volume(sys_path), Volume(ivi_path)
    check_libraries(system)
    for volume, script, line, node, number, name in (
            (system, "sbin/init", 296, "sys", 101, "ooc"), (ivi, "etc/rc.d/90_apps", 15, "ivi", 105, "oocl")):
        rows = clean(volume.read("etc/eso/framework.json").decode())["procs"]
        row, = (r for r in rows if r["id"] == number)
        command = volume.read(script).decode().splitlines()[line - 1].strip()
        if (row["node"] != node or row["name"] != name or row["exec"] is not None
                or row["transport"]["comm"][node]["local"]["path"] != name
                or command != f'echo "/usr/bin/{name}" >/tmp/enforcerd'):
            raise ValueError(f"Unexpected {name} service startup")
        print(f"{node.upper()} {number} /{script}:{line} -> enforcerd, /usr/bin/{name} without arguments.")

    path = "lib/modules/4.4.36/extra/pmnotify.ko"
    if system.read("sbin/init").decode().splitlines()[294].strip() != f'/sbin/esoinsmod /{path} "" #needed for ooc':
        raise ValueError("Missing OOC driver prerequisite in SYS init")
    module, image = system.read(path), kernel.read_bytes()
    abi = re.search(rb"\x00vermagic=(\S+)", module)
    release = re.search(rb"Linux version (\S+)", image)
    if (not abi or not release or abi[1] == release[1] or b"aptiv,pmnotify" not in module
            or b"\0pminf\0" not in module or b"/dev/pminf\0" not in system.read("usr/bin/ooc")
            or b"pmnotify" in image):
        raise ValueError("Expected the known SYS driver and ASI101 kernel mismatch")
    with ramdisk.open("rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as data:
        if any("pmnotify" in path for path, _, _ in newc_entries(data)):
            raise ValueError("Unexpected pmnotify file in base ramdisk")
    print(f"Verified missing prerequisite: SYS /sbin/init:295 requires pmnotify for {abi[1].decode()} "
          f"(/dev/pminf). ASI101 uses {release[1].decode()}. Launcher exit 1 remains unattributed.")
