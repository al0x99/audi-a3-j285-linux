"""Read one paired SIMULATED road.py drive for Vehicle.tick. No publisher."""

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from lab.dynamics import STEP_MS
from lab.livi import vss
from lab.livi.drive_tail import DriveTail, Sample, monotonic_us


def vehicle_patch(previous: dict, current: dict) -> dict:
    """Include explicit clears for paths dropped by this Vehicle writer only."""
    return {path: None for path in previous if path not in current} | current


class RoadLive(DriveTail):
    """Poll once per timer. None is temporary unless closed. Never cache a row."""

    def __init__(self, runs: Path, run: str, drive: str, *, max_age_ms: int = 500,
                 clock_us: Callable[[], int] = monotonic_us):
        super().__init__(runs, run, drive, max_age_ms=max_age_ms, clock_us=clock_us,
                         project=vss.signals)
        self._sample = self._input = 0
        self._epoch = self._output_epoch = None

    def _state(self, row: dict, now: int) -> tuple[dict, dict | None]:
        # Check each complete state, even when a poll coalesces several of them.
        car, world = row["car"], row["world"]
        weather, trips = world["weather"], car["trips"]
        if not isinstance(trips, dict):
            raise ValueError("Expected trip counters")
        for part in (row, car, world, weather, row["inputs"], row["lamps"], row["trip"],
                     trips, trips.get("refuel", {}), trips.get("long", {})):
            if (not isinstance(part, dict) or part.get("source", "SIMULATED") != "SIMULATED"
                    or part.get("origin", "SIMULATED") != "SIMULATED" or part.get("sent", False) is not False):
                raise ValueError("Expected local SIMULATED state")

        # vss.signals accepts partial patches. Vehicle.tick and RoadComfort need more.
        if (not {"fuel_l", "range_km", "coolant_c", "oil_c"} <= car.keys()
                or type(car["direction"]) is not int or car["direction"] not in (-1, 0, 1)
                or not {"lights", "left", "right", "high"} <= row["lamps"].keys()
                or not {"brake", "throttle"} <= row["inputs"].keys() or "night" not in weather
                or car["speed_kmh"] > 300 or car["tach_rpm"] > 8000 or not -60 <= car["ambient_c"] <= 65
                or row["trip"] != trips["start"]):
            raise ValueError("Incomplete or inconsistent road state")

        # restart resets both car and world time, but the Hub tick keeps increasing.
        ms = car["t_ms"]
        if (type(ms) is not int or ms <= 0 or ms % STEP_MS or ms > row["tick"] * STEP_MS
                or type(world["t_s"]) not in (int, float) or world["t_s"] != ms / 1000
                or row["input_id"] < self._input):
            raise ValueError("Inconsistent model clock or input sequence")
        epoch = row["tick"] - ms // STEP_MS
        if epoch != self._epoch and epoch < self.last_tick:
            raise ValueError("Restart precedes an already accepted state")
        result = super()._state(row, now)
        self._epoch, self._input = epoch, row["input_id"]
        return result

    def poll(self) -> Sample | None:
        """Return a scenario-compatible state and its prevalidated motion values."""
        sample = super().poll()
        if sample is None:
            return None
        row = sample.state
        source = row["world"]["source"]
        # The log carries pedal requests under inputs. It records no speed target.
        car = dict(row["car"], source=source, throttle=row["inputs"]["throttle"],
                   brake=row["inputs"]["brake"], target_kmh=None)
        state = dict(row, source=source, car=car,
                     scenario="road", run=self.run, drive=self.drive, t_s=row["world"]["t_s"],
                     sample=self._sample, reset=self._epoch != self._output_epoch)
        self._sample += 1
        self._output_epoch = self._epoch
        return replace(sample, state=state)
