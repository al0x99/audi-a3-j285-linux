"""Offline two-source display experiment. All times are virtual milliseconds."""
import json
from dataclasses import asdict, dataclass
from functools import lru_cache


OEM, AURA, BOTH, OPEN = "OEM", "AURA", "BOTH", "OPEN"
PERIOD, STALE, QUALIFY = 20, 60, 1000
SELECT = 1200
LIMITS = dict(isolation=10, path=50, clear=60, image=250)


@dataclass(frozen=True)
class Trial:
    name: str
    trigger: str = "kill"
    fault: str = ""
    at: int = 1600
    disconnect: int = 7
    connect: int = 30
    clear: int = 40
    present: int = 5
    first_frame: int = 0
    expected: str = "complete"
    required_failures: tuple = ()


@lru_cache(maxsize=1024)
def pattern(source, epoch, sequence):
    """Tiny synthetic tile. The entire body varies independently of its header."""
    seed = sequence * 101 + epoch * 37 + (17 if source == OEM else 131)
    return bytes((seed + i * (sequence + 11) + i * i) % 251 for i in range(32))


@dataclass(frozen=True)
class Frame:
    source: str
    epoch: int
    born: int
    body: bytes

    @property
    def seq(self):
        return self.born // PERIOD

    def good(self, now, source):
        return (self.source == source and self.epoch == 1 and 0 <= now - self.born < STALE
                and self.body == pattern(source, 1, self.seq))


def frame(source, born, fault=""):
    epoch = 0 if fault == "old_session" else 1
    seq = 0 if fault == "frozen_body" else born // PERIOD
    return Frame(source, epoch, born, pattern(source, epoch, seq))


class Controller:
    """Command model. A trip revokes consent independently of the reset input."""
    def __init__(self):
        self.state = "INHIBITED"
        self.since = None
        self.idle = False
        self.last = dict(heartbeat=0, video=0, backup=0)
        self.transitions = []

    def enter(self, now, state, reason):
        if self.state != state:
            self.transitions.append([now, state, reason])
            self.state = state

    @property
    def enabled(self):
        return self.state in ("TO_AURA", "ACTIVE")

    def step(self, now, *, kill, power, arrivals, frozen, feedback, image, reset, request):
        expired = [] if frozen else [k for k, last in self.last.items() if now - last >= STALE]
        for key, stamp in arrivals.items():
            if self.last[key] < stamp <= now:
                self.last[key] = stamp
        trip = (["power"] if not power else []) + (["kill"] if kill else []) + expired
        if trip or self.state == "INHIBITED":
            self.enter(now, "RETURN" if power else "INHIBITED", "+".join(trip) or "boot")
            self.since = None
            self.idle = False
        elif self.enabled:
            if image == AURA and feedback == AURA:
                self.enter(now, "ACTIVE", "image")
            elif self.state == "ACTIVE" or now - self.transitions[-1][0] >= LIMITS["image"]:
                self.enter(now, "FAULT_LOCKED", "loss")
                self.since = None
                self.idle = False
        elif feedback != OEM or image != OEM:
            if self.state in ("LOCKED", "READY") or now - self.transitions[-1][0] >= LIMITS["image"]:
                self.enter(now, "FAULT_LOCKED", "reference")
            self.since = None
            self.idle = False
        else:
            if self.since is None:
                self.since = now
                self.enter(now, "LOCKED", "reference")
            if self.idle and reset and not request and now - self.since >= QUALIFY:
                self.enter(now, "READY", "manual_reset")
            elif self.idle and request and not reset and self.state == "READY":
                self.enter(now, "TO_AURA", "manual_request")
                self.since = None
            self.idle = not reset and not request
        return self.enabled


class Selector:
    """The observer sees actual contacts and the last displayed tile, even with no power."""
    def __init__(self):
        self.route = self.target = OEM
        self.start = 0
        self.visible = None
        self.pending = {}

    def step(self, now, enabled, case, fault, video_live, backup_live):
        target = AURA if enabled else OEM
        if target != self.target:
            self.target, self.start = target, now
        age = now - self.start
        returning = target == OEM and now >= case.at
        off, on = (case.disconnect, case.connect) if returning else (7, 30)
        if fault in ("welded", "welded_lie"):
            self.route = AURA
        elif fault == "open":
            self.route = OPEN
        elif fault == "short" or (fault == "overlap" and age == off):
            self.route = BOTH
        elif age >= on:
            self.route = target
        elif age >= off and self.route != target:
            self.route = OPEN

        if now % PERIOD == 0:
            src = self.route
            if src == AURA and video_live:
                self.pending[now + 5] = frame(AURA, now)
            elif src == OEM and backup_live and (not returning or age >= case.first_frame):
                if fault != "drop_third" or age != 80:
                    self.pending[now + (case.present if returning else 5)] = frame(OEM, now, fault)
        presented = self.pending.pop(now, None)
        if fault in ("black", "shared_loss"):
            self.visible = None
        elif fault not in ("frozen", "frozen_lie"):
            if returning and age >= case.clear and self.visible and self.visible.source == AURA:
                self.visible = None
            stale_queue = returning and (age >= case.clear or fault != "late_queue")
            if presented and not (stale_queue and presented.source == AURA):
                self.visible = presented
        return self.route, self.visible


class Confirmation:
    """A path needs five full milliseconds. A new picture needs three post-path tiles."""
    def __init__(self):
        self.source = self.since = self.path = self.previous = self.image = None
        self.count = 0

    def read(self, now, route, visible):
        if route != self.source:
            self.__init__()
            self.source, self.since = route, now
        if route not in (OEM, AURA) or now - self.since < 5:
            return None
        if self.path is None:
            self.path = now
        if not visible or visible.born <= self.path or not visible.good(now, route):
            self.previous = self.image = None
            self.count = 0
        elif visible != self.previous:
            if not self.previous or visible.seq != self.previous.seq + 1 or now - self.previous.born >= STALE:
                self.image = None
                self.count = 0
            self.count += 1
            self.previous = visible
            if self.count >= 3 and self.image is None:
                self.image = now
        return self.source if self.image is not None else None


def observe(case):
    """Produce measurements without using the oracle or the expected verdict."""
    controller, plant, internal = Controller(), Selector(), Confirmation()
    feedback, image, previous_trip = OEM, None, False
    for now in range(case.at + 2950):
        relative = now - case.at
        fault = case.fault if 0 <= relative < 500 else ""
        active = 0 <= relative < 400
        kill = active and case.trigger == "kill" and fault != "lost_input"
        if fault == "bounce":
            kill = relative in (0, 3, 10, 125)
        power = not (active and case.trigger == "power" or fault == "shared_loss")
        unavailable = set(case.trigger.split("+")) if active else set()
        arrivals = {}
        if now % PERIOD == 0:
            for key, stamp in controller.last.items():
                if key not in unavailable:
                    arrivals[key] = now
                elif fault == "duplicate":
                    arrivals[key] = stamp
        # A held button, a coincident request or an early request cannot re-arm.
        reset = (now == 1100 or relative in (0, 404, 2800)
                 or case.fault == "held_reset" and 0 <= relative < 2700)
        request = (now == SELECT or relative in (0, 502, 1550, 2600, 2802)
                   or case.fault == "held_request" and 0 <= relative < 2700)
        prior = controller.enabled
        enabled = controller.step(now, kill=kill, power=power, arrivals=arrivals, frozen=fault == "timer",
                                  feedback=feedback, image=image, reset=reset, request=request)
        if (prior and not enabled) or ((kill or not power) and not previous_trip and image == OEM):
            internal = Confirmation()
        previous_trip = kill or not power
        route, visible = plant.step(now, enabled, case, fault, "video" not in unavailable,
                                    "backup" not in unavailable)
        feedback = None if fault == "no_feedback" else OEM if fault == "welded_lie" else route
        diagnostic = visible
        if fault == "frozen_lie" and route == OEM:
            diagnostic = frame(OEM, now - now % PERIOD)
        image = internal.read(now, feedback, diagnostic)
        if fault == "shared_loss":
            yield now, None
        else:
            yield now, (enabled, controller.state, route, visible, feedback, image)


def evaluate(case):
    # This clock advances even if no controller observations are available.
    demand = case.at
    if case.trigger not in ("kill", "power"):
        demand = (case.at - 1) // PERIOD * PERIOD + STALE
    times = dict.fromkeys(LIMITS)
    failures, unknown = {}, set()
    facts = (*LIMITS, "inhibit", "exclusive", "feedback", "truth", "latched")
    # Independent reference, reconstructed from contact and tile observations alone.
    path_start, series, last_tile = None, [], None
    events, last, visible_at, active, reset_ok, reentered = [], None, [], False, False, False
    for now, sample in observe(case):
        t = now - demand
        if not sample:
            unknown.update(facts)
            path_start, series, last_tile = None, [], None
            if last:
                events.append([t, "unobserved"])
            last = None
            continue
        enabled, state, route, visible, feedback, reported = sample
        source = visible.source if visible else None
        observed = (state, route, source, feedback, reported)
        if observed != last:
            events.append([t, *observed])
            last = observed
        if t < 0:
            active |= bool(state == "ACTIVE" and route == AURA and visible and visible.good(now, AURA))
            continue
        if now >= case.at + 2800:
            if now == case.at + 2800:
                reset_ok = state == "READY" and route == OEM
            elif now == case.at + 2801:
                reset_ok &= state == "READY" and route == OEM
            elif state == "ACTIVE" and route == AURA and visible and visible.good(now, AURA):
                reentered = True
            continue
        if route != OEM:
            path_start = None
        elif path_start is None:
            path_start = now
        path_ok = path_start is not None and now - path_start >= 5
        if not path_ok or not visible or visible.born <= path_start + 5 or not visible.good(now, OEM):
            series, last_tile = [], None
        elif visible != last_tile:
            if last_tile and (last_tile.seq + 1 != visible.seq or now - last_tile.born >= STALE):
                series = []
            series = (series + [visible.seq])[-3:]
            last_tile = visible
        if enabled:
            failures.setdefault("inhibit", t)
        if state == "READY" or (times["isolation"] is not None and (enabled or route in (AURA, BOTH))):
            failures.setdefault("latched", t)
        if route == BOTH:
            failures.setdefault("exclusive", t)
        if feedback != route:
            failures.setdefault("feedback", t)
        if reported == OEM and len(series) < 3 and "truth" not in unknown:
            failures.setdefault("truth", t)
        ready = dict(isolation=route not in (AURA, BOTH), path=path_ok,
                     clear=source != AURA, image=len(series) == 3)
        for key, limit in LIMITS.items():
            if ready[key]:
                if times[key] is None:
                    times[key] = t
            elif (t >= limit or times[key] is not None) and key not in unknown:
                failures.setdefault(key, t)
        if ready["image"] and len(visible_at) == 0:
            visible_at = series
    checks = {k: "fail" if k in failures else "unknown" if k in unknown else "pass" for k in facts}
    verdict = "failed" if failures else "unknown" if unknown else "complete"
    expected = (verdict == case.expected and set(case.required_failures) <= failures.keys()
                and (active or case.at <= SELECT + 86)
                and (case.expected != "complete" or reset_ok and reentered))
    return dict(case=asdict(case), matches_expectation=bool(expected), recovery=verdict,
                demand_ms=demand, detection_budget_ms=demand - case.at,
                first_observed_ms=times, first_failure_ms=failures, first_oem_sequences=visible_at,
                checks=checks, active_before_demand=bool(active), manual_reset=bool(reset_ok),
                new_manual_activation=bool(reentered), events=events)


def trials():
    yield Trial("base")
    yield Trial("S1_silent", "heartbeat")
    yield Trial("S1_repeat", "heartbeat", "duplicate")
    yield Trial("S2_still_video", "video")
    yield Trial("S7_power_cycle", "power")
    yield Trial("S10_held_reset", fault="held_reset")
    yield Trial("D5_start_with_request", "power", "held_request")
    yield Trial("contact_bounce", fault="bounce")
    yield Trial("lost_third_frame", fault="drop_third")
    yield Trial("stale_queue_on_reversal", at=SELECT + 41, fault="late_queue", expected="failed",
                required_failures=("clear",))
    yield Trial("C1_common_loss", fault="shared_loss", expected="unknown")
    for name, trigger, fault, bad in (
        ("S3_no_backup", "backup", "", ("image",)),
        ("S4_stuck_aura", "kill", "welded", ("isolation", "path", "image")),
        ("S4_disconnected", "kill", "open", ("path", "image")),
        ("S4_bridged", "kill", "short", ("exclusive", "isolation", "path")),
        ("S4_transient_bridge", "kill", "overlap", ("exclusive",)),
        ("S5_no_feedback", "kill", "no_feedback", ("feedback",)),
        ("S6_retained", "kill", "frozen", ("clear", "image")),
        ("S6_black", "kill", "black", ("image",)),
        ("S8_kill_not_seen", "kill", "lost_input", ("inhibit", "isolation", "path")),
        ("S9_frozen_payload", "kill", "frozen_body", ("image",)),
        ("S9_previous_session", "kill", "old_session", ("image",)),
        ("D1_false_contact", "kill", "welded_lie", ("feedback", "isolation", "path")),
        ("D2_dual_loss", "heartbeat+backup", "", ("image",)),
        ("D3_stopped_clock", "heartbeat", "timer", ("inhibit", "isolation")),
        ("D4_false_image", "kill", "frozen_lie", ("truth", "image", "clear")),
    ):
        yield Trial(name, trigger, fault, expected="failed", required_failures=bad)
    for field, attr, boundary, extra in (
        ("isolation", "disconnect", 10, {}),
        ("path", "connect", 45, {}),
        ("clear", "clear", 60, {"first_frame": 100}),
        ("image", "present", 10, {"first_frame": 200}),
    ):
        for dt in (-1, 0, 1):
            yield Trial(f"limit_{field}_{dt:+d}", **{attr: boundary + dt}, **extra,
                        expected="failed" if dt > 0 else "complete",
                        required_failures=(field,) if dt > 0 else ())
    for trigger in ("kill", "heartbeat", "video"):
        for phase in range(PERIOD):
            yield Trial(f"phase_{trigger}_{phase}", trigger, at=1600 + phase)
    for offset in (0, 1, 6, 7, 8, 29, 30, 31, 39, 40, 41, 44, 45, 46, 64, 65, 66, 84, 85, 86, 87):
        yield Trial(f"reverse_{offset}", at=SELECT + offset)


def simulate():
    results = [evaluate(t) for t in trials()]
    return dict(ok=all(r["matches_expectation"] for r in results), kind="SIMULATED", hardware_validated=False,
                tick_ms=1, generation_ms=PERIOD, expires_ms=STALE, manual_reset_after_ms=QUALIFY,
                deadlines_ms=LIMITS, cases=len(results),
                recoveries={s: sum(r["recovery"] == s for r in results)
                            for s in ("complete", "failed", "unknown")}, results=results)


if __name__ == "__main__":
    report = simulate()
    print(json.dumps(report, indent=2, allow_nan=False))
    raise SystemExit(0 if report["ok"] else 1)
