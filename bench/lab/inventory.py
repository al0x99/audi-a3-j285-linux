"""Freeze the local inputs and completed runs without touching the imported trees."""
import argparse
import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import time

from bench import LINUX, ROOT, sha256


def sources():
    paths = ["firmware-stock", "tools", "source", ".local-mmi/backend", ".local-mmi/paired",
             ".local-mmi/qemu-arm", ".local-mmi/linux-jammy", ".local-mmi/j285", "lab",
             ".local-mmi/linux/qemu-11.1.3.tar.xz", ".local-mmi/linux/qemu-9.2.4.tar.xz",
             ".local-mmi/linux/libslirp-dev_4.7.0-1ubuntu3.1_amd64.deb", ".local-mmi/linux/assets",
             ".local-mmi/linux/bin", ".local-mmi/linux/wheels", ".local-mmi/linux/wheels-lab",
             ".local-mmi/linux/revisions"]
    for name in paths:
        path = ROOT / name
        if not path.exists():
            raise FileNotFoundError(name)
        yield path
    for pattern in ("run-*.sh", "*.log", "*exit-status", ".local-mmi/linux/wheels.*"):
        yield from ROOT.glob(pattern)
    for run in (LINUX / "runs").glob("L[0-9]*"):
        if not any(run.glob("vm-*")) and (run / "qemu.log").is_file():
            yield run
    for path in (LINUX / "p").glob("A[0-9]*/status.json"):
        if json.loads(path.read_bytes()).get("phase") == "closed":
            yield path.parent


def snapshot():
    links, files = {}, {}
    for base in sorted(sources()):
        for path in sorted(base.rglob("*")) if base.is_dir() else [base]:
            if {"__pycache__", ".git", ".venv"} & set(path.parts):
                continue
            name = str(path.relative_to(ROOT))
            st = path.lstat()
            if stat.S_ISLNK(st.st_mode):
                links[name] = os.readlink(path)
            elif stat.S_ISREG(st.st_mode):
                digest = sha256(path)
                end = path.lstat()
                if st.st_ino != end.st_ino or st.st_mtime_ns != end.st_mtime_ns or st.st_size != end.st_size:
                    raise OSError("Unstable input " + name)
                files[name] = dict(bytes=st.st_size, sha256=digest, mode=oct(stat.S_IMODE(st.st_mode)))
    return files, links


def verify_inputs(files):
    stock = "firmware-stock/MHI3_ER_AU_P3853_8W0906961BA.7z"
    expected = {stock: (ROOT / "firmware-stock/p3853.sha256").read_text().strip(),
                ".local-mmi/linux/qemu-11.1.3.tar.xz":
                "5a8289c7940dc77d3873c81a6c29ba3afe1446fc9d36e77fa1658cdbecb84b22",
                ".local-mmi/linux/qemu-9.2.4.tar.xz":
                "f3cc1c4eabfdb288218ac3e33763dbe9e276d8bc890b867a2335d58de2ddd39a",
                ".local-mmi/linux/libslirp-dev_4.7.0-1ubuntu3.1_amd64.deb":
                "5e499e161e6785abc35d03d8c70cdd6fb99581b81508c3e81a2fa33f36ca052a",
                ".local-mmi/linux-jammy": "75b6003ed539bc2cd916f2a4a16585e40017c36ac47902bc8cc7e2b1a35f6dea",
                "tools/mmi_eu_cache.inc": "0e89c9bad213eb4c06c8e9608d4694582ab8320c4db70f1835a29a08686b6884"}
    for line in (ROOT / ".local-mmi/paired/paired.sha256").read_text().splitlines():
        digest, filename = line.split()
        expected[".local-mmi/paired/" + filename.removesuffix(".part")] = digest
    for line in (LINUX / "wheels.sha256").read_text().splitlines():
        digest, filename = line.split()
        expected[".local-mmi/linux/wheels/" + Path(filename).name] = digest
    for line in (ROOT / "lab/requirements.lock").read_text().splitlines():
        if line.startswith("#"):
            continue
        digest, size, source = line.split()
        name = ".local-mmi/linux/wheels-lab/" + Path(source).name
        if files.get(name, {}).get("bytes") != int(size):
            raise ValueError(f"Missing wheel or size mismatch: {name}")
        expected[name] = digest
    for path in (LINUX / "bin").glob("*/MANIFEST"):
        for line in path.read_text().splitlines():
            digest, filename = line.split()
            expected[str((path.parent / filename).relative_to(ROOT))] = digest
    for name, digest in expected.items():
        if files.get(name, {}).get("sha256") != digest:
            raise ValueError(f"Digest mismatch: {name}")
    decoded = [p for p in files if p.startswith(".local-mmi/j285/decoded/") and p.endswith(".bin")]
    if len(decoded) != 10 or files[stock]["bytes"] != 6162744986:
        raise ValueError("Missing or incomplete imported payloads")
    legacy = {}
    for line in (ROOT / "tools/MANIFEST").read_text().splitlines():
        digest, filename = line.split()
        name = Path(filename).name
        legacy[name] = [d for d in ("tools", "source/tools") if
                        files.get(f"{d}/{name}", {}).get("sha256") == digest]
    return dict(compared=len(expected), blocks=len(decoded), legacy_matches=legacy)


def host():
    programs = {}
    for name in ["cc", "c++", "python3", "ninja", "qemu-system-aarch64", "mformat", "tmux",
                 ".local-mmi/qemu-arm/qemu-system-aarch64", ".local-mmi/linux/bin/arm-9.2.4-r2/qemu-system-aarch64",
                 ".local-mmi/linux/bin/vector/qemu-system-x86_64"]:
        exe = shutil.which(name)
        if exe:
            result = subprocess.run([exe, "-V" if name in ("tmux", "mformat") else "--version"],
                                    text=True, capture_output=True, timeout=5)
            programs[name] = (result.stdout or result.stderr).splitlines()[:1]
        else:
            programs[name] = None
    return dict(architecture=platform.machine(), kernel=platform.release(), cpus=len(os.sched_getaffinity(0)),
                programs=programs, disk_free=shutil.disk_usage(ROOT).free, load=os.getloadavg(),
                meminfo=[s for s in Path("/proc/meminfo").read_text().splitlines()
                         if s.split(":")[0] in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree")],
                kvm=os.access("/dev/kvm", os.R_OK | os.W_OK), gpu=list(map(str, Path("/dev/dri").glob("renderD*"))))


if __name__ == "__main__":
    os.chdir(ROOT)
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("label")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", args.label):
        parser.error("Invalid label")
    dest = LINUX / "inventory" / (args.label + ".json")
    dest.parent.mkdir(exist_ok=True)
    records, links = snapshot()
    summary = verify_inputs(records)
    if args.check:
        old = json.loads(dest.read_bytes())
        changes = sorted(k for k, v in old["files"].items() if records.get(k) != v)
        changes += sorted(k for k, v in old["links"].items() if links.get(k) != v)
        print(json.dumps(dict(changed=changes, added=len(set(records) - set(old["files"])))))
        raise SystemExit(bool(changes))
    data = dict(utc=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), host=host(),
                git=subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
                checks=summary, files=records, links=links)
    with dest.open("x") as f:
        json.dump(data, f, indent=2, sort_keys=True)
        f.write("\n")
    print(dest, sha256(dest), len(records), sum(r["bytes"] for r in records.values()), summary["compared"])
