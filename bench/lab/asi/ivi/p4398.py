"""Read the P4398 C3 runtime libraries without mounting an archive on the host."""
from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat
import subprocess

from iap2_probe import check


VOLUMES = Path(os.environ["A3_P4398_VOLUMES"]).resolve(strict=True)
DIGESTS = {
    "9_ivi_root_C3.img": "d41037e30eff5564906cebe356108cb41d7cf86786a278d978985d447a74c052",
    "9_opt_ivi_C3.img": "940d9552bef5bc87f122ef2bac822eecb904503d31daf5b855a5b6bc8b6e3a1b",
    "9_sys_root_C3.img": "bacece3de837c17e821232c1ccb8e7b29e56502c5c453e8cf452e12f1cbc3d3a",
    "9_ivi_lgpl_C3.img": "444aef40953dfeb54839ac74bef0b73e5c62025516437cc533679a4194e8bc50",
    "9_sys_lgpl_C3.img": "76a6ec5c629cb72d8537e34cbc1526140c220b0aa8f14313dea4957913769c26",
}


@dataclass(frozen=True)
class Entry:
    name: str
    mode: int
    uid: int
    gid: int
    size: int

    @property
    def type(self):
        return self

    @property
    def is_dir(self):
        return stat.S_ISDIR(self.mode)

    @property
    def is_regular(self):
        return stat.S_ISREG(self.mode)

    @property
    def is_symlink(self):
        return stat.S_ISLNK(self.mode)


class Libraries:
    """Supply the guest's /gpl/lib to the existing read-only dependency walker."""

    def __init__(self, node):
        check(node in ("sys", "ivi"), "Unexpected node")
        self.image = VOLUMES / f"9_{node}_lgpl_C3.img"
        self.entries = {}
        for line in self._read("ls -p /lib").decode().splitlines():
            if not line:
                continue
            _, inode, mode, uid, gid, name, size, _ = line.split("/")
            if name == ".." or int(inode) == 0:
                continue
            check(re.fullmatch(r"[A-Za-z0-9._+-]+", name), "Unexpected library name")
            check(name not in self.entries, "Repeated directory entry")
            self.entries[name] = Entry(name, int(mode, 8), int(uid), int(gid), int(size or 0))

    def _read(self, request):
        result = subprocess.run(["/usr/sbin/debugfs", "-R", request, str(self.image)],
                                capture_output=True, check=True, env={"LC_ALL": "C"}, timeout=10)
        check(result.stdout, "Missing ext volume entry")
        return result.stdout

    def get_dir_entry_from_path(self, path):
        return self.entries.get(str(path))

    def read_file(self, ent):
        check(ent.is_regular and 0 < ent.size <= 25 * 1024**2, "Unexpected library")
        blob = self._read("cat /lib/" + ent.name)
        check(len(blob) == ent.size, ent.name)
        return blob

    def read_link(self, ent):
        check(ent.is_symlink, "Expected a library link")
        raw = self._read("stat /lib/" + ent.name)
        target = re.search(rb'^Fast link dest: "([A-Za-z0-9._+-]+)"$', raw, re.M)
        check(target and len(target[1]) == ent.size and target[1].decode() in self.entries,
              "Expected an in-directory library link")
        return target[1]
