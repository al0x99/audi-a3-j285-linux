"""Opt-in audio focus for one simulated phone and one shared LIVI road session."""
from collections import OrderedDict
import json
from pathlib import Path
import re
import subprocess
import time

TTL = 2_000_000_000
BEAT = 200_000_000
BUSY = ("ringing", "active")
STAMP = r"[0-9]{8}T[0-9]{12}Z"
OWNER = "livi-focus-owner.json"
STATUS = "livi-focus.json"


def binding(run, drive, session):
    if not (re.fullmatch(r"L[0-9]{3,5}", run) and re.fullmatch(STAMP, drive) and re.fullmatch(STAMP, session)):
        raise ValueError("Invalid call focus session")
    return dict(source="SIMULATED", run=run, drive=drive, session=session)


def load(path):
    if path.resolve(strict=True) != path or not path.is_file() or path.stat().st_size > 512:
        raise ValueError("Invalid call focus marker")
    return json.loads(path.read_bytes())


class Publisher:
    """Only anonymous call state from a recent vehicle tick can renew the heartbeat."""

    def __init__(self, root, run, atomic, clock=time.monotonic_ns, reader=load):
        self.root, self.run, self.atomic, self.clock = root, run, atomic, clock
        self.owner, self.reader = None, reader
        self.sent = OrderedDict()
        self.reset()

    def reset(self):
        self.sent.clear()
        self.epoch = self.clock()
        self.state, self.incoming, self.edge, self.last, self.published = None, 0, 0, 0, 0
        if self.owner:
            self.atomic(self.path, b"{}\n")

    def command(self, kind, value):
        if kind in ("touch", "phone") or (kind == "act" and value in ("play", "previous", "next")):
            self.reset()

    def tick(self, seq, road):
        drive = road.get("drive") if road else None
        if not (road and road.get("run") == self.run and road.get("source") == "SIMULATED"
                and isinstance(drive, str) and re.fullmatch(STAMP, drive)):
            if self.state is not None or self.sent:
                self.reset()
            return
        if not self.owner:
            folder = self.root / "drives" / drive
            try:
                owner = self.reader(folder / OWNER)
                if owner != binding(self.run, drive, owner["session"]):
                    return
            except (OSError, KeyError, TypeError, ValueError):
                return
            self.owner, self.path = owner, folder / STATUS
        if drive != self.owner["drive"]:
            self.reset()
            return
        self.sent[seq] = self.clock()
        if len(self.sent) > 128:
            self.sent.popitem(last=False)

    def meta(self, seq, state):
        stamp = self.sent.pop(seq, 0) if type(seq) is int else 0
        if state not in (*BUSY, "idle") or stamp <= self.last or not 0 <= self.clock()-stamp <= TTL:
            if self.state is not None:
                self.reset()
            return
        if self.last and stamp-self.last > TTL:
            self.reset()
            return
        self.last = stamp
        if state != self.state:
            self.edge = stamp
            if state == "ringing":
                self.incoming = stamp
        elif stamp-self.published < BEAT:
            return
        self.state, self.published = state, stamp
        row = dict(self.owner, ns=stamp, state=state, incoming=self.incoming, edge=self.edge, epoch=self.epoch)
        self.atomic(self.path, json.dumps(row, separators=(",", ":")).encode())


def manual(request):
    op = request.get("op")
    return op in ("wheel", "touch") or (op == "media" and request.get("action") != "state")


class Focus:
    """One serialized observer. Only a verified automatic pause owns one possible play."""

    def __init__(self, owner, tracks, pending, event, clock=time.monotonic_ns, reader=load):
        self.owner, self.tracks, self.pending, self.event, self.clock = owner, tracks, pending, event, clock
        self.reader = reader
        self.path = Path("/road") / owner["run"] / "drives" / owner["drive"] / STATUS
        self.phase = self.previous = None

    def cancel(self, reason):
        phase = self.phase
        self.phase = self.previous = None
        if phase:
            self.event("call_focus", step="released", phase=phase, reason=reason)

    def phone(self):
        row = self.reader(self.path)
        if (type(row) is not dict or row.keys() != self.owner.keys() | {"ns", "state", "epoch", "edge", "incoming"}
                or any(row[k] != v for k, v in self.owner.items()) or row["state"] not in ("idle", *BUSY)
                or any(type(row[k]) is not int for k in ("ns", "epoch", "edge", "incoming"))
                or not 0 < row["epoch"] <= row["edge"] <= row["ns"]
                or not 0 <= row["incoming"] <= row["edge"] or not 0 <= self.clock()-row["ns"] <= TTL):
            raise ValueError("Unbound or stale phone")
        return row

    def valid(self, m):
        return (m.get("track") in self.tracks and type(m.get("playing")) is bool
                and type(m.get("position_ms")) is int and 0 <= m["position_ms"] < 60_000
                and type(m.get("duration_ms")) is int and m["duration_ms"] == 60_000
                and m.get("source", "DISK") == "DISK" and m.get("kind", "audio") == "audio")

    def observe(self, started, media, read, send):
        try:
            self.step(started, media, read, send)
        except (OSError, ValueError, TypeError, KeyError, RuntimeError, subprocess.SubprocessError):
            self.cancel("unconfirmed")

    def needs_readback(self):
        """Check edges promptly. A new phone heartbeat is required for each pause observation."""
        if not self.previous:
            return False
        previous = self.previous[0]
        try:
            phone = self.phone()
        except (OSError, ValueError, TypeError, KeyError):
            self.cancel("unconfirmed")
            return False
        if phone["epoch"] != previous["epoch"] or phone["ns"] < previous["ns"]:
            self.cancel("expired")
            return False
        return (phone["ns"] > previous["ns"]
                and (phone["edge"] != previous["edge"] or self.phase in ("pausing", "verifying", "resuming")
                     or (self.phase == "held" and previous["state"] == "idle")))

    def step(self, started, media, read, send):
        phone = self.phone()
        now = self.clock()
        if not self.valid(media) or not 0 <= now-started <= TTL:
            return self.cancel("unavailable")
        previous = self.previous
        self.previous = (phone, started, media)
        if not previous:
            return
        prior, last, before = previous
        if (prior["epoch"] != phone["epoch"] or not 0 < phone["ns"]-prior["ns"] <= TTL
                or not last < started <= last+TTL or now-last > TTL or phone["edge"] < prior["edge"]):
            return self.cancel("expired")
        busy = phone["state"] in BUSY
        if self.phase is None:
            if (prior["state"] == "idle" and busy and prior["ns"] < phone["incoming"] <= phone["edge"]
                    and 0 <= now-phone["incoming"] <= TTL and media["playing"] and before["playing"]
                    and before["track"] == media["track"]):
                self.track, self.call = media["track"], phone["incoming"]
                self.issue("pause", started, phone, read, send)
            return
        if phone["incoming"] != self.call or media["track"] != self.track:
            return self.cancel("changed")
        if self.phase != "held" and not self.sent < started <= now <= self.sent+TTL:
            return self.cancel("timeout")
        if self.phase == "resuming":
            if busy:
                return self.cancel("interrupted")
            if media["playing"] and media["position_ms"] > self.position:
                self.phase = None
                self.event("call_focus", step="play_observed")
            return
        if self.phase == "pausing":
            if not busy:
                return self.cancel("no_pause_proof")
            if not media["playing"]:
                if media["position_ms"] < self.position:
                    return self.cancel("seek")
                self.phase, self.position = "verifying", media["position_ms"]
            return
        if media["playing"] or media["position_ms"] != self.position:
            return self.cancel("overridden")
        if self.phase == "verifying":
            if not busy:
                return self.cancel("no_pause_proof")
            self.phase, self.confirmed = "held", now
            self.event("call_focus", step="pause_observed")
        elif not busy:
            if not self.confirmed < phone["edge"] <= now <= phone["edge"]+TTL:
                return self.cancel("late_release")
            # Require one live heartbeat beyond the idle edge, not two reads of its file.
            if phone["ns"] > phone["edge"]:
                self.issue("play", started, phone, read, send)

    def issue(self, key, started, phone, read, send):
        # Re-read both producers immediately before the key. Never open a source or toggle.
        self.phase = "pausing" if key == "pause" else "resuming"
        current = read()
        latest = self.phone()
        if (not self.valid(current) or current["track"] != self.track or current["playing"] != (key == "pause")
                or (key == "play" and current["position_ms"] != self.position)
                or any(latest[k] != phone[k] for k in ("epoch", "state", "edge", "incoming"))
                or latest["ns"] < phone["ns"] or self.pending() or not 0 <= self.clock()-started <= TTL
                or self.clock()-phone["incoming" if key == "pause" else "edge"] > TTL):
            return self.cancel("guard")
        self.position = current["position_ms"]
        if send(key) is not True or not 0 <= self.clock()-started <= TTL:
            return self.cancel("unconfirmed")
        self.sent = self.clock()
        self.event("call_focus", step=key+"_sent", incoming_ns=phone["incoming"],
                   edge_ns=phone["edge"], sent_ns=self.sent)
