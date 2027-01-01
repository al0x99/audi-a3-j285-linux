"""Reproduce the v11.1.0 Linux payload offline without touching an existing build."""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess as sp
import tempfile
import time

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parents[1]
LAB = Path(os.environ.get("AUDI_LIVI_ROOT", PROJECT.parent / "audi-a3-cells/_shared/livi3")).resolve()
PACKAGE = Path(os.environ.get("AUDI_LIVI_BUNDLE", "/mnt/bench/audi-a3/livi3/offline-11.1.0")).resolve()
PAYLOAD = LAB / "build/linux"
LOCKS = HERE / "locks"
RUNTIME = "sha256:71fff9d27e3d0f4e9109bcf852efcd7eaa65acb081d92cba3b48be7912e66ce4"
BASE = "sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09"
REV = "40bacfa3ed8f330997cfdb5b993c34f5f6c4930a"
VERSION = "11.1.0"


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def hashes(name):
    lines = (LOCKS / (name + ".sha256")).read_text().splitlines()
    return {path: h for h, path in (line.split("  ", 1) for line in lines)}


def verify_payload(base=PAYLOAD):
    expected = hashes("runtime")
    links = dict(line.split("\t", 1) for line in (LOCKS / "runtime-links.tsv").read_text().splitlines())
    for directory in ("assets", "out"):
        root = base / directory
        require(root.is_dir() and not root.is_symlink(), f"Missing or unsafe runtime path {root}")
        for path in root.rglob("*"):
            rel = str(path.relative_to(base))
            if path.is_symlink():
                require(links.pop(rel, None) == os.readlink(path)
                        and path.resolve(strict=True).is_relative_to(base), f"Invalid link {rel}")
            elif not path.is_dir():
                require(stat.S_ISREG(path.stat().st_mode) and expected.pop(rel, None) == digest(path),
                        f"Unexpected or modified file {rel}")
    require(not expected and not links, f"Missing runtime content {sorted(expected.keys() | links.keys())[:3]}")
    for path in hashes("binaries"):
        require(os.access(base / path, os.X_OK), f"Not executable {path}")
    return True


def image_id(ref):
    p = sp.run(["docker", "image", "inspect", "-f", "{{.Id}}", ref], capture_output=True,
               timeout=12, text=True)
    return p.stdout.strip() if not p.returncode else None


@contextmanager
def locked(name):
    LAB.mkdir(parents=True, mode=0o700, exist_ok=True)
    with (LAB / ("." + name + ".lock")).open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def verified_bundle(name, tmp):
    filename = name + ".tar.zst"
    copy = tmp / filename
    shutil.copyfile(PACKAGE / filename, copy)
    require(digest(copy) == hashes("bundles")[filename], f"Bundle hash mismatch {filename}")
    return copy


def unpack(name, tmp):
    archive = verified_bundle(name, tmp)
    folder = tmp / name
    folder.mkdir()
    sp.run(["tar", "--zstd", "--no-same-owner", "-xf", archive, "-C", folder], check=True)
    return folder


def restore_images(tmp):
    # Fail closed on a pre-existing, different tag on another lab machine.
    require(image_id("audi-livi3/runtime:noble1") in (None, RUNTIME), "Conflicting Docker tag")
    archive = verified_bundle("images", tmp)
    sp.run(["docker", "image", "load", "-i", archive], check=True)
    require(all(image_id(ref) == ref for ref in (RUNTIME, BASE)), "Loaded image does not match the OCI lock")


def compile_offline(tmp, log):
    inputs = unpack("compiler", tmp)
    for name, h in hashes("inputs").items():
        require(digest(inputs / name) == h, f"Source mismatch {name}")
    target = tmp / "target"
    target.mkdir()
    cpus = sorted(os.sched_getaffinity(0))[:20]
    jobs = len(cpus)
    cmd = ["docker", "run", "--rm", "--pull=never", "--network=none", "--read-only",
           "--user", f"{os.getuid()}:{os.getgid()}", "--cap-drop=ALL", "--security-opt=no-new-privileges",
           "--cpuset-cpus=" + ",".join(map(str, cpus)), f"--cpus={jobs}", "--memory=40g",
           "--memory-swap=40g", "--pids-limit=1024", "--tmpfs", "/tmp:rw,nosuid,nodev,size=2g,mode=1777"]
    for folder, dest in (("sysroot/usr", "/usr"), ("tools", "/rust"), ("native", "/src/native"),
                         ("scripts", "/src/scripts"), ("cargo", "/cargo")):
        mode = "rw" if folder == "cargo" else "ro"
        cmd += ["-v", f"{inputs / folder}:{dest}:{mode}"]
    cmd += ["-v", f"{target}:/target:rw"]
    for item in ["HOME=/tmp", "TMPDIR=/tmp", "PATH=/rust/bin:/usr/bin:/bin", "CARGO_HOME=/cargo",
                 "CARGO_TARGET_DIR=/target", f"CARGO_BUILD_JOBS={jobs}", "CARGO_NET_OFFLINE=true",
                 "CARGO_INCREMENTAL=0", f"CMAKE_BUILD_PARALLEL_LEVEL={jobs}", "GIT_TERMINAL_PROMPT=0",
                 "PKG_CONFIG_ALLOW_CROSS=1", f"LIVI_VERSION={VERSION}", "LIVI_BUILD_SHA=" + REV[:7],
                 "LIVI_BUILD_RUN=", "LIVI_BUILD_DATE=2026-12-28", "SOURCE_DATE_EPOCH=1798496420",
                 "TZ=UTC", "LC_ALL=C.UTF-8"]:
        cmd.extend(["-e", item])
    cmd += ["--workdir", "/src/native", BASE, "cargo", "build", "--frozen", "--release", "--jobs", str(jobs)]
    for package in ("livi-output", "livi-helperd", "livi-core", "livi-ui", "livi-compositor"):
        cmd += ["-p", package]
    with log.open("xb") as stream:
        sp.run(cmd, check=True, stdout=stream, stderr=sp.STDOUT)
    result = target / "release"
    for path, h in hashes("binaries").items():
        require(digest(result / Path(path).name) == h, f"Rebuilt binary differs {path}")
    return result


def build(verify=False, restore=False):
    with locked("build"):
        start = time.monotonic()
        result = dict(revision=REV, version=VERSION, payload=str(PAYLOAD), offline=True)
        if not verify:
            build_dir = LAB / "build"
            build_dir.mkdir(mode=0o700, exist_ok=True)
            require(shutil.disk_usage(build_dir).free >= 16 << 30, "Need 16 GiB free for a clean build")
            with tempfile.TemporaryDirectory(dir=build_dir, prefix="clean-") as work:
                tmp = Path(work)
                if restore and any(image_id(ref) != ref for ref in (BASE, RUNTIME)):
                    restore_images(tmp)
                require(image_id(BASE) == BASE, "Missing build image. Use livi build --restore-images")
                log = build_dir / (tmp.name + ".log")
                print(f"Compilazione isolata in corso. Registro {log}", flush=True)
                release = compile_offline(tmp, log)
                result.update(identical_binaries=5, log=str(log))
                if not os.path.lexists(PAYLOAD):
                    package = unpack("runtime", tmp)
                    for path in hashes("binaries"):
                        shutil.copy2(release / Path(path).name, package / path)
                    verify_payload(package)
                    package.rename(PAYLOAD)
        require(image_id(RUNTIME) == RUNTIME, "Missing pinned runtime image")
        verify_payload()
        result.update(files=len(hashes("runtime")), symlinks=len((LOCKS / "runtime-links.tsv").read_text().splitlines()),
                      elapsed_s=round(time.monotonic()-start, 3), verified=True)
        print(json.dumps(result, indent=2))
