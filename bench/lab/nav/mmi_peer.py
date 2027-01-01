"""Synthetic MMI end of the KombiSync link, for a cluster that runs without the P3853.

It speaks only what the original MMI was seen to send on the same serial line: RSTP start,
KombiSync start, heartbeat, display status, answers to the cluster and one menu request.
Origin: SIMULATED. The cluster side is the original firmware.
"""
from binascii import crc_hqx
import json
from pathlib import Path
import re
import socket
import struct
import threading
import time

INIT, INIT_REPLY = b"\x00\xc5\x80\x80\x80", b"\x01"
OPEN = b"\x12\x02\x01\x00"
SIZES = {1: 5, 2: 4, 3: 13, 4: 4}
FOCUS_MMI = 8
RESEND = .25
CONTEXTS = {"navigation": 16, "audio": 32, "phone": 48, "computer": 176}


def pack(frame):
    frame += crc_hqx(frame, 0xffff).to_bytes(2, "little")
    return b"\x7e" + re.sub(rb"[\x7d\x7e]", lambda m: bytes([0x7d, m[0][0] ^ 32]), frame)


class Peer(threading.Thread):
    """Serve one cluster on ROOT/fpk.sock and keep one requested menu selected."""

    def __init__(self, root, output, context="navigation", single=False):
        super().__init__(name="mmi-peer", daemon=True)
        self.wanted = CONTEXTS[context]
        self.single = single
        self.requested = False
        self.first_navi = None
        self.log = (root / "from-ivi").open("xb", buffering=0)
        self.events = (output / "mmi-peer.jsonl").open("x", buffering=1)
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(str(root / "fpk.sock"))
        self.server.listen(1)
        self.server.settimeout(.2)
        self.path = root / "fpk.sock"
        self.stop = threading.Event()
        self.error = None
        self.context = 0
        self.cluster = None  # last display status of the cluster
        self.reset()

    def poll(self):
        """The runner watches this object like a process."""
        return None if self.is_alive() and self.error is None else 1

    def reset(self):
        self.linked = self.opened = self.greeted = self.acked = False
        self.sequence, self.expected = 0, 0
        self.queue, self.flight, self.buffer = [], None, bytearray()
        self.beat = self.beat_due = self.status_due = self.request_due = 0
        self.synced = False
        self.transaction = 0
        self.request = None

    def note(self, event, **data):
        self.events.write(json.dumps(dict(host_us=time.monotonic_ns() // 1000, event=event, **data)) + "\n")

    def write(self, frame):
        data = pack(frame) + b"\x7e"
        self.client.sendall(data)
        self.log.write(data)

    def message(self, kind, *body):
        self.queue.append(bytes((1, kind, SIZES[kind], *body)))

    def data(self, number, value):
        self.message(3, number, 8, *value)

    def run(self):
        try:
            while not self.stop.is_set():
                try:
                    self.client, _ = self.server.accept()
                except TimeoutError:
                    continue
                self.note("serial.connected")
                with self.client:
                    self.client.settimeout(.02)
                    self.serve()
        except OSError as error:
            if not self.stop.is_set():
                self.error = error

    def serve(self):
        raw, init_due = b"", 0
        self.reset()
        while not self.stop.is_set():
            try:
                chunk = self.client.recv(4096)
                if not chunk:
                    return
            except TimeoutError:
                chunk = b""
            *frames, raw = (raw + chunk).split(b"\x7e")
            for frame in frames:
                frame = re.sub(rb"\x7d(.)", lambda m: bytes([m[1][0] ^ 32]), frame, flags=re.S)
                if len(frame) > 2 and crc_hqx(frame[:-2], 0xffff) == int.from_bytes(frame[-2:], "little"):
                    self.frame(frame[:-2])
            now = time.monotonic()
            if not self.linked:
                if now >= init_due:
                    self.write(INIT)
                    init_due = now + .2
                continue
            self.schedule(now)
            if self.flight and now >= self.flight[1]:
                self.flight = (self.flight[0], now + RESEND)
                self.write(self.flight[0])
            elif not self.flight and self.queue:
                body = b""
                while self.queue and len(body) + len(self.queue[0]) <= 26:
                    body += self.queue.pop(0)
                frame = bytes((0x10, len(body) + 2, 1, self.sequence)) + body
                self.flight = (frame, now + RESEND)
                self.write(frame)

    def frame(self, frame):
        if frame == INIT:
            if self.linked and self.opened:
                self.note("rstp.restart")
                self.reset()
            self.write(INIT_REPLY)
        elif frame == INIT_REPLY and not self.linked:
            self.linked = True
            self.write(OPEN)
            self.message(1, 1, 4)
            self.note("rstp.linked")
        elif frame[0] == 0x12 and frame[2] == 1:
            self.opened = True
        elif frame[:3] == b"\x11\x02\x01" and len(frame) == 4:
            if self.flight and self.flight[0][3] == frame[3]:
                self.sequence, self.flight = (self.sequence + 1) & 255, None
        elif frame[0] == 0x10 and frame[2] == 1 and len(frame) == frame[1] + 2:
            self.write(bytes((0x11, 2, 1, frame[3])))
            if frame[3] != self.expected:
                return  # a repeated packet, already read
            self.expected = (self.expected + 1) & 255
            self.buffer += frame[4:]
            while len(self.buffer) >= 3 and len(self.buffer) >= self.buffer[2]:
                size = self.buffer[2]
                if self.buffer[0] != 1 or SIZES.get(self.buffer[1]) != size:
                    raise OSError("Unexpected KombiSync message")
                body = bytes(self.buffer[3:size])
                kind = self.buffer[1]
                del self.buffer[:size]
                self.receive(kind, body)

    def receive(self, kind, body):
        if kind == 1:
            self.message(4, 4)
            self.greeted = True
            self.note("kombisync.cluster_init")
        elif kind == 4:
            self.acked = True
            self.note("kombisync.acknowledged")
        elif kind == 3:
            number, value = body[0], body[2:]
            if number == 2:
                state = dict(state=value[0], context=value[1], view=value[2] >> 4, focus=value[2] & 15,
                             synced=bool(value[6] & 2))
                if self.single:
                    self.note("id2", value=value.hex(" "))
                    if value[:3] == bytes((3, 16, 8)) and state["synced"] and self.first_navi is None:
                        self.first_navi = time.monotonic()
                if state != self.cluster:
                    self.note("cluster.status", **state)
                self.cluster, self.synced = state, True
            elif number == 0:
                self.note("cluster.request" if value[0] != 4 else "cluster.answer", value=value.hex(" "))
                if value[0] in (1, 5):
                    # The MMI accepts the selection of the cluster and repeats its number.
                    self.data(1, bytes((4, value[1], value[2], 0, 0, 0, 0, value[7])))
                    self.transaction = value[7] & 0xf0 | self.transaction & 15
                    if value[1]:
                        self.context = value[1]
                elif value[0] == 4 and self.request and value[7] & 15 == self.request["number"]:
                    if self.single and (value[7] != self.request["tid"] or value[1:3] != bytes((self.wanted, FOCUS_MMI))):
                        self.note("menu.rejected", value=value.hex(" "))
                        return
                    self.context, self.request = self.request["context"], None
                    self.status_due = 0

    @staticmethod
    def focus(context):
        return 1 if context & 0xf0 in (0, 176) else FOCUS_MMI

    def schedule(self, now):
        if not self.acked or not self.greeted:
            return
        if now >= self.beat_due:
            self.message(2, self.beat)
            self.beat, self.beat_due = (self.beat + 1) & 255, now + 4
        if now >= self.status_due:
            state = 3 if self.context else 0
            focus = self.focus(self.context)
            view = 0x10 | focus if self.context else 0
            self.data(3, bytes((state, self.context, view, 0, 0, 0, 2 if self.synced else 0, 0)))
            self.data(11, bytes(8))
            clock = time.localtime()
            self.data(5, bytes((1, 0, 0xb2, clock.tm_hour, clock.tm_min, clock.tm_sec, 0, 0x1a)))
            self.status_due = now + 1
        ready = self.synced and self.cluster and self.cluster["synced"] and self.cluster["state"] in (1, 3)
        if self.single:
            ready = ready and self.cluster["state"] == 3 and not self.requested
        shown = self.cluster and self.cluster["context"] & 0xf0 == self.wanted
        if ready and not self.request and now >= self.request_due and (self.context != self.wanted or not shown):
            number = (self.transaction & 15) % 15 + 1
            self.transaction = self.transaction & 0xf0 | number
            self.requested = True
            self.request = dict(number=number, tid=self.transaction, context=self.wanted,
                                due=now + (3 if self.single else .5), retry=self.single)
            self.request_due = now + 6
            self.data(1, bytes((1, self.wanted, self.focus(self.wanted), 0, 0, 0, 0, self.transaction)))
            self.note("menu.request", context=self.wanted, transaction=self.transaction)
        elif self.request and now >= self.request["due"]:
            if self.request["retry"]:
                self.note("menu.unanswered")
                self.request = None
            else:
                self.request.update(due=now + 1, retry=True)
                self.data(1, bytes((9, self.wanted, self.focus(self.wanted), 0, 0, 0, 0, self.transaction)))

    def close(self):
        self.stop.set()
        self.join(3)
        self.server.close()
        self.path.unlink(missing_ok=True)
        self.log.close()
        self.events.close()


def annotation(context, view=1, focus=2, counter=0, background=0, stamp=None):
    """The two RGB lines that the MMI browser draws below its picture (format V2)."""
    text = (f"V2-0-{stamp or time.time_ns() // 1_000_000}|"
            f"{context}-0-{background}-{context}-{view}-{focus}-0-0-0-0|").encode()
    head = struct.pack("<4B", 65, 0, 2, counter & 255) + struct.pack("<HBBHB", len(text) + 3, 1, 0, len(text), 1)
    return (head + text).ljust(1920 * 2 * 3, b"\0")


def compositor(manager):
    """Original display manager routine that adds the second annotation, run offline."""
    import mmi_j285_fpk as fpk
    fpk.MANAGER = Path(manager)
    return fpk.Compositor()
