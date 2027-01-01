"""Run or replay the isolated LIVI media-player test on the lab CPU set."""
from datetime import datetime, timezone
import json
import os
import re
import shutil
import subprocess as sp
import sys

from .. import session
from ..build import HERE, LAB, PAYLOAD, REV, RUNTIME, digest, image_id, locked, require, verify_payload

SCRIPTS = HERE / "video"
FILES = ("inside.sh", "movie.py", "session.py", "observe.py", "export.py", "verify.py")
POOL = LAB / "video"
NAME = re.compile(r"[0-9]{8}T[0-9]{12}Z")
# Capture-only PID enumeration changed. The previous recording uses the same verifier.
ORIGINAL_CAPTURE = "841c1ca62b814aa507782259320df4ab02268912ed484f89becb8ad9aba16bb8"


def run(replay=None):
    """No input devices or media from the user. Both windows run inside one private compositor."""
    require(os.getuid() == 1000, "Video evidence requires uid 1000")
    cpus = session.video_cpus()
    # The standalone recorder certifies its capture affinity. Replay validates the archived value.
    require(replay is not None or cpus == list(range(64, 72)), "Standalone recording needs CPUs 64-71")
    require(image_id(RUNTIME) == RUNTIME, "Missing offline runtime image")
    require(not session.status()["active"], "Stop the other lab session first")
    require(replay is None or NAME.fullmatch(replay), "Expected a UTC video session id")
    name = replay or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    out = POOL / name
    with locked("benchmark"):
        require(not out.is_symlink() and out.resolve() == out, "Unexpected evidence directory")
        expected = dict(run=name, revision=REV, runtime=RUNTIME, network=False, phone=False,
                        files={f:digest(SCRIPTS / f) for f in FILES}, reader=digest(HERE / "cluster.py"))
        cmd = ["docker", "run", "--pull=never", "--rm", "--init", "--network=none", "--ipc=private",
               "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges", "--user", "1000:1000",
               "--cpuset-cpus=" + ",".join(map(str, cpus)), f"--cpus={len(cpus)}",
               "--memory=3800m", "--memory-swap=3800m", "--pids-limit=320",
               "--shm-size=256m", "--tmpfs", "/tmp:rw,nosuid,nodev,size=1024m,mode=1777", "--workdir=/tmp",
               "--mount", f"type=bind,src={SCRIPTS},dst=/opt/test,readonly"]
        if replay:
            recorded = session.file_json(out / "manifest.json")
            if recorded["files"].get("session.py") == ORIGINAL_CAPTURE:
                # Only replay pinned data. Never load a historical Python file from a run.
                require(digest(out / "SHA256SUMS") ==
                        "09a599a1ce02e3983e99e571b57ae6347a8350f5cc4f9544b498ae0630b66ba3",
                        "Unknown legacy recording")
                expected["files"]["session.py"] = ORIGINAL_CAPTURE
            require(recorded == expected, "Video test adapter changed")
            sp.run(["sha256sum","--quiet","--strict","-c","SHA256SUMS"], cwd=out, check=True)
            cmd += ["--mount", f"type=bind,src={out},dst=/evidence,readonly", "-e", "OPENBLAS_NUM_THREADS=1",
                    RUNTIME, "timeout", "-k", "6s", "160s", "python3", "-B", "/opt/test/verify.py"]
            replayed = json.loads(sp.check_output(cmd, timeout=185))
            require(replayed == session.file_json(out / "result.json"), "Video replay mismatch")
        else:
            verify_payload()
            require(shutil.disk_usage(LAB).free >= 3 << 30, "Insufficient disk space")
            out.mkdir(mode=0o700, parents=True)
            print(out, file=sys.stderr, flush=True)
            (out / "manifest.json").write_bytes(session.encode(expected))
            (out / "image.txt").write_text(RUNTIME+"\n")
            for src, dst in ((HERE / "cluster.py","/opt/lab/cluster.py"), (PAYLOAD / "out","/opt/native/out"),
                             (PAYLOAD / "assets","/opt/native/assets")):
                cmd += ["--mount", f"type=bind,src={src},dst={dst},readonly"]
            (out / "adapter.sha256").write_text("".join(f"{h}  {f}\n" for f,h in expected["files"].items()))
            cmd += ["--mount", f"type=bind,src={out},dst=/evidence", RUNTIME, "timeout", "-k", "6s", "375s",
                    "bash", "/opt/test/inside.sh"]
            with (out / "console.txt").open("xb") as log:
                sp.run(cmd, check=True, stdout=log, stderr=sp.STDOUT, timeout=400)
        result = session.file_json(out / "result.json")
        measure = result["measurement"]
        return dict(ok=result["verified"], run=name, replayed=bool(replay), path=str(out),
                    player=result["renderer"], source=result["source"], iphone=False, vehicle="P",
                    seen=measure["distinct_ids"], offered=measure["source_ids"], missing=measure["missing_ids"],
                    per_source_second=measure["confirmed_per_source_second"], video=str(out / "paired.mp4"))
