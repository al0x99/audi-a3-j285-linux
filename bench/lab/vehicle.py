"""Offline A3 Sedan 35 TDI scenarios. All samples are simulated.

See docs/evidence/H1-inputs.md for the PC shift thresholds, H2-kinematics.md
for the assumed 0GC gearing and nominal 205/55 R16 wheel, and H4-signals.md
for the 820 rpm idle example. Shifts are instantaneous. The clutch can slip
at launch and opens at a stop (gear 0). No shift transients are fitted to P57.

H5-energy.md supplies the flat-road model and the two 30-minute trips.
Speed is prescribed. Braking costs idle fuel, with no regeneration or fuel
cut. All three profiles fit in the initial 25 L. These are synthetic loads
and temperatures, without calibration to a car or a cluster.
"""
import argparse
from bisect import bisect_right
from dataclasses import dataclass
import json
import math
import sys


# Each segment gives its duration in seconds, final km/h and ignition state.
# B and C also supply the historical one-second samples used by lab/drive.py.
_PROFILES = {
    "A": ((5, 0, False), (30, 0, True), (5, 0, False)),
    "B": ((30, 0, True), (15, 48, True), (30, 48, True), (15, 0, True)) * 20,
    "C": ((30, 0, True), (30, 115, True), (1740, 115, True)),
}
_TICK_S = 0.25
_TIME_DECIMALS = 12
_HALF_TIME_UNIT_S = 0.5 * 10**(-_TIME_DECIMALS)
_AMBIENT_C = 20.0
_INITIAL_L = 25.0
_IDLE_RPM = 820
_WHEEL_M = math.pi * 0.6319
_SHIFTS_KMH = (21, 39, 59, 78, 99, 114)
_MIN_INSTANT_KMH = 5
_SPEED_THRESHOLDS = (_MIN_INSTANT_KMH, *_SHIFTS_KMH)
_RATIOS = (3.579 * 4.167, 2.750 * 3.125, 1.677 * 3.125, 0.889 * 4.167,
           0.677 * 4.167, 0.722 * 3.125, 0.561 * 3.125)


def _driveline(speed_kmh: float, ignition: bool) -> tuple[int, int]:
    if not ignition or speed_kmh == 0:
        return 0, _IDLE_RPM if ignition else 0
    index = bisect_right(_SHIFTS_KMH, speed_kmh)
    rpm = speed_kmh * 1000 * _RATIOS[index] / (60 * _WHEEL_M)
    return index + 1, max(_IDLE_RPM, round(rpm))


@dataclass(frozen=True)
class _Trip:
    speed_integral: float = 0.0  # (km/h) * s, converted once at readout
    burned_l: float = 0.0
    coolant_c: float = _AMBIENT_C
    oil_c: float = _AMBIENT_C

    def demand(self, speed_kmh: float, slope_kmh_s: float, ignition: bool) -> tuple[float, float]:
        """Return thermal load and fuel flow in L/h."""
        if not ignition:
            return 0.0, 0.0
        v = speed_kmh / 3.6
        a = slope_kmh_s / 3.6
        power_kw = v * max(0.0, 150 + 0.40 * v**2 + 1500 * a) / 1000
        cold = min(1.0, max(0.0, (80 - self.coolant_c) / 60))
        return min(1.0, power_kw / 20), (0.60 + 0.30 * power_kw) * (1 + 0.30 * cold)

    def advance(self, dt: float, speed_kmh: float, slope_kmh_s: float, ignition: bool) -> "_Trip":
        if dt == 0:
            return self
        mean_kmh = speed_kmh + slope_kmh_s * dt / 2
        load, flow = self.demand(mean_kmh, slope_kmh_s, ignition)
        if ignition:
            coolant_target, coolant_tau = 85 + 5 * load, 420 - 180 * load
            oil_target, oil_tau = 80 + 25 * load, 840 - 360 * load
        else:
            coolant_target, coolant_tau = _AMBIENT_C, 1800
            oil_target, oil_tau = _AMBIENT_C, 3600
        return _Trip(
            self.speed_integral + mean_kmh * dt,
            self.burned_l + flow * dt / 3600,
            self.coolant_c + (coolant_target - self.coolant_c) * (1 - math.exp(-dt / coolant_tau)),
            self.oil_c + (oil_target - self.oil_c) * (1 - math.exp(-dt / oil_tau)),
        )

    def sample(self, t_s: float, speed_kmh: float, slope_kmh_s: float, ignition: bool) -> dict:
        # Keep display rounding unless it changes a discrete state. A crossing
        # within half a unit of the elapsed clock belongs to this sample.
        rounded = round(speed_kmh, 9)
        false_stop = rounded == 0 < speed_kmh
        rounds_up = rounded > speed_kmh and rounded in _SPEED_THRESHOLDS
        tolerance_kmh = abs(slope_kmh_s) * _HALF_TIME_UNIT_S
        if not (false_stop or rounds_up) or abs(rounded - speed_kmh) <= tolerance_kmh:
            speed_kmh = rounded
        gear, rpm = _driveline(speed_kmh, ignition)
        _, flow = self.demand(speed_kmh, slope_kmh_s, ignition)
        fuel = _INITIAL_L - self.burned_l
        km = self.speed_integral / 3600
        return {
            "t_s": t_s, "source": "SIMULATED", "ignition": ignition,
            "speed_kmh": speed_kmh, "tach_rpm": rpm, "gear": gear,
            "ambient_c": _AMBIENT_C, "coolant_c": self.coolant_c, "oil_c": self.oil_c,
            "fuel_l": fuel,
            "range_km": fuel * km / self.burned_l if km >= 1 and self.burned_l > 0 else None,
            "instant_l_100km": 100 * flow / speed_kmh if speed_kmh >= _MIN_INSTANT_KMH else None,
            "mean_l_100km": 100 * self.burned_l / km if km > 0 else None,
        }


def scenario(name: str, step_s: float = 1.0) -> list[dict]:
    """Sample A (ignition), B (city) or C (motorway) in elapsed seconds.

    Include both endpoints even for a fractional last interval. The in-memory
    list is limited to 200001 samples. Below 5 km/h, idle fuel counts toward
    the trip but instantaneous L/100 km is undefined. Trip mean and range
    become available after motion and at 1 km respectively.
    """
    if not isinstance(name, str) or name not in _PROFILES:
        raise ValueError("scenario must be A, B or C")
    return _sample_profile(_PROFILES[name], step_s)


def _sample_profile(profile: tuple[tuple[int, int, bool], ...], step_s: float) -> list[dict]:
    if type(step_s) not in (int, float) or not 0 < step_s < math.inf:
        raise ValueError("step must be a finite positive number of seconds")
    duration = sum(seconds for seconds, _, _ in profile)
    if step_s < duration / 200_000:
        raise ValueError("step would produce more than 200001 samples")

    rows = []
    trip = _Trip()
    t = sample_s = start_kmh = 0.0
    for seconds, end_kmh, ignition in profile:
        slope = (end_kmh - start_kmh) / seconds
        for i in range(int(seconds / _TICK_S)):
            speed = start_kmh + slope * (i * _TICK_S)
            # A partial tick is for observation only. The H5 integration grid
            # stays fixed when a consumer changes the output cadence.
            while sample_s < t + _TICK_S:
                dt = sample_s - t
                observed = trip.advance(dt, speed, slope, ignition)
                rows.append(observed.sample(sample_s, speed + slope * dt, slope, ignition))
                sample_s = round(len(rows) * step_s, _TIME_DECIMALS)
            trip = trip.advance(_TICK_S, speed, slope, ignition)
            t += _TICK_S
        start_kmh = end_kmh
    rows.append(trip.sample(t, start_kmh, 0.0, ignition))
    return rows


def urban_shift_plan() -> dict:
    """Return a model timeline, never a sequence of live instrument or KSS commands."""
    # Two launches at 2 km/h per second. Half-second samples retain integer
    # speeds even one step either side of each shift. Integration stays at 4 Hz.
    segments = ((10, 0), (24, 48), (10, 48), (24, 0), (20, 0),
                (32, 64), (18, 64), (32, 0), (10, 0))
    step_s = 0.5
    states = _sample_profile(tuple((dt, kmh, True) for dt, kmh in segments), step_s)
    previous = 0
    for state in states:
        speed, gear = state["speed_kmh"], state["gear"]
        if (speed != int(speed) or not 0 <= gear <= 7 or (gear == 0) != (speed == 0)
                or abs(gear - previous) > 1):
            raise ValueError(f"Inconsistent urban shift at {state['t_s']} s")
        event = None
        if gear != previous:
            if not previous or not gear:
                event = "launch" if gear else "stop"
            else:
                event = "upshift" if gear > previous else "downshift"
        clutch = "open"
        if gear:
            coupled_rpm = speed * 1000 * _RATIOS[gear - 1] / (60 * _WHEEL_M)
            clutch = "slipping" if coupled_rpm < _IDLE_RPM else "engaged"
        state.update(speed_kmh=int(speed), clutch=clutch, event=event)
        previous = gear

    # Only the three static readings in L115 have a corresponding observation.
    # The other gears and the open clutch at rest are model states only.
    indices = [round(t / step_s) for t in (112, 129, 146)]
    if [(states[i]["speed_kmh"], states[i]["gear"]) for i in indices] != [(48, 3), (64, 4), (48, 3)]:
        raise ValueError("The urban samples no longer match the L115 gear sequence")
    return dict(scenario="urban-shift", source="SIMULATED", offline_only=True, clock="elapsed",
                step_s=step_s, selector="D", states=states,
                static_reference=dict(run="L115", speed_kmh=0, tach_rpm=0,
                                      gears=[3, 4, 3], model_indices=indices))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Print simulated A3 Sedan 35 TDI samples as JSON.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--scenario", choices=_PROFILES)
    mode.add_argument("--plan-only", choices=["urban-shift"], help="Offline gear and instrument timeline")
    parser.add_argument("--step", type=float, help="Scenario sample interval in seconds (default: 1)")
    args = parser.parse_args()
    try:
        if args.plan_only:
            if args.step is not None:
                parser.error("The urban shift plan has a fixed half-second sample interval")
            samples = urban_shift_plan()
        else:
            samples = scenario(args.scenario, 1.0 if args.step is None else args.step)
    except ValueError as error:
        parser.error(str(error))
    json.dump(samples, sys.stdout, allow_nan=False)
    print()
