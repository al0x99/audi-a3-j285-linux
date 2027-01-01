"""Read a single local road.py session. No server, publishing, or bench imports."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import stat
import time

MAX_ROAD_SECONDS = 7500


def monotonic_us() -> int:
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC) // 1000


def _finite(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("Non-finite JSON number")
    return value


def _unique(pairs: list) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return obj


@dataclass(frozen=True)
class Sample:
    run: str
    drive: str
    tick: int
    host_us: int
    age_us: int
    state: dict
    values: dict | None


class DriveTail:
    """Poll for the latest new state from one paired drive on this host/boot.

    Pass the runs directory, run and UTC drive ID explicitly. Optional project
    (e.g. vss.signals) must be a pure mapping, raising ValueError on bad data.
    No automatic fallback to latest.json, another file or an earlier tick.
    """

    def __init__(self, runs: Path, run: str, drive: str, *, max_age_ms: int = 500,
                 project: Callable[[dict], dict] | None = None,
                 clock_us: Callable[[], int] = monotonic_us):
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", run) or not re.fullmatch(r"[0-9]{8}T[0-9]{12}Z", drive):
            raise ValueError("Expected a run name and one UTC drive ID")
        if type(max_age_ms) is not int or max_age_ms <= 0:
            raise ValueError("Expected a positive age limit in milliseconds")
        self._utc = datetime.strptime(drive, "%Y%m%dT%H%M%S%fZ").replace(tzinfo=timezone.utc)
        self.path = Path(runs).resolve() / run / "drives" / drive / "drive.jsonl"
        self.run, self.drive = run, drive
        self._max_age, self._clock, self._project = max_age_ms * 1000, clock_us, project
        self._stream = None
        self._started_us = None
        self._linked = self.closed = False
        self.last_tick = self.last_host_us = self.rejected = 0
        self.status = "waiting"

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self, reason: str = "closed") -> None:
        if not self.closed:
            self.closed, self.status = True, reason
            if self._stream is not None:
                self._stream.close()

    def _open(self) -> None:
        if self.path.resolve(strict=True) != self.path or not stat.S_ISREG(self.path.lstat().st_mode):
            raise ValueError("Expected a regular drive file without symlinks")
        self._stream = open(self.path, "rb", opener=lambda p, flags:
                            os.open(p, flags | os.O_NOFOLLOW | os.O_NONBLOCK))

    def _state(self, row: dict, now: int) -> tuple[dict, dict | None]:
        tick, host, stamp = row["tick"], row["host_us"], row["us"]
        if (any(type(n) is not int for n in (tick, host, stamp, row["input_id"]))
                or tick <= self.last_tick or row["input_id"] < 0
                or not self._started_us <= host <= stamp <= now or host <= self.last_host_us):
            raise ValueError("Invalid or repeated model tick")
        car = row["car"]
        if (any(not isinstance(row[k], dict) for k in ("world", "car", "inputs", "lamps", "trip"))
                or row["world"].get("source") != "SIMULATED"
                or row.get("source", "SIMULATED") != "SIMULATED"
                or row.get("run", self.run) != self.run or row.get("drive", self.drive) != self.drive
                or type(car["speed_kmh"]) not in (int, float) or car["speed_kmh"] < 0
                or type(car["tach_rpm"]) is not int or car["tach_rpm"] < 0
                or type(car["ignition"]) is not bool or car["selector"] not in ("P", "R", "N", "D", "S")
                or type(car["gear"]) is not int or not -1 <= car["gear"] <= 7):
            raise ValueError("Invalid road state")
        values = self._project(row) if self._project is not None else None
        self.last_tick, self.last_host_us = tick, host
        return row, values

    def _read(self, size: int, now: int):
        latest = None
        while (remaining := size - self._stream.tell()) > 0:
            line = self._stream.readline(min(remaining, 65537))
            if not line or len(line) > 65536:
                return self.close("invalid_file")
            if not line.endswith(b"\n"):
                self._stream.seek(-len(line), os.SEEK_CUR)
                break
            try:
                row = json.loads(line.decode("utf-8"), parse_constant=_finite,
                                 parse_float=_finite, object_pairs_hook=_unique)
                kind = row["type"]
                if self._started_us is None:
                    if (kind != "start" or type(row["format"]) is not int or row["format"] != 1
                            or row["source"] != "SIMULATED" or row["offline"] is not False
                            or datetime.fromisoformat(row["utc"]) != self._utc
                            or type(row["us"]) is not int or row["us"] <= 0):
                        return self.close("invalid_header")
                    self._started_us = row["us"]
                elif kind == "end":
                    return self.close("end")
                elif kind == "start":
                    return self.close("restarted")
                elif kind == "link":
                    if row.get("drive") != self.drive or row.get("run") not in (None, self.run):
                        return self.close("wrong_session")
                    self._linked = row.get("run") == self.run
                    if not self._linked:
                        latest = None
                elif kind == "state" and self._linked:
                    latest = self._state(row, now)
            except (ValueError, KeyError, TypeError, RecursionError, OverflowError):
                if self._started_us is None:
                    return self.close("invalid_header")
                self.rejected += 1
        return latest

    def poll(self) -> Sample | None:
        """Drain one file-size snapshot. An end record cancels even a fresh state."""
        if self.closed:
            return None
        try:
            if self._stream is None:
                self._open()
            info = os.fstat(self._stream.fileno())
            if not os.path.samestat(info, self.path.lstat()) or not stat.S_ISREG(info.st_mode):
                return self.close("replaced")
            if info.st_size < self._stream.tell():
                return self.close("truncated")
            latest = self._read(info.st_size, self._clock())
            if self.closed:
                return None
            after = self.path.lstat()
            if not os.path.samestat(info, after) or after.st_size < info.st_size:
                return self.close("changed")
        except FileNotFoundError:
            if self._stream is not None:
                self.close("removed")
            return None
        except (OSError, RuntimeError, ValueError):
            return self.close("invalid_file")
        age = self._clock() - self.last_host_us
        if not self._linked or not self.last_tick:
            self.status = "waiting"
        elif not 0 <= age <= self._max_age:
            self.status = "stale"
        elif latest is None:
            self.status = "unchanged"
        else:
            self.status = "fresh"
            return Sample(self.run, self.drive, self.last_tick, self.last_host_us, age, *latest)
        return None
