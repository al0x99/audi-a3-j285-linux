#!/usr/bin/env python3
"""Publish changes of one verified LIVI Cluster window on the lab's private Xvfb."""
import argparse
from contextlib import contextmanager
import ctypes as ct
import fcntl
import hashlib
import json
import os
from pathlib import Path
import select
import signal
import socket
import struct
import sys
import time


DISPLAY = ":77"
DEADLINE_NS = 250_000_000
# Leave the non-real-time scheduler 2 ms for unlink. Readers must still check age.
RETAIN_NS = DEADLINE_NS - 2_000_000
INTERVAL_NS = 1_000_000_000 // (15 if os.environ.get("A3_ARCHIVE_SIMULATED") == "1" else 60)
CURRENT = "current.bin"
# v11.1.0, local Linux build (LIVI) and published x86-64 release (livi-ui).
LIVI_BINARIES = {
    "3464a23c0727462cbd79c2ecb761672bc8508eb5adc13fa3d9e333b103096701",
    "79ed3dcecec8d7cf9be2f337554c26aa184c84b2ce84e5a057e82807b2ac5188",
}


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def is_tmpfs(info):
    device = f"{os.major(info.st_dev)}:{os.minor(info.st_dev)}"
    return any(line.split()[2] == device and " - tmpfs " in line
               for line in Path("/proc/self/mountinfo").read_text().splitlines())


def private_container():
    require(os.environ.get("DISPLAY") == DISPLAY, "expected DISPLAY=:77")
    require(Path("/.dockerenv").is_file() and os.geteuid() != 0, "private non-root Docker only")
    status = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines())
    require(int(status["NoNewPrivs"]) == 1 and int(status["CapBnd"], 16) == 0,
            "expected no-new-privileges and no capabilities")
    require(os.statvfs("/").f_flag & os.ST_RDONLY and set(os.listdir("/sys/class/net")) == {"lo"},
            "expected read-only root and isolated network")
    require(is_tmpfs(os.stat("/tmp")), "expected private /tmp on tmpfs")


@contextmanager
def output_directory(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        info = os.fstat(fd)
        require(is_tmpfs(info) and info.st_uid == os.geteuid() and not info.st_mode & 0o077,
                "expected private output directory on tmpfs (0700)")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require(CURRENT not in os.listdir(fd), "use a fresh directory per session")
        try:
            yield fd
        finally:
            discard(fd, CURRENT)
    finally:
        os.close(fd)


def discard(fd, name):
    try:
        os.unlink(name, dir_fd=fd)
    except FileNotFoundError:
        pass


def publish(fd, seq, stamp, width, height, digest, pixels):
    require(len(pixels) == width * height * 4, "invalid pixel length")
    header = dict(seq=seq, mono_ns=stamp, width=width, height=height,
                  format="BGRX", source="LIVI NATIVE", sha256=digest)
    temporary = f".current.{os.getpid()}.tmp"
    raw = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=fd)
    try:
        with os.fdopen(raw, "wb") as stream:
            stream.write(json.dumps(header, separators=(",", ":")).encode("ascii") + b"\n")
            stream.write(pixels)
        if time.monotonic_ns() - stamp >= RETAIN_NS:
            return False
        os.replace(temporary, CURRENT, src_dir_fd=fd, dst_dir_fd=fd)
        if os.environ.get("A3_ARCHIVE_SIMULATED") == "1":
            # Only for short, isolated runs with synthetic signals. Fail before filling tmpfs.
            volume = os.fstatvfs(fd)
            require(seq * (len(pixels) + 4096) <= 7 << 30 and
                    volume.f_bavail * volume.f_frsize > 1 << 30, "archive limit")
            os.link(CURRENT, f"{seq}.bin", src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
        print(json.dumps(header, separators=(",", ":")), flush=True)
        return True
    finally:
        discard(fd, temporary)


# Xlib's Window, Atom and format-32 property items are unsigned long on LP64.
Int, UInt, Long, XID, Ptr = ct.c_int, ct.c_uint, ct.c_long, ct.c_ulong, ct.c_void_p
IP, UP, XP = ct.POINTER(Int), ct.POINTER(UInt), ct.POINTER(XID)


class Attributes(ct.Structure):
    _fields_ = [
        ("x", Int), ("y", Int), ("width", Int), ("height", Int), ("border", Int),
        ("depth", Int), ("visual", Ptr), ("root", XID), ("kind", Int),
        ("bit_gravity", Int), ("win_gravity", Int), ("backing_store", Int),
        ("backing_planes", XID), ("backing_pixel", XID), ("save_under", Int),
        ("colormap", XID), ("map_installed", Int), ("map_state", Int),
        ("all_events", Long), ("my_events", Long), ("propagate", Long),
        ("override_redirect", Int), ("screen", Ptr),
    ]


class Image(ct.Structure):
    # Prefix of XImage. Xlib allocates and frees the full structure.
    _fields_ = [
        ("width", Int), ("height", Int), ("xoffset", Int), ("format", Int), ("data", Ptr),
        ("byte_order", Int), ("unit", Int), ("bit_order", Int), ("pad", Int),
        ("depth", Int), ("stride", Int), ("bits", Int), ("red", XID), ("green", XID), ("blue", XID),
    ]


class Extension(ct.Structure):
    _fields_ = [("name", ct.c_char_p), ("global_id", Int)]


class Request(ct.Structure):
    _fields_ = [("count", ct.c_size_t), ("ext", ct.POINTER(Extension)),
                ("opcode", ct.c_ubyte), ("isvoid", ct.c_ubyte)]


class IOVec(ct.Structure):
    _fields_ = [("base", Ptr), ("length", ct.c_size_t)]


def bind(lib, name, result, *args):
    fn = getattr(lib, name)
    fn.argtypes, fn.restype = args, result
    return fn


X = ct.CDLL("libX11.so.6")
XCB = ct.CDLL("libxcb.so.1")
connection = bind(ct.CDLL("libX11-xcb.so.1"), "XGetXCBConnection", Ptr, Ptr)
bind(XCB, "xcb_send_request", UInt, Ptr, Int, Ptr, ct.POINTER(Request))
bind(XCB, "xcb_wait_for_reply", UP, Ptr, UInt, Ptr)
XRES_IDS = Request(1, ct.pointer(Extension(b"X-Resource", 0)), 4, 0)
Damage = ct.CDLL("libXdamage.so.1")
Shape = ct.CDLL("libXext.so.6")
bind(X, "XOpenDisplay", Ptr, ct.c_char_p)
bind(X, "XCloseDisplay", Int, Ptr)
bind(X, "XConnectionNumber", Int, Ptr)
bind(X, "XDefaultRootWindow", XID, Ptr)
bind(X, "XGrabServer", Int, Ptr)
bind(X, "XUngrabServer", Int, Ptr)
bind(X, "XFlush", Int, Ptr)
bind(X, "XFree", Int, Ptr)
bind(X, "XInternAtom", XID, Ptr, ct.c_char_p, Int)
bind(X, "XQueryTree", Int, Ptr, XID, XP, XP, ct.POINTER(XP), UP)
bind(X, "XGetWindowAttributes", Int, Ptr, XID, ct.POINTER(Attributes))
bind(X, "XGetWindowProperty", Int, Ptr, XID, XID, Long, Long, Int, XID,
     XP, IP, XP, XP, ct.POINTER(Ptr))
bind(X, "XGetImage", ct.POINTER(Image), Ptr, XID, Int, Int, UInt, UInt, XID, Int)
bind(X, "XDestroyImage", Int, ct.POINTER(Image))
bind(X, "XCheckTypedWindowEvent", Int, Ptr, XID, Int, Ptr)
bind(X, "XSetErrorHandler", Ptr, Ptr)
bind(X, "XSetIOErrorHandler", Ptr, Ptr)
bind(Damage, "XDamageQueryExtension", Int, Ptr, IP, IP)
bind(Damage, "XDamageCreate", XID, Ptr, XID, Int)
bind(Damage, "XDamageSubtract", None, Ptr, XID, XID, XID)
bind(Shape, "XShapeQueryExtents", Int, Ptr, XID, IP, IP, IP, UP, UP, IP, IP, IP, UP, UP)


def window_owner(display, window):
    """Ask the server for this resource's PID. _NET_WM_PID alone is client-supplied."""
    # XRes 1.2 QueryClientIds, one spec, LocalClientPIDMask. libxcb needs two spare iovecs.
    conn = connection(display)
    require(conn, "missing XCB connection")
    request = (UInt * 4)(0, 1, window, 2)
    vector = (IOVec * 3)()
    vector[2] = IOVec(ct.addressof(request), ct.sizeof(request))
    seq = XCB.xcb_send_request(conn, 1, ct.byref(vector, 2 * ct.sizeof(IOVec)), XRES_IDS)
    require(seq, "X-Resource unavailable")
    reply = XCB.xcb_wait_for_reply(conn, seq, None)
    require(reply, "cannot verify X11 window owner")
    try:
        # 32-byte header, one value (client, mask, byte length, local PID).
        require(reply[1:3] == [4, 1] and reply[9:11] == [2, 4], "invalid X-Resource reply")
        return reply[11]
    finally:
        X.XFree(reply)


@contextmanager
def private_display():
    private_container()
    endpoint = Path("/tmp/.X11-unix/X77")
    require(endpoint.is_socket() and endpoint.resolve() == endpoint and
            endpoint.stat().st_dev == os.stat("/tmp").st_dev, "expected private X11 socket")
    require(not any(line.split()[4].startswith("/tmp/.X11-unix")
                    for line in Path("/proc/self/mountinfo").read_text().splitlines()),
            "external X11 mount refused")
    display = X.XOpenDisplay(DISPLAY.encode())
    require(display, "private Xvfb unavailable")
    try:
        with socket.fromfd(X.XConnectionNumber(display), socket.AF_UNIX, socket.SOCK_STREAM) as peer:
            peer_pid, uid, _ = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        # -displayfd can omit the lock file. Check the real socket peer instead.
        server = Path(f"/proc/{peer_pid}")
        require(peer_pid > 0 and uid == os.geteuid()
                and (server / "exe").readlink() == Path("/usr/bin/Xvfb")
                and DISPLAY.encode() in (server / "cmdline").read_bytes().split(b"\0"),
                "expected local Xvfb :77")
        yield display
    finally:
        X.XCloseDisplay(display)


class Cluster:
    TITLE = b"Cluster"

    def __init__(self, display, window, pid, width, height):
        self.d, self.window, self.pid = display, window, pid
        self.width, self.height = width, height
        self.root = X.XDefaultRootWindow(display)
        require(0 < window <= 0xffffffff and window != self.root, "invalid window ID")
        require(200 <= width <= 4096 and 200 <= height <= 4096 and width * height <= 4096 * 2160,
                "invalid frame size")
        self.atoms = {key: X.XInternAtom(display, key.encode(), True)
                      for key in ("WM_NAME", "_NET_WM_NAME", "WM_CLASS", "_NET_WM_PID",
                                  "STRING", "UTF8_STRING", "CARDINAL")}
        require(all(self.atoms.values()), "missing X11 identity properties")
        event = Int()
        require(Damage.XDamageQueryExtension(display, event, Int()), "XDamage unavailable")
        self.event_type = event.value
        self.event = (Long * 24)()
        self.damage = None
        self.failed = False

    def error(self, display, event):
        self.failed = True
        return 0

    def prop(self, key, kind, bits=8):
        actual, size, count, remain, data = XID(), Int(), XID(), XID(), Ptr()
        expected = self.atoms[kind]
        status = X.XGetWindowProperty(self.d, self.window, self.atoms[key], 0, 16, False,
                                      expected, actual, size, count, remain, data)
        try:
            require(status == 0 and data and actual.value == expected and size.value == bits
                    and not remain.value and count.value, f"invalid {key}")
            if bits == 32:
                require(count.value == 1, "invalid PID length")
                return ct.cast(data, XP)[0]
            return ct.string_at(data, count.value)
        finally:
            if data:
                X.XFree(data)

    def children(self, window):
        root, parent, items, count = XID(), XID(), XP(), UInt()
        require(X.XQueryTree(self.d, window, root, parent, ct.byref(items), count), "window gone")
        try:
            return items[:count.value] if count.value else []
        finally:
            if items:
                X.XFree(items)

    def attributes(self, window):
        a = Attributes()
        require(X.XGetWindowAttributes(self.d, window, a), "window unavailable")
        return a

    def validate(self):
        siblings = self.children(self.root)
        require(self.window in siblings, "expected top-level window")
        require(window_owner(self.d, self.window) == self.pid, "X11 owner mismatch")
        require(self.prop("_NET_WM_PID", "CARDINAL", 32) == self.pid, "PID mismatch")
        require(self.prop("WM_CLASS", "STRING") == b"\0dev.f-io.livi\0", "WM_CLASS mismatch")
        require(self.prop("WM_NAME", "STRING") == self.prop("_NET_WM_NAME", "UTF8_STRING") == self.TITLE,
                "unexpected window title")
        a, screen = self.attributes(self.window), self.attributes(self.root)
        require(a.kind == 1 and a.map_state == 2 and not a.override_redirect and not a.border,
                "expected mapped InputOutput window without decorations")
        require((a.width, a.height) == (self.width, self.height) and a.depth in (24, 32),
                "window geometry or depth mismatch")
        require(a.x >= 0 and a.y >= 0 and a.x + a.width <= screen.width and a.y + a.height <= screen.height,
                "window outside screen")
        bounding, clip = Int(), Int()
        require(Shape.XShapeQueryExtents(self.d, self.window, bounding, Int(), Int(), UInt(), UInt(),
                                         clip, Int(), Int(), UInt(), UInt())
                and not (bounding.value or clip.value), "shaped window refused")
        require(not self.children(self.window), "child windows refused")
        for sibling in siblings[siblings.index(self.window) + 1:]:
            b = self.attributes(sibling)
            if b.kind == 1 and b.map_state == 2:
                require(b.x >= a.x + a.width or b.y >= a.y + a.height
                        or b.x + b.width + 2 * b.border <= a.x or b.y + b.height + 2 * b.border <= a.y,
                        "window occluded")

    def sample(self):
        image = None
        # Serialize the identity, stacking and geometry checks with the one window read.
        X.XGrabServer(self.d)
        try:
            self.validate()
            initial = self.damage is None
            if initial:
                self.damage = Damage.XDamageCreate(self.d, self.window, 3)  # NonEmpty
                require(self.damage, "cannot track XDamage")
            changed = X.XCheckTypedWindowEvent(self.d, self.window, self.event_type, self.event)
            if initial or changed:
                Damage.XDamageSubtract(self.d, self.damage, 0, 0)
                image = X.XGetImage(self.d, self.window, 0, 0, self.width, self.height, 0xffffff, 2)
                require(image, "XGetImage failed")
            checked = time.monotonic_ns()
        finally:
            X.XUngrabServer(self.d)
            X.XFlush(self.d)
        try:
            require(not self.failed, "X11 protocol error")
            if not image:
                return checked, None
            i = image.contents
            require(i.data and (i.width, i.height) == (self.width, self.height)
                    and i.format == 2 and i.byte_order == 0 and i.depth in (24, 32)
                    and i.bits == 32 and i.stride == self.width * 4 and i.xoffset == 0
                    and (i.red, i.green, i.blue) == (0xff0000, 0xff00, 0xff), "expected native BGRX")
            pixels = bytearray((ct.c_ubyte * (i.stride * i.height)).from_address(i.data))
            pixels[3::4] = b"\xff" * (i.width * i.height)  # Undefined X bits are not a visual change.
            return checked, pixels
        finally:
            if image:
                X.XDestroyImage(image)


def stream(cluster, fd, pidfd, executable, stopping):
    seq = expired = repeated = late = 0
    due = 0
    # An initial XDamage notification also occurs for a frozen window. Baseline only.
    previous_check, first = cluster.sample()
    last_digest = hashlib.sha256(first).hexdigest()
    del first
    print(json.dumps(dict(event="ready", window=cluster.window, width=cluster.width,
                          height=cluster.height)), flush=True)
    while not stopping():
        now = time.monotonic_ns()
        if due and now >= due:
            discard(fd, CURRENT)
            expired += 1
            due = 0
        wake = previous_check + INTERVAL_NS
        if due:
            wake = min(wake, due)
        if now < wake:
            time.sleep((wake - now) / 1e9)
            continue
        require(not select.select([pidfd], [], [], 0)[0] and
                os.path.samestat(executable, os.stat(f"/proc/{cluster.pid}/exe")), "UI process changed")
        # The earliest possible change was immediately after the previous locked check.
        # A suspended reader must never re-date a queued change when it wakes up.
        stamp = previous_check
        previous_check, pixels = cluster.sample()
        if pixels is None:
            continue
        digest = hashlib.sha256(pixels).hexdigest()
        if last_digest == digest:
            repeated += 1
            continue
        last_digest = digest
        if time.monotonic_ns() - stamp >= RETAIN_NS or not publish(
                fd, seq + 1, stamp, cluster.width, cluster.height, digest, pixels):
            late += 1
            continue
        seq += 1
        due = stamp + RETAIN_NS
    print(json.dumps(dict(event="stopped", published=seq, expired=expired,
                          unchanged=repeated, late=late)), flush=True)


def main(trusted_binaries=LIVI_BINARIES):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--window-id", type=lambda s: int(s, 0), required=True)
    parser.add_argument("--pid", type=int, required=True, help="trusted UI process in this PID namespace")
    parser.add_argument("--width", type=int, default=1920)
    parser.add_argument("--height", type=int, default=720)
    parser.add_argument("--out", type=Path, required=True, help="fresh private tmpfs directory")
    args = parser.parse_args()
    private_container()
    stopping = False

    def stop(signum, frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    pidfd = os.pidfd_open(args.pid)
    try:
        with open(f"/proc/{args.pid}/exe", "rb") as binary:
            executable = os.fstat(binary.fileno())
            require(hashlib.file_digest(binary, "sha256").hexdigest() in trusted_binaries,
                    "untrusted UI executable")
        with output_directory(args.out) as fd, private_display() as display:
            cluster = Cluster(display, args.window_id, args.pid, args.width, args.height)
            handler = ct.CFUNCTYPE(Int, Ptr, Ptr)(cluster.error)

            @ct.CFUNCTYPE(Int, Ptr)
            def disconnected(_):
                # Xlib's fatal I/O handler must not return. Normal cleanup cannot run.
                try:
                    discard(fd, CURRENT)
                    os.write(2, b"private Xvfb disconnected\n")
                finally:
                    os._exit(1)

            previous = X.XSetErrorHandler(handler)
            previous_io = X.XSetIOErrorHandler(disconnected)
            try:
                stream(cluster, fd, pidfd, executable, lambda: stopping)
            finally:
                X.XSetIOErrorHandler(previous_io)
                X.XSetErrorHandler(previous)
    finally:
        os.close(pidfd)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError) as error:
        sys.exit(f"capture stopped: {error}")
