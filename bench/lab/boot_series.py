"""Offline M10 check for ten consecutive cold, paired SW0088/P3853 boots.

    python -B lab/boot_series.py --preflight L081
    python -B lab/boot_series.py --radio-overlap L127
    python -B lab/boot_series.py --functional --preflight L123
    python -B lab/boot_series.py --cold-p57 --preflight L128
    python -B lab/boot_series.py --cold-p57 --ledger attempts.jsonl
    python -B lab/boot_series.py --functional --ledger attempts.jsonl
    python -B lab/boot_series.py --linux /path/to/.local-mmi/linux --ledger attempts.jsonl

Reserve each attempt BEFORE preparation by appending one {"run":"L123"} line
to the campaign ledger, including failures before a run directory exists.
Keep the original L123.start.jsonl from lab/start, runs/L123 and p/A123.
Use one host boot, sequential L numbers and a fixed workload. A preflight
never awards M10. Keep failures in the ledger even after resetting the streak.
The verifier can detect holes, overlaps and intervening archived launches,
but cannot attest to attempts removed from both the ledger and the archive.

Use the bench venv and trusted K28 tools (on PYTHONPATH in a detached
checkout). --linux selects data only. Times are host CLOCK_MONOTONIC us.
The deadlines in docs/evidence/C2-boot.md include cold ARM preparation.
Missing proof of a deadline fails it. A later recovery never erases a fault.
--functional adds a separate cold, idle instruments judgment. The top-level
M10 verdict and timings remain C2. In this mode exit status follows the
functional object. See docs/evidence/C42-cold-series.md for the two clocks.
Exit 0 means all preflights passed or M10 was demonstrated, 1 means an
unsuccessful check, 2 means invalid input or missing analysis dependencies.
--radio-overlap is separate. Exit 0 verifies the radio evidence, including
a timely degraded outcome. This mode never awards C2, C42 or M10.
--cold-p57 adds a separate cold, five-command profile. Its exit status follows
cold_p57 (series_10 for a ledger). C2 and the idle C42 results stay independent.
"""
import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from hashlib import sha256
from itertools import pairwise
import json
from pathlib import Path
import re
from struct import error as StructError
import sys

if __name__ == "__main__":
    sys.dont_write_bytecode = True
if __package__:
    # K28's bench adapters (including analyze.py) use sibling imports.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import loader
import registration
import retention
import sync


LINUX = Path(__file__).resolve().parents[1] / ".local-mmi/linux"
RUN = re.compile(r"L[0-9]{3,5}")
BOOT = re.compile(r"A[0-9]{3,5}")
HASH = re.compile(r"[0-9a-f]{64}")
SECOND = 1_000_000
REQUIRED = 10
OBSERVE_S = 240
RENDER_S = 180
ERRORS = (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, RuntimeError,
          OverflowError, StopIteration, ZeroDivisionError, StructError)


def unique(pairs):
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return row


def read(path):
    with retention.reader(path) as stream:
        return stream.read()


def load(path):
    return json.loads(read(path), object_pairs_hook=unique)


def lines(path):
    with retention.reader(path) as stream:
        for line in stream:
            if not line.endswith(b"\n"):
                raise ValueError("Unfinished JSONL record")
            yield json.loads(line, object_pairs_hook=unique)


def digest(record):
    return sha256(json.dumps(record, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()).hexdigest()


def utc(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() != timedelta(0):
        raise ValueError("Expected UTC")
    return stamp


def positive(value):
    return type(value) is int and value > 0


def snapshot(path):
    return {p: retention.stamp(info) for p, info in retention.snapshot(path).items()}


def processes(root, expected, begin, end):
    """A PID without its Linux start time is not a process identity."""
    data = load(root / "resources.json")
    guests = {p["exe"]: p for p in data["processes"]}
    if (guests.keys() != expected or len(guests) != len(data["processes"])
            or len({p["pid"] for p in guests.values()}) != len(guests)):
        raise ValueError("Missing or repeated guest")
    counts = Counter()
    first, last = {}, {}
    previous = n = observed = 0
    for n, row in enumerate(lines(root / "resources.jsonl"), 1):
        stamp = row["host_us"]
        event = "start" if n == 1 else "close" if n == data["samples"] else "sample"
        if not positive(stamp) or stamp <= previous or row["event"] != event or (
                n == 1 and stamp != data["start_us"]):
            raise ValueError("Resource timeline mismatch")
        previous = stamp
        seen = set()
        for sample in row["processes"]:
            exe = sample["exe"]
            guest = guests[exe]
            if (exe in seen or any(not positive(guest[k]) or guest[k] != sample[k] for k in ("pid", "start_ticks"))
                    or not guest["first_us"] <= stamp <= guest["last_us"]):
                raise ValueError("Changed process identity")
            seen.add(exe)
            counts[exe] += 1
            first.setdefault(exe, stamp)
            last[exe] = stamp
        if seen != {k for k, g in guests.items() if g["first_us"] <= stamp <= g["last_us"]}:
            raise ValueError("Missing guest sample")
        if begin <= stamp <= end:
            if seen != expected:
                raise ValueError("Guest disappeared during observation")
            observed += 1
    if (previous != data["end_us"] or n != data["samples"] or observed < 2 or any(
            (first.get(k), last.get(k)) != (p["first_us"], p["last_us"]) or p["present_at_close"] is not False
            or counts[k] != p["samples"] or not positive(p["measured_ns"])
            or not positive(p["cpu_ns"]) for k, p in guests.items())):
        raise ValueError("Incomplete process record")
    return data, guests


def services_ready(row):
    checks = row["checks"]
    return (row["ready"] is True and "/kombisync" in (registration.paths(row) or ())
            and registration.response(checks[registration.DISPLAY])["items"] is not None
            and all(registration.response(checks[k])["items"] for k in (registration.SOURCES, registration.PLAYERS)))


def peer_acks(root, stream, peer, timeline, end):
    """Keep only opposite ACK frames fully forwarded by the end of observation."""
    offsets = stream.peer_acks(peer)
    if not offsets:
        return offsets
    data = read(root / peer.file)
    confirmed = {}
    for number, offset in offsets.items():
        limit = data.find(b"\x7e", offset)
        _, stamp, _ = sync.byte_span(timeline[peer.file], offset, len(data) if limit < 0 else limit)
        if stamp <= end:
            confirmed[number] = offset
    return confirmed


def previous_channel_data(boot, run):
    """The ARM TX log spans attachments. Startup RSTP INIT polls are normal."""
    whole, sent = read(boot / "from-ivi"), read(run / "from-ivi")
    if not sent or whole.count(sent) != 1:
        return None
    before = whole[:whole.index(sent)]
    return sum(1 for raw in before.split(b"\x7e") if raw and (frame := sync.unframe(raw))
               and frame[0] in (0x10, 0x11) and frame[2] == 1)


def terminated_by(log, owner):
    return (log.count(b"terminating on signal ") == 1
            and f"terminating on signal 15 from pid {owner} ".encode() in log)


RADIO_TIMING = ("wait_arm_started_us", "wait_deadline_us", "arm_deadline_us", "radio_deadline_us")


def has_radio_overlap(rows):
    # A missing phase must not make an experimental boot eligible for either campaign.
    fields = {"overlap_radio", "radio_result", "cutoff_us", *RADIO_TIMING}
    return any(fields.intersection(row) or row.get("radio") == "PENDING"
               or row.get("phase") == "radio_overlap" or row.get("event") == "radio_result" for row in rows)


class Trial:
    def __init__(self, linux, run):
        self.linux = linux
        self.root = linux / "runs" / run
        self.run = run
        self.out = dict(run=run, status="FAIL", reasons=[])
        self.reasons = self.out["reasons"]
        self.identity = self.out["identity"] = {}
        self.journal = []
        self.events = defaultdict(list)

    def check(self, condition, reason):
        if not condition and reason not in self.reasons:
            self.reasons.append(reason)

    def assess(self):
        if not RUN.fullmatch(self.run):
            self.check(False, "invalid_run_id")
            return self.out
        # A failed preparation may have a launcher record and no run directory.
        for step in (self.launcher, self.archive, self.host, self.chaining, self.configuration, self.guests,
                     self.arm, self.startup, self.screen, self.link, self.dials, self.unchanged):
            try:
                step()
            except FileNotFoundError as exc:
                self.check(False, f"missing.{Path(exc.filename).name if exc.filename else step.__name__}")
            except ERRORS:
                self.check(False, f"invalid.{step.__name__}")
            if step == self.archive and not hasattr(self, "before"):
                break
        if not self.reasons:
            self.out["status"] = "PASS"
        return self.out

    def archive(self):
        self.before = snapshot(self.root)

    def unchanged(self):
        self.check(snapshot(self.root) == self.before, "archive_changed")

    def event(self, name, role):
        found = [r for r in self.journal if r["event"] == name and r["role"] == role]
        self.check(len(found) == 1, f"unconfirmed.{role}.{name}")
        return found[0]

    def launcher(self):
        sidecar = self.linux / f"{self.run}.exit"
        if sidecar.exists():
            code = int(read(sidecar))
            self.out["exit"] = code
            self.check(code == 0, "nonzero_exit")
        path = self.linux / f"{self.run}.start.jsonl"
        if not path.exists():
            self.check(False, "missing_launcher_journal")
            return
        # A torn final record must not erase a known start from the ledger.
        self.journal = []
        for row in lines(path):
            if not self.journal and row.get("event") == "launcher_start" and positive(row.get("monotonic_us")):
                self.out.update(start_us=row["monotonic_us"], utc=row.get("utc"))
            self.journal.append(row)
        first = self.event("launcher_start", "launcher")
        self.out.update(start_us=first["monotonic_us"], utc=first["utc"])
        self.check(first is self.journal[0] and first["attach"] is False
                   and first["boot"] == "A" + self.run[1:], "not_cold_launch")
        self.check(all(r["run"] == self.run and positive(r["monotonic_us"]) and positive(r["pid"])
                       and (r["role"] != "launcher" or r["pid"] == first["pid"]) for r in self.journal)
                   and all(a["monotonic_us"] <= b["monotonic_us"] and utc(a["utc"]) <= utc(b["utc"])
                           for a, b in pairwise(self.journal)), "launcher_identity_or_order")
        self.check(not any(r["event"] == "reuse" and r["role"] != "viewer" for r in self.journal),
                   "reused_launcher_child")
        self.check(not any(r["event"] == "signal_received" or r["event"] == "signal_request" and
                           (r["phase"] != "teardown" or r["reason"] != "teardown" or r["signal"] != 15
                            or r["role"] not in ("viewer", "arm")) for r in self.journal), "launcher_interrupted")
        last = self.event("launcher_exit", "launcher")
        self.out.update(exit_us=last["monotonic_us"], exit_utc=last["utc"], launcher_exit=last["exit_code"])
        self.check(last is self.journal[-1] and last["phase"] == "teardown" and last["reason"] == "completed"
                   and last["received_signal"] is None and type(last["exit_code"]) is int
                   and last["exit_code"] == 0, "launcher_failed")
        phases = [r["phase"] for r in self.journal if r["event"] == "phase"]
        phases_required = ["viewer", "warmup", "publication", "observation", "browser_shutdown", "teardown"]
        self.check(not has_radio_overlap(self.journal)
                   and phases in (phases_required, phases_required[:4] + ["offline"] + phases_required[4:]),
                   "launcher_phases")
        for role in ("runner", "browser", "arm"):
            if role == "arm" and first["attach"] is True:
                continue
            start, stop = self.event("spawn", role), self.event("child_exit", role)
            self.check(start["owned"] is stop["owned"] is True and start["pid"] == stop["pid"]
                       and start["monotonic_us"] < stop["monotonic_us"] and stop["signal"] is None
                       and type(stop["exit_code"]) is type(stop["returncode"]) is int
                       and stop["exit_code"] == stop["returncode"] == 0, f"{role}_exit")
        # A pre-existing viewer is independent of the two guests. Its owner
        # must retain it. A private viewer must be reaped by the launcher.
        viewer = [r for r in self.journal if r["role"] == "viewer"]
        kinds = [r["event"] for r in viewer]
        released = (kinds == ["reuse", "release"] and viewer[-1]["running"] is True
                    and all(r["owned"] is False for r in viewer))
        stopped = (kinds == ["spawn", "signal_request", "child_exit"] and all(r["owned"] is True for r in viewer)
                   and (viewer[-1]["returncode"], viewer[-1]["signal"]) in ((0, None), (-15, 15)))
        self.check((released or stopped) and len({r["pid"] for r in viewer}) == 1
                   and viewer[-1]["phase"] == "teardown", "viewer_release")
        issue = launcher_issue(self.journal)
        if issue:
            self.check(False, issue)

    def host(self):
        rows = load(self.root / "host.json")
        self.marks = {name: t for t, name in rows if " UART sampled " not in name}
        self.t0, self.end = self.marks["qemu.launch"], self.marks["observation.end"]
        self.out.update(launch_us=self.t0, end_us=self.end)
        self.check(all(positive(t) for t, _ in rows) and rows[0][1] == "qemu.launch"
                   and rows[-1][1] == "observation.end" and all(a[0] <= b[0] for a, b in pairwise(rows))
                   and len(self.marks) == sum(" UART sampled " not in name for _, name in rows), "host_order")
        qmp = self.marks["qmp.none"]
        self.out["observed_us"] = self.end - qmp
        self.out["launch_to_end_us"] = self.end - self.t0
        self.check(self.end - qmp >= OBSERVE_S * SECOND and self.end - self.t0 <= 255 * SECOND,
                   "observation_window")
        if self.journal:
            start = self.journal[0]
            self.check(0 < self.t0 - start["monotonic_us"] <= 60 * SECOND, "preparation_60s")
            measure = self.event("measurement", "runner")
            # A consistent measurement can still be outside the C2 campaign.
            consistent = (measure["status"] == "complete" and positive(start["requested_s"])
                          and all(positive(measure[k]) for k in ("requested_s", "qmp_none_us",
                                                                 "observation_end_us", "qmp_to_end_us"))
                          and measure["requested_s"] == start["requested_s"]
                          and measure["pid"] == self.event("spawn", "runner")["pid"]
                          and measure["qmp_none_us"] == qmp and measure["observation_end_us"] == self.end
                          and measure["qmp_to_end_us"] == self.end - qmp >= start["requested_s"] * SECOND
                          and self.end < measure["monotonic_us"] <= self.out["exit_us"])
            self.out["launcher_measurement_consistent"] = consistent
            self.check(consistent, "launcher_measurement")

    def chaining(self):
        stage, off, sam, on = (self.marks[k] for k in
                               ("stage2.observed", "qmp.nochain", "sam.launch", "qmp.none"))
        path = self.root / "qmp-chaining.json"
        if not path.exists():
            # The SAM-to-QMP interval also includes the display_starting wait.
            self.out["qmp"] = dict(source="host_upper_bounds", nochain_us=off - stage, none_us=on - sam)
            self.check(0 <= off - stage <= SECOND, "qmp_nochain_1s")
            self.check(0 <= on - sam <= SECOND, "qmp_none_1s_unproven")
            return
        requests = load(path)
        if (not isinstance(requests, list) or len(requests) != 2 or any(
                not isinstance(r, dict) or r.keys() != {"mode", "start_us", "return_us", "ok"}
                or not positive(r["start_us"]) or not positive(r["return_us"]) or type(r["ok"]) is not bool
                for r in requests) or [r["mode"] for r in requests] != ["log nochain", "log none"]):
            self.check(False, "qmp_chaining_invalid")
            return
        qmp = self.out["qmp"] = dict(source=path.name, requests=requests)
        self.check(off < sam, "qmp_chaining_order")
        for row, name, begin, mark in zip(requests, ("nochain", "none"), (stage, sam), (off, on)):
            start, stop = row["start_us"], row["return_us"]
            qmp[name + "_us"] = stop - start
            self.check(begin <= start < stop <= mark, f"qmp_{name}_window")
            self.check(row["ok"] is True, f"qmp_{name}_failed")
            self.check(0 < stop - start <= SECOND, f"qmp_{name}_1s")

    def requested_window(self, args, opts):
        self.out["requested_s"] = int(args["duration"])
        self.check(args["duration"] == opts["duration"] == str(OBSERVE_S)
                   and args["seconds"] == opts["require_render"] == str(RENDER_S), "requested_window")
        self.check(args["duration"] == opts["duration"]
                   and (not self.journal or str(self.journal[0]["requested_s"]) == args["duration"]),
                   "duration_mismatch")

    def configuration(self):
        exp, run = (load(self.root / name) for name in ("experiment.json", "run.json"))
        args, opts, cmd = exp["args"], run["options"], run["command"]
        if str(args.get("variable", "")).startswith(f"M23 instruments with A{self.run[1:]}, radio PENDING, "):
            self.check(False, "launcher_phases")
        self.requested_window(args, opts)
        self.x86 = load(self.root / "x86.json")
        self.out.update(profile=args["profile"], divisor=int(args["clock_divisor"]), run_utc=run["utc"])
        self.check(args["name"] == opts["name"] == self.run and utc(exp["utc"]) <= utc(run["utc"])
                   and (not self.journal or utc(self.out["utc"]) <= utc(exp["utc"])
                        <= utc(run["utc"]) <= utc(self.out["exit_utc"])),
                   "run_identity")
        self.check(args["standalone"] == "False" and all(opts[k] == "True" for k in
                   ("paired", "media", "live", "classic", "display_trace", "verify_plane"))
                   and opts["synthetic"] == "False" and args["input"] == opts["vehicle_input"] == "True"
                   and args["app_trace"] == opts["app_trace"] and args["workers"] == opts["raster_workers"]
                   and args["clock"] == opts["clock_rome"] and args["italian"] == opts["italian"], "paired_profile")
        self.check(args["timing"] == opts["timing"] == "window" and args["observer"] == opts["observer"]
                   == self.x86["observer"] in ("full", "lifecycle") and args["accel"] == self.x86["accel"] == "tcg"
                   and args["loader_affinity"] == self.x86["affinity"] and cmd[0] == opts["qemu"]
                   and Path(cmd[0]).parent.name == args["profile"] and "./lifecycle.so" in cmd
                   and "-no-reboot" in cmd and not {"-loadvm", "-incoming"} & set(cmd), "x86_options")
        accel = "tcg,thread=multi"
        if "-clock-" in args["profile"]:
            accel += ",x-lab-divisor=" + args["clock_divisor"]
        else:
            self.check(args["clock_divisor"] == "1", "clock_profile")
        self.check(args["clock_divisor"] in ("1", "2", "4") and cmd[cmd.index("-accel") + 1] == accel,
                   "clock_command")
        if not BOOT.fullmatch(args["attach"]):
            self.check(False, "no_supervised_arm")
            return
        self.out["boot"] = args["attach"]
        self.check(args["attach"] == "A" + self.run[1:], "different_arm_id")
        boot = load(self.linux / "p" / args["attach"] / "boot.json")
        files = load(self.root / "boot-files.json")
        hashes = run["sha256"]
        self.check({"qemu-system-x86_64", "qemu-system-arm", "lifecycle.so", "lifecycle.sites",
                    "mmi_j285_lab.py", "mmi_j285_board.py", "mmi_j285_lifecycle.c"} <= hashes.keys()
                   and {"stage.elf", "stage.initrd", "high.elf", "events", "mmi_j285_start.S"} <= files.keys()
                   and {"lab/start", "lab/run.py", "lab/arm.py", "lab/p100.json"} <= exp["code"].keys()
                   and all(HASH.fullmatch(v) for group in (hashes, files, exp["code"], boot["sha256"])
                           for v in group.values()), "incomplete_manifest")
        self.check(all(files[k] == hashes[k] for k in ("stage.elf", "stage.initrd"))
                   and all(sha256(read(self.root / k)).hexdigest() == files[k]
                           for k in ("events", "mmi_j285_start.S")), "boot_files")
        self.check(re.fullmatch(r"[a-f0-9]{40}", exp["git"]) and exp["git"] == boot["git"]
                   and exp["code"]["lab/arm.py"] == boot["sha256"]["arm.py"], "revision_changed_during_boot")
        browser = load(self.root / "browser.json")
        self.out["build"] = digest([exp["machine"], exp["revision"], exp["git"], exp["code"], hashes, files,
                                    boot["git"], boot["sha256"], browser["browser"]])
        arm_cmd = [re.sub(r"\bmmi_epoch=\d+\b", "mmi_epoch=<UTC>", arg) for arg in boot["command"]]
        # Only the temporary overlay directory changes. Its bytes remain in the build hash.
        index = arm_cmd.index("-initrd") + 1
        arm_cmd[index] = Path(arm_cmd[index]).name
        fixed = {k: v for k, v in args.items() if k not in ("name", "attach", "hypothesis", "control", "variable")}
        warmup = self.journal[0]["min_warmup_s"] if self.journal else None
        self.profile_data = fixed, opts, cmd, boot, warmup
        self.out["options"] = digest([fixed, {k: v for k, v in opts.items() if k != "name"}, cmd,
                                      boot["runtime"], arm_cmd, warmup])
        vehicle = load(self.root / "vehicle.json")
        commands = [{k: r.get(k) for k in ("speed_kmh", "tach_rpm", "key")} for r in vehicle
                    if r["name"] == "vehicle.request"]
        menus = [r["menu"] for r in lines(self.root / "browser.jsonl") if r["event"] == "click"]
        self.out["workload"] = digest([commands, menus])

    def guests(self):
        data, guests = processes(self.root, {"qemu-system-x86_64", "qemu-system-arm"}, self.marks["qmp.none"], self.end)
        self.out["runner"] = data["result"]
        self.check(data["result"] == "closed", "runner_failed")
        report = read(self.root / "report.txt")
        self.check(report and b"Traceback (most recent call last)" not in report, "report_exception")
        for role, exe in (("x86", "qemu-system-x86_64"), ("sam", "qemu-system-arm")):
            p = guests[exe]
            self.identity[role] = [p["pid"], p["start_ticks"]]
            self.check(data["start_us"] <= self.t0 <= p["first_us"] < p["last_us"] <= data["end_us"]
                       and self.end < data["end_us"], f"{role}_lifetime")
        self.check(self.x86["pid"] == self.identity["x86"][0]
                   and self.t0 <= self.x86["host_us"] <= self.marks["stage2.observed"], "x86_identity")
        if not {"x86_lifetime", "x86_identity"}.intersection(self.reasons):
            self.out["x86_mode"] = "new_process"
        browser = load(self.root / "browser.json")
        self.identity["browser"] = browser["instance"]
        self.check(browser["run"] == self.run and browser["instance"] and browser["running"] is False
                   and browser["source"] == "P3853 BrowserFpk" and browser["driver"] is True
                   and browser["status_accepted"] is True and data["start_us"] <= browser["started_us"]
                   < self.end <= browser["stopped_us"],
                   "browser_session")
        rudi = list(lines(self.root / "rudi-browser.jsonl"))
        self.check(rudi and len(rudi) == browser["events"] and all(
            r["run"] == self.run and r["instance"] == browser["instance"] for r in rudi)
            and any(r["direction"] == "P3853" and r["statusCode"] in (200, 201)
                    and self.t0 <= r["host_us"] < self.end for r in rudi if "statusCode" in r),
            "browser_peer")
        if self.journal:
            runner = self.event("spawn", "runner")
            self.check(runner["monotonic_us"] <= data["start_us"] < data["end_us"]
                       <= self.event("child_exit", "runner")["monotonic_us"], "runner_lifetime")
            self.check(self.event("spawn", "browser")["monotonic_us"] <= browser["started_us"]
                       < browser["stopped_us"] <= self.event("child_exit", "browser")["monotonic_us"],
                       "browser_lifetime")
            for name in ("qemu.log", "sam.log"):
                self.check(terminated_by(read(self.root / name), runner["pid"]), "guest_shutdown")

    def arm(self):
        attachment = load(self.root / "arm.json")
        name, state = attachment["boot"], attachment["status"]
        if not BOOT.fullmatch(name):
            raise ValueError("Invalid boot ID")
        root = self.linux / "p" / name
        raw = read(root / "boot.json")
        boot = json.loads(raw, object_pairs_hook=unique)
        final = load(root / "status.json")
        self.identity["arm"] = [state["pid"], state["birth"]]
        self.identity["provenance"] = attachment["provenance"]
        external = name != "A" + self.run[1:] or (self.journal and self.journal[0]["attach"])
        self.out["arm_mode"] = "external" if external else "cold_candidate"
        stable = ("boot", "runtime", "pid", "supervisor", "birth", "started_us",
                  "qmp_ready_us", "first_ready_us", "expires_us")
        self.check(name == self.out["boot"] == boot["boot"] == state["boot"]
                   == load(self.root / "uart-bridge.json")["boot"]
                   and sha256(raw).hexdigest() == attachment["provenance"]
                   and positive(state["pid"]) and positive(state["supervisor"]) and state["birth"] > 0
                   and state["pid"] != state["supervisor"] and all(
                       state["pid"] != self.identity[k][0] for k in ("x86", "sam") if k in self.identity)
                   and all(boot[k] == state[k] for k in ("runtime", "supervisor"))
                   and all(state[k] == final[k] for k in stable), "arm_identity")
        self.out["arm_qmp_timeouts"] = final["qmp_timeouts"]
        self.check(state["qmp_timeouts"] == final["qmp_timeouts"] == 0, "arm_qmp_timeout")
        self.out["arm_age_us"] = self.t0 - state["started_us"]
        if self.out["arm_mode"] == "cold_candidate":
            self.check(self.out["arm_age_us"] <= 60 * SECOND, "preparation_60s")
        self.check(boot["started_us"] <= state["started_us"] <= state["qmp_ready_us"] <= state["first_ready_us"]
                   <= state["checked_us"] <= state["host_us"] <= attachment["attached_us"] <= self.t0
                   < self.end <= state["expires_us"] and state["phase"] == "available" and state["ready"] is True,
                   "arm_lifetime")
        overlay = load(root / "overlay.json") if (root / "overlay.json").exists() else {}
        config = registration.configuration(boot, overlay, [])
        self.check(config["mode"] == "MMI-Paired" and config["profile"] == "usb" and "-no-reboot" in boot["command"]
                   and not {"-loadvm", "-incoming"} & set(boot["command"]) and all(HASH.fullmatch(config[k]) for k in
                   ("qemu_sha256", "kernel_sha256", "usb_sha256", "initrd_sha256", "base_sha256")), "arm_manifest")
        checks = attachment["confirmations"]
        self.check(len(checks) == 3 and checks[-1] == attachment["check"] and all(
            state["started_us"] <= r["start_us"] <= r["host_us"] <= attachment["attached_us"]
            and services_ready(r) for r in checks)
            and all(a["host_us"] < b["start_us"] for a, b in pairwise(checks)), "arm_confirmations")
        if self.journal and self.journal[0]["attach"] is False:
            spawn = self.event("spawn", "arm")
            owned = (spawn["pid"] == state["supervisor"] and self.journal[0]["boot"] == name
                     and utc(spawn["utc"]) <= utc(boot["utc"]) <= utc(self.out["run_utc"])
                     and spawn["monotonic_us"] <= boot["started_us"] < self.event("spawn", "runner")["monotonic_us"])
            self.check(owned, "arm_not_owned")
            if owned:
                self.out["arm_mode"] = "cold"
        else:
            self.check(False, "cold_arm_unproven")
        if final["phase"] != "closed" or final["ready"] is not False:
            self.check(False, "arm_not_closed")
            return
        data, guests = processes(root, {"qemu-system-aarch64"}, self.marks["qmp.none"], self.end)
        guest = guests["qemu-system-aarch64"]
        self.identity["arm_guest"] = [guest["pid"], guest["start_ticks"]]
        self.check(guest["pid"] == state["pid"] and guest["first_us"] <= self.t0 < self.end
                   <= guest["last_us"] <= data["end_us"] and self.end < final["host_us"], "arm_process")
        history = list(lines(root / "services.jsonl"))
        registration.history(history, final)
        active = [r for r in history if self.t0 <= r["start_us"] <= r["host_us"] <= self.end]
        self.check(history[-1]["host_us"] == final["checked_us"] and len(active) >= 2
                   and all(services_ready(r) for r in active), "arm_service_progress")
        prior = previous_channel_data(root, self.root)
        self.out["arm_prior_packets"] = prior
        self.check(prior is not None, "arm_uart_source")
        if prior:
            self.out["arm_mode"] = "reattached"
            self.check(False, "arm_prior_session")
        log = read(root / "mmi.log")
        self.check(not re.search(rb"Kernel panic|reboot: Restarting system|WATCHDOG MISSED|Requesting reset"
                                 rb"|watchdog: BUG: soft lockup|Out of memory: Killed process", log, re.I),
                   "arm_fatal_or_reset")
        if self.journal and self.journal[0]["attach"] is False:
            # arm.py catches KeyboardInterrupt *outside* monitor(). An owned
            # SIGTERM during teardown can thus record 'error' and exit cleanly.
            stop = self.event("signal_request", "arm")
            self.check(stop["pid"] == state["supervisor"] and self.end < stop["monotonic_us"]
                       <= final["host_us"] <= data["end_us"] <= self.event("child_exit", "arm")["monotonic_us"]
                       and data["result"] in ("closed", "error") and terminated_by(log, state["supervisor"]),
                       "arm_shutdown")

    def startup(self):
        import analyze
        import mmi_j285_board as board

        trial = loader.analyze(self.root, diagnostic=True)
        self.out["loader"] = trial["classification"]
        self.check(trial["valid"] and trial["classification"] == "stage2" and not trial["checksuccess_163"]
                   and trial["stage2_us"] <= loader.TIMEOUT_US and not trial.get("loader_error")
                   and not trial.get("expired_before_handoff"), "stage2_10s")
        console = read(self.root / "console").decode(errors="replace")
        self.check(console.count("sifsloader: Throughput (effct)") == 1
                   and re.search(r"sifsloader: Throughput \(raw\)\s*:\s*4583710 \[Byte\]", console)
                   and re.search(r"sifsloader: Throughput \(effct\):\s*12189696 \[Byte\]", console)
                   and "Failed to load image STAGE2" not in console, "stage2_image")
        self.check(console.count("dint_init successful") == console.count("Esel version:") == 1
                   and "Esel version: 2.149_1" in console and "hmi build:" in console
                   and not any(s in console for s in board.DISPLAY_FAILURES), "display_esel_hmi")
        health = analyze.supervision(self.root)
        self.out["faults"] = {k: v for k, v in health.items() if v and k != "vblank_warnings"}
        self.out["vblank_warnings"] = health["vblank_warnings"]
        for key in self.out["faults"]:
            self.check(False, key)
        for key, pattern in (("service_startup", r"failed to start-up|Could not start the agent"),
                             ("alive_missing", r"Alive response from .* missing"),
                             ("thermal_alarm", r"Overtemperature!"), ("gpu_hang", r"GPU HANG"),
                             ("audio_timeout", r"'audio_player' failed to start-up|'audio' timeout")):
            self.check(not re.search(pattern, console, re.I), key)
        self.check(not any(k.startswith(("timeout.", "reset.")) or ".exception." in k for k in self.marks),
                   "host_fault")
        trace = read(self.root / "trace").decode().splitlines()
        start = trace.index("sdhci_send_command CMD07 ARG[0x55aa0000]")
        sectors = board.completed_reads(trace[start+1:])
        # SW0088 header, then 17 full CMD18 transfers and 249 final sectors (C6).
        expected = {board.STAGE2, *range(board.STAGE2 + 8, board.STAGE2 + 8 + 17 * 512 + 249)}
        self.out["stage2_sectors"] = len(sectors & expected)
        self.check(expected <= sectors, "stage2_adma")
        stage, off, sam, on = (self.marks[k] for k in
                              ("stage2.observed", "qmp.nochain", "sam.launch", "qmp.none"))
        # A failed HMI can leave a complete loader and SAM trace, with neither
        # graphics marker. Preserve those measurements even on a failed boot.
        display, esel = self.marks.get("display.ok"), self.marks.get("esel.banner")
        self.out.update(stage2_us=stage - self.t0, esel_us=None if esel is None else esel - self.t0)
        self.check(display is not None and esel is not None and
                   self.t0 < stage <= off < sam <= on <= display <= esel <= self.t0 + 15 * SECOND,
                   "display_sequence_15s")
        log = read(self.root / "sam.log")
        self.check(b"SAM USB OUT " in log and b"SAM GMAC TX " in log
                   and sam <= self.marks.get("ethernet.configured", 0) <= self.end,
                   "sam_progress")

    def screen(self):
        import analyze
        import proof

        # Decode the raw trace again and match totals, clock, timeline and
        # the K28 verdict, never a selected interval or cached QA summary.
        scan = analyze.measure(self.root)
        self.out["max_gap_s"] = scan["maximum"]
        self.check(0 < scan["presented"] == scan["valid"] and not scan["issues"], "a1_dma_crc")
        self.check(scan["maximum"] is not None and scan["maximum"] <= 2.5, "a1_gap_2_5s")
        self.check(scan["continuous_a1"], "a1_continuity")
        self.origin, source, rows = proof.recorded_events(self.root)
        self.check(source == "lifecycle" and self.x86["host_us"] <= self.origin < self.end, "lifecycle_clock")
        for row in rows:
            if self.t0 <= self.origin + row["us"] <= self.end:
                self.events[row["name"]].append(row)
        totals = load(self.root / "totals.json")
        self.raw_observation = rows, totals
        saved = load(self.root / "rendering.json")
        render = analyze.k28.render_report(self.root, rows, totals, scan["last"], scan["issues"], RENDER_S,
                                          continuous_proof=True)
        self.check(saved == render and render["complete"] is True, "render_report_mismatch")
        self.check(not render["audio_timeout"], "audio_timeout")
        self.check(not render["task_exceptions"], "task_exception")
        self.check(render["passed"] is True, "k28_rendering")
        whole = analyze.continuity(self.root, scan, rows, RENDER_S)
        self.out.update(rendering=whole["status"], common_us=whole.get("common_us"))
        self.check(whole["status"] == "PASS", "full_session_rendering")
        dma = whole.get("dma_window")
        if dma:
            self.out.update(a1=dma["presented"], verified=dma["verified"],
                            dma_pages=dma["dma_pages"], trailing_dma=dma["trailing_dma"])
        self.check(dma and dma["verified"] == render["dma_crc_ok"] == render["dma_crc_total"]
                   == len(self.events["gpu.proof"]), "a1_dma_crc")
        events = self.events
        for name in ("start_hmi", "hmi.alive", "gss.hmi_connect", "ipc.manager.up", "main.show"):
            self.check(len(events[name]) == totals[name]["count"] == 1, f"hmi.{name}")
        if events["main.show"]:
            self.out["main_show_us"] = self.origin + events["main.show"][0]["us"] - self.t0
        self.check(len(events["gss.alive.connect"]) == 5 and not totals["gss.alive.timeout"]["count"],
                   "gss_startup")
        self.check(any(e["rax"] == 1 for e in events["audio.alive.result"]), "audio_startup")
        checks = events["alive.check"]
        self.out["alive"] = dict(checks=len(checks), failed=sum(e["value"] != 1 for e in checks),
                                 publications=len(events["alive.publish"]))
        # A healthy SW0088 cycle checks seven task slots before publishing.
        slots = [e["address"] for e in checks[:7]]
        self.check(len(events["alive.publish"]) >= 2 and len(set(slots)) == 7
                   and len(checks) == 7 * len(events["alive.publish"]) == totals["alive.check"]["count"]
                   and all(e["address"] == slots[i % 7] for i, e in enumerate(checks))
                   and all(e["value"] == 1 and e["size"] == 1 and e["access"] == "rd" for e in checks)
                   and not totals["alive.failed"]["count"] and not totals["alive.raise"]["count"],
                   "alive_supervision")
        visible = [e for e in events["gpu.present"] if e["different"] and e["draws"] and e["fragments"]]
        self.out["first_a1_us"] = self.origin + visible[0]["us"] - self.t0 if visible else None
        self.check(visible and self.out["first_a1_us"] <= 55 * SECOND, "first_a1_55s")
        for name, result in (("render.prepare", None), ("esel.render", None), ("render.result", 0),
                             ("esel.swap.result", 1), ("swap.result", 1), ("drm.atomic.result", 0)):
            limit = 45 if name == "render.prepare" else 55
            self.check(events[name] and self.origin + events[name][0]["us"] <= self.t0 + limit * SECOND
                       and (result is None or events[name][0]["rax"] == result), f"deadline.{name}")

    def link(self):
        streams = {s: sync.Stream(self.root / path, i) for s, (path, i) in sync.SIDES.items()}
        timeline = {}
        bridge = sync.bridge_report(self.root, streams, timeline=timeline)
        if (bridge["status"] != "ok" or bridge["timing"]["status"] != "ok"
                or not self.t0 <= bridge["connected_us"] <= self.marks["qmp.none"] < self.end <= bridge["closed_us"]):
            self.check(False, "uart_bridge")
            return
        mmi, cluster = streams["P3853"], streams["J285"]
        acks = {"P3853": peer_acks(self.root, mmi, cluster, timeline, self.end),
                "J285": peer_acks(self.root, cluster, mmi, timeline, self.end)}
        path = self.root / "fpk-samples.jsonl"
        report, observations = sync.sample_report(path, streams, acks, timeline=timeline)
        self.link_data = streams, acks, timeline, observations
        first = next((t for t, eligible, *rest in observations if eligible), None)
        home = next((t for t, _, context, *_ in observations if context == 176), None)
        self.out["fpk"] = dict(ready=report["ready_count"], samples=report["count"],
                               first_us=first - self.t0 if first else None, home_us=home - self.t0 if home else None)
        for side, stream in streams.items():
            peer = acks[side]
            self.out["fpk"][side] = dict(beats=stream.admitted, displays=len(stream.displays),
                                         ack=stream.ack, errors=list(stream.errors))
            self.check(not stream.errors and not stream.restarts and stream.ack
                       and not any(e["cleared_ack"] for e in stream.handshake), f"handshake.{side}")
            self.check(peer, f"peer_ack_unproven.{side}")
            self.check(stream.admitted == stream.consecutive >= 3, f"heartbeat.{side}")
        self.check(first and first <= self.t0 + 60 * SECOND, "fpk_sync_60s")
        self.check(home and home < self.end, "fpk_home")
        final = load(self.root / "fpk.json")
        self.check(report["status"] == "ok" and not report["discontinuities_us"] and sync.valid_sample(final)
                   and final["ready"] and observations and self.marks["qmp.none"] <= observations[0][0]
                   <= observations[-1][0] <= final["host_us"] <= self.end
                   and self.end - final["host_us"] < sync.STATUS_US and all(
                       final[s] == {k: v for k, v in report["last"][s].items() if not k.endswith("_age")}
                       for s in sync.SIDES), "fpk_samples")
        if first is None:
            return
        self.check(all(eligible for t, eligible, *_ in observations if t >= first), "fpk_interrupted")
        for side, stream in streams.items():
            # Use only new, admitted, peer-acknowledged packets of this
            # generation. A fresh final sample cannot bridge a stale gap.
            for label, messages, age in (("heartbeat", stream.heartbeats, sync.BEAT_US),
                                         ("display", stream.displays, sync.STATUS_US)):
                spans = []
                for msg in messages:
                    if msg.generation != stream.generation or not msg.admitted:
                        continue
                    start, stop, _ = sync.message_span(stream, msg, timeline)
                    if stop > self.end:
                        continue
                    if label == "display" and not msg.sync:
                        self.check(stop < first, f"sync_lost.{side}")
                        continue
                    if msg.covered(acks[side]):
                        spans.append((start, stop))
                before = sum(stop <= first for _, stop in spans)
                window = spans[before - 1:] if before else []
                self.check(before >= (3 if label == "heartbeat" else 1) and len(window) >= 2
                           and first - window[0][0] < age and self.end - window[-1][0] < age
                           and all(b[1] - a[0] < age for a, b in pairwise(window)),
                           f"stale_{label}.{side}")
        self.check(sum(first <= self.origin + e["us"] <= self.t0 + 60 * SECOND
                       for e in self.events["gpu.proof"] if e["valid"]) >= 2, "paired_latches_60s")

    def dials(self):
        import proof

        verified = proof.publications(self.root, self.events, self.origin, self.end - self.origin, Counter())
        archived = {r["frame"]: r["sha256"] for r in load(self.root / "published.json")}
        files = {}
        for path in self.root.glob("live-*.bgrx*"):
            match = re.fullmatch(r"live-([0-9]+)\.bgrx(?:\.zlib)?", path.name)
            if match:
                key = archived[int(match[1])]
                self.check(key not in files, "duplicate_raster")
                files[key] = path
        # A file is stored only once per digest. Its publication time may
        # predate the verified latch. Recheck the pixels against that latch.
        images, block, seen = {}, [], set()
        self.out["dials"] = None
        for pub in verified.values():
            latch, key = pub["latch"], pub["sha256"]
            if latch in seen:
                continue
            seen.add(latch)
            if key not in images and key in files:
                file = files[key]
                images[key] = proof.measure(proof.decode(file), file.name, pub)
            frame = images.get(key)
            if not (frame and frame["crc32"] == pub["crc32"] and frame["classic_rims"] and frame["graduated"]
                    and all(v and v["reading"] is not None for v in frame["observed"].values())):
                block.clear()
                continue
            show = self.events["main.show"]
            if block and (latch != block[-1]["latch"] + 1 or pub["us"] - block[-1]["us"] > proof.MAX_AGE_US
                          or show and block[-1]["us"] < show[0]["us"] <= pub["us"]):
                block.clear()
            block.append(pub)
            if len(block) >= proof.MIN_TERMINAL_LATCHES and pub["us"] - block[0]["us"] >= proof.MIN_TERMINAL_US:
                after = bool(show and block[0]["us"] >= show[0]["us"])
                if after or not self.out["dials"]:
                    self.out["dials"] = dict(first=block[0]["latch"], last=latch, file=frame["file"], after_main=after)
                if after:
                    self.dial_evidence = block, frame
                    return
        self.check(False, "no_dials_after_main_show" if self.out["dials"] else "no_verified_classic_dials")


def kombisync_startup(rows, browser, begin, end):
    """Match the initial KombiSync subscriptions and the focused BC insert, not a cached status."""
    if (not rows or len(rows) != browser["events"] or any(
            row["run"] != browser["run"] or row["instance"] != browser["instance"]
            or not positive(row["connection"]) or row["connection"] != rows[0]["connection"]
            or not positive(row["requestId"]) or not positive(row["host_us"])
            or not browser["started_us"] <= row["host_us"] <= browser["stopped_us"] for row in rows)
            or any(a["host_us"] > b["host_us"] for a, b in pairwise(rows))):
        raise ValueError("Mixed or unordered BrowserFpk session")
    exchanges = defaultdict(list)
    for row in rows:
        if begin <= row["host_us"] <= end:
            exchanges[row["requestId"]].append(row)
    subscriptions, focused = {}, []
    for number, (request, *replies) in exchanges.items():
        path = request["path"]
        if (request["direction"] != "HMI" or request["type"] != "actionRequest"
                or any(r["path"] != path or r["direction"] != "P3853"
                       or r["host_us"] <= request["host_us"] for r in replies)):
            raise ValueError("Unbound or repeated RUDI request")
        if request["command"] == "retrieve" and path in ("/kombidisplayrequests", "/kombidisplayresponses"):
            if (path in subscriptions or not replies or any(
                    r["type"] != "actionResponse" or r["statusCode"] != 200
                    or not all(sync.unsigned(r[k]) for k in ("sessionId", "context", "focus", "viewsize"))
                    for r in replies)):
                raise ValueError("Missing or invalid KombiSync subscription")
            subscriptions[path] = dict(request_id=number, first_us=replies[0]["host_us"], responses=len(replies))
        elif request["command"] == "insert" and path in ("/mmidisplaystatuses", "/mmidisplayresponses"):
            if (len(replies) != 2 or replies[0]["type"] != "actionResponse"
                    or replies[0]["statusCode"] != 201 or replies[1]["type"] != "actionCompleted"):
                raise ValueError("Unconfirmed KombiSync insert")
            if (path == "/mmidisplaystatuses" and request["state"] == 3
                    and request["context"] == 176 and request["focus"] == 1):
                focused.append(dict(request_id=number, sent_us=request["host_us"], accepted_us=replies[0]["host_us"]))
        else:
            raise ValueError("Unexpected action during idle startup")
    if len(subscriptions) != 2 or not focused:
        raise ValueError("No complete RUDI startup")
    return dict(instance=browser["instance"], connection=rows[0]["connection"],
                subscriptions=subscriptions, focused=focused[0])


def fixed_options(profile, recording):
    """Keep exact QEMU arguments except for the verified private scan and overlay names."""
    fixed, opts, command, boot, warmup = profile
    cmd = command.copy()
    tmpfs = fixed.get("scan_store") == "tmpfs"
    directories = [i for i, arg in enumerate(cmd) if "x-frame-dir" in arg]
    if tmpfs:
        if (len(directories) != 1 or recording.get("scan_store") != "tmpfs"
                or recording.get("confirm_plane") is not True or fixed["confirm_plane"] != "True"):
            raise ValueError("Unconfirmed tmpfs capture")
        i, = directories
        if not i or cmd[i-1] != "-device" or not cmd[i].startswith("apollo-500,") or cmd[i].count("x-frame-dir") != 1:
            raise ValueError("Unexpected frame device")
        cmd[i], count = re.subn(r",x-frame-dir=/dev/shm/a3-card-[a-z0-9_]{8}/scan(?=,|$)",
                                ",x-frame-dir=/dev/shm/a3-card-<private>/scan", cmd[i])
        if count != 1:
            raise ValueError("Unexpected private request directory")
    elif directories or recording.get("scan_store", "disk") != "disk":
        raise ValueError("Unexpected frame directory")
    if str(recording.get("scan_poll_ms", 20)) != fixed.get("scan_poll_ms", "20"):
        raise ValueError("Scan polling profile differs")
    arm = boot["command"].copy()
    i = arm.index("-initrd") + 1
    if Path(arm[i]).name != "radio.cpio":
        if not re.fullmatch(r"/dev/shm/a3-arm-[a-z0-9_]{8}/radio-d5\.cpio", arm[i]):
            raise ValueError("Unexpected private D5 ramdisk")
        arm[i] = "/dev/shm/a3-arm-<private>/radio-d5.cpio"
    i = arm.index("-append") + 1
    arm[i], count = re.subn(r"\bmmi_epoch=\d+\b", "mmi_epoch=<UTC>", arm[i])
    if count != 1:
        raise ValueError("Unconfirmed P3853 clock option")
    # Use the actual recording settings. For a consistent capture the canonical
    # fingerprint is byte-identical to the previous C42 representation.
    observed = dict(fixed, a1_compression=str(recording["a1_compression"]), capture_ms=str(recording["interval_ms"]))
    return digest([observed, {k: v for k, v in opts.items() if k != "name"}, cmd, boot["runtime"], arm, warmup])


class FunctionalTrial(Trial):
    """Reuse C2 observations. Only the cold preparation and display receipts have separate tests."""

    def both(self):
        self.arm_root = self.linux / "p" / ("A" + self.run[1:])
        self.journal_path = self.linux / f"{self.run}.start.jsonl"
        try:
            before = snapshot(self.arm_root), retention.stamp(self.journal_path.lstat())
        except ERRORS:
            before = None
        strict = self.assess()
        separate = {"preparation_60s", "stale_display.P3853", "stale_display.J285"}
        self.reasons = [r for r in strict["reasons"] if r not in separate]
        self.identity = strict["identity"].copy()
        self.out = dict(strict, status="FAIL", identity=self.identity, reasons=self.reasons,
                        c2_only=[r for r in strict["reasons"] if r in separate],
                        warmup=None, quadrants_verified=False)
        phases = {r.get("phase"): r.get("monotonic_us") for r in self.journal if r.get("event") == "phase"}
        if positive(phases.get("warmup")) and positive(phases.get("publication")):
            self.out["launcher_wait_us"] = phases["publication"] - phases["warmup"]
        if "start_us" in strict and "launch_us" in strict:
            self.out["preparation_us"] = self.t0 - strict["start_us"]
        for step in (self.cold_start, self.idle_profile, self.responses, self.uart, self.instruments, self.unchanged):
            try:
                step()
            except ERRORS:
                self.check(False, f"unproven.{step.__name__}")
        try:
            self.check(before == (snapshot(self.arm_root), retention.stamp(self.journal_path.lstat())),
                       "cold_archive_changed")
        except ERRORS:
            self.check(False, "missing_cold_archive")
        if not self.reasons:
            self.out["status"] = "PASS"
        return strict, self.out

    def cold_start(self):
        start = self.journal[0]
        self.check(self.out.get("arm_mode") == "cold" and self.out.get("x86_mode") == "new_process"
                   and self.out["boot"] == self.arm_root.name, "both_guests_must_be_new")
        self.check(not any(r["event"] in ("reuse", "release") for r in self.journal), "external_process")
        phases = {r["phase"]: r for r in self.journal if r["event"] == "phase"}
        spawn = self.event("spawn", "arm")
        publication = phases["publication"]["monotonic_us"]
        attachment = load(self.root / "arm.json")
        state = attachment["status"]
        birth = state["started_us"]
        attached = attachment["attached_us"]
        checks = attachment["confirmations"]
        history = list(lines(self.arm_root / "services.jsonl"))
        paired = next(b["host_us"] for a, b in pairwise(history) if a["ready"] and b["ready"])
        useful = next(r["host_us"] for r in history if r["ready"] and services_ready(r))
        self.out["warmup"] = dict(arm_spawn_us=spawn["monotonic_us"] - start["monotonic_us"],
                                  arm_start_us=birth - start["monotonic_us"],
                                  kombisync_us=paired - birth, populated_us=useful - birth,
                                  wait_us=publication - spawn["monotonic_us"], radio=phases["publication"]["radio"],
                                  attach_us=attached - publication, launch_after_attach_us=self.t0 - attached,
                                  total_us=self.out["exit_us"] - start["monotonic_us"])
        self.check(start["monotonic_us"] < spawn["monotonic_us"] <= birth <= useful <= publication
                   and 0 <= start["min_warmup_s"] * SECOND <= publication - birth
                   and publication - spawn["monotonic_us"] <= 600 * SECOND
                   and publication <= self.event("spawn", "runner")["monotonic_us"]
                   <= checks[0]["start_us"] <= attached <= self.t0
                   and attached - checks[0]["start_us"] <= 120 * SECOND
                   and self.t0 <= phases["observation"]["monotonic_us"] <= publication + 240 * SECOND,
                   "cold_launch_bounds")
        # No attaching to a different ARM image or aliasing a new process by PID.
        boot = load(self.arm_root / "boot.json")
        epoch_arg, = re.findall(r"\bmmi_epoch=(\d+)\b", boot["command"][boot["command"].index("-append")+1])
        self.check(int(utc(spawn["utc"]).timestamp()) <= int(epoch_arg) <= int(utc(boot["utc"]).timestamp()),
                   "arm_epoch")
        overlay = self.arm_root / "overlay.json"
        config = registration.configuration(boot, load(overlay) if overlay.exists() else {}, [])
        # P3853 assets from A081 and A087. The USB image is also fixed by the campaign build.
        self.check((config["kernel_sha256"], config["base_sha256"]) == (
            "75b6003ed539bc2cd916f2a4a16585e40017c36ac47902bc8cc7e2b1a35f6dea",
            "b73253e2ae054a04cfda8c927f17d082524d73564e4c1d1ed0279fd0b9c18370"), "p3853_identity")
        # Linux /proc exports start times in 100 Hz user ticks on the bench host.
        # Check overlap with the actual spawn bracket including tick quantization.
        arm_data = load(self.arm_root / "resources.json")
        epoch = round(state["birth"] * 100) - self.identity["arm_guest"][1]
        self.out["host_boot_epoch_s"] = epoch // 100
        self.check(epoch % 100 == 0 and abs(utc(arm_data["start_utc"]).timestamp()
                   - arm_data["start_us"] / SECOND - epoch / 100) < 1, "host_clock_identity")
        for role, lower, upper in (("arm_guest", arm_data["start_us"], birth),
                                   ("x86", self.t0, self.x86["host_us"]),
                                   ("sam", self.marks["qmp.nochain"], self.marks["sam.launch"])):
            tick = self.identity[role][1]
            self.check(tick * 10000 <= upper and lower < (tick + 1) * 10000, f"birth.{role}")
        children = {role: self.event("spawn", role)["pid"] for role in ("arm", "browser", "runner")}
        children["viewer"] = next(r["pid"] for r in self.journal if r["role"] == "viewer")
        pids = [*children.values(), start["pid"], *(self.identity[k][0] for k in ("arm_guest", "x86", "sam"))]
        self.check(len(set(pids)) == len(pids), "duplicate_process")
        self.identity.update({f"{key}_pid": pid for key, pid in children.items()})
        self.identity["launcher_pid"] = start["pid"]
        self.check(paired == state["first_ready_us"] and paired <= publication, "arm_ready_history")
        index = max(i for i, row in enumerate(history) if row["host_us"] <= publication)
        used = history[index]
        self.check(arm_probe_pair(history, index), "publication_kombisync_pair")
        checkpoint, = [r for r in history if r["host_us"] == state["checked_us"]]
        self.check(checkpoint["checks"] == state["checks"] and len(checkpoint["registry"]) == state["services"]
                   and publication - used["host_us"] <= 60 * SECOND, "arm_checkpoint")
        active = [r for r in history if used["host_us"] <= r["host_us"] <= self.end]
        span = range(index, index + len(active))
        self.check(all(arm_probe_pair(history, i) and arm_probe_spacing(history, i) for i in span)
                   and arm_probe_tail(history, active[-1]["host_us"], self.end), "arm_probe_coverage")
        samples = active + checks
        self.out["service_samples"] = dict(observed=len(active), attach=len(checks), minimum_items={
            name: min(registration.response(r["checks"][name])["items"] for r in samples)
            for name in (registration.DISPLAY, registration.PLAYERS, registration.SOURCES)})
        self.check(all(r["port"] == 31853 and services_ready(r)
                       and {"/entertainmentcontrol", "/media"} <= registration.paths(r) for r in samples)
                   and all(self.out["service_samples"]["minimum_items"].values())
                   and all(b["host_us"] - a["host_us"] <= 60 * SECOND for a, b in pairwise(active))
                   and self.end - active[-1]["host_us"] <= 60 * SECOND, "arm_services")

    def instrument_profile(self):
        fixed, opts, _, _, _ = self.profile_data
        return (self.journal[0].get("objective") == "instruments" and fixed["csi"] == "bands"
                and opts["require_capture"] == "True" and opts["csi_video"] == opts["require_composite"] == "False"
                and not (self.root / "media-commands.log").exists())

    def idle_profile(self):
        start = self.journal[0]
        fixed = self.profile_data[0]
        recording = load(self.root / "recording.json")
        self.out["options"] = fixed_options(self.profile_data, recording)
        level, interval = recording["a1_compression"], recording["interval_ms"]
        self.check(type(level) is type(start["a1_compression"]) is int and level in (1, 6)
                   and level == start["a1_compression"] and str(level) == fixed["a1_compression"]
                   and type(interval) is int and interval == 100 and str(interval) == fixed["capture_ms"]
                   and type(recording.get("confirm_plane", False)) is bool
                   and str(recording.get("confirm_plane", False)) == fixed.get("confirm_plane", "False"),
                   "recording_settings")
        if fixed.get("scan_store") == "tmpfs":
            staging = load(self.root / "staging.json")
            self.check(staging["store"] == "tmpfs" and positive(staging["allocated"]), "unconfirmed_tmpfs")
        self.check(self.instrument_profile() and self.out["workload"] == digest([[], []])
                   and not load(self.root / "vehicle.json"), "idle_instruments_profile")
        self.check(self.event("measurement", "runner").get("k28") == dict(
            objective="instruments", csi="bands", rendering="PASS", capture="PASS", composite="NOT TESTED"),
            "launcher_capture_verdict")
        import analyze
        events, totals = self.raw_observation
        if fixed.get("trace_alive") == "True":
            slots = analyze.alive_slots(self.root, events, reproduced=True)
            self.out["alive_slots"] = slots["status"]
            self.check(slots["status"] == "PASS", "alive_slot_trace")
        capture = analyze.k28.capture_report(self.root, self.origin, events, totals, RENDER_S)
        self.check(capture == load(self.root / "capture.json") and capture["passed"] and capture["complete"]
                   and capture["annotations_passed"] and not capture["video_requested"], "csi_reproduction")

    def responses(self):
        browser = load(self.root / "browser.json")
        offers = load(self.root / "cluster-source.json")
        self.check(offers and all(s["instance"] == browser["instance"] and s["source"] == "P3853"
                   and s["hmi"] == "BrowserFpk" and s["dm"] == "mcp_displaymanager"
                   and browser["started_us"] <= s["host_us"] <= s["sent_us"] for s in offers), "csi_browser_identity")
        self.out["rudi"] = kombisync_startup(list(lines(self.root / "rudi-browser.jsonl")),
                                             browser, self.t0, self.end)

    def uart(self):
        streams, acks, timeline, observations = self.link_data
        first = next(t for t, eligible, *_ in observations if eligible)
        paired = sync.heartbeat_pairs(streams, acks)
        self.out["heartbeat_pairs"] = paired
        self.check(paired and paired["mmi_first_on_both_logs"] >= 3, "no_three_acked_heartbeat_pairs")
        home = self.t0 + self.out["main_show_us"]
        self.check(any(t >= home and context == 176 for t, _, context, *_ in observations),
                   "no_acknowledged_home_after_main")
        # A forwarded state does not imply a receipt. Keep both series. Require
        # exact opposite ACKs at both ends and continuous fresh forwarded states.
        stats = self.out["displays"] = {}
        for side, stream in streams.items():
            spans = []
            for msg in stream.displays:
                if msg.generation == stream.generation and msg.admitted and msg.sync:
                    start, stop, _ = sync.message_span(stream, msg, timeline)
                    if stop <= self.end:
                        spans.append((start, stop, msg.covered(acks[side])))
            for confirmed in (False, True):
                selected = [s for s in spans if not confirmed or s[2]]
                before = sum(stop <= first for _, stop, _ in selected)
                window = selected[before-1:] if before else []
                key = "explicit_ack" if confirmed else "forwarded"
                self.check(len(window) >= 2, f"missing_{key}.{side}")
                if len(window) < 2:
                    continue
                gap = max(b[1] - a[0] for a, b in pairwise(window))
                head, tail = first - window[0][0], self.end - window[-1][0]
                stats.setdefault(side, {})[key] = dict(count=len(window), start_age_us=head,
                                                        tail_age_us=tail, max_gap_us=gap)
                self.check(max(head, tail) < sync.STATUS_US and (confirmed or gap < sync.STATUS_US),
                           f"stale_{key}.{side}")

    def instruments(self):
        block, frame = self.dial_evidence
        gauges = self.out["gauges"] = {}
        for key in ("rpm", "kmh"):
            gauge, scale = frame["observed"][key], frame["scales"][key]
            gauges[key] = dict(reading=gauge["reading"], graduated=scale["verified"])
        self.out["quadrants_verified"] = bool(
            self.out["dials"]["after_main"] and frame["classic_rims"] and frame["graduated"]
            and all(v["reading"] is not None and v["graduated"] for v in gauges.values()))
        self.out["quadrants_us"] = self.origin + block[-1]["us"] - self.t0
        self.check(self.out["quadrants_verified"], "both_quadrants")


def ledger_ids(path):
    names = []
    for row in lines(path):
        if not isinstance(row, dict) or set(row) != {"run"} or not RUN.fullmatch(row["run"]):
            raise ValueError("Invalid attempt reservation")
        names.append(row["run"])
    return names


def ordering(names):
    if not names or not all(RUN.fullmatch(name) for name in names):
        return "invalid_run_id"
    ids = [int(name[1:]) for name in names]
    if len(set(ids)) != len(ids):
        return "reused_run_id"
    if any(b <= a for a, b in pairwise(ids)):
        return "out_of_order"
    if any(b != a + 1 for a, b in pairwise(ids)):
        return "skipped_run_id"
    return None


def ledger_span(rows):
    times, dates = [], []
    for row in rows:
        times.extend(row[k] for k in ("start_us", "launch_us", "end_us", "exit_us") if positive(row.get(k)))
        dates.extend(utc(row[k]) for k in ("utc", "exit_utc") if row.get(k))
    return (min(times), max(times), min(dates), max(dates)) if times and dates else None


def intervening(linux, rows, *, arm=False):
    """Test the entire observed interval, including starts preceding the campaign."""
    bounds = ledger_span(rows)
    if not bounds:
        return []
    lower, upper, first, last = bounds
    names = {("A" + r["run"][1:]) if arm else r["run"] for r in rows}
    times, dates = defaultdict(list), defaultdict(list)

    def include(name, row):
        times[name].extend(row[k] for k in ("monotonic_us", "started_us", "start_us", "host_us", "end_us")
                           if positive(row.get(k)))
        dates[name].extend(utc(row[k]) for k in ("utc", "start_utc", "end_utc") if row.get(k))

    if not arm:
        for path in linux.glob("L*.start.jsonl"):
            run = path.name.split(".")[0]
            if run not in names and RUN.fullmatch(run):
                for event in lines(path):
                    include(run, event)
    parent, prefix, pattern = ("p", "A*", BOOT) if arm else ("runs", "L*", RUN)
    for root in (linux / parent).glob(prefix):
        run = root.name
        if run in names or not pattern.fullmatch(run):
            continue
        if not arm and (root / "host.json").is_file():
            times[run].extend(t for t, _ in load(root / "host.json") if positive(t))
        evidence = ("boot.json", "status.json") if arm else ("experiment.json",)
        for filename in (*evidence, "resources.json"):
            path = root / filename
            if path.is_file():
                include(run, load(path))
    omitted = {name for name, stamps in times.items() if stamps and min(stamps) <= upper and max(stamps) >= lower}
    omitted.update(name for name, stamps in dates.items() if stamps and min(stamps) <= last and max(stamps) >= first)
    return sorted(omitted)


def ledger_errors(rows):
    """Check reservations in order, even across a failed or incomplete attempt."""
    errors = set()
    prior_time, prior_date, pending = 0, None, False
    for row in rows:
        start = row.get("start_us", row.get("launch_us"))
        if not positive(start):
            if row["status"] == "PASS" or row.get("exit_us") is not None:
                errors.add("unproven_attempt_clock")
            continue  # A reservation may have failed before launching anything.
        if pending:
            errors.add("unclosed_previous_attempt")
        end = row.get("exit_us")
        pending = not positive(end)
        if pending and row["status"] == "PASS":
            errors.add("unproven_attempt_clock")
        try:
            begin = utc(row["utc"])
            finish = begin if pending else utc(row["exit_utc"])
        except ERRORS:
            errors.add("unproven_attempt_clock")
            continue
        if (start <= prior_time or (prior_date is not None and begin <= prior_date)
                or not pending and (end <= start or finish < begin)):
            errors.add("overlap_or_clock_reversal")
        prior_time = max(prior_time, start, end if not pending else start)
        prior_date = max(begin, finish, prior_date or begin)
    return sorted(errors)


def evaluate(rows, *, ledger):
    """Count runs in reservation order. Never sort, deduplicate or discard a failure."""
    seen = {}
    previous = None
    best = streak = 0
    errors = ledger_errors(rows) if ledger else []
    for row in rows:
        reused = {}
        for key, value in (row["identity"] | {"boot": row.get("boot")}).items():
            if value is None:
                continue
            owner = seen.setdefault((key, digest(value)), row["run"])
            if owner != row["run"]:
                role = "arm" if key in ("arm_guest", "boot", "provenance") else key
                reused[role] = owner
        if reused:
            row["reused_from"] = reused
            row["reasons"].extend(f"reused_{role}" for role in reused)
            if "x86" in reused:
                row["x86_mode"] = "reused"
            row["status"] = "FAIL"
        if previous:
            changed = [key for key in ("build", "options", "workload") if previous.get(key) != row.get(key)]
            if changed:
                row["changed"] = changed
                streak = 0
        streak = streak + 1 if row["status"] == "PASS" else 0
        best = max(best, streak)
        previous = row
    result = dict(mode="ledger" if ledger else "preflight", m10="NOT TESTED", attempts=len(rows),
                  passed=sum(r["status"] == "PASS" for r in rows), results=rows)
    if ledger:
        if errors:
            best = streak = 0  # No contiguous sequence can be attested on a disputed timeline.
        result.update(required=REQUIRED, longest=best, current=streak, reasons=errors.copy())
        if best < REQUIRED:
            result["reasons"].append("insufficient_consecutive_boots")
        if errors or len(rows) >= REQUIRED:
            result["m10"] = "FAIL" if result["reasons"] else "PASS"
    return result


def cold_campaign(rows, *, ledger, omitted=(), p57=False):
    """Apply the same chronological and ownership checks to each independent profile."""
    result = evaluate(rows, ledger=ledger)
    result["profile"] = "cold-p57-instruments" if p57 else "cold-idle-instruments"
    if ledger:
        epochs = {r["host_boot_epoch_s"] for r in rows if r["status"] == "PASS"}
        if len(epochs) > 1:
            result.update(m10="FAIL", longest=0, current=0)
            result["reasons"].append("host_boot_changed")
        if omitted:
            result.update(m10="FAIL", current=0, longest=0, omitted=sorted(omitted))
            result["reasons"].append("unlisted_attempts")
    elif len(rows) == 1:
        result["candidate"] = rows[0]["status"] == "PASS"
    if p57:
        result["series_10"] = result.pop("m10")
    return result


def verify(linux, names, *, ledger, functional=False, cold_p57=False):
    problem = ordering(names)
    if problem and (ledger or problem in ("invalid_run_id", "reused_run_id")):
        return dict(mode="ledger" if ledger else "preflight", m10="NOT TESTED", attempts=len(names),
                    reasons=[problem], invalid=True)
    if cold_p57:
        attempts = [CommandTrial(linux, name).combined() for name in names]
        rows = [strict for strict, _, _ in attempts]
        candidates = [candidate for _, candidate, _ in attempts]
        reports = [report for _, _, report in attempts]
    elif functional:
        pairs = [FunctionalTrial(linux, name).both() for name in names]
        rows = [strict for strict, _ in pairs]
        candidates = [candidate for _, candidate in pairs]
    else:
        rows = [Trial(linux, name).assess() for name in names]
    result = evaluate(rows, ledger=ledger)
    others = set()
    if ledger:
        omitted = intervening(linux, rows)
        if omitted:
            result.update(m10="FAIL", longest=0, current=0, omitted=omitted)
            result["reasons"].append("unlisted_attempts")
        if functional or cold_p57:
            # Also catch an ARM-only cold start without a launcher or x86 archive.
            others = set(omitted) | set(intervening(linux, rows, arm=True))
    if functional or cold_p57:
        result["functional"] = cold_campaign(candidates, ledger=ledger, omitted=others)
    if cold_p57:
        result["cold_p57"] = cold_campaign(reports, ledger=ledger, omitted=others, p57=True)
    return result


def launcher_issue(rows, *, guest_pids=()):
    """Replay the phase and child lifecycle written by Session, without trusting phase labels."""
    first, last = rows[0], rows[-1]
    elapsed = last.get("elapsed_us")
    # Session starts just before launcher_start and samples elapsed just before
    # launcher_exit. The inner span is exact. The archive has no earlier origin.
    if not (positive(elapsed) and rows[-2]["monotonic_us"] - first["monotonic_us"] <= elapsed
            <= last["monotonic_us"] and abs(last["monotonic_us"] - first["monotonic_us"] - elapsed) < SECOND):
        return "launcher_duration"
    if first["event"] != "launcher_start" or last["event"] != "launcher_exit":
        return "launcher_boundary"
    groups = defaultdict(list)
    phase = "preflight"
    for r in rows:
        role, kind = r["role"], r["event"]
        if kind == "phase":
            if role != "launcher" or (r["phase"] == "teardown" and r["previous_phase"] != phase):
                return "launcher_phase_owner"
            phase = r["phase"]
        if r["phase"] != phase:
            return "launcher_event_phase"
        if role == "launcher":
            if (r["pid"], r["pgid"]) != (first["pid"], first["pgid"]) or (
                    kind not in ("launcher_start", "launcher_exit", "phase", "radio_result")):
                return "launcher_event_owner"
        else:
            groups[role].append(r)
    if groups.keys() != {"viewer", "arm", "runner", "browser"}:
        return "launcher_children"
    pids = [first["pid"], *(items[0]["pid"] for items in groups.values()), *guest_pids]
    if len(set(pids)) != len(pids) or not all(positive(pid) for pid in pids):
        return "duplicate_process"
    expected = {"viewer": ("viewer", ["spawn", "signal_request", "child_exit"]),
                "arm": ("warmup", ["spawn", "signal_request", "child_exit"]),
                "runner": ("publication", ["spawn", "child_exit", "measurement"]),
                "browser": ("observation", ["spawn", "child_exit"])}
    for role, (initial, kinds) in expected.items():
        events = groups[role]
        child = events[0]
        reused = role == "viewer" and child["event"] == "reuse"
        if reused:
            kinds = ["reuse", "release"]
        if [r["event"] for r in events] != kinds or child["phase"] != initial:
            return f"{role}_lifecycle"
        stop = events[1] if role == "runner" else events[-1]
        if (child["monotonic_us"] >= stop["monotonic_us"]
                or not all((r["pid"], r["pgid"]) == (child["pid"], child["pgid"])
                           and r["owned"] is (not reused) for r in events)):
            return f"{role}_lifecycle"
        if reused:
            if (stop["phase"] != "teardown" or stop["running"] is not True or stop["returncode"] is not None
                    or stop.get("exit_code") is not None or stop.get("signal") is not None):
                return "viewer_release"
            continue
        if child["pgid"] != child["pid"]:
            return f"{role}_group"
        if role in ("arm", "viewer"):
            request = events[1]
            if not (request["phase"] == stop["phase"] == "teardown" and request["target"] == "pid"
                    and request["reason"] == "teardown" and type(request["signal"]) is int and request["signal"] == 15):
                return f"{role}_shutdown"
        clean = (type(stop["exit_code"]) is int and stop["exit_code"] == 0 == stop["returncode"]
                 and stop["signal"] is None)
        terminated = (role == "viewer" and stop["returncode"] == -15 and type(stop["signal"]) is int
                      and stop["signal"] == 15 and stop["exit_code"] is None)
        if type(stop["returncode"]) is not int or not (clean or terminated):
            return f"{role}_exit"
    runner, browser = groups["runner"], groups["browser"]
    measure = runner[-1]
    end = measure["observation_end_us"]
    last_phase = "offline" if any(r["phase"] == "offline" for r in rows) else "observation"
    if not (positive(end) and runner[1]["phase"] == measure["phase"] == last_phase
            and browser[-1]["phase"] in ("offline", "browser_shutdown")
            and browser[0]["monotonic_us"] < end <= min(runner[1]["monotonic_us"], browser[-1]["monotonic_us"])
            and all(end <= r["monotonic_us"] for r in rows if r["phase"] == "offline")
            and rows.index(groups["arm"][-1]) < rows.index(groups["viewer"][1])):
        return "launcher_child_order"
    return None


def arm_probe_pair(history, i):
    """Check readiness from the display reply, including the row before publication."""
    if i < 1:
        return False
    a, b = history[i - 1:i + 1]
    return all(r["ready"] is True and r["port"] == 31853 and kombisync_confirmed(r) for r in (a, b))


def arm_probe_spacing(history, i):
    # arm.py schedules the next start 6 s after a first success, 15 s after a pair.
    # A second period could hide a missing probe even when the 60 s limit holds.
    if i < 1:
        return False
    a, b = history[i - 1:i + 1]
    period = (15 if arm_probe_pair(history, i - 1) else 6) * SECOND
    return (period <= b["start_us"] - a["host_us"] < 2 * period
            and 0 < b["host_us"] - a["host_us"] <= 60 * SECOND)


def arm_probe_tail(history, last, deadline):
    following = next((r["start_us"] for r in history if r["host_us"] > deadline), deadline)
    return 0 <= deadline - last <= 60 * SECOND and min(following, deadline) - last < 30 * SECOND


def radio_require(condition, message):
    if not condition:
        raise ValueError(message)


def kombisync_confirmed(row):
    display = row.get("checks", {}).get(registration.DISPLAY, {})
    return ("/kombisync" in (registration.paths(row) or ())
            and registration.response(display)["items"] is not None)


def radio_timeline(linux, run, rows, out):
    """Bind the launcher to a single cold ARM process and its attached J285 host clock."""
    def event(kind, role):
        found = [r for r in rows if r["event"] == kind and r["role"] == role]
        radio_require(len(found) == 1, f"Expected one {role} {kind}, found {len(found)}")
        return found[0]

    digest(rows)  # Reject NaN and infinity before reporting any untrusted field.
    name = "A" + run[1:]
    arm, root = linux / "p" / name, linux / "runs" / run
    start, exit_row = event("launcher_start", "launcher"), event("launcher_exit", "launcher")
    decision = event("radio_result", "launcher")
    out.update(boot=name, launcher_exit=exit_row["exit_code"], reported_radio=decision["radio"])
    radio_require(rows[0] is start and rows[-1] is exit_row and start.get("overlap_radio") is True
                  and start["objective"] == "instruments" and start["attach"] is False
                  and start["boot"] == name, "Expected cold instruments launch with overlap_radio=true")
    radio_require(all(r["run"] == run and positive(r["monotonic_us"]) and positive(r["pid"])
                      and (r["role"] != "launcher" or r["pid"] == start["pid"]) for r in rows)
                  and all(a["monotonic_us"] <= b["monotonic_us"] and utc(a["utc"]) <= utc(b["utc"])
                          for a, b in pairwise(rows)), "Launcher identity or timestamp order changed")
    radio_require(decision["radio"] != "INCOMPLETE", "Incomplete radio observation: " + str(decision["reason"]))
    radio_require(exit_row.get("radio_result") == decision["radio"] and exit_row["phase"] == "teardown",
                  "Missing or inconsistent final radio_result")
    sidecar = linux / f"{run}.exit"
    radio_require(type(exit_row["exit_code"]) is int and exit_row["exit_code"] == 0
                  and exit_row["reason"] == "completed" and exit_row["received_signal"] is None
                  and (not sidecar.exists() or int(read(sidecar)) == 0), "Launcher did not finish cleanly")
    phases = [r for r in rows if r["event"] == "phase"]
    expected = ["viewer", "warmup", "radio_overlap", "publication", "observation", "browser_shutdown", "teardown"]
    radio_require([r["phase"] for r in phases] in (expected, expected[:5] + ["offline"] + expected[5:])
                  and all(r["role"] == "launcher" for r in phases), "Missing, duplicate or unordered launcher phase")
    gate, publication = phases[2:4]
    phase = "preflight"
    for r in rows:
        if r["event"] == "phase":
            phase = r["phase"]
        radio_require(r["phase"] == phase and r["event"] != "signal_received"
                      and (r["event"] != "radio_result" or r is decision)
                      and (r["event"] != "reuse" or r["role"] == "viewer"), "Inconsistent launcher sequence")
    spawn = event("spawn", "arm")
    runner, measurement = event("spawn", "runner"), event("measurement", "runner")
    for child in (spawn, runner):
        stop = event("child_exit", child["role"])
        radio_require(child["owned"] is stop["owned"] is True and stop["pid"] == child["pid"]
                      and child["monotonic_us"] < stop["monotonic_us"] and stop["signal"] is None
                      and type(stop["exit_code"]) is type(stop["returncode"]) is int
                      and stop["exit_code"] == stop["returncode"] == 0, "Missing ownership or unclean ARM/runner exit")
    raw = read(arm / "boot.json")
    boot = json.loads(raw, object_pairs_hook=unique)
    attachment, final = load(root / "arm.json"), load(arm / "status.json")
    state, attached = attachment["status"], attachment["attached_us"]
    args = load(root / "experiment.json")["args"]
    duration, warmup = start["requested_s"], start["min_warmup_s"]
    radio_require(args["variable"].startswith(f"M23 instruments with {name}, radio {publication['radio']}, "),
                  "Runner radio state differs from publication")
    radio_require(positive(duration) and 5 <= duration <= 13560 and type(warmup) is int and 0 <= warmup <= 570
                  and args["duration"] == str(duration) and args["name"] == run and args["attach"] == name
                  and measurement["pid"] == runner["pid"] and measurement["requested_s"] == duration
                  and measurement["k28"]["objective"] == "instruments", "Run, duration or objective mismatch")
    stable = ("boot", "runtime", "pid", "supervisor", "birth", "started_us", "qmp_ready_us",
              "first_ready_us", "expires_us")
    radio_require(name == gate["boot"] == attachment["boot"] == boot["boot"] == state["boot"]
                  and boot["runtime"] == state["runtime"] and sha256(raw).hexdigest() == attachment["provenance"]
                  and positive(state["pid"]) and state["pid"] == gate["arm_pid"]
                  and boot["supervisor"] == state["supervisor"] == spawn["pid"]
                  and len({start["pid"], spawn["pid"], runner["pid"], state["pid"]}) == 4
                  and all(state[k] == final[k] for k in stable), "ARM identity, ownership or boot digest mismatch")
    host = load(root / "host.json")
    marks = {key: t for t, key in host if " UART sampled " not in key}
    launch, end = marks["qemu.launch"], marks["observation.end"]
    radio_require(all(positive(t) for t, _ in host) and all(a[0] <= b[0] for a, b in pairwise(host))
                  and len(marks) == sum(" UART sampled " not in key for _, key in host)
                  and host[0][1] == "qemu.launch" and host[-1][1] == "observation.end"
                  and measurement["status"] == "complete" and measurement["observation_end_us"] == end
                  and measurement["qmp_none_us"] == marks["qmp.none"]
                  and measurement["qmp_to_end_us"] == end - marks["qmp.none"] >= duration * SECOND,
                  "Incomplete or inconsistent J285 host observation")
    birth, begin, deadline = state["started_us"], gate["gate_us"], gate["deadline_us"]
    radio_require(all(positive(t) for t in (birth, begin, deadline, gate["checked_us"], attached,
                                            decision["deadline_us"], state["host_us"], final["host_us"]))
                  and spawn["phase"] == "warmup" and runner["phase"] == "publication"
                  and spawn["monotonic_us"] <= boot["started_us"] <= birth <= state["qmp_ready_us"]
                  <= state["first_ready_us"] <= gate["checked_us"] <= begin <= gate["monotonic_us"] < deadline
                  and begin >= birth + warmup * SECOND and state["expires_us"] == birth + (duration + 840) * SECOND
                  and state["phase"] == "available" and state["ready"] is True
                  and gate["checked_us"] <= state["checked_us"] <= state["host_us"] <= attached <= launch
                  <= phases[4]["monotonic_us"] <= end <= measurement["monotonic_us"] <= phases[-1]["monotonic_us"]
                  <= final["host_us"] <= event("child_exit", "arm")["monotonic_us"]
                  and final["phase"] == "closed" and final["ready"] is False, "Unproven ARM or J285 lifetime")
    checks = attachment["confirmations"]
    radio_require(len(checks) == 3 and checks[-1] == attachment["check"] and all(
        runner["monotonic_us"] <= r["start_us"] <= r["host_us"] <= attached and r["ready"] is True
        and r["port"] == 31853 and kombisync_confirmed(r) for r in checks)
        and all(a["host_us"] < b["start_us"] for a, b in pairwise(checks)),
        "Missing or unordered independent attachment confirmations")
    data, guests = processes(arm, {"qemu-system-aarch64"}, begin, end)
    guest = guests["qemu-system-aarch64"]
    runtime, paired = processes(root, {"qemu-system-x86_64", "qemu-system-arm"}, marks["qmp.none"], end)
    problem = launcher_issue(rows, guest_pids=[guest["pid"], *(p["pid"] for p in paired.values())])
    if problem:
        raise ValueError(f"Launcher lifecycle: {problem}")
    radio_require(runner["monotonic_us"] <= runtime["start_us"] <= attached <= launch
                  and end <= runtime["end_us"] <= event("child_exit", "runner")["monotonic_us"]
                  and end < final["host_us"] <= data["end_us"] <= event("child_exit", "arm")["monotonic_us"]
                  and runtime["result"] == "closed", "Launcher and guest resource intervals disagree")
    ticks = guest["start_ticks"]
    epoch = round(state["birth"] * 100) - ticks
    radio_require(guest["pid"] == state["pid"] and guest["first_us"] <= begin < end <= guest["last_us"]
                  and ticks * 10000 <= birth and data["start_us"] < (ticks + 1) * 10000
                  and epoch % 100 == 0 and abs(utc(data["start_utc"]).timestamp()
                  - data["start_us"] / SECOND - epoch / 100) < 1, "ARM process or host clock identity mismatch")
    offset = utc(data["start_utc"]).timestamp() - data["start_us"] / SECOND
    radio_require(all(abs(utc(r["utc"]).timestamp() - r["monotonic_us"] / SECOND - offset) < 1 for r in rows)
                  and abs(utc(boot["utc"]).timestamp() - boot["started_us"] / SECOND - offset) < 1
                  and all(abs(utc(r["utc"]).timestamp() - r["start_us"] / SECOND - offset) < 1 for r in checks),
                  "Launcher and ARM have incompatible host clock origins")
    # C50 does not journal the exact entry to wait_arm(). Its deadline can never
    # precede spawn + 600 s. The guest cap holds even if wait_arm() starts late.
    low = min(begin + 150 * SECOND, spawn["monotonic_us"] + 600 * SECOND)
    high = min(begin + 150 * SECOND, birth + 600 * SECOND)
    # C52 journals the warmup origin, making a truncated window verifiable.
    if "cutoff_us" in decision or any(k in gate for k in RADIO_TIMING):
        radio_require(all(positive(gate.get(k)) for k in RADIO_TIMING), "Incomplete radio_overlap clock record")
        wait, wait_cap, arm_cap, radio_cap = (gate[k] for k in RADIO_TIMING)
        radio_require(spawn["monotonic_us"] <= wait <= begin and wait_cap == wait + 600 * SECOND
                      and arm_cap == birth + 600 * SECOND and radio_cap == begin + 150 * SECOND,
                      "Invalid wait_arm origin or inconsistent component deadline")
        low = high = min(wait_cap, arm_cap, radio_cap)
        cutoff = decision.get("cutoff_us")
        radio_require(positive(cutoff) and begin <= cutoff <= min(deadline, decision["monotonic_us"]),
                      "Missing or out-of-range radio cutoff_us")
        out.update({k: gate[k] for k in RADIO_TIMING}, cutoff_us=cutoff)
    out.update(gate_us=begin, deadline_us=deadline, deadline_bounds_us=[low, high], arm_to_gate_us=begin - birth,
               grace_us=deadline - begin, launch_us=launch, observation_end_us=end,
               result_us=decision["monotonic_us"], publication_us=publication["monotonic_us"],
               publication_radio=publication["radio"])
    radio_require(low <= deadline <= high and deadline == decision["deadline_us"],
                  "Deadline outside the 150 s grace or 600 s ARM budget")
    radio_require(gate["monotonic_us"] <= decision["monotonic_us"] <= phases[-1]["monotonic_us"]
                  and decision["phase"] != "teardown", "Radio result outside supervised interval")
    return gate, decision, state, final, offset


def radio_samples(history, gate, decision, state, final, offset, out):
    """Use only the supervisor history, never the independent attachment requests."""
    begin, deadline = gate["gate_us"], gate["deadline_us"]
    result, sample = decision["monotonic_us"], decision["sample"]
    checked = sample["checked_us"]
    cutoff = out.get("cutoff_us", min(result, deadline))
    radio_require(positive(checked) and gate["checked_us"] <= checked <= cutoff,
                  "Radio reading before the gate sample, after the decision or after the deadline/cutoff")
    radio_require(history and all(positive(r["start_us"]) and positive(r["host_us"])
                  and state["qmp_ready_us"] <= r["start_us"] <= r["host_us"] <= final["host_us"] for r in history)
                  and all(a["host_us"] < b["start_us"] for a, b in pairwise(history)),
                  "Missing, duplicate or unordered ARM supervisor probes")
    probes = {r["host_us"]: r for r in history}
    for ref in (state, final):
        row = probes.get(ref["checked_us"])
        radio_require(row and digest(row.get("checks", {})) == digest(ref["checks"])
                      and len(row.get("registry", [])) == ref["services"]
                      and row["host_us"] == max(t for t in probes if t <= ref["host_us"]),
                      "ARM checkpoint does not match services.jsonl")
    coverage_end = max(out["publication_us"], cutoff)
    for row in history:
        if row["host_us"] <= coverage_end:
            radio_require(row["ready"] is kombisync_confirmed(row), "ARM readiness contradicts the KombiSync probe")
    first = next((b["host_us"] for a, b in pairwise(history) if a["ready"] and b["ready"]), None)
    radio_require(first == state["first_ready_us"], "First pair of ARM confirmations is inconsistent")

    def check_pair(i):
        row = history[i]
        when = row["host_us"]
        radio_require(abs(utc(row["utc"]).timestamp() - row["start_us"] / SECOND - offset) < 1,
                      f"ARM probe has a different host clock origin at {when}")
        radio_require(arm_probe_pair(history, i) and services_ready(row),
                      f"Missing ARM readiness, media or sources at {when}")
        radio_require(arm_probe_spacing(history, i), f"Unverifiable ARM probe coverage at {when}")

    for field in ("gate_us", "publication_us"):
        moment = out[field]
        through = [r for r in history if r["host_us"] <= moment]
        pair = through[-2:]
        radio_require(len(pair) == 2 and all(r["ready"] and r["port"] == 31853 for r in pair)
                      and abs(utc(pair[0]["utc"]).timestamp() - pair[0]["start_us"] / SECOND - offset) < 1
                      and services_ready(pair[-1]) and moment - pair[-1]["host_us"] <= 60 * SECOND,
                      f"Missing consecutive KombiSync confirmations or media at {field}")
        check_pair(len(through) - 1)
        out[field.removesuffix("_us") + "_pair_us"] = [r["host_us"] for r in pair]
    radio_require(out["gate_pair_us"][-1] == gate["checked_us"], "Not the latest gate probe")
    radio_require(checked in probes, "Reported reading absent from ARM supervisor history")
    ready = False
    active = []
    prerequisites = []
    for i, row in enumerate(history):
        when = row["host_us"]
        if when < gate["checked_us"] or when > coverage_end:
            continue
        check_pair(i)
        prerequisites.append(when)
        # Later radio lists cannot overwrite the first populated pair. C52
        # still needs uninterrupted media and KombiSync up to its cutoff.
        if ready or when > cutoff:
            continue
        active.append(when)
        observed = dict(checked_us=when)
        for key in ("stations", "tuners"):
            entry = row["checks"].get("/radio/" + key, {})
            code, items = entry.get("status"), entry.get("items")
            radio_require(type(code) is int and 100 <= code <= 599 and
                          ((items is None and code != 200) or registration.count(items) is not None),
                          f"Missing or invalid radio {key} reading at {when}")
            observed[key] = dict(status=code, items=items)
        ready = all(observed[k]["status"] == 200 and positive(observed[k]["items"]) for k in ("stations", "tuners"))
    radio_require(active and active[0] == gate["checked_us"], "Missing ARM observation at radio gate")
    radio_require(coverage_end - prerequisites[-1] <= 60 * SECOND, "Stale ARM prerequisites at cutoff")
    stop = max(begin, active[-1]) if ready else deadline
    out.update(probes=len(active), prerequisite_probes=len(prerequisites), checked_us=checked,
               first_populated_us=active[-1] if ready else None,
               max_probe_gap_us=max((b - a for a, b in pairwise(active)), default=None),
               decision_lag_us=result - stop, waited_us=stop - begin,
               j285_overlap_us=max(0, min(stop, out["observation_end_us"]) - out["launch_us"]))
    radio_require(checked == active[-1] and digest(sample) == digest(observed),
                  "Expected first populated or last timely ARM probe, including both radio lists")
    radio_require(result >= stop and stop - checked <= 60 * SECOND, "Early decision or stale radio reading")
    if ready:
        # C52 can recover a timely positive reply even if the status file has
        # advanced. C50 had access only to the latest published state.
        radio_require(result - checked <= 60 * SECOND and (
            "wait_arm_started_us" in out or checked == max(t for t in probes if t <= result)),
            "Ready result uses a stale or superseded probe")
    else:
        radio_require(cutoff == deadline, "Degraded result before radio cutoff reached the deadline")
        radio_require(arm_probe_tail(history, checked, deadline), "Unverifiable ARM coverage at radio deadline")
    initial = ready and checked == gate["checked_us"]
    radio_require((decision["phase"] == "radio_overlap") == initial
                  and out["publication_radio"] == ("ready" if initial else "PENDING"),
                  "Publication inconsistent with radio state at the gate")
    radio_require((decision["radio"], decision["reason"]) == (
        ("ready", "populated") if ready else ("DEGRADED (radio unavailable)", "deadline")),
        "Reported radio outcome contradicts the ARM probes")


def radio_overlap(linux, run):
    """Check C50 evidence only. No path from this diagnostic to the campaign evaluator."""
    out = dict(mode="radio_overlap", run=run, status="FAIL", clock="CLOCK_MONOTONIC",
               m10="NOT TESTED", eligible=False, reasons=[])
    if not RUN.fullmatch(run):
        return dict(out, invalid=True, reasons=["invalid_run_id"])
    path = linux / f"{run}.start.jsonl"
    arm = linux / "p" / ("A" + run[1:])

    def stamps():
        files = [path, linux / f"{run}.exit"]
        files.extend(arm / name for name in ("boot.json", "status.json", "services.jsonl",
                                             "resources.json", "resources.jsonl"))
        files.extend(linux / "runs" / run / name for name in ("experiment.json", "arm.json", "host.json",
                                                               "resources.json", "resources.jsonl"))
        return [retention.stamp(f.lstat()) if f.exists() else None for f in files]

    try:
        before = stamps()
        rows = list(lines(path))
        radio_require(rows and all(isinstance(row, dict) for row in rows), "Empty or invalid launcher journal")
        if not has_radio_overlap(rows):
            return dict(out, status="NOT TESTED", reasons=["No radio_overlap evidence in launcher journal"])
        timing = radio_timeline(linux, run, rows, out)
        radio_samples(list(lines(arm / "services.jsonl")), *timing, out)
        radio_require(stamps() == before, "Archive changed during radio verification")
        if out["deadline_bounds_us"][0] != out["deadline_bounds_us"][1]:
            return dict(out, status="NOT TESTED", reasons=["Missing exact wait_arm start for capped grace"])
        out.update(status="PASS", radio_lists_populated=out["first_populated_us"] is not None)
    except FileNotFoundError as exc:
        out["reasons"].append("Missing evidence: " + (Path(exc.filename).name if exc.filename else "unknown"))
    except KeyError as exc:
        out["reasons"].append(f"Missing radio evidence field: {exc}")
    except ValueError as exc:
        out["reasons"].append(str(exc))
    except ERRORS as exc:
        out["reasons"].append(f"Malformed radio evidence: {type(exc).__name__}")
    return out


def p57_check(valid, reason):
    if not valid:
        raise ValueError(reason)


def p57_receipts(root, plan, origin, end):
    """Read the first KSS delivery of each command, retaining repeats as refreshes."""
    import drive

    first, neutral, previous = {}, 0, origin
    with retention.reader(root / "qemu.log") as stream:
        for line in stream:
            p57_check(not line.startswith((b"KSS wheel ", b"KSS signal ")), "mixed_inputs")
            if not line.startswith(b"KSS instruments "):
                continue
            match = drive.INSTRUMENT_ACK.fullmatch(line)
            p57_check(match, "malformed_kss")
            stamp, kmh, rpm, seq, command = map(int, match.groups())
            p57_check(previous < stamp and seq <= 255 and 0 <= command <= len(plan), "kss_order")
            previous = stamp
            expected = plan[command - 1] if command else dict(speed_kmh=0, tach_rpm=0)
            p57_check((kmh, rpm) == (expected["speed_kmh"], expected["tach_rpm"]), "kss_payload")
            if stamp <= end:
                p57_check(command in (len(first), len(first) - 1), "kss_sequence")
                first.setdefault(command, stamp)
                neutral += command == 0
            else:
                p57_check(command == len(first) - 1, "new_command_after_end")
    return first, neutral


def p57_commands(plan, scenario, vehicle, receipts, proof_data, out):
    """Compare the driver, wire and both published latches in absolute host microseconds."""
    import proof

    params, records, instance = scenario["parameters"], scenario["records"], proof_data["instance"]
    origin, end = out["lifecycle_origin_us"], out["end_us"]
    p57_check(scenario["run"] == params["run"] == out["run"]
              and scenario["scenario"] == params["scenario"] == "P57"
              and scenario["clock"] == "CLOCK_MONOTONIC" and scenario["source"] == "SIMULATED"
              and scenario["status"] == "delivered" and scenario["origin_us"] == out["x86_origin_us"]
              and re.fullmatch("[a-f0-9]{32}", instance) and digest(scenario["plan"]) == digest(plan)
              and len(records) == len(proof_data["commands"]) == len(plan) == 5
              and len(vehicle) == 2 * len(plan) and list(receipts) == list(range(6)), "scenario_identity")
    p57_check(type(params["pace"]) is bool and type(params["delay"]) in (int, float)
              and type(params["dwell"]) in (int, float) and 5 <= params["delay"] <= 600
              and 4 <= params["dwell"] <= 600, "scenario_timing")
    out.update(instance=instance, timing=dict(delay_s=params["delay"], dwell_s=params["dwell"], pace=params["pace"]))
    samples = {}
    for frame in proof_data["frames"]:
        p57_check(frame["file"].startswith("live-"), "missing_native_bgrx")
        for pub in frame["presentations"]:
            p57_check(pub["latch"] not in samples, "duplicate_latch")
            samples[pub["latch"]] = (pub, frame)
    p57_check(len(samples) == proof_data["verified_latches"], "missing_latch")
    due = scenario["origin_us"] + round(params["delay"] * SECOND)
    previous = 0
    for i, (record, target, cmd) in enumerate(zip(records, plan, proof_data["commands"], strict=True), 1):
        req, ack = vehicle[2 * i - 2:2 * i]
        sent, received, confirmed = req["issued_us"], req["host_us"], ack["host_us"]
        payload = dict(seq=i, instance=instance, **target)
        p57_check(digest(req) == digest(dict(payload, name="vehicle.request", host_us=received, issued_us=sent))
                  and digest(ack) == digest(dict(payload, name="vehicle.spi_ack", host_us=confirmed))
                  and record["instance"] == instance and type(record["seq"]) is int and record["seq"] == cmd["seq"] == i
                  and digest(record["target"]) == digest(target), f"payload.{i}")
        issue, seen = record["issue_us"], record["ack_seen_us"]
        limit = records[i]["issue_us"] if i < len(plan) else end
        p57_check(all(positive(t) for t in (record["due_us"], issue, sent, received, confirmed, seen, limit))
                  and (record["due_us"] >= due if i > 1 and params["pace"] else record["due_us"] == due)
                  and record["due_us"] <= issue <= sent <= received <= receipts[i] <= confirmed <= seen < limit <= end
                  and out["main_show_us"] < issue and received - sent <= proof.MAX_AGE_US
                  and (sent, received, receipts[i], confirmed) == tuple(
                      origin + cmd[k] for k in ("issued_us", "request_us", "kss_us", "ack_us")), f"command_clock.{i}")
        due = seen + 2_500_000 if params["pace"] else issue + round(params["dwell"] * SECOND)
        baseline, first = cmd["baseline"], cmd["first_correct"]
        second, image = samples[cmd["confirmed_latch"]]
        # A previous plane can publish during the driver's HTTP call, before
        # the viewer actually emits the request (L098, command 2).
        p57_check(cmd["passed"] is True and cmd["status"] == "matched" and cmd["stable_latches"] >= 2
                  and previous <= baseline["latch"] < first["latch"] and first["latch"] + 1 == second["latch"]
                  and samples[first["latch"]][1]["sha256"] == first["sha256"] != baseline["sha256"]
                  and first["publication_frame"] < second["publication_frame"]
                  and out["main_show_us"] <= origin + baseline["us"] <= origin + baseline["published_us"] < sent
                  and confirmed < origin + first["us"] <= origin + first["published_us"] < origin + second["us"]
                  <= origin + second["published_us"] < limit, f"response_window.{i}")
        previous = second["latch"]
        out["commands"].append(dict(
            seq=i, **target, baseline=baseline["latch"], first=first["latch"], second=second["latch"],
            baseline_us=origin + baseline["us"], baseline_publication_us=origin + baseline["published_us"],
            driver_issue_us=issue, issued_us=sent, received_us=received, kss_us=receipts[i], spi_ack_us=confirmed,
            ack_seen_us=seen, latch_us=origin + first["us"], published_us=origin + first["published_us"],
            confirmed_latch_us=origin + second["us"], confirmed_publication_us=origin + second["published_us"],
            limit_us=limit, issued_to_latch_us=first["issued_to_latch_us"],
            issued_to_publication_us=first["issued_to_publication_us"],
            files=[first["file"], image["file"]], sha256=[first["sha256"], image["sha256"]],
            observed={k: v["reading"] for k, v in first["observed"].items()}))
    p57_check(positive(scenario["finished_us"]) and seen <= scenario["finished_us"] < end, "driver_not_finished")


class CommandTrial(FunctionalTrial):
    """C54 keeps the cold checks, replacing only the idle input with one fixed P57 drive."""

    def interaction(self, out):
        import drive
        import proof

        retention.check_run(self.root)
        p57_check(not set(self.reasons).intersection({"host_order", "run_identity", "paired_profile"}),
                  "different_host_or_run")
        with retention.reader(self.root / "lifecycle.trace") as stream:
            stream.seek(-min(128, (self.root / "lifecycle.trace").stat().st_size), 2)
            finish = int(stream.read().splitlines()[-1].split()[1])
        qmp = self.marks["qmp.none"]
        p57_check(self.t0 <= self.x86["host_us"] <= self.origin < self.marks["stage2.observed"]
                  <= self.marks["qmp.nochain"] < self.marks["sam.launch"] <= qmp < self.end <= finish,
                  "incomplete_lifecycle_window")
        plan = drive.plan("P57", None)
        vehicle = load(self.root / "vehicle.json")
        scenario_file = self.root / "scenario.json"
        trial = load(scenario_file) if scenario_file.exists() else None
        receipts, neutral = p57_receipts(self.root, plan, self.origin, self.end)
        report = proof.analyze(self.root)
        main = load(self.root / "totals.json")["main.show"]
        out.update(x86_origin_us=self.x86["host_us"], lifecycle_origin_us=self.origin, qmp_us=qmp,
                   end_us=self.end, neutral_kss_samples=neutral, verified_latches=report["verified_latches"],
                   unverified_latches=report["unverified_latches"], source="SIMULATED", plane="A1",
                   main_show_us=self.origin + main["last_us"], terminal=report["terminal_states"])
        p57_check(report["clock"] == "CLOCK_MONOTONIC" and report["run"] == self.run
                  and report["evidence"] == "lifecycle" and report["origin_us"] == self.origin
                  and self.origin + report["end_us"] == self.end, "different_observation")
        p57_check(main["count"] == 1 and positive(main["last_us"]) and main["mismatches"] == 0
                  and qmp <= out["main_show_us"] < self.end, "unconfirmed_main_show")
        p57_check(not any((self.root / name).exists() for name in (
            "signal-plan.json", "shift-plan.json", "media-commands.log"))
            and not any(r["event"] == "click" for r in lines(self.root / "browser.jsonl"))
            and not any(r.get("direction") == "HMI" and r.get("command") == "insert"
                        and r.get("path") == "/mmidisplayrequests" for r in lines(self.root / "rudi-browser.jsonl")),
            "mixed_inputs")
        if trial is None and vehicle == [] and list(receipts) == [0]:
            out.update(status="NOT TESTED", reason="no_command")
            return
        if report["issues"]:
            out["issues"] = report["issues"]
        p57_check(trial is not None and report["p57"] == "PASS" and report["passed"] is True
                  and not report["issues"] and not report["unverified_latches"], "incomplete_p57")
        p57_commands(plan, trial, vehicle, receipts, report, out)
        out["status"] = "PASS"

    def cold_evidence(self, out):
        # C42 already establishes ownership, guest births, no previous ARM
        # channel traffic and the original K28, UART and CSI observations.
        p57_check(self.instrument_profile(), "wrong_instruments_profile")
        runner = self.event("child_exit", "runner")["monotonic_us"]
        bridge = load(self.root / "uart-bridge.json")
        browser = load(self.root / "browser.json")
        p57_check(bridge["boot"] == self.arm_root.name
                  and self.t0 <= bridge["connected_us"] < self.end <= bridge["closed_us"] <= runner,
                  "unbound_j285_uart")
        p57_check(self.t0 <= self.event("spawn", "browser")["monotonic_us"] <= browser["started_us"]
                  and all(browser["started_us"] <= r["host_us"] <= browser["stopped_us"]
                          for r in lines(self.root / "rudi-browser.jsonl")), "unbound_browser_events")
        arm = load(self.root / "arm.json")
        p57_check(self.event("spawn", "arm")["monotonic_us"] <= load(self.arm_root / "resources.json")["start_us"]
                  <= arm["status"]["started_us"] < self.event("spawn", "runner")["monotonic_us"]
                  <= arm["attached_us"] <= self.t0, "unbound_arm_start")
        out.update(browser_start_us=browser["started_us"], arm_start_us=arm["status"]["started_us"],
                   launcher_wait_us=self.out["launcher_wait_us"], preparation_us=self.out["preparation_us"],
                   attached_us=arm["attached_us"], quadrants_verified=self.out["quadrants_verified"])
        publication = next(r for r in self.journal if r["event"] == "phase" and r["phase"] == "publication")
        history = list(lines(self.arm_root / "services.jsonl"))
        probe = [r for r in history if r["host_us"] <= publication["monotonic_us"]][-1]

        def radio_lists(row):
            return {k: registration.response(row["checks"].get("/radio/" + k, {})) for k in ("stations", "tuners")}

        initial = radio_lists(probe)
        active = [radio_lists(r) for r in history if self.t0 <= r["start_us"] <= r["host_us"] <= self.end]
        statuses = Counter(f'{r["stations"]["status"]}/{r["tuners"]["status"]}' for r in active)
        out["radio"].update(sample_us=probe["host_us"], **initial,
                            populated=all(positive(val["items"]) for val in initial.values()),
                            observation=dict(samples=len(active), station_tuner_status=dict(statuses),
                                populated=sum(all(positive(v["items"]) for v in r.values()) for r in active)))

    def combined(self):
        journal = self.linux / f"{self.run}.start.jsonl"
        exit_file = self.linux / f"{self.run}.exit"
        arm = self.linux / "p" / ("A" + self.run[1:])

        def stamps():
            return (snapshot(self.root), snapshot(arm) if arm.is_dir() else None,
                    *(retention.stamp(f.lstat()) if f.exists() else None for f in (journal, exit_file)))

        try:
            before = stamps()
        except ERRORS:
            before = None
        strict, functional = self.both()
        publication = next((r.get("radio") for r in self.journal if isinstance(r, dict)
                            and r.get("event") == "phase" and r.get("phase") == "publication"), None)
        cold = dict(status="FAIL", radio=dict(publication=publication, audio="NOT TESTED"))
        effect = dict(status="FAIL", run=self.run, commands=[])
        keys = ("run", "boot", "start_us", "utc", "exit_us", "exit_utc", "host_boot_epoch_s",
                "launch_us", "end_us", "build", "options", "workload")
        result = {k: functional[k] for k in keys if k in functional}
        reasons = [r for r in functional["reasons"] if r != "idle_instruments_profile"]
        result.update(status="FAIL", reasons=reasons, clock="CLOCK_MONOTONIC", cold=cold, interaction=effect,
                      identity=functional["identity"].copy(), c2_only=functional["c2_only"])
        if not reasons:
            try:
                self.cold_evidence(cold)
                cold["status"] = "PASS"
            except ERRORS as exc:
                reasons.append(f"cold_evidence.{exc}")
        if not self.root.is_dir():
            effect.update(status="NOT TESTED", reason="no_j285_archive")
        else:
            try:
                self.interaction(effect)
            except ERRORS as exc:
                effect.update(status="FAIL", reason=str(exc) or type(exc).__name__)
        result["confirmed"] = len(effect["commands"])
        if effect["status"] == "PASS":
            result["identity"]["vehicle"] = effect["instance"]
            result["workload"] = digest([result.get("workload"), effect["timing"]])
            if cold["status"] == "PASS":
                first = effect["commands"][0]
                if not (result["start_us"] < cold["arm_start_us"] <= self.t0 <= cold["browser_start_us"]
                        < first["driver_issue_us"] <= first["issued_us"] < first["latch_us"]
                        < first["confirmed_publication_us"] < self.end < result["exit_us"]):
                    reasons.append("unbound_first_response")
                else:
                    result.update(start_to_issue_us=first["issued_us"] - result["start_us"],
                                  start_to_latch_us=first["latch_us"] - result["start_us"],
                                  start_to_publication_us=first["published_us"] - result["start_us"])
        elif effect["status"] == "FAIL":
            reasons.append("p57." + effect["reason"])
        try:
            if (self.root.is_dir() or before is not None) and (before is None or before != stamps()):
                reasons.append("p57_archive_changed")
        except ERRORS:
            reasons.append("p57_archive_unavailable")
        if not reasons:
            result["status"] = effect["status"]
        return strict, functional, result


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                     allow_abbrev=False)
    parser.add_argument("--linux", type=Path, default=LINUX, help="Evidence root containing runs/ and p/")
    profile = parser.add_mutually_exclusive_group()
    profile.add_argument("--functional", action="store_true",
                         help="Also report cold idle startup, distinct from the C2 verdict")
    profile.add_argument("--cold-p57", action="store_true",
                         help="Check all five P57 commands within the same private cold boot")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--preflight", metavar="L###", nargs="+", help="Inspect individual boots without claiming M10")
    mode.add_argument("--ledger", type=Path, help="Ordered JSONL campaign reservations")
    mode.add_argument("--radio-overlap", metavar="L###", help="Check C50 radio probes only, never M10")
    args = parser.parse_args()
    if args.radio_overlap is not None:
        if args.functional:
            parser.error("--radio-overlap cannot be combined with --functional")
        if args.cold_p57:
            parser.error("--radio-overlap cannot be combined with --cold-p57")
        result = radio_overlap(args.linux, args.radio_overlap)
        print(json.dumps(result, allow_nan=False, separators=(",", ":")))
        return 2 if result.get("invalid") else int(result["status"] != "PASS")
    names = args.preflight
    if args.ledger:
        try:
            names = ledger_ids(args.ledger)
        except ERRORS:
            print(json.dumps(dict(mode="ledger", m10="NOT TESTED", invalid=True, reasons=["invalid_ledger"])))
            return 2
    try:
        result = verify(args.linux, names, ledger=bool(args.ledger), functional=args.functional,
                        cold_p57=args.cold_p57)
        payload = json.dumps(result, allow_nan=False, separators=(",", ":"))
    except ImportError as exc:
        print(json.dumps(dict(m10="NOT TESTED", invalid=True, reasons=["missing_analysis_dependency"],
                              module=exc.name)))
        return 2
    except ERRORS:
        print(json.dumps(dict(m10="NOT TESTED", invalid=True, reasons=["invalid_archive"])))
        return 2
    print(payload)
    if result.get("invalid"):
        return 2
    if args.cold_p57:
        result = result["cold_p57"]
    elif args.functional:
        result = result["functional"]
    if args.ledger:
        return int(result["series_10" if args.cold_p57 else "m10"] != "PASS")
    return int(result["passed"] != result["attempts"])


if __name__ == "__main__":
    raise SystemExit(main())
