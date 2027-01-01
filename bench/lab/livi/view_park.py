"""Optional stationary VIEW contract shared by the simulator, GNAV and offline replay."""
import json
import os
from pathlib import Path
import re
import stat
import struct
import tempfile
import time

CONTRACT = "gnav-park-view-v1"
VIEW = dict(seq=1, key="view", speed_kmh=0, tach_rpm=0)
NAV = dict(origin="SIMULATED", active=True, speed_kmh=0, travelled_m=60, style="night")
PARK_NS = 250_000_000
BOX = "Vehicle.Powertrain.Transmission."
ENGINE = "Vehicle.Powertrain.CombustionEngine."
PARK = {"Vehicle.Speed": "0.0", "Vehicle.IsMoving": "false", ENGINE+"Speed": "0", ENGINE+"IsRunning": "false",
        BOX+"SelectedGear": "126", BOX+"CurrentGear": "0", BOX+"IsParkLockEngaged": "true",
        "Vehicle.Chassis.Accelerator.PedalPosition": "0", "Vehicle.Chassis.Brake.PedalPosition": "40",
        "Vehicle.Chassis.ParkingBrake.IsEngaged": "true", "Vehicle.Body.Lights.Brake.IsActive": "ACTIVE"}


class Hold(ValueError):
    """Expected interruption while GNAV publishes only its original map."""


def check(ok):
    if not ok:
        raise ValueError("Invalid stationary VIEW evidence")


def binding(cell, run, session, nonce):
    check(all(isinstance(value, str) and re.fullmatch(pattern, value, re.ASCII) for value, pattern in
              ((cell, "[A-Z][A-Z0-9]{1,11}"), (run, r"L\d{3,5}"), (session, r"\d{8}T\d{12}Z"),
               (nonce, "[a-f0-9]{32}"))))
    return dict(cell=cell, run=run, session=session, nonce=nonce)


def profile(args, options, owner):
    check(args["name"] == owner["run"] and args["variable"].startswith(
          f"{CONTRACT} {owner['nonce']} session {owner['session']},")
          and args["accel"] == "tcg" and args["mmi_peer"] == "navigation" and args["csi"] == "video"
          and args["duration"] == "87" and args["nav_fsg"] == args["nav_tour"] == args["nav_normal_after"] == "0"
          and args["nav_drive"] == args.get("nav_strada", "False") == "False"
          and args["nav_style"] == "night" and float(args["nav_start"]) == 60
          and args["attach"] == args["lab_signal"] == args.get("nav_bench_film", "None") == "None"
          and all(args[k] == "True" for k in ("standalone", "confirm_plane", "input", "bap_nodes"))
          and options["csi_input"] == "live" and options["spi"] == "run" and options["vehicle_input"] == options["mfl"] == "True"
          and options["mfl_key"] == options["speed_kmh"] == options["tach_rpm"] == "None")


def navigation(row):
    return (NAV.items() <= row.items() and row["active"] is True
            and type(row["speed_kmh"]) in (int, float))


def display(context, stamp, *, compact=False):
    status, fpk = context["id2"], context["fpk"]
    expected = "03 10 28 14 00 00 0e 00" if compact else "03 10 08 14 00 00 0e 00"
    return (status and status["event"] == "id2" and status["value"] == expected
            and 0 <= stamp - status["host_us"] <= 4_000_000 and 0 <= stamp - fpk["host_us"] <= 1_000_000
            and fpk["ready"] is True and all(fpk[k]["sync"] is True and fpk[k]["ack"] is True
            and fpk[k]["display"] == dict(state=3, context=16, view=v, focus=8)
            for k, v in (("J285", 2 if compact else 0), ("P3853", 1))) and navigation(context["nav"]))


def private(path, directory=False):
    info = path.lstat()
    check(info.st_uid == os.geteuid() and not info.st_mode & 0o077 and path.resolve(strict=True) == path
          and (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)))
    return info


def read(path, limit=8192):
    check(path.parent.resolve(strict=True) == path.parent)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as stream:
        info = os.fstat(stream.fileno())
        check(info.st_uid == os.geteuid() and stat.S_ISREG(info.st_mode)
              and not info.st_mode & 0o077 and info.st_size <= limit)
        raw = stream.read(limit + 1)
    check(len(raw) == info.st_size)
    return raw


def decode(raw):
    def unique(pairs):
        obj = dict(pairs)
        check(len(obj) == len(pairs))
        return obj
    data = json.loads(raw, object_pairs_hook=unique)
    check(isinstance(data, dict))
    return data


def publish(path, data):
    private(path.parent, directory=True)
    with tempfile.NamedTemporaryFile(dir=path.parent) as tmp:
        tmp.write(json.dumps(data, allow_nan=False, separators=(",", ":")).encode())
        tmp.flush()
        os.link(tmp.name, path)


def park(row, owner, now):
    check(row.keys() == {"binding", "event", "values", "seq", "since_ns", "start_ns", "ns"}
          and row["binding"] == owner and row["event"] == "view_park" and row["values"] == PARK
          and all(type(row[k]) is int and row[k] > 0 for k in ("seq", "since_ns", "start_ns", "ns"))
          and row["since_ns"] <= row["start_ns"] <= row["ns"] <= now <= row["start_ns"] + PARK_NS)
    return row["ns"]


def vehicle(state, instance, stamp):
    check(state["mfl"] is True and instance == state["instance"] and re.fullmatch("[0-9a-f]{32}", instance)
          and all(type(state[k]) is int for k in ("seq", "speed_kmh", "tach_rpm", "host_us"))
          and state["speed_kmh"] == state["tach_rpm"] == 0 and 0 <= stamp - state["host_us"] <= 1_000_000)
    fields = {"instance", "seq", "speed_kmh", "tach_rpm", "host_us", "mfl"}
    check((state["seq"] == 0 and state.keys() == fields)
          or (state.keys() == fields | {"key"} and VIEW.items() <= state.items()))


def request(sent, held, stamp):
    check(sent == dict(VIEW, instance=held["instance"], host_us=sent["host_us"])
          and all(type(sent[k]) is int for k in ("speed_kmh", "tach_rpm", "seq", "host_us"))
          and held["held_us"] < sent["host_us"] <= stamp and sent["host_us"] <= held["hold_us"] + 5_000_000)


def _wheel():
    if __package__:
        from lab import wheel
    else:
        import wheel
    return wheel


def spi(path, sent=None, ack=None, events=None):
    wheel = _wheel()
    info = private(path)
    issues = []
    samples, buttons = wheel.kss(path, 0, issues)
    check(not issues and os.path.samestat(info, private(path)) and samples.get(0)
          and all(s["speed"] == s["rpm"] == 0 for group in samples.values() for s in group)
          and all(a["us"] < b["us"] for group in samples.values() for a, b in zip(group, group[1:])))
    if sent is None:
        check(set(samples) == {0} and not buttons)
        return
    check(set(samples) == {0, 1} and set(buttons) == {1} and samples[0][-1]["us"] < sent["host_us"])
    # Live bounds only. The closed run must also supply the actual vehicle.request and SPI ACK.
    issue = dict(sent, issued_us=sent["host_us"], us=sent["host_us"])
    accepted = dict(ack, us=ack["host_us"])
    if events is not None:
        req, wire = events
        command = dict(VIEW, instance=sent["instance"])
        check(req == dict(command, name="vehicle.request", issued_us=sent["host_us"], host_us=req["host_us"])
              and wire == dict(command, name="vehicle.spi_ack", host_us=wire["host_us"])
              and all(type(t) is int for t in (req["issued_us"], req["host_us"], wire["host_us"]))
              and wire["host_us"] <= ack["host_us"])
        issue, accepted = dict(req, us=req["host_us"]), dict(wire, us=wire["host_us"])
    proof = wheel.transport(issue, ack["host_us"] + 1, [accepted], samples[1], buttons[1])
    check(proof["transport_verified"] and proof["wheel_codes"] == [35, 0] and VIEW.items() <= proof.items()
          and proof["first_kss_us"] == proof["press"]["us"])
    return proof


def release(log, owner, hold, sent, ack, seen, confirmed=None):
    proof = spi(log, sent, ack)
    if confirmed is None:
        confirmed = time.monotonic_ns() // 1000
    check(all(type(t) is int and t > 0 for t in (hold["hold_us"], hold["held_us"], seen, confirmed))
          and hold.keys() == {"binding", "instance", "hold_us", "held_us"} and hold["binding"] == owner
          and 0 <= hold["held_us"] - hold["hold_us"] <= 2_500_000
          and sent["host_us"] < ack["host_us"] <= seen <= confirmed <= sent["host_us"] + 15_000_000)
    request(sent, hold, confirmed)
    vehicle(ack, sent["instance"], seen)
    check(ack["seq"] == 1)
    return dict(hold=hold, request=sent, ack_state=ack, ack_seen_us=seen, confirmed_us=confirmed,
                edges={key: proof[key] for key in ("press", "release")})


def check_packet(root):
    check(read(root / "vehicle.bin", 9) == struct.pack("<IHHB", 1, 0, 0, 35)
          and read(root / "vehicle.ack", 4) == struct.pack("<I", 1))


class Gate:
    """Single-use barrier. A failed check cannot restore the pre-command path."""

    def __init__(self, owner, live, source):
        self.owner, self.live, self.source = binding(**owner), live, source
        private(live, directory=True)
        private(source.parent, directory=True)
        # Loading the SPI decoder can outlast the first Park sample's entire lifetime.
        _wheel()
        self.instance = self.held = self.receipt = self.active = self.sent = None
        self.broken = False
        self.park_ns = self.park_seq = self.vehicle_us = self.seq = 0
        self.since = None

    def sample(self, root):
        try:
            return self._sample(root)
        except Hold:
            return None
        except (OSError, ValueError, TypeError, KeyError, RecursionError, IndexError, AttributeError, OverflowError):
            self.broken = True
            raise ValueError("Rejected VIEW state") from None

    def _sample(self, root):
        check(not self.broken)
        private(root, directory=True)
        owner = decode(read(self.live.parent / "active.json"))
        check(owner["run"] == self.owner["run"] and owner["pid"] == os.getpid()
              and owner["root"] == str(root) and self.active in (None, owner)
              and not any(os.path.lexists(p) for p in (root / "signals.bin", root / "signals.ack",
                                                       root.parent / "scenario.json")))
        if self.active is None:
            exp = decode(read(root.parent / "experiment.json", 512 << 10))
            profile(exp["args"], decode(read(root.parent / "run.json", 64 << 10))["options"], self.owner)
            check(owner["utc"] == exp["utc"] and owner["profile"] == exp["args"]["profile"])
        self.active = owner
        check(navigation(decode(read(self.live / "navigation.json"))))
        state = decode(read(self.live / "vehicle.json"))
        stamp = time.monotonic_ns()
        vehicle(state, self.instance or state["instance"], stamp // 1000)
        row = decode(read(self.source))
        parked = park(row, self.owner, time.monotonic_ns())
        check(self.since in (None, row["since_ns"]) and parked >= self.park_ns and row["seq"] >= self.park_seq
              and state["host_us"] >= self.vehicle_us and state["seq"] >= self.seq)
        self.since = row["since_ns"]
        self.vehicle_us, self.seq = state["host_us"], state["seq"]
        self.park_ns, self.park_seq = parked, row["seq"]
        hold_path, held_path, released = (self.live / ("view-" + k + ".json") for k in ("hold", "held", "release"))
        path, packet, ack = self.live / "vehicle-request.json", root / "vehicle.bin", root / "vehicle.ack"
        log = root / "qemu.log"
        if self.held is None:
            check(state["seq"] == 0 and not any(os.path.lexists(p) for p in (path, packet, ack, released, held_path)))
            spi(log)
            if os.path.lexists(hold_path):
                pause = decode(read(hold_path))
                check(self.instance and pause == dict(binding=self.owner, instance=self.instance, hold_us=pause["hold_us"])
                      and type(pause["hold_us"]) is int and 0 <= time.monotonic_ns() // 1000 - pause["hold_us"] < 2_500_000)
                self.held = dict(pause, held_us=time.monotonic_ns() // 1000)
                publish(held_path, self.held)
                raise Hold()
            self.instance = state["instance"]
        else:
            check(decode(read(held_path)) == self.held and decode(read(hold_path)) ==
                  {k: v for k, v in self.held.items() if k != "held_us"})
            if self.sent or state["seq"] or any(os.path.lexists(p) for p in (path, packet, ack, released)):
                sent = decode(read(path, 512))
                request(sent, self.held, time.monotonic_ns() // 1000)
                check(self.sent in (None, sent))
                self.sent = sent
                if state["seq"] or os.path.lexists(ack):
                    check_packet(root)
                elif os.path.lexists(packet):
                    check(read(packet, 9) == struct.pack("<IHHB", 1, 0, 0, 35))
            if self.receipt is None and not os.path.lexists(released):
                raise Hold()
            receipt = decode(read(released))
            check(state["seq"] == 1 and state["host_us"] >= receipt["ack_state"]["host_us"]
                  and self.receipt in (None, receipt) and receipt["confirmed_us"] <= time.monotonic_ns() // 1000
                  and receipt == release(log, self.owner, self.held, self.sent, receipt["ack_state"],
                                         receipt["ack_seen_us"], receipt["confirmed_us"]))
            self.receipt = receipt
            if row["start_ns"] // 1000 <= receipt["confirmed_us"]:
                raise Hold()
        now = time.monotonic_ns()
        park(row, self.owner, now)
        vehicle(state, self.instance, now // 1000)
        state["view"] = dict(binding=self.owner, instance=self.instance, park_ns=parked,
                             confirmed_us=self.receipt["confirmed_us"] if self.receipt else 0)
        return state
