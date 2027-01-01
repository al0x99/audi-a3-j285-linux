"""Simulated head unit side of the KombiSync UART, for a J285 without a P3853.

SIMULATED. No byte of the P3853 runs here. The framing and the messages are the
ones that the closed runs L083, L123 and L127 recorded between the two original
units: a byte-stuffed serial link with single-packet acknowledgements, channel 1,
and four kinds of KombiSync message (init, heartbeat, display record, init ACK).
There is no authentication or encryption on this link and none is emulated.

Display records carry an ID and eight bytes. ID0 and ID1 are the requests and
answers of the cluster and of the head unit, ID2 and ID3 their periodic states.
IDs 5 and 11 are periodic records of the P3853 whose meaning is not known. They
are repeated with the recorded content and an advancing counter.
"""
from binascii import crc_hqx
from collections import deque
import json
import re
import socket
import threading
import time

RETRY_S, STATUS_S, BEAT_S, ANSWER_S = .2, 1.0, 4.0, .5
STATUS_US = 4_000_000                        # Same ID2 freshness window as lab/sync.py
REPEAT_S = 1.0                               # Our link loses nothing. A slow cluster only acknowledges late
PAYLOAD = 32                                 # Largest payload of the recorded P3853 packets
TRIES = 20                                   # A cluster that still starts answered after 4.9 s (L901)
LINK_INIT, LINK_REPLY = bytes.fromhex("00c5808080"), b"\x01"
OPEN_CHANNEL = bytes.fromhex("12020100")
INIT, INIT_ACK = bytes.fromhex("0101050104"), bytes.fromhex("01040404")
NAVI, AUDIO, PHONE, INSTRUMENTS = 16, 32, 48, 176
CLUSTER, HEAD_UNIT = 1, 8                    # Who owns the steering wheel keys
HOME_PENDING = bytes.fromhex("03 b1 01 14 00 00 0e 00")
HOME_RETURNED = bytes.fromhex("03 b1 01 24 00 00 0e 08")
SIZES = {1: 5, 2: 4, 3: 13, 4: 4}
STUFFED = re.compile(rb"[\x7d\x7e]")
ESCAPED = re.compile(rb"\x7d(.)", re.S)


def now_us():
    return time.monotonic_ns() // 1000


def frame(body):
    body += crc_hqx(body, 0xffff).to_bytes(2, "little")
    return STUFFED.sub(lambda m: bytes((0x7d, m[0][0] ^ 32)), body) + b"\x7e"


def unframe(raw):
    if raw.endswith(b"\x7d"):
        return None
    body = ESCAPED.sub(lambda m: bytes((m[1][0] ^ 32,)), raw)
    if len(body) < 3 or crc_hqx(body[:-2], 0xffff) != int.from_bytes(body[-2:], "little"):
        return None
    return body[:-2]


class HeadUnit:
    """Serve fpk.sock for QEMU, keep the link alive and own the requested context."""

    def __init__(self, root, output, log=print):
        self.root, self.output, self.log = root, output, log
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.events = []
        self.target = None                   # Last selection survives a new display exchange
        self.counter = 1                     # Low nibble of the transaction number, the high one is the cluster's
        self.reset()

    def reset(self):
        self.context, self.view, self.focus, self.state = INSTRUMENTS, 1, CLUSTER, 3
        self.cluster, self.cluster_us = None, 0
        self.peer_tid = 0
        self.wanted = self.target
        self.linked = self.opened = self.peer_init = self.acked = False
        self.queue, self.states = deque(), {}    # Ordered messages, and the latest periodic ones
        self.flight = None
        self.sequence, self.received = 0, None
        self.beat, self.ordinal = 0, 11
        self.due = dict(link=0, status=0, beat=0)
        self.request = None
        self.payload = bytearray()

    # Public side

    def show(self, context):
        """Ask the cluster to give its centre to this context. The answer arrives later."""
        with self.lock:
            if self.request and self.request["context"] == context:
                return
            self.request = None
            self.wanted = self.target = context

    @property
    def synchronized(self):
        """State 3 with the sync flag. In state 1 the cluster still starts and answers 04 00 to every request."""
        return bool(self.acked and self.cluster and self.cluster[0] == 3 and self.cluster[6] & 2
                    and now_us() - self.cluster_us < STATUS_US)

    def matching_status(self):
        """Only the instruments use two different context IDs on the two wires."""
        expected = (INSTRUMENTS, INSTRUMENTS | 1) if self.context == INSTRUMENTS else (self.context,)
        return self.cluster[1] in expected and self.cluster[2] & 15 == self.focus

    @property
    def granted(self):
        """True when both sides report the context that was asked for."""
        return bool(self.synchronized and self.request is None and self.wanted is None
                    and self.target == self.context and self.matching_status())

    def snapshot(self):
        with self.lock:
            return dict(synchronized=self.synchronized, granted=self.granted, context=self.context, view=self.view,
                        focus=self.focus, cluster=list(self.cluster or ()), cluster_us=self.cluster_us)

    # Transport

    def __enter__(self):
        path = self.root / "fpk.sock"
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(str(path))
        self.listener.listen(1)
        self.capture = (self.root / "from-ivi").open("xb", buffering=0)
        self.worker = threading.Thread(target=self.serve, name="kombi", daemon=True)
        self.worker.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.worker.join(3)
        self.listener.close()
        self.capture.close()
        (self.root / "fpk.sock").unlink(missing_ok=True)
        (self.output / "kombi.json").write_text(json.dumps(self.events, indent=1) + "\n")

    def poll(self):                          # board.partner peers look like a process
        return None if self.worker.is_alive() else 1

    def note(self, name, **details):
        self.events.append(dict(us=now_us(), name=name, **details))

    def serve(self):
        self.listener.settimeout(.2)
        peer = None
        while peer is None:
            try:
                peer, _ = self.listener.accept()
            except TimeoutError:
                if self.stop.is_set():
                    return
        self.note("uart.connected")
        peer.settimeout(.02)
        self.peer, rest = peer, b""
        with peer:
            while not self.stop.is_set():
                try:
                    data = peer.recv(65536)
                    if not data:
                        self.note("uart.closed")
                        return
                except TimeoutError:
                    data = b""
                except OSError:
                    return
                with self.lock:
                    *frames, rest = (rest + data).split(b"\x7e")
                    for raw in frames:
                        body = raw and unframe(raw)
                        if body:
                            self.receive(body)
                    try:
                        self.tick(time.monotonic())
                    except OSError:
                        return

    def write(self, body):
        data = frame(body)
        self.capture.write(data)
        self.peer.sendall(data)

    # Serial link

    def receive(self, body):
        if body == LINK_INIT:
            if self.opened:
                self.note("link.restarted")
                self.reset()
            self.write(LINK_REPLY)
        elif body == LINK_REPLY and not self.linked:
            self.linked = self.opened = True
            self.note("link.up")
            self.write(OPEN_CHANNEL)
            self.send(INIT)
        elif body[0] == 0x11 and body[2] == 1:
            if self.flight and self.flight[0] == body[3]:
                self.flight = None
        elif body[0] == 0x10 and body[2] == 1 and len(body) == body[1] + 2:
            self.write(bytes((0x11, 2, 1, body[3])))
            if body[3] != self.received:
                self.received = body[3]
                self.payload += body[4:]
                self.messages()

    def send(self, message):
        self.queue.append(message)

    @staticmethod
    def head(source):
        return source[0] if isinstance(source, deque) else next(iter(source.values()))

    def tick(self, now):
        if not self.linked:
            if now >= self.due["link"]:
                self.due["link"] = now + RETRY_S
                self.write(LINK_INIT)
            return
        if self.flight and now >= self.flight[2]:
            self.flight[2] = now + REPEAT_S
            self.write(self.flight[1])
        if self.acked and self.peer_init:
            self.cycle(now)
        if not self.flight and (self.queue or self.states):
            message = b""
            for source, take in ((self.queue, deque.popleft), (self.states, lambda d: d.pop(next(iter(d))))):
                while source and len(message) + len(self.head(source)) <= PAYLOAD:
                    message += take(source)
            packet = bytes((0x10, len(message) + 2, 1, self.sequence)) + message
            self.flight = [self.sequence, packet, now + REPEAT_S]
            self.sequence = (self.sequence + 1) & 255
            self.write(packet)

    # KombiSync messages

    def messages(self):
        while len(self.payload) >= 3:
            version, kind, size = self.payload[:3]
            if version != 1 or size != SIZES.get(kind):
                self.note("payload.rejected", data=bytes(self.payload).hex())
                self.payload.clear()
                return
            if len(self.payload) < size:
                return
            body = bytes(self.payload[3:size])
            del self.payload[:size]
            if kind == 1:
                self.peer_init = True
                self.send(INIT_ACK)
            elif kind == 4:
                self.acked = True
                self.note("kombi.init")
            elif kind == 3:
                self.record(body[0], body[2:])

    def display(self, number, data):
        self.send(bytes((1, 3, 13, number, 8)) + bytes(data))

    def periodic(self, number, data):
        """A newer state replaces one that was not sent yet."""
        self.states[number] = bytes((1, 3, 13, number, 8)) + bytes(data)

    def resync(self, reason):
        """Discard the application transaction only. The serial packet still needs its ACK."""
        if self.request:
            self.note("context.deferred", context=self.request["context"], tid=self.request["tid"], reason=reason)
        self.request, self.wanted = None, self.target
        self.cluster, self.cluster_us = None, 0

    def expire_request(self):
        # A late ID2 can still confirm an accepted switch (L083). Never retry without a fresh status.
        if self.request and not self.request["accepted"] and not self.synchronized:
            self.resync("status.expired")

    def record(self, number, data):
        if number == 2:
            self.expire_request()
            if self.cluster != data:
                self.note("cluster.state", data=data.hex(" "))
            if data[0] != 3 or not data[6] & 2:
                self.resync("status.unsynchronized")
            self.cluster, self.cluster_us = data, now_us()
            if (self.request and self.request["accepted"] and self.request["context"] == self.context
                    and self.synchronized and self.matching_status()):
                self.note("context.granted", context=self.context, tid=self.request["tid"],
                          waited_us=now_us() - self.request["us"])
                self.request = None
        elif number == 0:
            self.note("cluster.message", data=data.hex(" "))
            kind, context, packed, tid = data[0], data[1], data[2], data[7]
            if kind == 0:
                self.resync("display.reset")
                self.peer_tid = 0
                self.context, self.view, self.focus = INSTRUMENTS, 1, CLUSTER
                self.due["status"] = 0
            elif kind & 7 in (1, 5):
                # The cluster asks for a focus, a view or a context. Accept and follow.
                if self.request and ((not self.request["accepted"] and tid & 0xf0 != self.peer_tid)
                                     or (context and context & 0xf0 != self.request["context"])):
                    self.resync("transaction.changed")
                self.peer_tid = tid & 0xf0
                self.display(1, (4, context, packed, 0, 0, 0, 0, self.peer_tid | self.counter))
                self.context = context & 0xf0 if context else self.context
                self.view = packed >> 4 or self.view
                self.focus = packed & 15 or self.focus
                self.due["status"] = 0
            elif kind == 4 and self.request and not self.request["accepted"] and tid == self.request["tid"]:
                if not self.synchronized:
                    self.resync("status.expired")
                    return
                if context != self.request["context"]:
                    self.note("context.declined", context=self.request["context"], answer=context, tid=tid)
                    self.request = None
                    return
                # Start the matching raster now. Only a later ID2 can confirm the switch.
                self.request["accepted"] = True
                self.context, self.focus = context, CLUSTER if context == INSTRUMENTS else HEAD_UNIT
                self.note("context.acknowledged", context=context, tid=tid,
                          waited_us=now_us() - self.request["us"])
                self.due["status"] = 0

    def cycle(self, now):
        self.expire_request()
        # Queue a request only when this tick can write it, never behind an old packet.
        ready = self.synchronized and not self.queue and not self.flight
        if self.wanted is not None and ready and self.request is None:
            context, self.wanted = self.wanted, None
            if context != self.context or not self.matching_status():
                self.counter = self.counter % 15 + 1
                self.request = dict(context=context, tid=self.peer_tid | self.counter, us=now_us(),
                                    retry=now + ANSWER_S, tries=1, accepted=False)
                self.ask(1)
        elif ready and self.request and not self.request["accepted"] and now >= self.request["retry"]:
            if self.request["tries"] >= TRIES:
                self.note("context.refused", context=self.request["context"])
                self.request = None
            else:
                self.request.update(retry=now + ANSWER_S, tries=self.request["tries"] + 1)
                self.ask(9)
        if now >= self.due["beat"]:
            self.due["beat"] = now + BEAT_S
            self.queue.appendleft(bytes((1, 2, 4, self.beat)))   # Late beats end the session on the cluster
            self.beat = (self.beat + 1) & 255
        if now >= self.due["status"]:
            self.due["status"] = now + STATUS_S
            self.periodic(3, (self.state, self.context, self.view << 4 | self.focus, 0, 0, 0,
                             2, 0))          # Advertise our own readiness from the first ID3
            self.periodic(11, bytes(8))
            self.periodic(5, (1, 0, 0xb2, 0, 7, self.ordinal, 0, 0x1a))
            self.ordinal = (self.ordinal + 1) & 255

    def ask(self, kind):
        request = self.request
        focus = 0 if request["context"] == INSTRUMENTS else HEAD_UNIT
        self.note("context.requested", context=request["context"], kind=kind, tid=request["tid"])
        self.display(1, (kind, request["context"], focus, 0, 0, 0, 0, request["tid"]))
