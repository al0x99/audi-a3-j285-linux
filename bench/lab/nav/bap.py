"""Serve BAP nodes that the car would have, for the original cluster firmware.

QEMU exchanges the records with this process through two append-only files next to the
virtual machine (x-bap-bridge, hw/i2c/mmi_lpss.c). The cluster asks for configuration,
function list, status of all properties and then listens to indications. Property sizes,
protocol versions and channels were read from the receiving tables of SW0088 at 0x21fc10
and 0x22cd68. No node here carries an activation or an authentication function.

All values are SIMULATED. What the cluster draws from them is drawn by its own firmware.
"""
from binascii import crc_hqx
import json
import struct
import threading
import time

HEARTBEAT = 10  # 100 ms units
GET, STATUS = 1, 4
# bits of the availability vector (LUN 6, CID 0x11), known: AudioSD. Others are announced together.
AVAILABLE = 0x03ffffff


def l4c(number, data):
    """One vehicle signal record, LUN 20. The last byte is the signal status, 0 = valid."""
    data = bytes(data) + b"\0"
    return struct.pack(">HHHH", 0xbabe, len(data) << 2, number << 4, crc_hqx(data, 0xffff)) + data


def text(value, limit):
    data = value.encode()[:limit]
    while data and data[-1] & 0xc0 == 0x80 or data and data[-1] >= 0xc0:
        data = data[:-1]  # never cut a character
    return bytes((len(data),)) + data


class Node:
    """One FSG with its properties. Values may change at any time.

    long: properties whose largest size exceeds six bytes. They are always segmented and
    carry a u16le length in the status of all properties. wide: sent on the second channel.
    """

    def __init__(self, name, lsg, version, cid, wide=(), wide_cid=None, long=()):
        self.name, self.lsg, self.cid = name, lsg, cid
        self.version = bytes.fromhex(version)
        self.wide, self.wide_cid = frozenset(wide) | {1}, wide_cid or cid
        self.long = frozenset(long)
        self.values, self.sent = {}, {}
        self.online = False
        self.beat_due = None

    def functions(self):
        present = {2, 3, 4, *self.values}
        return bytes(sum(0x80 >> bit for bit in range(8) if 8 * byte + bit in present) for byte in range(8))

    def payload(self, function):
        if function == 1:
            rest = b"".join((len(value).to_bytes(2, "little") if number in self.long else b"") + value
                            for number, value in sorted(self.values.items()))
            return self.version + self.functions() + bytes((HEARTBEAT,)) + rest
        return {2: self.version, 3: self.functions(), 4: bytes((HEARTBEAT,))}.get(function, self.values.get(function))

    def records(self, function):
        """A status as 8-byte BAP packets. Long ones start with 0x80|size and continue with 0xc0|n."""
        data = self.payload(function)
        header = (STATUS << 12 | self.lsg << 6 | function).to_bytes(2, "big")
        cid = self.wide_cid if function in self.wide else self.cid
        if len(data) <= 6 and function not in self.long:
            return [(6, cid, header + data)]
        rows = [bytes((0x80 | len(data) >> 8, len(data) & 255)) + header + data[:4]]
        rows += [bytes((0xc0 | n & 15,)) + data[at:at + 7] for n, at in enumerate(range(4, len(data), 7))]
        return [(6, cid, row) for row in rows]


def navigation():
    return Node("navigation", 0x32, "030032000408", 5, wide=(0x13, 0x14), wide_cid=6,
                long=(0x12, 0x13, 0x14))


def online():
    return Node("online", 0x2a, "03002a000301", 28, long=(0x10,))


ARROWS = ((-180, 0x72), (-135, 0x60), (-90, 0x40), (-45, 0x20), (0, 0x00),
          (45, 0xe0), (90, 0xc0), (135, 0xa0), (180, 0x92))


def arrow(angle):
    return min(ARROWS, key=lambda row: abs(row[0] - angle))[1]


class Light:
    """Simulated traffic light at the next manoeuvre: no real infrastructure data."""

    RED, GREEN, NEAR = 18, 14, 350

    def state(self, distance, speed, now):
        phase = now % (self.RED + self.GREEN)
        red = phase < self.RED
        wait = round(self.RED - phase) if red else 0
        advice = 0
        if red and wait > 2:
            advice = max(10, min(50, round(distance / wait * 3.6 / 5) * 5))
        return dict(red=red, time_to_green=wait, advice_kmh=advice)


class Vehicle(threading.Thread):
    """Answer the cluster and send changed properties, at most five times per second."""

    def __init__(self, root, output, route_state, mode="route", fsg=None, fixed=False):
        super().__init__(name="bap", daemon=True)
        self.root, self.route_state, self.mode = root, route_state, mode
        self.fsg, self.fixed = fsg, fixed
        self.nodes = {node.lsg: node for node in (navigation(), online())}
        self.log = (output / "bap.jsonl").open("x", buffering=1)
        self.out = (root / "bap-rx.bin").open("xb", buffering=0)
        self.offset = 0
        self.stop, self.error = threading.Event(), None
        self.light = Light()
        self.update()

    def note(self, event, **data):
        self.log.write(json.dumps(dict(host_us=time.monotonic_ns() // 1000, event=event, **data)) + "\n")

    def send(self, rows):
        self.out.write(b"".join(struct.pack("<BBH", lun, cid, len(data)) + data for lun, cid, data in rows))

    def update(self):
        state = self.route_state()
        turn = state.get("manoeuvre")
        distance = round(state.get("to_manoeuvre_m") or 0)
        angle = turn["angle"] if turn else 0
        near = bool(turn) and turn["kind"] != "arrive" and distance <= self.light.NEAR
        light = self.light.state(distance, state["speed_kmh"], 3 if self.fixed else time.monotonic())
        nav = self.nodes[0x32].values
        nav[0x0f] = bytes([self.fsg() if self.fsg else 0])
        nav[0x10] = struct.pack("<BH", round(state["heading"] / 22.5) % 16, round(state["heading"]) % 360)
        nav[0x11] = bytes((int(bool(state["active"])),))
        nav[0x12] = struct.pack("<IBBBB", distance * 10, 0, int(near), max(0, min(100, distance * 100 // 350)), 1)
        nav[0x13] = text(state["street"], 96)
        nav[0x14] = text(turn["street"] if turn else "", 50) + text("", 0)
        nav[0x15] = struct.pack("<IBB", round(state["remaining_m"]) * 10, 0, 1)
        service = self.nodes[0x2a].values
        service[0x0f] = bytes(2)
        others = [arrow(a) for a in turn.get("others", ())][:3] if near else []
        # 3 red, 1 green, 0 no traffic light. Direction 0xff = no arrow.
        service[0x10] = bytes(((3 if light["red"] else 1) if near else 0, arrow(angle) if near else 0xff,
                               len(others), *others, 0, 0))
        advice = light["advice_kmh"] if near else 0
        service[0x11] = bytes((advice, 0, int(advice > 0)))
        service[0x12] = bytes((light["time_to_green"], int(near and light["red"]), 0, 0, 0))
        service[0x13] = b"\x07" + bytes(5)  # traffic light, speed and time are offered
        self.shown = dict(near=near, angle=angle, distance=distance, **light)

    def vehicle_records(self):
        """Equipment that the coding of this car declares: BAP routes, online functions fitted."""
        route = bytearray(23)
        route[14] = 1  # onlinefunctions_bap_verbaut
        return [(20, 0, l4c(0x3e, route)), (20, 0, l4c(0x41, bytes(31))), (20, 0, l4c(0x0a, b"\1"))]

    def requests(self):
        try:
            with (self.root / "bap-tx.bin").open("rb") as stream:
                stream.seek(self.offset)
                raw = stream.read(65536)
        except FileNotFoundError:
            return
        while len(raw) >= 8:
            ms, lun, cid, size = struct.unpack_from("<IBBH", raw)
            if len(raw) < 8 + size:
                return
            data, raw = raw[8:8 + size], raw[8 + size:]
            self.offset += 8 + size
            if size < 2 or data[0] & 0x80:
                continue
            header = int.from_bytes(data[:2], "big")
            yield ms, cid & 0x7f, header >> 12, header >> 6 & 63, header & 63, data[2:]

    def run(self):
        try:
            self.serve()
        except Exception as error:
            self.error = error
            raise

    def serve(self):
        equipment_due = change_due = 0
        while not self.stop.wait(.02):
            now = time.monotonic()
            if now >= equipment_due:
                self.send(self.vehicle_records())
                equipment_due = now + 1
            for ms, cid, operation, lsg, function, data in self.requests():
                node = self.nodes.get(lsg)
                served = bool(node and operation == GET and node.payload(function) is not None)
                self.note("get" if operation == GET else "request", virtual_ms=ms, cid=cid, op=operation,
                          lsg=f"{lsg:#x}", fct=f"{function:#x}", data=data.hex(), served=served)
                if not served:
                    continue
                self.send(node.records(function))
                self.note("status", lsg=f"{lsg:#x}", fct=f"{function:#x}", data=node.payload(function).hex())
                node.sent[function] = node.payload(function)
                if function == 2:
                    node.online, node.beat_due = False, None
                elif function in (1, 4):
                    node.online = node.online or function == 1
                    node.beat_due = now + HEARTBEAT / 10
                    node.sent.update(node.values if function == 1 else {})
            if now < change_due:
                continue
            change_due = now + .2
            self.update()
            for node in self.nodes.values():
                if not node.online:
                    continue
                if node.beat_due and now >= node.beat_due:
                    self.send(node.records(4))
                    self.note("heartbeat", lsg=f"{node.lsg:#x}", period=HEARTBEAT)
                    node.beat_due = now + HEARTBEAT / 10
                changed = {f: v for f, v in node.values.items() if node.sent.get(f) != v}
                for function, value in changed.items():
                    self.send(node.records(function))
                    self.note("indication", lsg=f"{node.lsg:#x}", fct=f"{function:#x}", data=value.hex())
                node.sent.update(changed)

    def close(self):
        self.stop.set()
        self.join(2)
        self.log.close()
        self.out.close()
