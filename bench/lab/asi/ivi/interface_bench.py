"""Serve verified C3 web resources locally to the hybrid BrowserFpk bench."""

import gzip
import hashlib
import json
import mimetypes
import mmap
import os
import re
import socket
import threading
from collections import Counter
from pathlib import Path, PurePosixPath

from kaitaistruct import KaitaiStream
from tffsmount.interface import TFFS

HASHES = {
    "3853": (
        "07bb55ef296bbda47e97843944a0d6e62406552bb46ec2e3e5c1e64207a0f4ad",
        "e25bf461aa935c29e0ed021e534ca2952d399b20fedc7e260ce0aad97ac4c67b",
    ),
    "4398": (
        "940d9552bef5bc87f122ef2bac822eecb904503d31daf5b855a5b6bc8b6e3a1b",
        "fffa4dad1052b86bc777e4a3b4fba4442bfd51863668d8f3d87f3fc917d700d1",
    ),
}
LAB = {"lab.js", "lab.css", "listen.js", "j285.js", "mmi_esel.js"}


def profile():
    version = os.environ["A3_UI_RELEASE"]
    if version not in HASHES:
        raise ValueError(f"Unknown C3 interface: {version}")
    return f"P{version} BrowserFpk / P3853 services"


class PublisherUnavailable(RuntimeError):
    """The selected BrowserFpk publisher cannot supply assets right now."""


class Interface:
    @classmethod
    def for_viewer(cls, linux, run):
        """A supervised boot can host several successive BrowserFpk sessions."""
        legacy = linux / "static-interface.json"
        if not run:
            if any((linux / "runs").glob("*/static-interface.json")):
                raise FileExistsError("Use a fresh bench cell for a standalone session")
            return cls(legacy)
        if not re.fullmatch(r"L[0-9]{3,5}", run):
            raise ValueError("Invalid interface run")
        if legacy.exists():
            raise FileExistsError("Cannot mix standalone and attached sessions")
        interface = cls(linux / "runs" / run / legacy.name)
        interface.report["run"] = run
        return interface

    def __init__(self, log=None):
        if socket.if_nameindex() != [(1, "lo")]:
            raise RuntimeError("Run in a private bench cell with loopback only")
        if log is not None and log.exists():
            raise FileExistsError("Interface evidence already exists for this session")
        version = os.environ["A3_UI_RELEASE"]
        base = Path(os.environ["A3_UI_FOLDER"])
        self.sources = []
        self.lock = threading.Lock()
        self.log = log
        self.report = {
            "version": version,
            "images": {},
            "files": {},
            "counts": Counter(),
        }
        for name, digest, prefix in zip(
            ("9_opt_ivi_C3.img", "hmi_ui_res.img"),
            HASHES[version],
            ("hmi/ui/app", ""),
            strict=True,
        ):
            with (base / name).open("rb") as src:
                data = mmap.mmap(src.fileno(), 0, access=mmap.ACCESS_READ)
            if hashlib.sha256(data).hexdigest() != digest:
                raise ValueError(f"{name} does not match P{version}")
            self.sources.append((TFFS(KaitaiStream(data)), prefix))
            self.report["images"][name] = digest

    def read(self, name):
        for fs, prefix in self.sources:
            for suffix in ("", ".gz"):
                item = fs.get_dir_entry_from_path(PurePosixPath(prefix, name + suffix))
                if item and item.type.is_regular:
                    data = fs.read_file(item)
                    self.report["files"][name + suffix] = hashlib.sha256(
                        data
                    ).hexdigest()
                    self.report["counts"]["app" if prefix else "resources"] += 1
                    return gzip.decompress(data) if suffix else data
        return None

    def document(self, path, instance):
        name = path.lstrip("/")
        if (
            name in LAB
            or name == "etc/eso/rudi.json"
            or name.startswith(("lab/", "x86/"))
        ):
            return None
        if ".." in name.split("/") or "\x00" in name or "\\" in name:
            raise ValueError("Invalid asset path")
        if not name or name == "display":
            return None
        name = str(PurePosixPath(name))
        with self.lock:
            if not instance:
                raise PublisherUnavailable("BrowserFpk publisher unavailable")
            if self.report.setdefault("instance", instance) != instance:
                raise PublisherUnavailable("BrowserFpk publisher changed")
            data = self.read(name)
            if data is None:
                self.report["counts"]["absent"] += 1
                self.report.setdefault("missing", []).append(name[:160])
            tmp = self.log.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.report, sort_keys=True))
            tmp.replace(self.log)
        if data is None:
            raise FileNotFoundError(name)
        return data, mimetypes.guess_type(name)[0] or "application/octet-stream"


def verify_profile(directory, instance):
    """Bind the browser to the active publisher and re-read the actual assets."""
    local = directory / "static-interface.json"
    legacy = directory.parents[1] / local.name
    attached = local.exists()
    if attached and legacy.exists():
        raise ValueError("Ambiguous interface evidence")
    evidence = json.loads((local if attached else legacy).read_bytes())
    if (attached and evidence.get("run") != directory.name) or (not attached and "run" in evidence):
        raise ValueError("Interface evidence belongs to another run")
    original = Interface()
    files = evidence["files"]
    if (
        evidence["instance"] != instance
        or evidence["version"] != original.report["version"]
        or evidence["images"] != original.report["images"]
        or evidence.get("missing")
        or "index.html" not in files
        or not any(name.startswith("main.") for name in files)
    ):
        raise ValueError("Missing or unrelated C3 interface evidence")
    for name in files:
        if PurePosixPath(name).is_absolute() or ".." in PurePosixPath(name).parts:
            raise ValueError("Invalid asset path")
        original.read(name)
    if original.report["files"] != files:
        raise ValueError("Interface assets do not match the selected images")
    return profile()
