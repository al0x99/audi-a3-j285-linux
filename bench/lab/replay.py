"""Read Linux A1 archives through the transferred viewer, without extracting files.

Call install(viewer) before make_view. Keep the viewer's run and QEMU checks,
input validation, URL allowlist, BMP encoder and per-request pixel SHA-256.
"""
from dataclasses import dataclass
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import re

if __package__:
    from . import capture, retention
else:
    import capture
    import retention


LIMIT = 128
SHA = re.compile(r"[0-9a-f]{64}")
INITIAL = re.compile(r"(?:scan-[0-9]{2}|plateau-[0-9]{1,10})\.bgrx")
ARCHIVE = re.compile(r"(live|late)-([0-9]{1,16})\.bgrx(?:\.zlib)?")


def _metadata(viewer, path, limit):
    viewer.private_directory(path.parent)
    with retention.reader(path) as stream:
        info = os.fstat(stream.fileno())
        # analyze.py writes its optional checksum report with the caller's
        # umask inside the private run. It can only disqualify an image.
        if (info.st_uid != os.getuid() or info.st_size > limit
                or (info.st_mode & 0o077 and path.name != "scanout.json")):
            raise ValueError("Invalid private A1 evidence")
        data = stream.read(info.st_size + 1)
        if len(data) != info.st_size:
            raise ValueError("A1 evidence changed during read")
    if path.name == "run.json":
        run = json.loads(data)
        if (not isinstance(run, dict) or not isinstance(run.get("options"), dict)
                or run["options"].get("name") != path.parent.name
                or not isinstance(run.get("sha256"), dict)
                or not all(isinstance(run["sha256"].get(key), str) and SHA.fullmatch(run["sha256"][key])
                           for key in ("stage.initrd", "stage.elf", "mmi_j285_lab.py"))):
            raise ValueError("Invalid A1 run identity or source hashes")
    return data


def _manifest(folder):
    try:
        payload = capture._read_private(folder / capture.MANIFEST)
    except FileNotFoundError:
        return {}
    try:
        files = json.loads(payload)["files"]
        if not isinstance(files, dict):
            raise ValueError("Invalid capture records")
        capture._check_names(name for name in files if not INITIAL.fullmatch(name)
                             and not re.fullmatch(r"late-[0-9]{1,16}\.bgrx", name))
        if payload != retention.encode(capture._manifest(folder.name, files)):
            raise ValueError("Inconsistent capture manifest")
    except (KeyError, TypeError, RecursionError) as error:
        raise ValueError("Invalid capture manifest") from error
    return files


@dataclass(frozen=True)
class _Raster:
    path: Path
    snapshot: os.stat_result
    record: dict | None

    def read(self):
        if self.record is not None:
            if self.path.suffix != ".zlib":
                raise ValueError("Missing compressed capture")
            return capture._recover(self.path.parent, self.path.stem, self.record, self.snapshot)
        data = capture._read_private(self.path, self.snapshot)
        if self.path.suffix == ".zlib":
            return capture._inflate(data)
        if len(data) != capture.SIZE:
            raise ValueError("Invalid A1 raster length")
        return data


def _initial(path, manifest):
    # The upstream reader requests the original name even after compression.
    found = None
    with retention.directory(path.parent) as root:
        for name in (path.name, path.name + ".zlib"):
            try:
                info = os.stat(name, dir_fd=root, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if found:
                raise ValueError("Ambiguous A1 raster")
            found = _Raster(path.parent / name, info, manifest.get(path.name))
    if not found:
        raise FileNotFoundError(path)
    return found


def _publications(viewer, folder):
    try:
        log = json.loads(viewer.read_private(folder / "published.json", 8 << 20))
    except FileNotFoundError:
        return {}
    if not isinstance(log, list):
        raise ValueError("Invalid A1 publication log")
    published = {}
    previous = None
    for row in log:
        if (not isinstance(row, dict) or not viewer.natural(row.get("frame"))
                or not viewer.natural(row.get("host_us")) or not isinstance(row.get("sha256"), str)
                or not SHA.fullmatch(row["sha256"])):
            raise ValueError("Invalid A1 publication")
        if row.get("plane") != "A1" or row.get("category") not in ("HYBRID", "NATIVE"):
            continue
        if previous and (row["frame"] <= previous["frame"] or row["host_us"] < previous["host_us"]):
            raise ValueError("Unordered A1 publications")
        published[row["frame"]] = previous = row
    return published


def _sources(folder, published, manifest):
    """A later return to the same SHA can use the first saved pixels, never its time."""
    saved = {}
    with retention.directory(folder) as root, os.scandir(root) as entries:
        for entry in entries:
            match = ARCHIVE.fullmatch(entry.name)
            if not match:
                continue
            frame = int(match[2])
            if frame not in published:
                continue
            name = f"live-{frame:06}.bgrx" if match[1] == "live" else f"late-{frame}.bgrx"
            if name != entry.name.removesuffix(".zlib") or frame in saved:
                raise ValueError("Ambiguous A1 publication file")
            saved[frame] = _Raster(folder / entry.name, entry.stat(follow_symlinks=False), manifest.get(name))
    for name, record in manifest.items():
        if name.startswith("live-"):
            frame = int(name[5:-5])
            if (frame not in saved or saved[frame].path.name != name + ".zlib"
                    or record.get("sha256") != published[frame]["sha256"]):
                raise ValueError("Compacted A1 recording disagrees with its publication")
    return saved


def _check_reports(viewer, folder, images, published, saved):
    try:
        report = json.loads(_metadata(viewer, folder / "scanout.json", 1 << 20))
    except FileNotFoundError:
        pass
    else:
        scans = report.get("captures") if isinstance(report, dict) else None
        if not isinstance(scans, dict):
            raise ValueError("Invalid A1 scanout report")
        for path, digest in images.values():
            scan = scans.get(path.name)
            if not isinstance(scan, dict) or scan.get("sha256") != digest:
                raise ValueError("A1 scan disagrees with the scanout report")
    try:
        summary = json.loads(_metadata(viewer, folder / "recording.json", 4096))
    except FileNotFoundError:
        return
    expected = dict(plane="A1", format="BGRX", width=viewer.WIDTH, height=viewer.HEIGHT,
                    publications=len(published))
    if (not isinstance(summary, dict) or not expected.items() <= summary.items()
            or not all(viewer.natural(summary.get(key)) for key in ("raw", "compressed"))
            or summary["raw"] + summary["compressed"] != len(saved)
            or {row["sha256"] for row in published.values()} != {published[f]["sha256"] for f in saved}):
        raise ValueError("Incomplete or inconsistent A1 recording")


def _sample(rows):
    """Keep scans, inputs and endpoints. Prefer distinct images and long holds."""
    if len(rows) <= LIMIT:
        return rows
    keep = {i for i, row in enumerate(rows) if "tick" in row or "vehicle" in row}
    keep.update((0, len(rows) - 1))
    if len(keep) > LIMIT:
        raise ValueError("Too many A1 input markers for one replay")
    holds = sorted((i for i in range(len(rows) - 1) if i not in keep),
                   key=lambda i: rows[i + 1]["host_us"] - rows[i]["host_us"], reverse=True)
    fixed = {rows[i]["sha256"] for i in keep}
    distinct = {}
    for i in holds:
        if rows[i]["sha256"] not in fixed:
            distinct.setdefault(rows[i]["sha256"], i)
    if len(distinct) <= LIMIT - len(keep):
        keep.update(distinct.values())
        keep.update([i for i in holds if i not in keep][:LIMIT - len(keep)])
    else:
        # Half for long stable views (including returns), half for changes
        # spaced across the remaining distinct pictures in acquisition order.
        keep.update(holds[:(LIMIT - len(keep)) // 2])
        remaining = sorted(i for i in distinct.values() if i not in keep)
        slots = LIMIT - len(keep)
        keep.update(remaining[(2 * n + 1) * len(remaining) // (2 * slots)] for n in range(slots))
    return [rows[i] for i in sorted(keep)]


def _published_scans(viewer, folder, rows, images):
    manifest = _manifest(folder)
    published = _publications(viewer, folder)
    inputs = viewer.recorded_inputs(folder, published)
    saved = _sources(folder, published, manifest)
    _check_reports(viewer, folder, images, published, saved)
    scans = {row["frame"]: row for row in rows}
    if len(scans) != len(rows):
        raise ValueError("Duplicate A1 scan frame")
    known = {row["sha256"]: row for row in rows}
    for url, (path, digest) in images.items():
        images[url] = _initial(path, manifest), digest
    for frame, (path, _) in inputs.items():
        if frame not in saved:
            saved[frame] = _initial(path, manifest)

    candidates = []
    available = set()
    last = next(reversed(published), None)
    for frame in sorted(scans.keys() | published.keys()):
        row = scans.get(frame)
        record = published.get(frame)
        if row and record and row["sha256"] != record["sha256"]:
            raise ValueError("Conflicting A1 images for a single frame")
        if row:
            available.add(row["sha256"])
        else:
            sha = record["sha256"]
            if frame in saved:
                available.add(sha)
            if sha not in available:
                continue
            if (frame not in inputs and frame != last
                    and candidates and candidates[-1]["sha256"] == sha):
                continue
            row = dict(frame=frame, sha256=sha, host_us=record["host_us"])
        if frame in inputs:
            row["vehicle"] = inputs[frame][1]
        if not viewer.natural(row["host_us"]) or (candidates and row["host_us"] < candidates[-1]["host_us"]):
            raise ValueError("Unordered A1 recording timestamps")
        candidates.append(row)

    rows[:] = _sample(candidates)
    selected = {row["sha256"] for row in rows}
    # Check every referenced file, including skipped changes and copies of
    # initial scans. Only selected URLs and their file identities survive.
    for frame, source in sorted(saved.items()):
        raw = source.read()
        sha = published[frame]["sha256"]
        if hashlib.sha256(raw).hexdigest() != sha:
            raise ValueError("A1 capture disagrees with the publication log")
        if sha in selected and sha not in known:
            url = f"/x86/recording-{frame}.bmp"
            images[url] = source, sha
            known[sha] = dict(url=url, lit=viewer.lit_pixels(raw))
    for ordinal, row in enumerate(rows, 1):
        sha = row["sha256"]
        row.setdefault("index", ordinal)
        row.setdefault("url", known[sha]["url"])
        row["lit"] = known[sha]["lit"]
    rows[0]["sampling"] = dict(available=len(candidates), selected=len(rows), limit=LIMIT,
                               distinct=len(available), selected_distinct=len(selected),
                               method="All changes" if len(rows) == len(candidates) else
                               "Scans, inputs, endpoints, long holds and spaced changes")


def install(viewer):
    """Adapt only saved A1 samples. Never redirect the live plane or GLES replay."""
    if getattr(viewer.published_scans, "func", None) is _published_scans:
        return
    original = viewer.read_private

    def read_private(path, limit):
        if isinstance(path, _Raster):
            if limit != capture.SIZE:
                raise ValueError("Unexpected replay size")
            return path.read()
        if isinstance(path, Path) and path.parent.parent == viewer.ROOT / "runs":
            if limit == capture.SIZE and INITIAL.fullmatch(path.name):
                return _initial(path, _manifest(path.parent)).read()
            if path.name in ("run.json", "qemu.log", "published.json", "plateaus.json"):
                return _metadata(viewer, path, limit)
        return original(path, limit)

    viewer.read_private = read_private
    viewer.published_scans = partial(_published_scans, viewer)
