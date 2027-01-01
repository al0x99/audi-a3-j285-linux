"""SIMULATED body, steering and cluster functions for the offline lab.

EcuState.command(t_ms, name, value) advances a manual clock and returns one
event. A snapshot contains levels only. Commands latch until changed, except
for contacts and keys explicitly configured as sampled streams (K4). Example:

    car = EcuState(streams=("door.RL",))
    car.command(0, "vehicle", vehicle_scenario("B", 45)[1])
    car.command(10, "door.RL", True, generation=1, seq=10)
    car.command(2511, "tick")  # contact unavailable, not closed
    car.command(2600, "key", "view")
    car.command(2700, "key", "released")

Scenario F reads the same in-memory revision on two simulated displays.
Its negative control starts with a separate clock and contact generation.
Receipt and errors describe incoming samples. Freshness measures the age
of the last accepted sample, even if it explicitly reported an invalid value.

bench_target is only a lab/drive.py plan item. A live adapter would still
need enabled input, current instance and sequence, no pending request and,
for a key, MFL and the same confirmed instrument pair. No transport, ACK,
firmware response or physical equipment is inferred here.
"""
import argparse
from dataclasses import dataclass
import json
import sys

if __package__:
    from .vehicle import scenario as vehicle_scenario
else:
    from vehicle import scenario as vehicle_scenario


_SIDES = ("FL", "FR", "RL", "RR")
DOORS = (*_SIDES, "hood", "hatch")
SEATS = ("FL", "FR", "RL", "RC", "RR")
KEYS = ("view", "down", "up", "ok", "right", "left")
# Scenario choices, not measured vehicle settings.
TTL_MS = 2500
HALF_BLINK_MS = 500
DARK_LUX = 100
_OPTIONS = {
    "turn": ("neutral", "left", "right"),
    "unlock_scope": ("all", "vehicleSide", "singleDoor"),
    "light_selector": ("auto", "off", "position", "low"),
    "drive_mode": ("auto", "comfort", "dynamic", "efficiency", "individual"),
    "key": ("released", *KEYS),
}
_CONTACTS = tuple("door." + side for side in DOORS)
_F_CONTACT = "door.RL"
_SWITCHES = (*_CONTACTS, *("locked." + s for s in _SIDES), "central_locked",
             *("occupied." + s for s in SEATS), *("belt." + s for s in SEATS),
             "hazard", "high_beam", "ignition", "door_contact")
_PERCENTAGES = ("doors_pct", "cockpit_pct", *("window_pct." + s for s in _SIDES))


@dataclass
class _Stream:
    generation: int = 1
    opened_ms: int = 0
    state: str = "waiting"
    seq: int = 0
    sample_ms: int | None = None
    gaps: int = 0
    cause_id: int | None = None

    def rejection(self, now_ms, generation, seq, sample_ms):
        if self.state == "disconnected":
            return "disconnected"
        if generation != self.generation:
            return "wrong_generation"
        if seq <= self.seq:
            return "duplicate" if seq == self.seq else "out_of_order"
        if sample_ms < self.opened_ms or (self.sample_ms is not None and sample_ms < self.sample_ms):
            return "old_sample"
        if not 0 <= now_ms - sample_ms <= TTL_MS:
            return "future" if sample_ms > now_ms else "expired"
        return None


def _validate(name, value):
    if name in _SWITCHES:
        valid = type(value) is bool
    elif name in _OPTIONS:
        valid = value in _OPTIONS[name]
    elif name in _PERCENTAGES:
        valid = type(value) is int and 0 <= value <= 100
    elif name == "ambient_lux":
        valid = type(value) is int and value >= 0
    elif name == "vehicle":
        if not isinstance(value, dict) or value.get("source") != "SIMULATED":
            raise ValueError("Expected a simulated vehicle sample")
        speed, rpm = value.get("speed_kmh"), value.get("tach_rpm")
        valid = (type(value.get("ignition")) is bool and type(speed) in (float, int)
                 and 0 <= speed <= 300 and type(rpm) is int and 0 <= rpm <= 8000)
    elif name in ("zero", "tick"):
        valid = value is None
    else:
        raise ValueError(f"Unknown control: {name}")
    if not valid:
        raise ValueError(f"Invalid value for {name}")


class EcuState:
    """One independent run, initially powered with a neutral wheel and zero dials.

    The vehicle command takes a lab.vehicle sample. As in lab.drive, speed
    rounds to integer km/h. Zero clears both dials without changing ignition.
    Door, locked, window_pct, occupied and belt use a location suffix, e.g.
    door.RL, locked.RL or belt.RC. Lighting thresholds, menu actions, belt
    warnings and drive modes are local conventions. Modes do not alter the trip.

    Stream names are door.FL/FR/RL/RR/hood/hatch and key. For these, supply
    generation and seq starting at 1, optionally sample_ms (default t_ms).
    None explicitly invalidates a sample. Reconnect starts a new generation
    in waiting. Use 'released' to arm the next wheel press.
    """

    def __init__(self, streams=()):
        self.t_ms = self.revision = self._stream_event = 0
        self._streams = {}
        self._values = dict.fromkeys(_SWITCHES, False)
        self._values.update({k: v[0] for k, v in _OPTIONS.items()})
        self._values.update(dict.fromkeys(_PERCENTAGES, 0))
        self._values.update(ignition=True, door_contact=True, cockpit_pct=100, ambient_lux=1000)
        for name in sorted(streams):
            if name not in (*_CONTACTS, "key"):
                raise ValueError(f"Unknown sample stream: {name}")
            self._streams[name] = _Stream()
            self._values[name] = None
        self._blink_start = 0
        self._dials = dict(speed_kmh=0, tach_rpm=0)
        self._menu = dict(view="classic", row=1, column=1, detail=False)

    def _direction(self):
        if self._values["hazard"]:
            return "both"
        return self._values["turn"] if self._values["ignition"] else "neutral"

    def _press(self, key):
        # A local three-by-three selector on a fixed simulated page (K3).
        menu = self._menu
        if key == "view":
            menu["view"] = "compact" if menu["view"] == "classic" else "classic"
        elif key == "ok":
            menu["detail"] = not menu["detail"]
        else:
            axis = "row" if key in ("up", "down") else "column"
            step = 1 if key in ("down", "right") else -1
            menu[axis] = min(2, max(0, menu[axis] + step))

    def snapshot(self) -> dict:
        """Return a detached JSON-ready revision. Reading never renews a sample."""
        v = self._values
        doors = {side: v["door." + side] for side in DOORS}
        occupied = {seat: v["occupied." + seat] for seat in SEATS}
        belts = {seat: v["belt." + seat] for seat in SEATS}
        # A lost contact cannot establish that all doors are closed.
        any_open = any(doors.values())
        if not any_open and None in doors.values():
            any_open = None
        direction = self._direction()
        phase = direction != "neutral" and (self.t_ms - self._blink_start) // HALF_BLINK_MS % 2 == 0
        selector = v["light_selector"]
        low = v["ignition"] and (selector == "low" or selector == "auto" and v["ambient_lux"] < DARK_LUX)
        lamps = dict(left=phase and direction in ("left", "both"),
                     right=phase and direction in ("right", "both"),
                     position=low or selector == "position", low_beam=low,
                     high_beam=low and v["high_beam"])
        warnings = [s for s in SEATS if v["ignition"] and occupied[s] and not belts[s]]
        return dict(
            source="SIMULATED", t_ms=self.t_ms, revision=self.revision,
            streams={k: dict(vars(s), age_ms=None if s.sample_ms is None else self.t_ms - s.sample_ms)
                     for k, s in self._streams.items()},
            J527=dict(turn=v["turn"], high_beam=v["high_beam"]),
            J453=dict(key=v["key"]),
            J519=dict(ignition=v["ignition"], doors=doors, hazard=v["hazard"], phase=phase,
                      locked={s: v["locked." + s] for s in _SIDES},
                      window_pct={s: v["window_pct." + s] for s in _SIDES},
                      central_locked=v["central_locked"], unlock_scope=v["unlock_scope"],
                      light_selector=selector, ambient_lux=v["ambient_lux"], lamps=lamps,
                      door_contact=v["door_contact"], courtesy_light=v["door_contact"] and any_open,
                      doors_pct=v["doors_pct"], cockpit_pct=v["cockpit_pct"]),
            occupied=occupied, belts=belts,
            J285=dict(**self._dials, menu=self._menu.copy(), drive_mode=v["drive_mode"],
                      open_doors=[k for k, value in doors.items() if value],
                      unavailable_doors=[k for k, value in doors.items() if value is None],
                      door_warning=any_open, belt_warnings=warnings, lamps=lamps.copy()),
        )

    def _update_streams(self, name, value, generation, seq, sample_ms):
        """Expire levels before processing a sample, including after a long time jump."""
        changes = []

        def transition(key, state):
            channel = self._streams[key]
            if state == channel.state:
                return
            self._stream_event += 1
            if state not in ("waiting", "ready") and channel.cause_id is None:
                channel.cause_id = self._stream_event
            changes.append(dict(event_id=self._stream_event, stream=key, before=channel.state,
                                after=state, cause_id=channel.cause_id))
            channel.state = state
            if state == "ready":
                channel.cause_id = None
            else:
                self._values[key] = None

        for key, channel in self._streams.items():
            last_ms = channel.opened_ms if channel.sample_ms is None else channel.sample_ms
            if channel.state in ("ready", "waiting") and self.t_ms - last_ms > TTL_MS:
                transition(key, "stale")

        reason = None
        stream = self._streams.get(name)
        if stream is not None:
            reason = stream.rejection(self.t_ms, generation, seq, sample_ms)
            if reason is None:
                if stream.seq:
                    stream.gaps += seq - stream.seq - 1
                stream.seq, stream.sample_ms = seq, sample_ms
                transition(name, "invalid" if value is None else "ready")
        elif name in ("disconnect", "reconnect"):
            channel = self._streams[value]
            if name == "disconnect":
                transition(value, "disconnected")
            elif channel.state == "disconnected":
                channel.generation += 1
                channel.opened_ms, channel.seq, channel.sample_ms = self.t_ms, 0, None
                transition(value, "waiting")
            else:
                reason = "already_connected"
        return reason, changes

    def command(self, t_ms: int, name: str, value=None, *, generation=None, seq=None, sample_ms=None) -> dict:
        """Apply one command at nondecreasing elapsed milliseconds. No external I/O."""
        if type(t_ms) is not int or t_ms < self.t_ms:
            raise ValueError("Expected nondecreasing integer milliseconds")
        if not isinstance(name, str):
            raise ValueError("Expected a control name")
        sampled = name in self._streams
        if name in ("disconnect", "reconnect"):
            if not isinstance(value, str) or value not in self._streams:
                raise ValueError("Expected a configured stream")
        elif not sampled or value is not None:
            _validate(name, value)
        if sampled:
            sample_ms = t_ms if sample_ms is None else sample_ms
            if (type(seq) is not int or seq <= 0 or type(generation) is not int or generation <= 0
                    or type(sample_ms) is not int or sample_ms < 0):
                raise ValueError("Expected positive generation and seq and nonnegative sample_ms")
        elif (generation, seq, sample_ms) != (None, None, None):
            raise ValueError("Sample metadata requires a configured stream")

        self.t_ms = t_ms
        self.revision += 1
        reason, changes = self._update_streams(name, value, generation, seq, sample_ms)
        previous = self._direction()
        target = None
        if name in ("vehicle", "zero"):
            if name == "vehicle":
                self._values["ignition"] = value["ignition"]
                self._dials = dict(speed_kmh=round(value["speed_kmh"]), tach_rpm=value["tach_rpm"])
                value = {k: value[k] for k in ("source", "ignition", "speed_kmh", "tach_rpm")}
            else:
                self._dials = dict(speed_kmh=0, tach_rpm=0)
            target = self._dials.copy()
        elif name in self._values and reason is None:
            if (name == "key" and self._values[name] == "released"
                    and value in KEYS and self._values["ignition"]):
                self._press(value)
                target = dict(self._dials, key=value)
            self._values[name] = value
        if self._direction() != previous:
            self._blink_start = t_ms
        event = dict(command=name, value=value, accepted=reason is None, reason=reason,
                     changes=changes, bench_target=target, **self.snapshot())
        if sampled:
            event["sample"] = dict(generation=generation, seq=seq, sample_ms=sample_ms)
        return event


def _wheel():
    # K3-wheel-scenario: two passes, independent trials, 5 s quiet and
    # 25 s between plan items. The held and released levels are local only.
    events = []
    expected = dict(view=("view", "compact"), down=("row", 2), up=("row", 0),
                    ok=("detail", True), right=("column", 2), left=("column", 0))
    checks = dict(one_step=True, unchanged_dials=True)
    negative = dict(zero_has_no_key_effect=True, no_repeat=True, no_turn_from_keys=True)
    zero = dict(speed_kmh=0, tach_rpm=0)
    for trial, key in enumerate((*KEYS, *reversed(KEYS)), 1):
        car = EcuState()
        start = (trial - 1) * 80000 + 5000
        initial = car.snapshot()["J285"]
        before = car.command(start, "zero")
        press = car.command(start + 25000, "key", key)
        held = car.command(start + 25050, "key", key)
        release = car.command(start + 25100, "key", "released")
        after = car.command(start + 50000, "zero")
        steps = (before, press, held, release, after)
        events.extend(dict(trial=trial, **event) for event in steps)
        field, value = expected[key]
        checks["one_step"] &= press["J285"]["menu"] == {**initial["menu"], field: value}
        checks["unchanged_dials"] &= all(e["J285"]["speed_kmh"] == e["J285"]["tach_rpm"] == 0
                                         for e in steps)
        negative["zero_has_no_key_effect"] &= (before["J285"] == initial and after["J285"] == release["J285"]
                                               and before["bench_target"] == after["bench_target"] == zero)
        negative["no_repeat"] &= (press["J285"] == held["J285"] == release["J285"]
                                  and [e["bench_target"] for e in (press, held, release)]
                                  == [dict(zero, key=key), None, None])
        negative["no_turn_from_keys"] &= all(not e["J285"]["lamps"][side]
                                             for e in steps for side in ("left", "right"))
    return events, checks, negative


def _contact_phase(phase, event, expected_state, expected_open, error=None, *, last=None):
    """Read both sides of the simulated J533 bus without filtering on stream state."""
    stream = event["streams"][_F_CONTACT]
    current = {key: stream[key] for key in ("generation", "seq", "sample_ms")}
    stamp, age = stream["sample_ms"], stream["age_ms"]
    fresh = age is not None and 0 <= age <= TTL_MS
    sample = event.get("sample")
    received = sample is not None
    accepted = event["accepted"] if received else None
    # Even during a fault, the retained identity and age must still refer
    # to the last accepted sample. Receipt time never renews its timestamp.
    if accepted:
        last = event
    if last is None:
        coherent = current["seq"] == 0 and stamp is None and age is None
    else:
        coherent = (current == last.get("sample") and stamp is not None
                    and stream["opened_ms"] <= stamp <= last["t_ms"] and age == event["t_ms"] - stamp)

    body, cluster = event["J519"], event["J285"]
    # The MMI reads the body contact. The cluster exposes lists and an
    # aggregate warning. All other doors are closed at these checkpoints.
    mmi = dict(door_open=body["doors"]["RL"])
    panel = dict(open_doors=cluster["open_doors"].copy(),
                 unavailable_doors=cluster["unavailable_doors"].copy(),
                 door_warning=cluster["door_warning"])
    passed = (coherent and received == (event["command"] == _F_CONTACT)
              and event["reason"] == error and event["accepted"] is (error is None)
              and (not accepted or (fresh and event["value"] is expected_open))
              and (expected_open is None or fresh)
              and stream["state"] == expected_state
              and mmi["door_open"] is expected_open and body["courtesy_light"] is expected_open
              and panel["door_warning"] is expected_open
              and panel["open_doors"] == (["RL"] if expected_open is True else [])
              and panel["unavailable_doors"] == (["RL"] if expected_open is None else []))
    return dict(phase=phase, t_ms=event["t_ms"], revision=event["revision"],
                received=received, accepted=accepted, error=event["reason"],
                incoming=dict(sample, value=event["value"]) if received else None,
                **current, age_ms=age, fresh=fresh,
                state=stream["state"], cause_id=stream["cause_id"], courtesy_light=body["courtesy_light"],
                consumers=dict(J794=mmi, J285=panel), passed=passed)


def _negative_contact():
    """Disconnect before TTL, then reopen without ever sending a usable new level."""
    contact = _F_CONTACT
    car = EcuState(streams=(contact,))
    opened = car.command(0, contact, True, generation=1, seq=1)
    offline = car.command(1, "disconnect", contact)
    dropped = car.command(2, contact, False, generation=1, seq=2)
    waiting = car.command(3, "reconnect", contact)
    invalid = car.command(5, contact, None, generation=2, seq=1, sample_ms=4)
    duplicate = car.command(6, contact, True, generation=2, seq=1)
    return [
        _contact_phase("open", opened, "ready", True),
        _contact_phase("early_disconnect", offline, "disconnected", None, last=opened),
        _contact_phase("while_disconnected", dropped, "disconnected", None, "disconnected", last=opened),
        _contact_phase("reopened", waiting, "waiting", None),
        _contact_phase("invalid_sample", invalid, "invalid", None),
        _contact_phase("duplicate", duplicate, "invalid", None, "duplicate", last=invalid),
    ]


def _lifecycle():
    contact = _F_CONTACT
    car = EcuState(streams=(contact,))
    events = []

    def step(*args, **kwargs):
        event = car.command(*args, **kwargs)
        events.append(event)
        return event

    # Hold the B plateau from trip second 45 while exercising body functions.
    running = step(0, "vehicle", vehicle_scenario("B", 45)[1])
    closed = step(0, contact, False, generation=1, seq=10)
    preference = step(25, "unlock_scope", "singleDoor")
    warning = step(50, "occupied.FL", True)
    belted = step(100, "belt.FL", True)
    hatch = step(150, "door.hatch", True)
    step(200, "door.hatch", False)
    bright = step(250, "doors_pct", 50)
    dim = step(300, "doors_pct", 0)
    dark = step(350, "ambient_lux", 30)
    high = step(400, "high_beam", True)
    step(450, "drive_mode", "dynamic")
    left = step(500, "turn", "left")
    blink_off = step(1000, "tick")
    both = step(1500, "hazard", True)
    both_off = step(2000, "tick")
    opened = step(2300, contact, True, generation=1, seq=12)
    duplicate = step(2350, contact, False, generation=1, seq=12)
    old = step(2400, contact, False, generation=1, seq=11)
    both_again = step(2500, "tick")
    resumed = step(3000, "hazard", False)
    right = step(3500, "turn", "right")
    step(4000, "turn", "neutral")
    step(4100, "high_beam", False)
    step(4200, "ambient_lux", 1000)
    boundary = 2300 + TTL_MS
    fresh = step(boundary, "tick")
    lost = step(boundary + 1, "tick")
    offline = step(boundary + 2, "disconnect", contact)
    waiting = step(boundary + 3, "reconnect", contact)
    late = step(boundary + 4, contact, True, generation=1, seq=99)
    cached = step(boundary + 5, contact, True, generation=2, seq=1, sample_ms=boundary)
    back = step(boundary + 6, contact, False, generation=2, seq=1)

    phases = [
        _contact_phase("initial", running, "waiting", None),
        _contact_phase("closed", closed, "ready", False),
        _contact_phase("open", opened, "ready", True),
        _contact_phase("duplicate", duplicate, "ready", True, "duplicate", last=opened),
        _contact_phase("out_of_order", old, "ready", True, "out_of_order", last=opened),
        _contact_phase("ttl_boundary", fresh, "ready", True, last=opened),
        _contact_phase("expired", lost, "stale", None, last=opened),
        _contact_phase("disconnected", offline, "disconnected", None, last=opened),
        _contact_phase("reopened", waiting, "waiting", None),
        _contact_phase("previous_generation", late, "waiting", None, "wrong_generation"),
        _contact_phase("cached_sample", cached, "waiting", None, "old_sample"),
        _contact_phase("recovered", back, "ready", False),
    ]
    negative_phases = _negative_contact()
    outage = (lost, offline, waiting, late, cached)
    cause = lost["streams"][contact]["cause_id"]
    changes = [c for e in (*outage, back) for c in e["changes"]]
    restored = back["streams"][contact]

    def indicators(event):
        return tuple(event["J285"]["lamps"][side] for side in ("left", "right"))

    checks = dict(
        belt=warning["J285"]["belt_warnings"] == ["FL"] and not belted["J285"]["belt_warnings"],
        apertures=hatch["J285"]["open_doors"] == ["hatch"] and opened["J285"]["open_doors"] == ["RL"],
        lighting=dark["J285"]["lamps"]["low_beam"] and high["J285"]["lamps"]["high_beam"],
        indicators=([indicators(e) for e in (left, blink_off, both, both_off, both_again, resumed, right)]
                    == [(True, False), (False, False), (True, True), (False, False),
                        (True, True), (True, False), (False, True)]),
        consumers=all(p["passed"] for p in phases),
        lifecycle=(cause is not None and all(e["streams"][contact]["cause_id"] == cause for e in outage)
                   and [c["after"] for c in changes] == ["stale", "disconnected", "waiting", "ready"]
                   and all(c["cause_id"] == cause for c in changes) and restored["cause_id"] is None),
        recovery=(waiting["streams"][contact]["generation"] == restored["generation"] == 2
                  and restored["seq"] == 1 and restored["opened_ms"] == waiting["t_ms"]
                  and restored["sample_ms"] == back["t_ms"] > waiting["t_ms"]
                  and restored["age_ms"] == 0 and back["J285"]["door_warning"] is False),
        independent=all(e["J285"]["drive_mode"] == "dynamic" and e["J285"]["speed_kmh"] == 48
                        and e["J285"]["tach_rpm"] == 2112 for e in (fresh, *outage, back)),
    )
    negative = dict(
        preference_isolated=(preference["J519"]["unlock_scope"] == "singleDoor"
                             and preference["J519"]["doors"] == closed["J519"]["doors"]
                             and preference["J285"] == closed["J285"]),
        brightness_isolated=(bright["J519"]["doors_pct"] == 50 and dim["J519"]["doors_pct"] == 0
                             and bright["J519"]["cockpit_pct"] == dim["J519"]["cockpit_pct"] == 100
                             and bright["J285"] == dim["J285"]),
        no_renewal=(duplicate["reason"] == "duplicate" and old["reason"] == "out_of_order"
                    and fresh["streams"][contact]["gaps"] == 1 and fresh["J285"]["door_warning"] is True
                    and fresh["streams"][contact]["age_ms"] == TTL_MS
                    and lost["streams"][contact]["age_ms"] == TTL_MS + 1),
        no_replay=(late["reason"] == "wrong_generation" and cached["reason"] == "old_sample"
                   and all(e["streams"][contact] == waiting["streams"][contact] for e in (late, cached))),
        no_recovery_without_valid_sample=all(p["passed"] for p in negative_phases),
        unknown_is_not_closed=(closed["J285"]["door_warning"] is False
                               and all(e["J285"]["door_warning"] is None for e in outage)),
        no_body_targets=(running["bench_target"] == dict(speed_kmh=48, tach_rpm=2112)
                         and all(e["bench_target"] is None for e in events[1:])),
    )
    return events, checks, negative, dict(
        stream=contact, bus="in_memory", phases=phases, negative_phases=negative_phases,
        limits=["SIMULATED J533 delivery only. J794 reads the J519 contact and J285 reports its own warning.",
                "No external transport, firmware ACK, visual evidence or physical equipment.",
                "Elapsed milliseconds and TTL are lab settings. The negative control starts a separate run.",
                "Receipt and errors refer to incoming samples. Freshness uses the last accepted timestamp.",
                "Only ready exposes a value. A fresh sample can explicitly report invalid data."],
    )


def scenario(name: str) -> dict:
    """Run E (wheel controls) or F (body and contact lifecycle) entirely in memory."""
    if name not in ("E", "F"):
        raise ValueError("Scenario must be E or F")
    details = {}
    if name == "E":
        events, checks, negative = _wheel()
    else:
        events, checks, negative, details = _lifecycle()
    return dict(source="SIMULATED", scenario=name, clock="elapsed_ms", sent=False,
                firmware_effect="unverified", ttl_ms=TTL_MS, half_blink_ms=HALF_BLINK_MS,
                dark_lux=DARK_LUX, events=events, checks=checks, negative_controls=negative,
                model_passed=all(checks.values()) and all(negative.values()), **details)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Print an offline SIMULATED ECU report.", allow_abbrev=False)
    parser.add_argument("--scenario", required=True, choices=("E", "F"))
    report = scenario(parser.parse_args().scenario)
    json.dump(report, sys.stdout, allow_nan=False)
    print()
    sys.exit(0 if report["model_passed"] else 1)
