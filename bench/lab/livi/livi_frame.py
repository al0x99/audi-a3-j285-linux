"""C03 snapshot -> GNAV CSI. Only the stationary, simulated NAVI bench may opt in."""

import hashlib
import json
import os
from pathlib import Path
import stat
import time

ROI = (712, 291, 1208, 570)  # Classic, below the CSI marker and inside the undimmed area.
COMPACT_ROI = ROI  # A separate, recorded cell can opt into a map-preserving position.
MAX_AGE_NS = 250_000_000
SOURCE = "LIVI NATIVE"
FIELDS = {"seq", "mono_ns", "width", "height", "format", "source", "sha256"}


def configured(options, live):
    path = os.environ.get("A3_LIVI_FRAME")
    guarded = "A3_VIEW_PARK" in os.environ or "A3_VIEW_SOURCE" in os.environ
    if path is None:
        if guarded:
            raise ValueError("Missing VIEW source")
        return None
    path = Path(path)
    if (not path.is_absolute() or path.name != "current.bin" or ".." in path.parts
            or not os.environ.get("A3_CELL") or not options.standalone or options.accel != "tcg"
            or options.mmi_peer != "navigation" or not options.input or not options.bap_nodes
            or options.nav_fsg != 0 or options.nav_drive or options.nav_tour
            or options.attach or options.lab_signal or getattr(options, "nav_bench_film", None)):
        raise ValueError("A3_LIVI_FRAME requires an absolute current.bin and the stationary GNAV ready profile")
    if not guarded:
        return Feed(path, live)
    if "A3_VIEW_PARK" not in os.environ or "A3_VIEW_SOURCE" not in os.environ:
        raise ValueError("Incomplete parked VIEW binding")
    if __package__:
        from . import view_park
    else:
        import view_park
    owner = view_park.decode(os.environ["A3_VIEW_PARK"])
    source = Path(os.environ["A3_VIEW_SOURCE"])
    view_park.check(owner["cell"] == os.environ["A3_CELL"] and owner["run"] == options.name
                    and path.parent.name == "a3-livi-" + options.name and source.name == "view-park.json"
                    and source.parent.parent == path.parent.parent and source.parent.name.endswith("-" + owner["session"]))
    view_park.private(path.parent, directory=True)
    return Feed(path, live, view_park.Gate(owner, live, source))


class Rejected(ValueError):
    """Only fixed reason codes, never untrusted metadata, go into the run log."""


def _object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise Rejected("duplicate-key")
    return obj


def _open(path):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
        os.close(fd)
        raise Rejected("file")
    return os.fdopen(fd, "rb")


def _age(stamp):
    age = time.monotonic_ns() - stamp
    if age < 0:
        raise Rejected("future")
    if age > MAX_AGE_NS:
        raise Rejected("stale")
    return age


def read_frame(path, *, archived=False):
    # One descriptor holds one immutable publication even across os.replace().
    with _open(path) as stream:
        line = stream.readline(4097)
        if len(line) > 4096 or not line.endswith(b"\n") or b"\r" in line:
            raise Rejected("header")
        h = json.loads(line.decode("ascii"), object_pairs_hook=_object)
        if (not isinstance(h, dict) or h.keys() != FIELDS or h["source"] != SOURCE or h["format"] != "BGRX"
                or any(type(h[k]) is not int or h[k] < 1 for k in ("seq", "mono_ns", "width", "height"))
                or h["width"] > 4096 or h["height"] > 4096 or h["width"] * h["height"] > 4096 * 2160):
            raise Rejected("schema")
        _age(h["mono_ns"])
        size = h["width"] * h["height"] * 4
        if archived:
            info = os.fstat(stream.fileno())
            if (info.st_mode & 0o077 or (h["width"], h["height"]) != (1280, 720)
                    or not os.path.samestat(info, (path.parent / f"{h['seq']}.bin").lstat())):
                raise Rejected("unbound-frame")
            h["_archive"] = info
        if os.fstat(stream.fileno()).st_size != len(line) + size:
            raise Rejected("length")
        pixels = stream.read(size + 1)
        if len(pixels) != size or hashlib.sha256(pixels).hexdigest() != h["sha256"]:
            raise Rejected("digest")
        _age(h["mono_ns"])
        return h, pixels


def compose(base, header, pixels, roi=ROI):
    """Fit the full source in the map ROI. Keep the original marker and every surrounding byte."""
    from PIL import Image

    if len(base) != 1920 * 720 * 4:
        raise Rejected("base-size")
    x, y, right, bottom = roi
    w, h = header["width"], header["height"]
    scale = min((right - x) / w, (bottom - y) / h)
    size = max(1, round(w * scale)), max(1, round(h * scale))
    src = Image.frombytes("RGB", (w, h), pixels, "raw", "BGRX")
    tile = Image.new("RGB", (right - x, bottom - y))
    dx, dy = (tile.width - size[0]) // 2, (tile.height - size[1]) // 2
    tile.paste(src.resize(size, Image.Resampling.BILINEAR), (dx, dy))
    rows = memoryview(tile.tobytes("raw", "BGRX"))
    out = bytearray(base)
    stride = tile.width * 4
    for row in range(tile.height):
        offset = ((y + row) * 1920 + x) * 4
        out[offset:offset + stride] = rows[row * stride:(row + 1) * stride]
    return bytes(out), (x + dx, y + dy, *size)


class Feed:
    def __init__(self, path, live, view=None):
        self.path, self.live = path, live
        self.last = self.instance = None
        self.view = view
        self.staged = None

    def _stationary(self, peer, vehicle_root):
        layout = peer.cluster.get("view") if peer.cluster else None
        if (not peer.synced or peer.first_navi is None or peer.context != 16 or peer.wanted != 16
                or layout not in ((0, 2) if self.view is not None else (0,))
                or peer.cluster != dict(state=3, context=16, view=layout, focus=8, synced=True)):
            raise Rejected("navi")
        if self.view is not None:
            try:
                state = self.view.sample(vehicle_root)
            except ValueError:
                raise Rejected("view-invalid") from None
            if state is None:
                raise Rejected("view-hold")
            # The barrier admits only Classic before the command, and only Compact after its release.
            if (state["seq"], layout) not in ((0, 0), (1, 2)):
                raise Rejected("view-transition")
            return state
        # In ready, the simulator republishes its zero state every 500 ms. No driver sends commands.
        if os.path.lexists(self.live / "vehicle-request.json"):
            raise Rejected("command")
        with _open(self.live / "vehicle.json") as stream:
            raw = stream.read(1025)
        v = json.loads(raw, object_pairs_hook=_object) if len(raw) <= 1024 else None
        if (not isinstance(v, dict) or not isinstance(v.get("instance"), str) or not v["instance"]
                or self.instance not in (None, v["instance"]) or type(v.get("host_us")) is not int
                or not 0 <= time.monotonic_ns() // 1000 - v["host_us"] <= 1_000_000
                or any(type(v.get(k)) is not int or v[k] != 0 for k in ("speed_kmh", "seq", "tach_rpm"))):
            raise Rejected("vehicle")
        # A request can disappear after K28 has staged it but before the next vehicle.json.
        try:
            (vehicle_root / "vehicle.bin").lstat()
        except FileNotFoundError:
            pass
        else:
            raise Rejected("pending")
        self.instance = v["instance"]
        return v

    def authorize(self, peer, root, data):
        """Check the last handoff too. Writing the staged CSI files can take hundreds of ms."""
        try:
            state = self._stationary(peer, root)
            if self.view is not None:
                tag = data.get("livi_view")
                if (state["seq"] != data.get("livi_vehicle_seq") or not isinstance(tag, dict)
                        or any(tag.get(k) != state["view"][k] for k in ("binding", "instance", "confirmed_us"))
                        or data["livi_mono_ns"] // 1000 <= state["view"]["confirmed_us"]):
                    raise Rejected("view-transition")
                archived = (self.path.parent / f"{data['livi_seq']}.bin").lstat()
                if (not self.staged or not os.path.samestat(archived, self.staged)
                        or archived.st_mtime_ns != self.staged.st_mtime_ns or archived.st_size != self.staged.st_size
                        or not stat.S_ISREG(archived.st_mode) or archived.st_uid != os.geteuid() or archived.st_mode & 0o077):
                    raise Rejected("unbound-frame")
                data["livi_view"]["commit_park_ns"] = state["view"]["park_ns"]
            if not stat.S_ISREG(self.path.lstat().st_mode):
                raise Rejected("file")
            return _age(data["livi_mono_ns"])
        except (OSError, ValueError, RecursionError) as exc:
            reason = str(exc) if isinstance(exc, Rejected) else type(exc).__name__
            raise Rejected("commit-" + reason) from None

    def offer(self, peer, data, base, stage, *, vehicle_root=None):
        """Check again after hashing and staging. Publish only one file, with the original CSI id."""
        vehicle_root = self.live if vehicle_root is None else vehicle_root
        begin = time.monotonic_ns()
        try:
            initial = self._stationary(peer, vehicle_root)
            h, pixels = read_frame(self.path, archived=self.view is not None)
            if self.view is not None and h["mono_ns"] // 1000 <= initial["view"]["confirmed_us"]:
                raise Rejected("view-transition")
            read = time.monotonic_ns()
            key = h["seq"], h["mono_ns"], h["width"], h["height"], h["sha256"]
            if self.last and key != self.last and (key[0] <= self.last[0] or key[1] <= self.last[1]):
                raise Rejected("sequence")
            compact = self.view is not None and initial["seq"] == 1
            image, rect = compose(base, h, pixels, COMPACT_ROI if compact else ROI)
            digest = hashlib.sha256(image).hexdigest()
            _age(h["mono_ns"])
            crc = stage(image)
            vehicle = self._stationary(peer, vehicle_root)
            if initial["seq"] != vehicle["seq"]:
                raise Rejected("view-transition")
            if not stat.S_ISREG(self.path.lstat().st_mode):
                raise Rejected("file")
            dt = _age(h["mono_ns"])
        except (OSError, ValueError, RecursionError) as exc:
            reason = str(exc) if isinstance(exc, Rejected) else type(exc).__name__
            data.update(livi_status=reason, livi_work_ns=time.monotonic_ns() - begin)
            return base, stage(base)
        data.update(livi_map_sha256=data["video_sha256"], livi_map_host_us=data["video_host_us"],
                    video_source=SOURCE, video_sha256=digest, video_host_us=h["mono_ns"] // 1000,
                    host_us=(h["mono_ns"] + dt) // 1000, livi_status="repeat" if key == self.last else "ok",
                    livi_seq=h["seq"], livi_mono_ns=h["mono_ns"], livi_sha256=h["sha256"],
                    livi_width=h["width"], livi_height=h["height"], livi_xywh=rect,
                    livi_dt_ns=dt, livi_read_ns=read - begin, livi_work_ns=h["mono_ns"] + dt - begin,
                    livi_vehicle_us=vehicle["host_us"], livi_speed_kmh=vehicle["speed_kmh"],
                    livi_vehicle_seq=vehicle["seq"])
        if self.view is not None:
            data["livi_view"] = vehicle["view"]
            self.staged = h["_archive"]
        self.last = key
        return image, crc
