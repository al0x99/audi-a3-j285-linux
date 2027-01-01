"""SIMULATED Audi wheel edges to the public LIVI 11.1.0 API. Default: plan only."""

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import socket
import subprocess
import time


ROOT = "Vehicle.Cabin.Infotainment."
KEY = ROOT + "HMI.Key"
VOLUME = ROOT + "Media.Volume"
ACTIONS = ROOT + "Media.Played.Actions"
PROJECTION = ROOT + "SmartphoneProjection."
MFL = ("left", "right", "up", "down", "ok", "view")
KEYS = {
    "left": "left", "right": "right", "up": "up", "down": "down",
    "wheel_up": "knobLeft", "wheel_down": "knobRight",
    "ok": "selectDown", "back": "back", "view": "clusterLayout",
    "next": "next", "previous": "prev", "voice": "voiceAssistant",
}
STEPS = {"volume_down": -1, "volume_up": 1}
LOCAL = "127.0.0.1:6443"


def _us():
    return time.monotonic_ns() // 1000


def _percent(level):
    return (5 * level + 1) // 2  # J794 0..40 to VSS percent, halves up.


def _utc(stamp):
    if not isinstance(stamp, str) or stamp[10:11] != "T" or not stamp.endswith("Z"):
        raise ValueError("Expected a VISS timestamp in UTC")
    return datetime.fromisoformat(stamp)


def _uint(raw, limit):
    if not isinstance(raw, str) or len(raw) > 3 or not raw.isascii() or not raw.isdecimal():
        raise ValueError("Expected an unsigned VISS integer")
    value = int(raw)
    if str(value) != raw or value > limit:
        raise ValueError("Invalid VISS integer")
    return value


def _edge(row):
    name, value = row["command"], row["value"]
    if not (name == "key" and value in MFL or name == "volume"):
        return None
    if "units" in row:
        if row["sent"] is not False:
            return None
        if name == "volume":
            unit = row["units"]["J794"]
            if unit["state"] == "ready" and unit["data"]["volume"] == value:
                return "volume", value
            return None
        wheel, cluster = row["units"]["J453"], row["units"]["J285"]
        if wheel["state"] != "ready" or cluster["state"] != "ready":
            return None
        key, pressed = wheel["data"]["key"], cluster["data"]["pressed"]
    else:
        if (row["accepted"] is not True or row["J519"]["ignition"] is not True
                or not isinstance(row.get("bench_target"), dict)):
            return None
        key, pressed = row["J453"]["key"], row["bench_target"]["key"]
    if name == "key" and value == key == pressed:
        return value, None
    return None


class Wheel:
    """One sequential producer per simulated run. A synthetic callback returns CLI stdout."""

    def __init__(self, *, core=None, synthetic=None):
        if synthetic is not None and (core is not None or not callable(synthetic)):
            raise ValueError("Select one transport")
        self._core = Path(core) if core is not None else None
        self._api = self._cli if core is not None else synthetic
        self._revision = 0

    def _cli(self, method, field):
        env = {k: os.environ[k] for k in ("HOME", "XDG_CONFIG_HOME") if k in os.environ}
        return subprocess.run(
            [self._core, "api", method, field, "--to", LOCAL], env=env, timeout=3,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            check=True, text=True,
        ).stdout

    def _read(self, path):
        reply = json.loads(self._api("get", path))
        data = reply["data"]
        point = data["dp"]
        stamp, observed = _utc(point["ts"]), _utc(reply["ts"])
        if "error" in reply or data["path"] != path or stamp > observed:
            raise ValueError("Invalid VISS response")
        return point["value"], stamp, observed

    def _gate(self, command):
        if command in ("next", "previous"):
            actions = self._read(ACTIONS)[0]
            if (not isinstance(actions, list) or not all(isinstance(a, str) for a in actions)
                    or command.upper() not in actions):
                return "media_unavailable"
        if command == "voice":
            if self._read(PROJECTION + "Active")[0] != "ACTIVE":
                return "no_projection"
            if self._read(PROJECTION + "ActiveMode")[0] not in ("APPLE_CARPLAY", "ANDROID_AUTO"):
                return "unsupported_projection"
            if _uint(self._read(PROJECTION + "DrivingRestrictions")[0], 255) & 4:
                return "voice_restricted"
        return None

    def event(self, row):
        """Consume EcuState.command or Network.command once. Ignore held keys and non-edges."""
        if (not isinstance(row, dict) or row.get("source") != "SIMULATED"
                or type(row.get("revision")) is not int or row["revision"] <= self._revision):
            return None
        self._revision = row["revision"]
        try:
            edge = _edge(row)
        except (KeyError, TypeError):
            return None
        return dict(self.send(*edge), revision=self._revision) if edge else None

    def send(self, command, level=None):
        """One short press, one detent or an absolute J794 volume level. Never retry a write."""
        transport = "livi-core api" if self._core else "synthetic" if self._api is not None else "plan"
        out = dict(source="SIMULATED", transport=transport, requested_us=_us(), command=None,
                   received=None, applied=None, effect=None, status="unsupported")
        if not isinstance(command, str):
            return out
        if command == "volume" and type(level) is int and 0 <= level <= 40:
            path, value = VOLUME, _percent(level)
            out["level"] = level
        elif command in STEPS and level is None:
            path, value = VOLUME, None
        elif command in KEYS and level is None:
            path, value = KEY, KEYS[command]
        else:
            return out
        out.update(command=command, path=path, value=value, status="planned")
        if self._api is None:
            return out
        try:
            out["status"] = "precondition_failed"
            if self._core:
                if not self._core.is_absolute() or self._core.name != "livi-core":
                    return dict(out, status="invalid_core")
                if {name for _, name in socket.if_nameindex()} != {"lo"}:
                    return dict(out, status="not_isolated")
            reason = self._gate(command)
            if reason:
                return dict(out, status=reason)
            if path == VOLUME:
                raw, stamp, baseline = self._read(VOLUME)
                before = out["before_pct"] = _uint(raw, 100)
                out["before_ts"] = stamp.isoformat()
                out["baseline_ts"] = baseline.isoformat()
                if command in STEPS:
                    step = (2 * before + 2) // 5 + STEPS[command]
                    value = out["value"] = _percent(min(40, max(0, step)))
                if value == before:
                    return dict(out, status="already_at_target")
            out.update(status="write_unconfirmed", attempted_us=_us())
            reply = self._api("set", f"{path}={value}")
            expected = json.dumps({path: value}, separators=(",", ":"))
            if not isinstance(reply, str) or reply.strip() != f"set {expected} on {LOCAL}":
                return out
            out.update(received=True, received_us=_us(), status="received")
            if path == VOLUME:
                out["status"] = "readback_unconfirmed"
                for attempt in range(3):
                    if attempt and self._core:
                        time.sleep(0.05)
                    raw, updated, _ = self._read(VOLUME)
                    after = out["after_pct"] = _uint(raw, 100)
                    out["after_ts"] = updated.isoformat()
                    if after == value and updated > baseline:
                        out.update(applied=True, applied_scope="VISS", applied_us=_us(),
                                   status="volume_viss_confirmed")
                        break
                    if after != before or updated != stamp:
                        break
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
            out["error"] = type(exc).__name__  # No raw stderr or environment in evidence.
        return out


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("command", help=", ".join((*KEYS, *STEPS, "volume")))
    parser.add_argument("level", nargs="?", type=int, help="J794 0..40, only for volume")
    parser.add_argument("--core", type=Path, help="Run the API client in the isolated lab")
    args = parser.parse_args()
    result = Wheel(core=args.core).send(args.command, args.level)
    print(json.dumps(result, sort_keys=True))
    if result["status"] == "unsupported":
        return 2
    return 0 if result["status"] in ("planned", "received", "volume_viss_confirmed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
