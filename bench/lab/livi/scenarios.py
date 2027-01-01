"""SIMULATED drive cycles for the offline Audi road model and LIVI."""

from collections.abc import Iterator
from fractions import Fraction
from math import ceil, isfinite

from lab import road_dynamics, road_world


# Milliseconds within one cycle. Each command changes only the named controls.
# The car owns engine start/stop, direction, shifting, energy and all counters.
_CITY = {
    250: dict(ignition="start", brake=0.35, lights="low"),
    1_000: dict(selector="D", blink="left"),
    1_250: dict(brake=0.0, throttle=0.52),
    4_500: dict(blink=None),
    8_250: dict(throttle=0.09),
    10_500: dict(throttle=0.0),
    11_500: dict(brake=0.48),
    16_500: dict(selector="S", brake=0.0, throttle=0.58),
    19_500: dict(blink="right"),
    21_000: dict(throttle=0.0),
    21_250: dict(brake=0.54),
    23_500: dict(selector="N", blink=None),
    24_500: dict(selector="R"),
    25_000: dict(brake=0.0, throttle=0.21),
    27_000: dict(throttle=0.0, brake=0.32),
    28_000: dict(selector="P"),
    28_500: dict(ignition="off", lights="off"),
    29_500: dict(brake=0.0),
}
_HIGHWAY = {
    250: dict(ignition="start", brake=0.35, lights="low"),
    1_000: dict(selector="S"),
    1_250: dict(brake=0.0, throttle=0.89),
    7_000: dict(blink="left"),
    11_500: dict(selector="D", blink=None),
    12_000: dict(throttle=0.62),
    17_000: dict(throttle=0.36),
    22_500: dict(blink="right"),
    26_000: dict(throttle=0.0),
    28_000: dict(brake=0.44, blink=None),
    37_250: dict(selector="P"),
    38_500: dict(ignition="off", lights="off"),
    39_500: dict(brake=0.0),
}
_CYCLES = {"city": (30_000, _CITY), "highway": (40_000, _HIGHWAY)}


def _cycle(name: str) -> tuple[int, dict]:
    if type(name) is not str or name not in _CYCLES:
        raise ValueError("Expected scenario 'city' or 'highway'")
    return _CYCLES[name]


def commands(name: str) -> Iterator[dict]:
    """Yield the timed control patches of one cycle, including lamp switches."""
    _, plan = _cycle(name)
    for t_ms, patch in plan.items():
        yield dict(t_ms=t_ms, **patch)


def states(name: str, seconds: float, hz: float, *, world=None) -> Iterator[dict]:
    """Yield road snapshots at i/hz in [0, seconds), with no real-time waits.

    The car advances in whole 25 ms steps. Each sample reads the latest tick
    at or before t_s, even when hz is fractional or exceeds the model rate.
    Longer requests repeat the controls without resetting the car.
    """
    period_ms, plan = _cycle(name)
    if type(seconds) not in (int, float) or not isfinite(seconds) or seconds < 0:
        raise ValueError("seconds must be finite and non-negative")
    if type(hz) not in (int, float) or not isfinite(hz) or hz <= 0:
        raise ValueError("hz must be finite and positive")

    # Exact decimal ratios avoid accumulating a floating-point time step.
    rate = Fraction(str(hz))
    count = ceil(Fraction(str(seconds)) * rate)
    step_ms = road_dynamics.STEP_MS
    car = road_dynamics.Car(fuel_l=38.0, ambient_c=20.0, coolant_c=88.0, oil_c=92.0)
    lights, blink, input_id = "off", None, 0
    for sample in range(count):
        numerator = sample * rate.denominator
        tick = numerator * 1000 // (rate.numerator * step_ms)
        while car.t_ms < tick * step_ms:
            car.advance()
            if world is not None:
                world.advance(step_ms / 1000, car.mps * step_ms / 1000, 0)
                world.events.clear()
            patch = plan.get(car.t_ms % period_ms)
            if patch:
                controls = patch.copy()
                lights = controls.pop("lights", lights)
                blink = controls.pop("blink", blink)
                if controls:
                    car.command(controls)
                input_id += 1

        row = state(car, lights, blink, name, sample, numerator / rate.numerator, input_id)
        if world is not None:
            row["world"] = world.snapshot()
        yield row


def state(car, lights, blink, name, sample, t_s, input_id):
    row = car.snapshot()
    return dict(
        type="state", source=row["source"], scenario=name, sample=sample,
        t_s=t_s, tick=car.t_ms // road_dynamics.STEP_MS, input_id=input_id,
        car=row, trip=dict(row["trips"]["start"]),
        inputs=dict(throttle=row["throttle"], brake=row["brake"], steer=0.0),
        blink=blink, lamps=dict(lights=lights, high=False, left=blink == "left", right=blink == "right"),
        world=dict(source="SIMULATED", weather=dict(road_world.WEATHER, traffic=False)),
    )
