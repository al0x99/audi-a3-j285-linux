"""Extend K28's screen recording without changing its DMA or scanout decisions."""
from bisect import bisect_right
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
import ctypes
import gzip
import hashlib
import json
import os
import queue
from pathlib import Path
import re
import shutil
from statistics import median
import struct
import threading
import time
import zlib

if __package__:
    from . import retention
else:
    import retention

SIZE = 1920 * 720 * 4
RASTER_LIMIT = SIZE + 65536
RAW = re.compile(r"(live|csi|scan)-([0-9]+)\.bgrx")
MANIFEST = "capture-manifest.json"
CONFIRMATIONS = "plane-confirmations.json"
SCAN_REQUESTS = "scan-requests.json"


def decode(path):
    with path.open("rb") as stream:
        source = stream.read(SIZE + 65537)
    if path.suffix == ".bgrx":
        if len(source) != SIZE:
            raise ValueError("Invalid raster length")
        return source
    return _inflate(source)


def _inflate(source):
    reader = zlib.decompressobj()
    try:
        data = reader.decompress(source, SIZE + 1)
    except zlib.error as exc:
        raise ValueError("Invalid compressed raster") from exc
    if not reader.eof or reader.unused_data or reader.unconsumed_tail or len(data) != SIZE:
        raise ValueError("Corrupt or oversized compressed raster")
    return data


def _check_directory(fd):
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise ValueError("Expected an owner-controlled capture directory")


def _read_private(path, expected=None, *, limit=RASTER_LIMIT):
    with retention.reader(path, expected) as stream:
        info = os.fstat(stream.fileno())
        if info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_size > limit:
            raise ValueError(f"Expected a private, bounded capture file: {path}")
        data = stream.read(info.st_size + 1)
        if len(data) != info.st_size:
            raise ValueError(f"Capture changed during read: {path}")
        return data


def _stage(path, data, *, limit=RASTER_LIMIT):
    if len(data) > limit:
        raise ValueError(f"Capture payload exceeds {limit} bytes: {path}")
    with retention.private_file(path) as stream:
        stream.write(data)
    if _read_private(path, limit=len(data)) != data:
        raise ValueError(f"Capture read-back mismatch: {path}")


def _confirmation_limit(count: int) -> int:
    # One v1 envelope and one v2 display state with timestamps and digest per publication.
    # Bound the read by the separate publication list, including on long recordings.
    return min(512 * (count + 1), 512 * 1024 * 1024)


def _write_confirmations(output, samples):
    payload = retention.encode(dict(version=1, run=output.name, clock="CLOCK_MONOTONIC", samples=samples))
    with retention.publish(output / CONFIRMATIONS) as path:
        _stage(path, payload, limit=_confirmation_limit(len(samples)))
    return hashlib.sha256(payload).hexdigest()


def _record(name, data, packed):
    return dict(sha256=hashlib.sha256(data).hexdigest(), source_bytes=len(data),
                compressed=name + ".zlib", compressed_sha256=hashlib.sha256(packed).hexdigest(),
                compressed_bytes=len(packed))


def _recover(output, name, record, expected=None):
    packed = _read_private(output / (name + ".zlib"), expected)
    data = _inflate(packed)
    if _record(name, data, packed) != record:
        raise ValueError(f"Capture digest or size mismatch: {name}")
    return data


def _manifest(run, files):
    return dict(version=1, run=run, files=files, source_bytes=len(files) * SIZE,
                compressed_bytes=sum(row["compressed_bytes"] for row in files.values()))


def _check_names(names):
    seen = set()
    for name in names:
        match = RAW.fullmatch(name)
        if not match:
            raise ValueError(f"Invalid raster: {name!r}")
        key = match[1], int(match[2])
        if key in seen:
            raise ValueError(f"Ambiguous raster: {name!r}")
        seen.add(key)


def _check_compression(level):
    if type(level) is not int or level not in (1, 6):
        raise ValueError("A1 compression level must be 1 or 6")


def compact(output: Path, *, a1_compression=1):
    """Run once under the runner's lock after K28 has closed and reported on this new run."""
    _check_compression(a1_compression)
    with retention.directory(output) as root:
        _check_directory(root)
        entries = os.listdir(root)
        names = sorted(n for n in entries if RAW.fullmatch(n))
        if not names:
            return
        basenames = (n.removesuffix(".zlib") for n in entries)
        _check_names(n for n in basenames if RAW.fullmatch(n))

        def snapshot(name):
            return os.stat(name, dir_fd=root, follow_symlinks=False)

        expected = {name: snapshot(name) for name in names}
        files = {}
        # ExitStack publishes in reverse order. Make the manifest durable last,
        # with all originals still present even if any publication fails.
        with ExitStack() as staged:
            manifest = staged.enter_context(retention.publish(output / MANIFEST))
            for name in names:
                data = _read_private(output / name, expected[name])
                if len(data) != SIZE:
                    raise ValueError(f"Invalid raster length: {name}")
                # K28 kept the first 32 live images raw for its compositor.
                packed = zlib.compress(data, a1_compression if name.startswith("live-") else 1)
                files[name] = _record(name, data, packed)
                pending = staged.enter_context(retention.publish(output / files[name]["compressed"]))
                _stage(pending, packed)
            summary = _manifest(output.name, files)
            payload = retention.encode(summary)
            _stage(manifest, payload)

        expected[MANIFEST] = snapshot(MANIFEST)
        if _read_private(output / MANIFEST, expected[MANIFEST]) != payload:
            raise ValueError("Capture manifest changed")
        for name, record in files.items():
            archive = record["compressed"]
            expected[archive] = snapshot(archive)
            restored = _recover(output, name, record, expected[archive])
            if restored != _read_private(output / name, expected[name]):
                raise ValueError(f"Lossless capture verification failed: {name}")

        for name, record in files.items():
            for path in (MANIFEST, record["compressed"], name):
                if retention.stamp(snapshot(path)) != retention.stamp(expected[path]):
                    raise ValueError(f"Capture changed before cleanup: {path}")
            os.unlink(name, dir_fd=root)
        os.fsync(root)
        return summary


def restore(output: Path, destination: Path, names: list[str]):
    """Restore only explicitly selected original basenames into a new or empty directory."""
    output = Path("/", *output.absolute().parts[1:])
    destination = Path("/", *destination.absolute().parts[1:])
    if not names or destination.is_relative_to(output):
        raise ValueError("Select rasters and an empty destination outside the run")
    _check_names(names)
    payload = _read_private(output / MANIFEST)
    try:
        manifest = json.loads(payload)
        files = manifest["files"]
        _check_names(files)
        if payload != retention.encode(_manifest(output.name, files)) or not set(names) <= files.keys():
            raise ValueError("Invalid capture manifest or unknown raster")
    except (KeyError, TypeError, AttributeError) as error:
        raise ValueError("Invalid capture manifest") from error
    with retention.directory(destination.parent) as parent:
        try:
            os.mkdir(destination.name, mode=0o700, dir_fd=parent)
            os.fsync(parent)
        except FileExistsError:
            pass
    with retention.directory(destination) as target, ExitStack() as staged:
        _check_directory(target)
        if os.listdir(target):
            raise FileExistsError(f"Non-empty restore destination: {destination}")
        for name in names:
            data = _recover(output, name, files[name])
            _stage(staged.enter_context(retention.publish(destination / name)), data)


def store(path, digest, data, *, compression=1):
    _check_compression(compression)
    if shutil.disk_usage(path.parent).free < (2 << 30):
        raise OSError("Insufficient recording space")
    if len(data) != SIZE or hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("Inconsistent raster publication")
    with path.open("xb") as stream:
        stream.write(zlib.compress(data, compression))
    if decode(path) != data:
        raise ValueError("Raster read-back mismatch")
    return path.stat().st_size


def verify_bands(path, events):
    """Recheck the lossless RGBX source against every offer, including its BGRX wire CRC."""
    with gzip.open(path, "rb") as stream:
        for row in events:
            frame = stream.read(4)
            data = stream.read(15360)
            if (frame != struct.pack("<I", row["frame"]) or len(data) != 15360 or
                    hashlib.sha256(data).hexdigest() != row["sha256"] or any(data[3::4]) or
                    (data[4], data[2004]) != (row["hmi_counter"], row["dm_counter"]) or
                    zlib.crc32(data) != row["crc32"]):
                raise ValueError(f"Annotation mismatch at frame {row['frame']}")
            swapped = bytearray(data)
            swapped[0::4], swapped[2::4] = data[2::4], data[0::4]
            if zlib.crc32(swapped) != row["bgrx_crc32"]:
                raise ValueError(f"Annotation wire CRC mismatch at frame {row['frame']}")
        if stream.read(1):
            raise ValueError("Unreferenced annotation data")
    return len(events)


def vehicle_recorder():
    import mmi_j285_lab as k28

    class VehicleRecorder(k28.VehicleInput):
        def receive(self, now):
            # K28 calls receive after it has recorded an exact SPI acknowledgment,
            # before issuing the next command. Avoid a synchronous replacement of
            # that transient file on the QEMU device thread.
            last = self.events[-1] if self.events else None
            if (last and last["name"] == "vehicle.spi_ack" and last["host_us"] == now
                    and self.pending is None and last["instance"] == self.state["instance"]
                    and last["seq"] == self.state["seq"]):
                ack = self.root / "vehicle.ack"
                if (ack.is_symlink() or not ack.is_file()
                        or ack.read_bytes() != struct.pack("<I", last["seq"])):
                    raise ValueError("SPI acknowledgment changed after receipt")
                ack.unlink()
            return super().receive(now)

    return VehicleRecorder


def cluster_recorder():
    from bench import save
    import mmi_j285_lab as k28

    class ClusterRecorder(k28.ClusterInput):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.bands = self.output / "cluster-bands.rgbx.gz"
            self.archive = gzip.open(self.bands, "xb", compresslevel=1) if self.source == "live" else None
            self.extra = set()
            self.writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="csi")
            self.tasks = []
            self.size = 0
            self.image = self.band = None

        def read(self, path, size):
            data = super().read(path, size)
            if path.name == "cluster-video.bgrx":
                self.image = data
            elif path.name == "cluster.rgbx":
                self.band = data
            return data

        def sample(self):
            before = len(self.events)
            self.image = self.band = None
            super().sample()
            if len(self.events) == before or self.archive is None:
                return
            # Retain exactly the bytes accepted by K28, never a later browser frame.
            row = self.events[-1]
            self.archive.write(struct.pack("<I", row["frame"]) + self.band)
            # BrowserFpk can advertise a raster even when K28 only reads the two bands.
            if not self.video:
                return
            digest = row.get("video_sha256")
            if not digest or digest in self.saved_video or digest in self.extra:
                return
            if self.image is None:
                raise ValueError("The first offer of a new CSI raster has no source bytes")
            while self.tasks and (len(self.tasks) >= 3 or self.tasks[0].done()):
                self.size += self.tasks.pop(0).result()
            path = self.output / f"csi-{row['video_id']:04d}.bgrx.zlib"
            self.tasks.append(self.writer.submit(store, path, digest, self.image))
            self.extra.add(digest)

        def close(self):
            try:
                super().close()
            finally:
                self.writer.shutdown()
                if self.archive:
                    self.archive.close()
            if self.archive:
                self.size += sum(task.result() for task in self.tasks)
                count = verify_bands(self.bands, self.events)
                save(self.output / "csi-recording.json", dict(bands=count, verified=True,
                     raw=len(self.saved_video), compressed=len(self.extra), compressed_bytes=self.size,
                     band_bytes=self.bands.stat().st_size, source_bytes=len(self.extra) * SIZE))

    return ClusterRecorder


def _active_sample(state, frame, different):
    """Only a complete v2 display_sample for this exact snapshot can corroborate it."""
    fields = ("frame", "different", "rgb", "blockedMask", "completed", "empty", "direct", "indirect")
    return (isinstance(state, dict) and type(frame) is int and type(different) is int
            and all(type(state.get(k)) is int and 0 <= state[k] < 2**32 for k in fields)
            and state["frame"] == frame and state["different"] == different and 0 < different < SIZE // 4
            and state.get("mode") == "pixels" and state["rgb"] <= 0xffffff
            and state["blockedMask"] == 0 and state.get("planeEnables") == ["A1"])


def publication_planes(directory, planes, published):
    """Merge post-snapshot observations into a new list for the closed-run audit.

    The start of the read is the conservative timestamp. The consumer must
    still require a preceding latch, DMA evidence and a timely publication.
    No confirmation may override a K28 observation or repair a different row.
    """
    def metadata(name):
        try:
            with retention.reader(directory / name) as stream:
                body = json.load(stream)
        except FileNotFoundError:
            return {}
        if not isinstance(body, dict):
            raise ValueError(f"Invalid {name}")
        return body

    args = metadata("experiment.json").get("args", {})
    summary = metadata("recording.json")
    if not isinstance(args, dict):
        raise ValueError("Invalid experiment arguments")
    requested = args.get("confirm_plane")
    enabled = summary.get("confirm_plane")
    if (requested is None or requested is False or requested == "False") and not enabled:
        if any("plane_sample_us" in row for row in published) or "plane_confirmations" in summary:
            raise ValueError("Unexpected A1 confirmation references")
        return planes
    if not (requested is None or requested is True or requested == "True") or enabled is not True:
        raise ValueError("Inconsistent A1 confirmation profile")

    try:
        payload = _read_private(directory / CONFIRMATIONS, limit=_confirmation_limit(len(published)))
    except FileNotFoundError as error:
        raise ValueError("Missing A1 plane confirmations") from error
    archive = json.loads(payload)
    checks = summary.get("plane_confirmations")
    atomic = summary.get("live_bus") is True
    if atomic != (args.get("live_bus") == "True"):
        raise ValueError("Inconsistent live bus profile")
    if (not isinstance(checks, dict) or checks.get("sha256") != hashlib.sha256(payload).hexdigest()
            or not isinstance(archive, dict) or type(archive.get("version")) is not int or archive["version"] != 1
            or archive.get("run") != directory.name or archive.get("clock") != "CLOCK_MONOTONIC"
            or not isinstance(archive.get("samples"), list)
            or type(summary.get("publications")) is not int
            or len(archive["samples"]) != len(published) or summary["publications"] != len(published)):
        raise ValueError("Invalid or incomplete A1 plane confirmations")

    times = [t for t, _ in planes]
    if any(type(t) is not int for t in times) or any(t >= u for t, u in zip(times, times[1:])):
        raise ValueError("Unordered K28 observations")
    extra = []
    previous_frame = previous_us = -1
    for row, item in zip(published, archive["samples"], strict=True):
        if not isinstance(row, dict) or not isinstance(item, dict):
            raise ValueError("Malformed A1 confirmation")
        start, stop, state = item.get("start_us"), item.get("stop_us"), item.get("state")
        frame, different = row.get("frame"), row.get("different")
        stamp, host, digest = row.get("monotonic_us"), row.get("host_us"), row.get("sha256")
        if (not all(type(v) is int for v in (start, stop, stamp, host, frame, different,
                                              row.get("plane_sample_us"), item.get("monotonic_us"), item.get("host_us")))
                or not previous_us < start <= stop <= stamp <= host or frame <= previous_frame
                or not _active_sample(state, frame, different)
                or row.get("plane_sample_us") != start or row.get("plane") != "A1" or row.get("category") != "HYBRID"
                or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)
                or (item.get("monotonic_us"), item.get("host_us"), item.get("sha256")) != (stamp, host, digest)):
            raise ValueError(f"Inconsistent A1 plane confirmation at frame {frame}")
        index = bisect_right(times, start)
        # A bus slot commits pixels, latch and state together. A file request
        # needs an interval without other observations instead.
        if not index or (not atomic and index < len(times) and times[index] <= host):
            raise ValueError("A1 confirmation outside the capture interval")
        prior_us, prior = planes[index - 1]
        if (not isinstance(prior, dict) or type(prior.get("frame")) is not int or prior["frame"] > frame
                or ((prior_us == start or prior["frame"] == frame) and prior != state)):
            raise ValueError("Conflicting K28 and A1 observations")
        if prior_us != start:
            extra.append((start, state))
        previous_frame, previous_us = frame, host
    return sorted([*planes, *extra], key=lambda pair: pair[0])


STEP_S = 0.1
SCAN_TIMEOUT_S = 2.5


@contextmanager
def _reserved_request(path, attempt, k28):
    """Reserve one frame on tmpfs while keeping the request invisible and zero length."""
    directory = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
    try:
        fd = os.open(".", os.O_TMPFILE | os.O_RDWR, 0o600, dir_fd=directory)
        with os.fdopen(fd, "r+b") as output:
            allocate = ctypes.CDLL(None, use_errno=True).fallocate
            allocate.argtypes = ctypes.c_int, ctypes.c_int, ctypes.c_int64, ctypes.c_int64
            # FALLOC_FL_KEEP_SIZE leaves the byte count under the producer's control.
            attempt["fallocate_start_us"] = k28.mono_us()
            cpu_start = time.thread_time_ns()
            result = allocate(fd, 1, 0, SIZE + 8)
            attempt["fallocate_cpu_us"] = (time.thread_time_ns() - cpu_start) // 1000
            attempt["fallocate_stop_us"] = k28.mono_us()
            if result:
                code = ctypes.get_errno()
                raise OSError(code, os.strerror(code))
            if os.fstat(fd).st_size:
                raise ValueError("A reserved scan request must be empty")
            attempt["reserved_us"] = k28.mono_us()
            if attempt["reserved_us"] - attempt["start_us"] >= SCAN_TIMEOUT_S * 1_000_000:
                raise TimeoutError("A1 reservation exceeded the scan budget")
            # Link only after allocation. An existing request fails without being replaced.
            os.link(f"/proc/self/fd/{fd}", path.name, dst_dir_fd=directory, follow_symlinks=True)
            yield output
    finally:
        os.close(directory)


def _polled_snapshot(root, poll_ms, attempt, k28, *, preallocate=False):
    """Mirror board.snapshot for fast polling only. The producer unlinks the open file."""
    request = root / "frame.req"
    opening = _reserved_request(request, attempt, k28) if preallocate else request.open("x+b")
    with opening as output:
        try:
            # A paused VM also pauses the producer. One step can use at most STEP_S of the
            # budget. The full pause stays in the request times and in every continuity check.
            budget, paused, waits, last = SCAN_TIMEOUT_S, 0.0, 0, time.monotonic()
            if preallocate:
                budget -= (k28.mono_us() - attempt["start_us"]) / 1_000_000
            while (size := os.fstat(output.fileno()).st_size) != SIZE + 8:
                now = time.monotonic()
                budget -= min(now - last, STEP_S)
                if now - last > STEP_S:
                    paused += now - last - STEP_S
                    attempt["paused_us"] = round(paused * 1e6)
                last = now
                if budget < 0:
                    reason = "timeout"
                    if size:
                        reason = "truncated" if size < SIZE + 8 else "oversized"
                    attempt.update(waits=waits, bytes_observed=size, outcome=reason)
                    raise TimeoutError("No current scanout from the J285")
                time.sleep(poll_ms / 1000)
                waits += 1
            # First observed complete size, not the producer's write time.
            attempt.update(waits=waits, ready_us=k28.mono_us(), bytes_observed=size)
            data = output.read(SIZE)
            frame, different = struct.unpack("<II", output.read(8))
        finally:
            request.unlink(missing_ok=True)
    if len(data) != SIZE or different >= SIZE // 4:
        raise ValueError("Invalid J285 frame")
    return frame, different, k28.board.bitmap(data)


def _scan_report(output, attempts, poll_ms):
    """Summarize on close. Request times are host observations, never latch timestamps."""
    def timing(first, last):
        values = sorted(r[last] - r[first] for r in attempts if first in r and last in r)
        if not values:
            return dict(count=0, median=None, p95=None, maximum=None)
        return dict(count=len(values), median=median(values),
                    p95=values[(len(values)*95-1)//100], maximum=values[-1])

    outcomes = Counter()
    maxima = {}
    for row in attempts:
        key = row["outcome"]
        outcomes[key] += 1
        maxima[key] = max(maxima.get(key, 0), row["end_us"] - row["start_us"])
    summary = dict(outcomes=dict(outcomes), max_us_by_outcome=maxima,
                   total_us=timing("start_us", "end_us"), wait_us=timing("start_us", "ready_us"),
                   read_bmp_us=timing("ready_us", "snapshot_us"), check_us=timing("check_start_us", "check_end_us"),
                   publish_us=timing("check_end_us", "published_us"))
    payload = retention.encode(dict(version=1, run=output.name, clock="CLOCK_MONOTONIC",
                                    scan_poll_ms=poll_ms, summary=summary, attempts=attempts))
    with retention.publish(output / SCAN_REQUESTS) as path:
        _stage(path, payload, limit=len(payload))
    return dict(file=SCAN_REQUESTS, attempts=len(attempts), sha256=hashlib.sha256(payload).hexdigest())


def recorder(paired, interval_ms, *, confirm_plane=False, scan_poll_ms=20, a1_compression=1,
             request_root=None, scan_preallocate=False):
    _check_compression(a1_compression)
    if request_root is not None and not confirm_plane:
        raise ValueError("A separate request directory requires plane confirmation")
    if type(scan_poll_ms) is not int or scan_poll_ms not in (1, 2, 5, 20):
        raise ValueError("Scan polling interval must be 1, 2, 5 or 20 ms")
    if scan_poll_ms != 20 and confirm_plane is not True:
        raise ValueError("Fast scan polling requires plane confirmation")
    if scan_preallocate and (request_root is None or scan_poll_ms == 20):
        raise ValueError("A1 reservation requires a private tmpfs and fast polling")
    if __package__:
        from .bench import save
    else:
        from bench import save
    import mmi_j285_lab as k28

    class Recorder(k28.LivePlane):
        def __init__(self, path, output, record_changes):
            # The original compositor needs its first 32 uncompressed images.
            super().__init__(path, output, record_changes and paired)
            self.enabled = record_changes
            self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="a1")
            self.queue = []
            self.unique = set()
            self.pending = None
            self.size = 0
            if confirm_plane:
                self.confirmations = []
                self.rejected = Counter()
                if scan_poll_ms != 20:
                    self.attempts = []

        def publish(self, name, data):
            super().publish(name, data)
            if self.enabled and name == "current.bgrx":
                self.pending = data

        def _confirmed_sample(self, root, state):
            # LivePlane.sample has no callback between snapshot and publication.
            # Keep its wire format and sampling budget, without patching board globals.
            if not state or state["blockedMask"] or not state["different"] or state.get("planeEnables") != ["A1"]:
                if self.last and state:
                    self.clear()
                return
            now = k28.mono_us()
            if now < self.due:
                return
            self.due = now + interval_ms * 1000
            inbox = root if request_root is None else request_root
            if scan_poll_ms == 20:
                self._check_snapshot(root, state, k28.board.snapshot(inbox))
                return
            attempt = dict(start_us=now, before_frame=state["frame"], outcome="interrupted")
            self.attempts.append(attempt)
            try:
                shot = _polled_snapshot(inbox, scan_poll_ms, attempt, k28, preallocate=scan_preallocate)
                attempt.update(snapshot_us=k28.mono_us(), frame=shot[0], different=shot[1])
                attempt["outcome"] = self._check_snapshot(root, state, shot, attempt)
            except Exception as error:
                attempt["error"] = type(error).__name__
                if attempt["outcome"] == "interrupted":
                    attempt["outcome"] = attempt["error"]
                raise
            finally:
                attempt["end_us"] = k28.mono_us()

        def _check_snapshot(self, root, state, shot, attempt=None):
            frame, different, bmp = shot
            if not different:
                self.clear()
                self.rejected["uniform"] += 1
                return "uniform"
            if frame < state["frame"] or (self.frames and frame <= self.frames[-1]["frame"]):
                self.rejected["non_advancing_snapshot"] += 1
                return "non_advancing_snapshot"
            start = k28.mono_us()
            current = k28.board.display_sample(root)
            stop = k28.mono_us()
            if attempt is not None:
                attempt.update(check_start_us=start, check_end_us=stop,
                               after_frame=current["frame"] if current else None)
            if not _active_sample(current, frame, different):
                reason = "advanced_plane" if current and current.get("frame", -1) > frame else "inconsistent_plane"
                self.rejected[reason] += 1
                self.clear()
                return reason
            pixels = memoryview(bmp)[54:]
            if len(pixels) != SIZE:
                raise ValueError("Incomplete A1 snapshot")
            digest = hashlib.sha256(pixels).hexdigest()
            if self.last != digest:
                self.publish("current.bgrx", pixels)
                self.last = digest
            record = dict(category="HYBRID", plane="A1", frame=frame, monotonic_us=k28.mono_us(), sha256=digest)
            self.publish("current.json", json.dumps(record).encode())
            host = k28.mono_us()
            self.frames.append(dict(record, host_us=host, different=different, plane_sample_us=start))
            self.confirmations.append(dict(start_us=start, stop_us=stop, state=current,
                                           monotonic_us=record["monotonic_us"], host_us=host, sha256=digest))
            if attempt is not None:
                attempt["published_us"] = host
            if self.saved is not None and len(self.saved) < 32 and digest not in self.saved:
                with (self.output / f"live-{frame:06}.bgrx").open("xb") as stream:
                    stream.write(pixels)
                self.saved.add(digest)
            return "published"

        def sample(self, root, state):
            before = len(self.frames)
            if confirm_plane:
                self._confirmed_sample(root, state)
            else:
                super().sample(root, state)
            if len(self.frames) == before:
                return
            if not confirm_plane:
                self.due += interval_ms * 1000 - 240000
            image, self.pending = self.pending, None
            if image is None:
                return
            frame = self.frames[-1]
            digest = frame["sha256"]
            if digest in self.unique or (self.saved and digest in self.saved):
                return
            # Keep the original write-back limit. A slow level-6 worker must
            # fail the capture explicitly instead of stalling the sampling thread.
            while self.queue and (len(self.queue) >= 3 or self.queue[0].done()):
                if a1_compression == 6 and not self.queue[0].done():
                    raise RuntimeError(f"A1 compression queue full at frame {frame['frame']}")
                self.size += self.queue.pop(0).result()
            path = self.output / f"live-{frame['frame']:06}.bgrx.zlib"
            self.queue.append(self.worker.submit(store, path, digest, image, compression=a1_compression))
            self.unique.add(digest)

        def close(self):
            try:
                super().close()
            finally:
                self.worker.shutdown()
            self.size += sum(task.result() for task in self.queue)
            extra: dict[str, object] = {}
            if confirm_plane:
                extra["scan_store"] = "tmpfs" if request_root is not None else "disk"
                if scan_preallocate:
                    extra["scan_preallocate"] = True
                extra.update(confirm_plane=True, plane_confirmations=dict(
                    sha256=_write_confirmations(self.output, self.confirmations), rejected=dict(self.rejected)))
                if scan_poll_ms != 20:
                    requests = _scan_report(self.output, self.attempts, scan_poll_ms)
                    if scan_preallocate:
                        requests["allocation_cpu_clock"] = "CLOCK_THREAD_CPUTIME_ID"
                    extra.update(scan_poll_ms=scan_poll_ms, scan_requests=requests)
            save(self.output / "recording.json", dict(interval_ms=interval_ms, a1_compression=a1_compression,
                 publications=len(self.frames), compressed=len(self.unique), compressed_bytes=self.size,
                 source_bytes=len(self.unique) * SIZE, raw=len(self.saved or ()),
                 plane="A1", format="BGRX", width=1920, height=720, **extra))

    return Recorder


def bus_recorder(paired, path, *, a1_compression=1, workers=3, backlog=64):
    """Record every latch of the live bus outside the runner loop and the live path.

    One thread only empties the ring, so a slow disk cannot cost a frame. One
    hashes and archives. One keeps current.* for the file readers, latest first.
    An overwritten latch is counted, no frame is repeated or invented."""
    _check_compression(a1_compression)
    from bench import save
    import bus
    import mmi_j285_lab as k28

    class BusRecorder(k28.LivePlane):
        def __init__(self, live, output, record_changes):
            super().__init__(live, output, record_changes and paired)
            self.unique = set()
            self.tasks = []
            self.size = self.deepest = 0
            self.confirmations = []
            self.counts = Counter()
            self.errors = []
            self.stopped = threading.Event()
            self.frame_queue = queue.Queue(backlog)
            self.pixels = self.digest = None
            self.latest = None, None  # Record and pixels, replaced together.
            self.fresh = threading.Event()
            self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="a1")
            self.bus = bus.Bus(path)
            bus.publish(live, path)
            self.threads = [threading.Thread(target=self.guard, args=(step,), name=step.__name__)
                            for step in (self.collect, self.archive, self.offer)]
            for thread in self.threads:
                thread.start()

        def sample(self, root, state):
            if self.errors:
                raise RuntimeError("A1 bus recording failed") from self.errors[0]

        def guard(self, step):
            try:
                step()
            except Exception as error:
                self.errors.append(error)

        def collect(self):
            following = 1
            try:
                while not self.errors:
                    last = self.stopped.is_set()
                    seen, newest = self.bus.bell(), self.bus.newest()
                    if following > newest:
                        if last:
                            return
                        self.bus.wait(seen, .25)
                        continue
                    lost = max(0, newest - self.bus.slots + 1 - following)
                    frame = self.bus.frame(following + lost)
                    self.counts["overwritten"] += lost + (frame is None)
                    following += lost + 1
                    if frame is not None:
                        self.frame_queue.put(frame)
                        self.deepest = max(self.deepest, self.frame_queue.qsize())
            finally:
                self.frame_queue.put(None)

        def archive(self):
            while (frame := self.frame_queue.get()) is not None:
                if not self.errors:  # After a failure only keep the collector free to stop.
                    try:
                        self.record(*frame)
                    except Exception as error:
                        self.errors.append(error)

        def record(self, meta, pixels):
            state = meta["state"]
            if (state is None or state["blockedMask"] or not state["different"]
                    or state["planeEnables"] != ["A1"]):
                self.counts["inactive"] += 1
                self.latest = None, None
                self.fresh.set()
                return
            if pixels != self.pixels:
                self.pixels, self.digest = pixels, hashlib.sha256(pixels).hexdigest()
                if meta["proven"] and zlib.crc32(pixels) != meta["scan_crc"]:
                    raise ValueError(f"A1 bus pixels differ from the scan at latch {meta['latch']}")
                self.store(state["frame"], self.digest, pixels)
            stamp, host = meta["committed_us"], k28.mono_us()
            record = dict(category="HYBRID", plane="A1", frame=state["frame"], monotonic_us=stamp,
                          sha256=self.digest)
            self.frames.append(dict(record, host_us=host, different=state["different"], plane_sample_us=stamp,
                                    latch=meta["latch"], latch_us=meta["latch_us"], scanned_us=meta["scanned_us"]))
            self.confirmations.append(dict(start_us=stamp, stop_us=stamp, state=state, monotonic_us=stamp,
                                           host_us=host, sha256=self.digest))
            self.latest = dict(record, changes=meta["changes"], different=state["different"]), pixels
            self.fresh.set()

        def store(self, frame, digest, pixels):
            if digest in self.unique or (self.saved is not None and digest in self.saved):
                return
            if self.saved is not None and len(self.saved) < 32:
                with (self.output / f"live-{frame:06}.bgrx").open("xb") as stream:
                    stream.write(pixels)
                self.saved.add(digest)
                return
            while self.tasks and (len(self.tasks) >= 16 or self.tasks[0].done()):
                self.size += self.tasks.pop(0).result()
            name = self.output / f"live-{frame:06}.bgrx.zlib"
            self.tasks.append(self.pool.submit(store, name, digest, pixels, compression=a1_compression))
            self.unique.add(digest)

        def offer(self):
            """Keep current.* valid for the tools that read files. Never faster than every 100 ms."""
            while not self.stopped.wait(.1) and not self.errors:
                fresh = self.fresh.wait(.4)
                self.fresh.clear()
                record, pixels = self.latest
                if record is None:
                    if self.last:
                        self.clear()
                    continue
                record = dict(record)
                changes, different = record.pop("changes"), record.pop("different")
                if not fresh:  # The device still scans the same plane. Refresh its stamp.
                    scan = self.bus.status()
                    if (not scan or not scan["state"] or scan["changes"] != changes
                            or scan["state"]["different"] != different):
                        continue
                    record.update(frame=scan["state"]["frame"], monotonic_us=scan["us"])
                if record["sha256"] != self.last:
                    self.publish("current.bgrx", pixels)
                    self.last = record["sha256"]
                self.publish("current.json", json.dumps(record).encode())

        def close(self):
            self.stopped.set()
            for thread in self.threads:
                thread.join()
            (self.path / bus.LINK).unlink(missing_ok=True)
            try:
                super().close()
            finally:
                self.pool.shutdown()
            self.size += sum(task.result() for task in self.tasks)
            digest = _write_confirmations(self.output, self.confirmations)
            save(self.output / "recording.json", dict(
                live_bus=True, slots=self.bus.slots, latches=self.bus.newest(), interval_ms=0,
                a1_compression=a1_compression, overwritten=self.counts["overwritten"],
                inactive=self.counts["inactive"], deepest_backlog=self.deepest,
                publications=len(self.frames), compressed=len(self.unique), compressed_bytes=self.size,
                source_bytes=len(self.unique) * SIZE, raw=len(self.saved or ()), scan_store="tmpfs",
                plane="A1", format="BGRX", width=1920, height=720, confirm_plane=True,
                plane_confirmations=dict(sha256=digest, rejected={})))
            self.bus.close()
            self.sample(None, None)

    return BusRecorder


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        description="Restore selected compacted K28 rasters.", allow_abbrev=False,
        epilog="For new live A1 rasters only, use --a1-compression {1,6} with lab/start or "
               "lab/run.py --capture-ms MS (default 1). Restore reads either level automatically.")
    parser.add_argument("command", choices=["restore"])
    parser.add_argument("run", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("names", metavar="original.bgrx", nargs="+")
    args = parser.parse_args()
    try:
        restore(args.run, args.destination, args.names)
    except (OSError, ValueError, RecursionError) as error:
        parser.exit(1, f"capture: {error}\n")
