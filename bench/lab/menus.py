#!/usr/bin/python3 -B
"""Observe P81-style BC -> Audio -> BC cycles in an active lab/start run.

    lab/menus.py L123 --cycles 3 --wait 170 --dwell 18
    lab/menus.py L123 --enter-after-latch 120 --wait 105
    lab/menus.py L123 --enter-after-latch 155 --select Navi --wait 215

Run once after BrowserFpk starts, with the instruments at rest. Each return
is also the control for the next cycle. The run's menus.jsonl records host
monotonic microseconds and references controls/menus-*.{json,png}. A timeout
or conflict stops the sequence without retries. Exit zero means the sequence
was observed. A changed A1 alone cannot identify the displayed source.
In single-entry mode success means one request was queued after an aligned
BC control. The outcome of the request must still be measured offline.
For UART/RUDI evidence after shutdown use:

    python3 lab/sync.py .local-mmi/linux/runs/L123
"""
import argparse
import hashlib
import json
import os
import re
import sys
import time
import zlib
from functools import cache
from pathlib import Path

if __package__:
    from . import sync
else:
    import sync


LAB = Path(__file__).resolve().parent
LINUX = LAB.parent / ".local-mmi/linux"
PYTHON = LINUX / "venv/bin/python"
LIVE = LINUX / "live"
ACTIVE = LINUX / "active.json"
FRESH_US = 2_500_000
BEAT_PHASE_US = 1_500_000
TARGET = {"BC": 176, "Navi": 16, "Audio": 32, "Phone": 48}


def now():
    return time.monotonic_ns() // 1000


def load(path):
    return json.loads(path.read_bytes())


def paired(row, menu, stamp):
    return (sync.valid_sample(row) and sync.unsigned(row.get("host_us"))
            and row["ready"] and 0 <= stamp - row["host_us"] < FRESH_US
            and all(row[s]["ack"] and row[s]["sync"] and row[s]["beats"] >= 3 for s in sync.SIDES)
            and sync.paired_context(row) == TARGET[menu])


def advancing(history, row, menu, stamp):
    """Bound each counter change by actual samples, even if a poll is late."""
    if not paired(row, menu, stamp):
        history.clear()
        return False
    return counters_advanced(history, row, stamp)


def counters_advanced(history, row, stamp):
    """Track only the counter history. The caller checks context and focus."""
    if history:
        prev = history[-1]
        if (row["host_us"] == prev["host_us"] and row != prev):
            raise RuntimeError("Conflicting FPK samples at the same time")
        if row["host_us"] < prev["host_us"] or any(
                row[s][k] < prev[s][k] for s in sync.SIDES for k in ("beats", "displays")):
            raise RuntimeError("FPK clock or counter regressed")
        if row["host_us"] - prev["host_us"] >= sync.STATUS_US:
            history.clear()
    if not history or row["host_us"] != history[-1]["host_us"]:
        history.append(row)
    while history and stamp - history[0]["host_us"] >= sync.BEAT_US:
        history.pop(0)
    return all(any(stamp - old["host_us"] < limit and old[s][field] < row[s][field]
                   for old in history) for s in sync.SIDES
               for field, limit in (("beats", sync.BEAT_US), ("displays", sync.STATUS_US)))


def aligned(history, row, stamp):
    """Require two fresh display advances per peer and bracket the last J285 beat."""
    return (any(0 <= stamp - old["host_us"] < BEAT_PHASE_US
                and old["J285"]["beats"] < row["J285"]["beats"] for old in history)
            and all(len({old[side]["displays"] for old in history}) >= 3 for side in sync.SIDES))


@cache
def load_pair_reader():
    """Keep the drive and SciPy imports out of timed captures and FPK-only tools."""
    if __package__:
        from .drive import confirm_pair
    else:
        from drive import confirm_pair
    return confirm_pair


def picture(root, meta, raw, earliest, stamp):
    """Match the actual bytes to recent DMA in this runner's qemu.log."""
    if (meta["category"] != "HYBRID" or meta["plane"] != "A1" or not sync.unsigned(meta["frame"])
            or not 0 <= stamp - meta["monotonic_us"] < FRESH_US
            or len(raw) != 1920 * 720 * 4 or hashlib.sha256(raw).hexdigest() != meta["sha256"]):
        return None
    confirm_pair = load_pair_reader()
    return confirm_pair(root, meta, zlib.crc32(raw), max(earliest, stamp - FRESH_US))


def capture(root, earliest, original):
    try:
        meta = load(LIVE / "current.json")
        raw = (LIVE / "current.bgrx").read_bytes()
        pair = picture(root, meta, raw, earliest, now())
    except FileNotFoundError:
        return None, None
    if not pair:
        return None, None
    same = meta["sha256"] == original if original else None
    return {"meta": meta, "latches": pair, "original_image": same, "observed_us": now()}, raw


class Tail:
    """Consume only complete lines of an append-only run log."""

    def __init__(self, path):
        self.path = path
        self.offset = 0

    def read(self):
        with self.path.open("rb") as source:
            if source.seek(0, os.SEEK_END) < self.offset:
                raise RuntimeError(f"Truncated {self.path.name}")
            source.seek(self.offset)
            for line in source:
                if not line.endswith(b"\n"):
                    break
                self.offset += len(line)
                yield line


class Session:
    def __init__(self, run, owner, root, stream):
        from browser import mmi_instance

        self.run, self.owner, self.root, self.stream = run, owner, root, stream
        self.instance = mmi_instance(root)
        self.started = None
        self.browser_log = Tail(root.parent / "browser.jsonl")
        self.rudi_log = Tail(root.parent / "rudi-browser.jsonl")
        self.trace = Tail(root / "lifecycle.trace")
        sites = load(root.parent / "sites.json")
        self.sites = {i: s["label"] for i, s in enumerate(sites)
                      if s["label"] in ("main.show", "cluster.context")}
        self.guest = {}
        self.command = root / "context.json"
        self.action = self.click = self.insert = self.vehicle = None
        self.last = {}

    def log(self, event, **fields):
        self.stream.write(json.dumps(dict(event=event, host_us=now(), **fields)) + "\n")

    def check(self):
        from browser import mmi_instance

        if (load(ACTIVE) != self.owner or not self.instance or mmi_instance(self.root) != self.instance
                or (LIVE / "r.sock").resolve(strict=True) != self.root / "r.sock"):
            raise RuntimeError("Active run or MMI instance changed")
        if (os.path.lexists(self.command) != bool(self.action)
                or (self.action and load(self.command) != self.action)):
            raise RuntimeError("Another operator changed the menu request")
        path = self.root.parent / "browser.json"
        if self.started is None and not path.exists():
            return None
        browser = load(path)
        if self.started is None:
            self.started = browser["started_us"]
        if (browser["run"] != self.run or browser["instance"] != self.instance or not browser["running"]
                or browser["source"] != "P3853 BrowserFpk" or self.started != browser["started_us"]):
            raise RuntimeError("BrowserFpk stopped or changed identity")
        self.read_selections()
        return browser

    def read_selections(self):
        for line in self.browser_log.read():
            row = json.loads(line)
            if row["event"] in ("click", "rejected"):
                if (not self.action or self.click or row["event"] != "click"
                        or row["menu"] != self.action["menu"] or row["requested_us"] != self.action["host_us"]
                        or not row["requested_us"] <= row["host_us"] <= now()):
                    raise RuntimeError("Rejected or unexpected BrowserFpk selection")
                self.click = row
                self.log("click", record=row)
        # Count inserts to detect a second operator. Only sync.py judges the exchange.
        for line in self.rudi_log.read():
            row = json.loads(line)
            if row.get("command") == "insert" and row.get("path") == "/mmidisplayrequests":
                if (not self.action or self.insert or row["direction"] != "HMI" or row["run"] != self.run
                        or row["instance"] != self.instance or row["context"] != TARGET[self.action["menu"]]
                        or not self.action["host_us"] <= row["host_us"] <= now()):
                    raise RuntimeError("Unexpected or concurrent menu insert")
                self.insert = row
                self.log("insert", record=row)

    def sample(self, menu):
        browser = self.check()
        if not browser:
            return None
        try:
            for line in self.trace.read():
                if line.startswith(b"pc "):
                    _, index, stamp, _cpu, _count, *registers = line.split()
                    name = self.sites.get(int(index))
                    if name:
                        self.guest[name] = {"us": int(stamp), "rsi": int(registers[0], 16)}
            row = load(self.root / "fpk.json")
            vehicle = load(LIVE / "vehicle.json")
        except FileNotFoundError:
            if self.action:
                raise
            return None
        identity = vehicle["instance"], vehicle["seq"]
        if self.vehicle is None:
            self.vehicle = identity
        pending = LIVE / "vehicle-request.json"
        if (identity != self.vehicle or vehicle["speed_kmh"] or vehicle["tach_rpm"]
                or (pending.exists() and load(pending)["seq"] > vehicle["seq"])):
            raise RuntimeError("Concurrent vehicle input or moving instruments")
        previous = self.last.get("fpk")
        self.last = {"menu": menu, "fpk": row, "guest": self.guest.copy(), "browser": browser, "vehicle": vehicle}
        if self.action and previous and any(
                not row[s]["ack"] or row[s].get("generation") != previous[s].get("generation")
                or any(row[s][k] < previous[s][k] for k in ("beats", "displays")) for s in sync.SIDES):
            raise RuntimeError("FPK link reset during the sequence")
        stamp = now()
        if self.action and not self.click and stamp - self.action["host_us"] > FRESH_US + 1_500_000:
            raise TimeoutError("No matching BrowserFpk click")
        if self.action and not (self.click and self.insert):
            return None
        clicked = self.click["host_us"] if self.click else 0
        inserted = self.insert["host_us"] if self.insert else 0
        shown = self.guest.get("main.show", {}).get("us")
        context = self.guest.get("cluster.context", {})
        # Playwright may log the click after the insert has already reached the bridge.
        if (shown and context.get("rsi") == (177 if menu == "BC" else 32)
                and inserted < context["us"] <= stamp and max(shown, clicked, inserted) < row["host_us"]
                and browser.get("driver") and browser.get("available") and browser.get("active") == menu
                and clicked < browser["observed_us"] and 0 <= stamp - browser["observed_us"] < FRESH_US
                and 0 <= stamp - vehicle["host_us"] < FRESH_US):
            return row
        return None

    def observe(self, menu, deadline, dwell, original, align_beat=False, *, minimum_latch=0,
                reacquire_home=False):
        history: list[dict] = []
        seen = False
        interrupted = None
        while now() < deadline:
            row = self.sample(menu)
            stamp = now()
            if not row:
                history.clear()
            if interrupted is not None or (seen and (not row or not paired(row, menu, stamp))):
                previous = interrupted if interrupted is not None else (history[-1] if history else None)
                # Only before the first selection. Discard the whole evidence window on a ready gap.
                if not (reacquire_home and not self.action and menu == "BC" and previous
                        and row and sync.valid_sample(row) and sync.paired_context(row) == TARGET[menu]
                        and previous["host_us"] <= row["host_us"] <= stamp
                        and stamp - row["host_us"] < FRESH_US
                        and all(row[s]["ack"] and row[s]["sync"]
                                and row[s].get("generation") == previous[s].get("generation")
                                and row[s]["displays"] >= previous[s]["displays"]
                                and row[s]["beats"] >= previous[s]["beats"] for s in sync.SIDES)):
                    raise RuntimeError(f"Lost {menu} before the next control")
                if interrupted is None:
                    self.log("window.discarded", menu=menu, reason="FPK not ready", fpk=row)
                history.clear()
                seen = False
                interrupted = None if row["ready"] else row
            if row and advancing(history, row, menu, stamp):
                if not seen:
                    self.log("state", menu=menu, first_fpk=history[0], fpk=row)
                    seen = True
                if ((not self.click or stamp - self.click["host_us"] >= dwell)
                        and (not align_beat or aligned(history, row, stamp))):
                    earliest = max(self.guest["cluster.context"]["us"], history[0]["host_us"])
                    image, raw = capture(self.root, earliest, original)
                    if (image and image["latches"][-1]["latch"] >= minimum_latch
                            and (original is None or image["original_image"] == (menu == "BC"))):
                        return dict(self.last, **image, fpk_window=history), raw
            time.sleep(.2)
        if self.click:
            # A visual return with conflicting FPK samples is diagnostic only.
            self.last["unconfirmed_a1"], _ = capture(self.root, self.click["host_us"], original)
        raise TimeoutError(f"No fresh, coherent {menu} and matching A1 within --wait")

    def select(self, menu):
        from browser import select

        issued = now()
        self.log("select", menu=menu, issued_us=issued)
        select(self.owner, self.instance, menu)
        action = load(self.command)
        if (action["instance"] != self.instance or action["menu"] != menu
                or not issued <= action["host_us"] <= now()):
            raise RuntimeError("Unexpected BrowserFpk command")
        self.action, self.click, self.insert = action, None, None
        self.log("requested", record=action)


def run(args):
    from PIL import Image

    directory = LINUX / "runs" / args.run
    owner = load(ACTIVE)
    root = Path(owner["root"])
    if (owner["run"] != args.run or root.parent != directory or not root.name.startswith("vm-")
            or root.resolve(strict=True) != root):
        raise ValueError("Expected the active lab/start run")
    controls = directory / "controls"
    controls.mkdir(exist_ok=True)
    if controls.resolve() != controls or any(controls.glob("menus-*")):
        raise FileExistsError("Expected a local directory with no prior menu controls")
    load_pair_reader()
    with (directory / "menus.jsonl").open("x", buffering=1) as stream:
        session = Session(args.run, owner, root, stream)
        session.log("start", parameters=vars(args), owner=owner, instance=session.instance,
                    clock="CLOCK_MONOTONIC", uart_rudi="pending offline sync.py")
        original = None
        try:
            entry = getattr(args, "enter_after_latch", None)
            for step in range(1 if entry is not None else 2 * args.cycles + 1):
                menu = "Audio" if step % 2 else "BC"
                deadline = now() + round(args.wait * 1e6)
                align = entry is not None or (args.align_beat and step < 2 * args.cycles)
                control, raw = session.observe(menu, deadline, round(args.dwell * 1e6), original, align,
                                               minimum_latch=entry or 0,
                                               reacquire_home=entry is not None and getattr(args, "reacquire_home", False))
                original = original or control["meta"]["sha256"]
                path = controls / f"menus-{menu.lower()}{(step + 1) // 2}"
                with path.with_suffix(".png").open("xb") as out:
                    Image.frombytes("RGB", (1920, 720), raw, "raw", "BGRX").save(out, "PNG", compress_level=1)
                with path.with_suffix(".json").open("x") as out:
                    json.dump(control, out, indent=2)
                session.log("control", step=step, file=str(path.with_suffix(".json").relative_to(directory)),
                            menu=menu, meta=control["meta"], latches=control["latches"],
                            original_image=control["original_image"])
                row = session.sample(menu)
                stamp = now()
                if (stamp >= deadline or not row or not advancing(control["fpk_window"], row, menu, stamp)
                        or stamp - control["latches"][0]["us"] >= FRESH_US
                        or (align and not aligned(control["fpk_window"], row, stamp))):
                    raise RuntimeError("Control expired or changed before proceeding")
                if entry is not None:
                    destination = getattr(args, "select", None) or "Audio"
                    if getattr(args, "manual", False):
                        session.log("armed", menu=destination, minimum_latch=entry, outcome="not_measured")
                        return
                    session.select(destination)
                    session.log("queued", minimum_latch=entry, outcome="not_measured")
                    print(f"{args.run}: queued {destination} after BC latch {control['latches'][-1]['latch']}")
                    return
                if step < 2 * args.cycles:
                    session.select("BC" if menu == "Audio" else "Audio")
            session.log("observed", cycles=args.cycles, original_sha256=original,
                        uart_rudi="pending offline sync.py")
            print(f"{args.run}: observed {args.cycles} cycles. UART/RUDI pending offline sync.py")
        except BaseException as exc:
            session.log("stopped", error=str(exc) or type(exc).__name__, last=session.last)
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                     allow_abbrev=False)
    parser.add_argument("run", metavar="L123", help="Active Linux run with one BrowserFpk")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--cycles", type=int, help="Audio/BC pairs (default 3)")
    mode.add_argument("--enter-after-latch", type=int, default=argparse.SUPPRESS, metavar="N",
                      help="Queue one request after a verified BC pair ending at latch >= N and a fresh beat")
    parser.add_argument("--select", choices=("Audio", "Navi", "Phone"), help="Single-entry page (default Audio)")
    parser.add_argument("--wait", type=float, default=170, help="Maximum seconds per state, including startup")
    parser.add_argument("--dwell", type=float, default=18, help="Minimum seconds after each observed click")
    parser.add_argument("--align-beat", action="store_true",
                        help="Queue each menu within 1.5 s of a J285 heartbeat after two display updates on both sides")
    args = parser.parse_args()
    # Keep an explicit --cycles 3 mutually exclusive with the single-entry mode.
    if args.cycles is None:
        args.cycles = 3
    if args.select and not hasattr(args, "enter_after_latch"):
        parser.error("--select requires --enter-after-latch")
    if getattr(args, "enter_after_latch", 0) < 0:
        parser.error("Use a nonnegative minimum latch")
    if (not re.fullmatch(r"L[0-9]{3,5}", args.run)
            or not (1 <= args.cycles <= 99 and 0 < args.dwell < args.wait <= 14400)):
        parser.error("Use L123, 1..99 cycles and 0 < dwell < wait <= 14400 seconds")
    if Path(sys.executable) != PYTHON:
        os.execv(PYTHON, [str(PYTHON), "-B", __file__, *sys.argv[1:]])
    os.umask(0o077)
    from browser import controls

    with controls():
        run(args)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        sys.exit(f"menus: {exc}")
