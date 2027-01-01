"""Deterministic, offline vehicle state. All loads and powertrain maps are synthetic.

No movement or control is sent to a device. Simulation time is integer milliseconds.
H01/H02 specify the powertrain, H03 the fuel balance and H04 thermal lag.
"""
from dataclasses import dataclass, field, replace
from math import exp, expm1
from sys import float_info

if __package__:
    from . import propulsion, vehicle
else:
    import propulsion
    import vehicle


STEP_MS = 25
CAPACITY_L = 50.0
RESERVE_L = 5.0


def _check_temperature(value: float) -> None:
    if type(value) not in (int, float) or not -273.15 <= value <= float_info.max:
        raise ValueError("Temperature must be finite and at least -273.15 °C")


@dataclass(frozen=True, slots=True)
class Temperatures:
    coolant_c: float
    oil_c: float
    ambient_c: float
    source: str = field(default="SIMULATED", init=False)

    def __post_init__(self) -> None:
        for value in (self.coolant_c, self.oil_c, self.ambient_c):
            _check_temperature(value)

    @classmethod
    def cold(cls, ambient_c: float = 20.0) -> "Temperatures":
        """Start a new cold trip. Keep the existing state across restarts."""
        return cls(ambient_c, ambient_c, ambient_c)


def _approach(current: float, target: float, dt_s: float, tau_s: float) -> float:
    # Preserve both the small initial increment and the late residual.
    ratio = dt_s / tau_s
    if ratio < 1:
        return current + (target - current) * -expm1(-ratio)
    return target + (current - target) * exp(-ratio)


def thermal_step(state: Temperatures, dt_s: float, *, engine_running: bool,
                 load: float, ambient_c: float) -> Temperatures:
    """Advance one constant-input interval of elapsed simulation time.

    H5 load is wheel power in kW divided by 20 and limited to [0, 1].
    Zero load with the engine running means idle. When parked with the
    engine off, use zero load. Ambient is a prescribed outside temperature,
    without sensor filtering. Split intervals at input changes. A zero time
    step pauses the simulation, including the outside sample.
    """
    if not isinstance(state, Temperatures):
        raise ValueError("A previous temperature state is required")
    if type(dt_s) not in (int, float) or not 0 <= dt_s <= float_info.max:
        raise ValueError("Elapsed seconds must be finite and nonnegative")
    if type(engine_running) is not bool:
        raise ValueError("Engine state must be a boolean")
    if type(load) not in (int, float) or not 0 <= load <= 1:
        raise ValueError("Thermal load must be in [0, 1]")
    if not engine_running and load != 0:
        raise ValueError("Engine-off load must be zero")
    _check_temperature(ambient_c)
    if dt_s == 0:
        return state
    if engine_running:
        coolant_target, coolant_tau = 85 + 5 * load, 420 - 180 * load
        oil_target, oil_tau = 80 + 25 * load, 840 - 360 * load
    else:
        coolant_target, coolant_tau = ambient_c, 1800
        oil_target, oil_tau = ambient_c, 3600
    return Temperatures(
        _approach(state.coolant_c, coolant_target, dt_s, coolant_tau),
        _approach(state.oil_c, oil_target, dt_s, oil_tau),
        ambient_c,
    )


@dataclass(frozen=True, slots=True)
class Driver:
    ignition: bool = False
    selector: str = "P"
    throttle: float = 0.0
    brake: float = 0.0
    drive_mode: str = "auto"
    grade_pct: float = 0.0
    ambient_c: float = 20.0

    def __post_init__(self):
        if type(self.ignition) is not bool or self.selector not in ("P", "R", "N", "D", "S"):
            raise ValueError("Invalid ignition or selector")
        if type(self.drive_mode) is not str or self.drive_mode not in propulsion._PEDAL_GAIN:
            raise ValueError("Unknown drive mode")
        for key, lo, hi in (("throttle", 0, 1), ("brake", 0, 1),
                            ("grade_pct", -30, 30), ("ambient_c", -60, 65)):
            propulsion._bounded(key, getattr(self, key), lo, hi)


@dataclass(frozen=True, slots=True)
class Trip:
    """An immutable trajectory point. Restarting the engine preserves trip counters."""
    temperatures: Temperatures
    initial_l: float
    driver: Driver
    t_ms: int = 0
    speed_kmh: float = 0.0
    direction: int = 0
    gear: int = 0
    tach_rpm: int = 0
    clutch: str = "open"
    distance_km: float = 0.0
    engine_s: float = 0.0
    moving_s: float = 0.0
    burned_l: float = 0.0
    flow_l_h: float = 0.0
    wheel_power_kw: float = 0.0
    empty_at_s: float | None = None

    @classmethod
    def cold(cls, fuel_l: float = vehicle._INITIAL_L, ambient_c: float = 20.0) -> "Trip":
        propulsion._bounded("fuel_l", fuel_l, 0, CAPACITY_L)
        driver = Driver(ambient_c=ambient_c)
        return cls(Temperatures.cold(ambient_c), fuel_l, driver, empty_at_s=0.0 if fuel_l == 0 else None)

    def advance(self, ms: int, inputs: Driver) -> "Trip":
        if type(ms) is not int or not 0 <= ms <= 3_600_000 or ms % STEP_MS:
            raise ValueError("Duration must be a multiple of 25 ms up to 1 h")
        if not isinstance(inputs, Driver):
            raise ValueError("Expected validated driver controls")
        if self.speed_kmh and (inputs.selector == "P" or
                               inputs.selector == "R" and self.direction > 0 or
                               inputs.selector in ("D", "S") and self.direction < 0):
            raise ValueError("Stop before parking or changing direction")
        state = self
        for _ in range(ms // STEP_MS):
            state = state._tick(inputs)
        return state

    def _tick(self, d: Driver) -> "Trip":
        dt = STEP_MS / 1000
        start = self.speed_kmh
        running = d.ignition and self.empty_at_s is None
        throttle = d.throttle if running and not d.brake else 0.0
        selector = d.selector
        direction = self.direction or (-1 if selector == "R" else 1)
        if selector in ("P", "N") or not running:
            gear = 0
        elif selector == "R":
            gear = -1
        else:
            gear = propulsion._automatic(selector, start, self.gear, throttle)

        def motion(speed: float, seconds: float, powered: bool):
            # P locks the wheels. Neutral never initiates a roll from rest.
            hold = selector == "P" or (not speed and (selector == "N" or not powered))
            return propulsion.advance_engine(
                speed, ignition=powered, throttle=throttle, brake=d.brake, gear=gear if powered else 0,
                grade_pct=0.0 if hold else d.grade_pct, drive_mode=d.drive_mode, dt_s=seconds)

        step = motion(start, dt, running)
        temp = self.temperatures
        cold = min(1.0, max(0.0, (80 - temp.coolant_c) / 60))

        def fuel_rate(power_kw):
            return (0.60 + 0.30 * power_kw) * (1 + 0.30 * cold) if running else 0.0

        flow = fuel_rate(step["wheel_power_kw"])
        empty = self.empty_at_s
        remaining = self.initial_l - self.burned_l
        powered_s = dt if running else 0.0
        speed = step["speed_kmh"]
        km = (start + speed) * dt / 7200
        used = flow * dt / 3600
        if running and used >= remaining:
            # Locate the last powered substep. Keep vehicle inertia afterwards.
            left, right = 0.0, dt
            for _ in range(32):
                mid = (left + right) / 2
                fuel = fuel_rate(motion(start, mid, True)["wheel_power_kw"]) * mid / 3600
                if fuel < remaining:
                    left = mid
                else:
                    right = mid
            powered_s = right
            empty = self.t_ms / 1000 + powered_s
            step = motion(start, powered_s, True)
            split = step["speed_kmh"]
            speed = motion(split, dt - powered_s, False)["speed_kmh"]
            km = ((start + split) * powered_s + (split + speed) * (dt - powered_s)) / 7200
            flow = 0.0
        if powered_s:
            temp = thermal_step(temp, powered_s, engine_running=True,
                                load=min(1.0, step["wheel_power_kw"] / 20), ambient_c=d.ambient_c)
        if dt > powered_s:
            temp = thermal_step(temp, dt - powered_s, engine_running=False, load=0, ambient_c=d.ambient_c)
        live = running and empty is None
        box = propulsion.transmission_step(selector, speed, gear, throttle=throttle, ignition=live)
        return replace(self, driver=d, t_ms=self.t_ms + STEP_MS, temperatures=temp, speed_kmh=speed,
                       direction=direction if speed else 0, gear=box["gear"], tach_rpm=box["tach_rpm"],
                       clutch=box["clutch"], distance_km=self.distance_km + km,
                       engine_s=self.engine_s + powered_s, moving_s=self.moving_s + (dt if km else 0),
                       burned_l=self.initial_l if empty is not None else self.burned_l + used,
                       flow_l_h=flow, wheel_power_kw=step["wheel_power_kw"] if live else 0, empty_at_s=empty)

    def snapshot(self) -> dict:
        d = self.driver
        fuel = self.initial_l - self.burned_l
        km = self.distance_km
        remaining = fuel * km / self.burned_l if km >= 1 and self.burned_l > 0 else None
        moving = self.speed_kmh >= vehicle._MIN_INSTANT_KMH
        return dict(source="SIMULATED", t_ms=self.t_ms, t_s=self.t_ms / 1000, ignition=d.ignition,
                    engine_running=bool(self.tach_rpm), speed_kmh=self.speed_kmh, direction=self.direction,
                    tach_rpm=self.tach_rpm, gear=self.gear, selector=d.selector, clutch=self.clutch,
                    throttle=d.throttle, brake=d.brake, drive_mode=d.drive_mode, grade_pct=d.grade_pct,
                    wheel_power_kw=self.wheel_power_kw, fuel_l=fuel, burned_l=self.burned_l,
                    level_percent=100 * fuel / CAPACITY_L, reserve=fuel <= RESERVE_L, empty_at_s=self.empty_at_s,
                    flow_l_h=self.flow_l_h, instant_l_100km=100 * self.flow_l_h / self.speed_kmh if moving else None,
                    mean_l_100km=100 * self.burned_l / km if km else None,
                    range_km=remaining if fuel else 0.0, distance_km=km,
                    engine_s=round(self.engine_s, 9), moving_s=round(self.moving_s, 9),
                    coolant_c=self.temperatures.coolant_c, oil_c=self.temperatures.oil_c,
                    ambient_c=self.temperatures.ambient_c)
