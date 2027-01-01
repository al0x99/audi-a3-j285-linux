"""Receive one G04 stream from an owned, anonymous Linux pipe. No capture or storage."""

from dataclasses import dataclass, field
import fcntl
import hashlib
import json
import os
import re
import select
import stat
import threading
import time


APPLE_SIMULATOR = "APPLE SIMULATOR"
SIMULATED = "SIMULATED"
MAX_WIDTH, MAX_HEIGHT = 1920, 720
MAX_HEADER = 512  # Includes the LF.
MAX_TIMEOUT_MS = 250
_UINT64 = (1 << 64) - 1
_KEYS = {"origin", "width", "height", "format", "seq", "mono_ns", "sha256"}
_DIGEST = re.compile(r"[0-9a-fA-F]{64}")


@dataclass(frozen=True, slots=True, eq=False)
class Frame:
    """Immutable snapshot. Only the sender owns sender_mono_ns."""

    origin: str
    width: int
    height: int
    format: str
    seq: int
    sender_mono_ns: int
    sha256: str
    host_first_ns: int
    host_received_ns: int
    host_verified_ns: int
    host_deadline_ns: int
    pixels_changed: bool
    pixels: bytes = field(repr=False)


class _End(Exception):
    """Only fixed reason codes cross the reader boundary."""


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise _End("duplicate-key")
    return obj


def _header(line, origin, width, height, seq, previous_ns, timeout_ns):
    if not line or b"\r" in line or not line.isascii():
        raise _End("header")
    try:
        item = json.loads(line.decode("ascii"), object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        raise _End("header") from None
    if type(item) is not dict or item.keys() != _KEYS:
        raise _End("fields")
    if any(type(item[k]) is not int or not 1 <= item[k] <= _UINT64
           for k in ("width", "height", "seq", "mono_ns")):
        raise _End("integer")
    if item["origin"] != origin:
        raise _End("origin")
    if (item["width"], item["height"]) != (width, height):
        raise _End("geometry")
    if item["format"] != "BGRX":
        raise _End("format")
    if item["seq"] != seq:
        raise _End("sequence")
    stamp = item["mono_ns"]
    if previous_ns is not None:
        if stamp <= previous_ns:
            raise _End("sender-order")
        if stamp - previous_ns >= timeout_ns:
            raise _End("sender-gap")
    if type(item["sha256"]) is not str or not _DIGEST.fullmatch(item["sha256"]):
        raise _End("digest-field")
    return item


def _check_pipe(fd):
    if type(fd) is not int or fd < 0:
        raise ValueError("read-pipe-required")
    info = os.fstat(fd)
    flags = fcntl.fcntl(fd, fcntl.F_GETFL)
    if (not stat.S_ISFIFO(info.st_mode) or info.st_uid != os.geteuid()
            or flags & (os.O_ACCMODE | os.O_PATH | os.O_DIRECT) != os.O_RDONLY
            or os.readlink(f"/proc/self/fd/{fd}") != f"pipe:[{info.st_ino}]"):
        raise ValueError("read-pipe-required")


class Receiver:
    """One reader thread, one latest frame. Construction transfers sole ownership of fd."""

    def __init__(self, fd: int, *, width: int, height: int, expected_origin: str,
                 timeout_ms: int = MAX_TIMEOUT_MS):
        if type(width) is not int or type(height) is not int or not (
                1 <= width <= MAX_WIDTH and 1 <= height <= MAX_HEIGHT):
            raise ValueError("invalid-geometry")
        if type(expected_origin) is not str or expected_origin not in (APPLE_SIMULATOR, SIMULATED):
            raise ValueError("invalid-origin")
        if type(timeout_ms) is not int or not 1 <= timeout_ms <= MAX_TIMEOUT_MS:
            raise ValueError("invalid-timeout")
        _check_pipe(fd)
        self._width, self._height = width, height
        self._origin = expected_origin
        self._size = width * height * 4
        self._timeout_ns = timeout_ms * 1_000_000
        self._cv = threading.Condition()
        self._last: Frame | None = None
        self._reason: str | None = None
        self._fd = fd
        self._reader = select.poll()
        self._reader.register(fd, select.POLLIN)
        # A separate poller lets the console detect hangup even before the next read.
        self._loss = select.poll()
        self._loss.register(fd, 0)
        self._thread = threading.Thread(target=self._run, name="g04-pipe", daemon=True)
        os.set_inheritable(fd, False)
        os.set_blocking(fd, False)
        self._deadline = time.monotonic_ns() + self._timeout_ns
        self._thread.start()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    @property
    def reason(self) -> str | None:
        """None while receiving, otherwise the terminal reason. Never reconnect implicitly."""
        with self._cv:
            return self._reason

    def _finish(self, reason):
        with self._cv:
            if self._reason is None:
                self._reason = reason
                self._last = None
                self._cv.notify_all()

    def close(self) -> None:
        self._finish("closed")
        self._thread.join(timeout=1)
        if self._thread.is_alive():
            raise TimeoutError("reader-stop")

    def _live(self):
        frame = self._last
        if frame is None or self._loss.poll(0) or time.monotonic_ns() >= frame.host_deadline_ns:
            return None
        return frame

    def latest(self, after_seq: int = 0) -> Frame | None:
        """Nonblocking snapshot for the console, with an optional consumer cursor."""
        return self.wait_next(after_seq, timeout_ms=0)

    def current(self, frame: Frame) -> bool:
        """Recheck immediately before a handoff, especially after slow processing."""
        with self._cv:
            return frame is not None and self._live() is frame

    def wait_next(self, after_seq: int = 0, *, timeout_ms: int = MAX_TIMEOUT_MS) -> Frame | None:
        if type(after_seq) is not int or not 0 <= after_seq <= _UINT64:
            raise ValueError("invalid-cursor")
        if type(timeout_ms) is not int or not 0 <= timeout_ms <= MAX_TIMEOUT_MS:
            raise ValueError("invalid-wait")
        with self._cv:
            self._cv.wait_for(lambda: self._reason is not None or
                              (self._last is not None and self._last.seq > after_seq),
                              timeout_ms / 1000)
            frame = self._live()
            return frame if frame is not None and frame.seq > after_seq else None

    def _ready(self):
        # A short poll quantum bounds cancellation. Fragments never reset the deadline.
        while True:
            with self._cv:
                if self._reason is not None:
                    raise _End("closed")
            remaining = self._deadline - time.monotonic_ns()
            if remaining <= 0:
                raise _End("host-timeout")
            if self._reader.poll(min(20, (remaining + 999_999) // 1_000_000)):
                now = time.monotonic_ns()
                if now >= self._deadline:
                    raise _End("host-timeout")
                return now

    def _receive(self, seq, previous_ns, previous_digest):
        line = bytearray()
        first = None
        while True:
            ready = self._ready()
            try:
                # Even a 1x1 frame cannot overread the next header.
                chunk = os.read(self._fd, min(MAX_HEADER - len(line), self._size + 1))
            except BlockingIOError:
                continue
            if not chunk:
                raise _End("partial-header" if line else "eof")
            if first is None:
                first = ready
            part, lf, prefix = chunk.partition(b"\n")
            line.extend(part)
            if lf:
                break
            if len(line) >= MAX_HEADER:
                raise _End("header-limit")
        item = _header(line, self._origin, self._width, self._height, seq, previous_ns, self._timeout_ns)
        raw = bytearray(self._size)
        view = memoryview(raw)
        offset = len(prefix)
        view[:offset] = prefix
        while offset < self._size:
            self._ready()
            try:
                count = os.readv(self._fd, [view[offset:offset + 65536]])
            except BlockingIOError:
                continue
            if not count:
                raise _End("partial-pixels")
            offset += count
        received = time.monotonic_ns()
        if raw[3::4].count(0) != self._size // 4:
            raise _End("padding")
        digest = hashlib.sha256(raw).hexdigest()
        if digest != item["sha256"].lower():
            raise _End("digest")
        pixels = bytes(raw)
        verified = time.monotonic_ns()
        return Frame(item["origin"], self._width, self._height, item["format"], seq,
                     item["mono_ns"], digest, first, received, verified, first + self._timeout_ns,
                     digest != previous_digest, pixels)

    def _run(self):
        seq = 1
        previous_ns = previous_digest = None
        reason = "reader-error"
        try:
            while True:
                frame = self._receive(seq, previous_ns, previous_digest)
                with self._cv:
                    if self._reason is not None:
                        return
                    if self._loss.poll(0):
                        raise _End("eof")
                    if time.monotonic_ns() >= self._deadline:
                        raise _End("host-timeout")
                    self._deadline = frame.host_deadline_ns
                    self._last = frame
                    self._cv.notify_all()
                previous_ns, previous_digest = frame.sender_mono_ns, frame.sha256
                seq += 1
                del frame
        except _End as exc:
            reason = str(exc)
        except OSError:
            reason = "pipe-error"
        finally:
            self._finish(reason)
            os.close(self._fd)
