"""Shared-memory path between the SW0088 devices, the runner and the viewer.

The runner creates one private file on tmpfs. QEMU writes every new A1 latch
into a ring of slots, the runner posts vehicle commands and the KSS peer its
receipts. A futex wakes readers in other processes, so nobody polls a file.
Same layout as include/mmi_lab_bus.h in the QEMU tree.
"""
import ctypes
import errno
import json
import mmap
import os
from pathlib import Path
import select
import stat
import struct
import threading
import time

import numpy as np

MAGIC, VERSION = 0x5355423544414c33, 1
PAGE = 4096
WIDTH, HEIGHT = 1920, 720
PIXELS = WIDTH * HEIGHT * 4
SLOT = PAGE + PIXELS
HEAD = struct.Struct("<QIIII")
DOORBELL, NEWEST, STATUS, INPUT, RECEIPT = 24, 32, 40, 104, 128
STATE = struct.Struct("<12I")
FRAME = struct.Struct("<QQQQQQ10I12I")
FIELDS = ("sequence", "latch_us", "scanned_us", "committed_us", "draws", "fragments",
          "tick", "latch", "live", "changes", "scan_crc", "target_crc", "dma_pages", "proven",
          "pending", "resets")
MODES = ("off", "unsupported", "unmapped", "uniform", "pixels")
PLANES = ["ABC"[bit // 5] + ("cursor" if bit % 5 == 0 else str(bit % 5)) for bit in range(14)]
LINK = "live.bus"
WAIT, WAKE, SYS_FUTEX = 0, 1, 202
IN_MOVED_TO = 0x80

_libc = ctypes.CDLL(None, use_errno=True)


class _Timespec(ctypes.Structure):
    _fields_ = [("sec", ctypes.c_long), ("nsec", ctypes.c_long)]


def now_us():
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC) // 1000


def plane_state(words):
    """Decode the twelve words of scan.state version 2 like board.display_sample."""
    version, frame, mode, color, different, jobs, blocked, empty, direct, indirect, mask, end = words
    if (version != 2 or frame != end or mode >= len(MODES) or color > 0xffffff or blocked > 15 or mask >> 14
            or different >= WIDTH * HEIGHT or bool(different) != (MODES[mode] == "pixels")):
        return None
    return {"frame": frame, "mode": MODES[mode], "rgb": color if mode >= 3 else None,
            "different": different, "completed": jobs, "blockedMask": blocked, "empty": empty,
            "direct": direct, "indirect": indirect,
            "planeEnables": [name for bit, name in enumerate(PLANES) if mask & (1 << bit)]}


def create(path, slots=8):
    """Reserve every page now. A full tmpfs must fail here, not in QEMU."""
    if not 2 <= slots <= 64:
        raise ValueError("Use 2 to 64 frame slots")
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.posix_fallocate(fd, 0, PAGE + slots * SLOT)
        os.pwrite(fd, HEAD.pack(MAGIC, VERSION, slots, WIDTH, HEIGHT), 0)
    finally:
        os.close(fd)


class Bus:
    """Map one bus. Only the runner opens it writable, for commands and wake-ups."""

    def __init__(self, path, *, writable=False):
        fd = os.open(path, (os.O_RDWR if writable else os.O_RDONLY) | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077
                    or info.st_size < PAGE + 2 * SLOT):
                raise ValueError("Expected a private live bus file")
            self.map = mmap.mmap(fd, info.st_size, mmap.MAP_SHARED,
                                 mmap.PROT_READ | (mmap.PROT_WRITE if writable else 0))
        finally:
            os.close(fd)
        self.key = info.st_dev, info.st_ino
        self.view = memoryview(self.map)
        magic, version, self.slots, width, height = HEAD.unpack_from(self.map)
        if ((magic, version, width, height) != (MAGIC, VERSION, WIDTH, HEIGHT)
                or info.st_size != PAGE + self.slots * SLOT):
            self.close()
            raise ValueError("Unexpected live bus layout")
        self.address = np.frombuffer(self.map, np.uint8).ctypes.data

    def close(self):
        self.view.release()
        self.map.close()

    def bell(self):
        return struct.unpack_from("<I", self.map, DOORBELL)[0]

    def wait(self, seen, timeout):
        """Sleep until the doorbell differs from seen. Return its current value."""
        value = self.bell()
        if value != seen or timeout <= 0:
            return value
        limit = _Timespec(int(timeout), int(timeout % 1 * 1e9))
        if _libc.syscall(SYS_FUTEX, ctypes.c_void_p(self.address + DOORBELL), WAIT, ctypes.c_uint32(seen),
                         ctypes.byref(limit), None, 0) and ctypes.get_errno() not in (
                             errno.EAGAIN, errno.EINTR, errno.ETIMEDOUT):
            raise OSError(ctypes.get_errno(), "Live bus wait failed")
        return self.bell()

    def ring(self):
        # A lost increment between two writers still wakes everybody now, and
        # readers compare the state they care about, not the count.
        struct.pack_into("<I", self.map, DOORBELL, (self.bell() + 1) & 0xffffffff)
        _libc.syscall(SYS_FUTEX, ctypes.c_void_p(self.address + DOORBELL), WAKE, 2**31 - 1, None, None, 0)

    def newest(self):
        return struct.unpack_from("<Q", self.map, NEWEST)[0]

    def status(self):
        """Last scan of the plane, or None while the device is updating it."""
        for _ in range(4):
            lock, *words = struct.unpack_from("<I13I", self.map, STATUS)
            stamp, = struct.unpack_from("<Q", self.map, STATUS + 56)
            if not lock & 1 and struct.unpack_from("<I", self.map, STATUS)[0] == lock:
                state = plane_state(words[:12]) if lock else None
                return state and dict(state=state, changes=words[12], us=stamp)
        return None

    def held(self, start, sequence):
        return struct.unpack_from("<Q", self.map, start)[0] == sequence

    def meta(self, sequence):
        """Describe one latch. None means that the writer has already reused its slot."""
        start = PAGE + (sequence - 1) % self.slots * SLOT
        if not self.held(start, sequence):
            return None
        values = FRAME.unpack_from(self.map, start)
        if not self.held(start, sequence):
            return None
        return dict(zip(FIELDS, values), state=plane_state(values[len(FIELDS):]))

    def frame(self, sequence, target=None):
        """Copy one latch with its pixels, or None like meta()."""
        start = PAGE + (sequence - 1) % self.slots * SLOT
        meta = self.meta(sequence)
        if meta is None:
            return None
        with self.view[start + PAGE:start + SLOT] as source:
            if target is None:
                target = bytes(source)
            else:
                target[:] = source
        return (meta, target) if self.held(start, sequence) else None

    def post(self, command, speed_kmh, tach_rpm, key=0):
        """Offer a command to the next KSS request of the guest."""
        lock, = struct.unpack_from("<I", self.map, INPUT)
        struct.pack_into("<I", self.map, INPUT, lock + 1)
        struct.pack_into("<IHHIQ", self.map, INPUT + 4, command, speed_kmh, tach_rpm, key, now_us())
        struct.pack_into("<I", self.map, INPUT, lock + 2)

    def receipt(self):
        picked, confirmed, picked_us, confirmed_us = struct.unpack_from("<IIQQ", self.map, RECEIPT)
        return dict(picked=picked, confirmed=confirmed, picked_us=picked_us, confirmed_us=confirmed_us)


def published(directory):
    """Resolve the bus of the current run from the viewer directory."""
    link = Path(directory) / LINK
    path = Path(os.readlink(link))
    if not path.is_absolute() or path.name != LINK:
        raise ValueError("Unexpected live bus link")
    return path


def publish(directory, path):
    link = Path(directory) / LINK
    link.unlink(missing_ok=True)
    link.symlink_to(path)


class Watch:
    """Block until a file is renamed into one directory."""

    def __init__(self, directory):
        self.fd = _libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if self.fd < 0 or _libc.inotify_add_watch(self.fd, os.fsencode(directory), IN_MOVED_TO) < 0:
            raise OSError(ctypes.get_errno(), "Cannot watch the viewer directory")

    def wait(self, timeout):
        if select.select([self.fd], [], [], timeout)[0]:
            os.read(self.fd, 65536)

    def close(self):
        os.close(self.fd)


def vehicle_input(path):
    """Forward viewer commands to the KSS peer without the 50 ms runner tick."""
    import mmi_j285_lab as k28

    class BusVehicle(k28.VehicleInput):
        def __init__(self, live, output, root, mfl=False):
            super().__init__(live, output, root, mfl)
            self.bus = Bus(path, writable=True)
            self.watch = Watch(live)
            self.stop = threading.Event()
            self.error = None
            self.beat()
            self.thread = threading.Thread(target=self.pump, name="vehicle-bus")
            self.thread.start()

        def sample(self):
            if self.error is not None:
                raise RuntimeError("Vehicle bus failed") from self.error

        def pump(self):
            try:
                while not self.stop.is_set():
                    seen = self.bus.bell()
                    if self.pending:
                        if not self.confirm():
                            self.bus.wait(seen, .25)
                    else:
                        self.receive(k28.mono_us())
                        if self.pending:
                            row = self.pending
                            self.bus.post(row["seq"], row["speed_kmh"], row["tach_rpm"],
                                          k28.MFL_KEYS[row["key"]] if "key" in row else 0)
                        else:
                            self.watch.wait(.25)
                    if k28.mono_us() >= self.due:
                        self.beat()
            except Exception as error:
                self.error = error

        def confirm(self):
            receipt = self.bus.receipt()
            if receipt["confirmed"] != self.pending["seq"]:
                return False
            self.state, self.pending = self.pending, None
            self.events.append(dict(name="vehicle.spi_ack", host_us=k28.mono_us(), picked_us=receipt["picked_us"],
                                    confirmed_us=receipt["confirmed_us"], **self.state))
            self.beat()
            return True

        def beat(self):
            self.due = now = k28.mono_us()
            state = dict(self.state, host_us=now)
            if self.mfl:
                state["mfl"] = True
            pending = self.path / ".vehicle.tmp"
            pending.write_text(json.dumps(state))
            pending.replace(self.path / "vehicle.json")
            self.due += 500000
            self.bus.ring()

        def close(self):
            self.stop.set()
            self.thread.join()
            self.watch.close()
            self.bus.close()
            super().close()
            self.sample()

    return BusVehicle
