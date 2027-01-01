"""Send the proven part of a unit scenario to an active cluster run. HYBRID.

    python3 -m lab.units.live L901 --scenario drive

Needs a QEMU peer with the x-signals record channel and lab/run.py --input.
Records go through signals.bin, wheel keys through the vehicle input. The
scenario clock follows the host clock at --rate. Every line of
units-SCENARIO.jsonl keeps the simulated levels, the transmitted payloads and
the SPI receipt. Neither proves what the firmware stored or displayed.
"""
import argparse
import json
import os
import struct
import time
from pathlib import Path

from ..bench import LINUX, LIVE, RUNS, atomic
from .cluster import LINKS, outgoing
from .scenarios import SCENARIOS, build


ID = {link.signal: link.record for link in LINKS}


def now_us():
    return time.monotonic_ns() // 1000


def packet(command: int, records: dict) -> bytes:
    body = b"".join(struct.pack("<HB", ident, len(data)) + data for ident, data in records.items())
    return struct.pack("<IB", command, len(records)) + body


class Session:
    """One writer for one run. A receipt covers the complete record set."""

    def __init__(self, run, status=0, timeout=60):
        self.run, self.status, self.timeout = run, status, timeout
        owner = json.loads((LINUX / "active.json").read_bytes())
        if owner["run"] != run:
            raise RuntimeError(f"Active run is {owner['run']}")
        self.root, self.owner = Path(owner["root"]), owner
        ack = self.root / "signals.ack"
        # The peer ignores a number it already accepted, for example from an earlier writer.
        self.command = struct.unpack("<I", ack.read_bytes())[0] if ack.exists() else 0
        self.last = None

    def _wait(self, done, what, timeout):
        end = time.monotonic() + timeout
        while not done():
            if time.monotonic() > end:
                raise TimeoutError(f"No confirmation of {what}")
            if json.loads((LINUX / "active.json").read_bytes()) != self.owner:
                raise RuntimeError("The active run changed")
            time.sleep(.02)
        return now_us()

    def send(self, records, unavailable=()):
        """Omit unavailable records, or repeat their last payload with an error status."""
        if self.status:
            for ident in unavailable:
                if ident in (self.last or {}):
                    records = {**records, ident: self.last[ident][:-1] + bytes([self.status])}
        if records == self.last:
            return None
        self.command += 1
        issued, ack = now_us(), self.root / "signals.ack"
        atomic(self.root / "signals.bin", packet(self.command, records))
        self.last = records
        expected = struct.pack("<I", self.command)
        seen = self._wait(lambda: ack.exists() and ack.read_bytes() == expected, "the record set", self.timeout)
        return dict(command=self.command, issued_us=issued, ack_us=seen)

    def press(self, key):
        read = lambda: json.loads((LIVE / "vehicle.json").read_bytes())
        state = read()
        seq, issued = state["seq"] + 1, now_us()
        atomic(LIVE / "vehicle-request.json", json.dumps(dict(
            instance=state["instance"], seq=seq, speed_kmh=state["speed_kmh"], tach_rpm=state["tach_rpm"],
            key=key, host_us=issued)).encode())
        seen = self._wait(lambda: (s := read())["seq"] == seq and "pending" not in s,
                          f"key {key}", self.timeout)
        return dict(command=seq, issued_us=issued, ack_us=seen)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("run")
    parser.add_argument("--scenario", choices=SCENARIOS, required=True)
    parser.add_argument("--delay", type=float, default=10, help="Host seconds between the first A1 image and the scenario")
    parser.add_argument("--rate", type=float, default=.5, help="Scenario seconds per host second")
    parser.add_argument("--period-ms", type=int, default=500, help="Scenario interval between record sets")
    parser.add_argument("--status", type=lambda v: int(v, 0), default=0, metavar="BYTE",
                        help="Send an unavailable value with this L4C status instead of omitting its record")
    parser.add_argument("--wait", type=float, default=400, help="Host seconds until the first A1 image")
    parser.add_argument("--timeout", type=float, default=60, help="Host seconds for one receipt")
    parser.add_argument("--trial", nargs="*", default=[], help="Also send these signals without a full proof")
    args = parser.parse_args()
    if not 0 < args.rate <= 1 or args.period_ms % 100 or args.period_ms < 100:
        parser.error("Use a rate in 0..1 and a multiple of 100 ms")
    os.umask(0o077)
    folder, end = RUNS / args.run, time.monotonic() + 700
    while not ((folder / "x86.json").exists() and (LIVE / "vehicle.json").exists()):
        if time.monotonic() > end:
            raise TimeoutError("The cluster did not start")
        time.sleep(.2)
    session = Session(args.run, args.status, args.timeout)
    network, commands = build(args.scenario)
    # The original boot runs without lab records until the HMI draws.
    session._wait((LIVE / "current.json").exists, "A1", args.wait)
    time.sleep(args.delay)
    start = time.monotonic()
    name = f"units-{args.scenario}" + (f"-{args.status:02x}" if args.status else "")
    with (folder / f"{name}.jsonl").open("x", buffering=1) as out:
        for t_ms, label, name, value in ticks(commands, args.period_ms):
            time.sleep(max(0, start + t_ms / 1000 / args.rate - time.monotonic()))
            levels = network.command(t_ms, name, value)
            plan = outgoing(levels, args.trial)
            key = plan["key"] and session.press(plan["key"])
            receipt = session.send(plan["records"], [ID[s] for s in plan["unavailable"]])
            if receipt or key or name != "tick":
                expected = levels["units"]["J285"]["data"]
                out.write(json.dumps(dict(
                    source="HYBRID", t_ms=t_ms, label=label, command=name, value=value, faults=levels["faults"],
                    states={k: u["state"] for k, u in levels["units"].items()}, simulated=expected,
                    transmitted={f"{k:03x}": v.hex() for k, v in session.last.items()}, key=plan["key"],
                    unavailable=plan["unavailable"], withheld=plan["withheld"], records_ack=receipt, key_ack=key)) + "\n")
            if label:
                print(t_ms, label, flush=True)


def ticks(commands, period_ms):
    """Merge the scenario with a steady sampling clock."""
    t = 0
    for t_ms, label, name, value in commands:
        while t < t_ms:
            yield t, None, "tick", None
            t += period_ms
        yield t_ms, label, name, value
        t = max(t, t_ms // period_ms * period_ms + period_ms)


if __name__ == "__main__":
    main()
