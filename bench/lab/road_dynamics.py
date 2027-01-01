"""Deterministic dynamic model of the A3 Sedan 35 TDI S tronic. Every value is SIMULATED.

Car.command() changes controls at the current step and Car.advance() runs fixed
25 ms steps, so the trajectory depends only on the initial state and on the
step at which each command arrives, never on the calling cadence.

Sources. docs/evidence/H2-kinematics.md gives peak torque and power, the ratios
and the nominal wheel, H5-energy.md the road load, fuel and thermal estimates,
docs/phase2/H/H01.md to H04.md their earlier checks. Everything marked ESTIMATE
is a laboratory choice without calibration on a car. There is no odometer: only
resettable trip counters exist.
"""
from bisect import bisect_right
from dataclasses import asdict, dataclass
from math import exp, expm1, hypot, pi, tau


STEP_MS = 25
_DT = STEP_MS / 1000

# H2: published peaks, operating bands, 0GC ratios and 205/55 R16 wheel.
MAX_NM, MAX_W = 360.0, 110_000.0
TORQUE_START_RPM, POWER_END_RPM = 1600, 4200
WHEEL_M = pi * 0.6319
RATIOS = (3.579 * 4.167, 2.750 * 3.125, 1.677 * 3.125, 0.889 * 4.167,
          0.677 * 4.167, 0.722 * 3.125, 0.561 * 3.125)
REVERSE_RATIO = 2.900 * 4.167

# H5 ESTIMATES: road load, fuel flow and tank.
MASS_KG, ROLL_N, DRAG_N_PER_MPS2 = 1500.0, 150.0, 0.40
CAPACITY_L, RESERVE_L, INITIAL_L = 50.0, 5.0, 25.0
IDLE_RPM = 820
AMBIENT_C = 20.0
MIN_INSTANT_KMH = 5

# H01 and H02 ESTIMATES: driveline. SHIFTS_KMH is the light throttle map.
EFFICIENCY, ENGINE_DRAG_NM, BRAKE_MPS2 = 0.90, 15.0, 8.0
LIMIT_RPM, FULL_SHIFT_RPM, KICKDOWN_RPM = 4500, 4100, 3300
SHIFTS_KMH = (21, 39, 59, 78, 99, 114)
HYSTERESIS_KMH = 5.0
REVERSE_LIMIT_KMH = 40.0
PEDAL_GAIN = {"efficiency": -0.5, "comfort": -0.25, "auto": 0.0, "individual": 0.0, "dynamic": 0.5}

# ESTIMATES introduced with the integrated model. Traction and torque build-up
# are chosen to land near the 8.1 to 8.4 s published for 0-100 km/h in H2.
TRACTION_N, TORQUE_TAU_S = 6400.0, 0.35
UPSHIFT_MS, DOWNSHIFT_MS, SHIFT_PAUSE_MS, SHIFT_TORQUE = 200, 350, 400, 0.8
CRANK_MS, CRANK_RPM, RESTART_MS = 700, 250, 350
LAUNCH_RPM, FREE_RPM, RPM_TAU_S = 900.0, 3000.0, 0.20
CREEP_N = 900.0
FUEL_CUT_RPM = 1100
STOP_DELAY_MS, STOP_MIN_COOLANT_C = 1000, 50
AVERAGE_L_100KM, AVERAGE_KM = 5.5, 30.0
TRIPS = ("start", "refuel", "long")
SELECTORS = ("P", "R", "N", "D", "S")


def _number(name, value, low, high):
    if type(value) not in (int, float) or not low <= value <= high:
        raise ValueError(f"{name} must be a number in {low}..{high}")
    return float(value)


def coupled_rpm(speed_kmh, ratio):
    return speed_kmh * 1000 * ratio / (60 * WHEEL_M)


def road_load_n(mps):
    return ROLL_N + DRAG_N_PER_MPS2 * mps**2


def fuel_flow(wheel_kw, coolant_c):
    """L/h with the engine running. Cold running costs up to 30% more."""
    return (0.60 + 0.30 * wheel_kw) * (1 + 0.30 * min(1.0, max(0.0, (80 - coolant_c) / 60)))


def _approach(current, target, dt_s, tau_s):
    # Preserve both the small initial increment and the late residual.
    ratio = dt_s / tau_s
    if ratio < 1:
        return current + (target - current) * -expm1(-ratio)
    return target + (current - target) * exp(-ratio)


def thermal_step(coolant_c, oil_c, dt_s, *, running, load, ambient_c):
    """Advance coolant and engine oil over one interval of constant load in 0..1."""
    if running:
        return (_approach(coolant_c, 85 + 5 * load, dt_s, 420 - 180 * load),
                _approach(oil_c, 80 + 25 * load, dt_s, 840 - 360 * load))
    return _approach(coolant_c, ambient_c, dt_s, 1800), _approach(oil_c, ambient_c, dt_s, 3600)


def shift_speeds(selector, throttle):
    """Upshift and downshift speeds between each pair of gears.

    Up to 35% pedal they are the H02 map with its 5 km/h hysteresis. Towards
    full pedal they grow to fixed engine speeds, further apart to avoid hunting.
    """
    load = max(0.0, (throttle - 0.35) / 0.65)
    pairs = []
    for low, ratio in zip(SHIFTS_KMH, RATIOS):
        full, kickdown = (rpm * 60 * WHEEL_M / (1000 * ratio) for rpm in (FULL_SHIFT_RPM, KICKDOWN_RPM))
        up = min(full, low * (1.25 if selector == "S" else 1.0))
        pairs.append((up + (full - up) * load, up - HYSTERESIS_KMH + (kickdown - up + HYSTERESIS_KMH) * load))
    return pairs


def light_gear(speed_kmh):
    """The gear of the light throttle map, without memory of the previous one."""
    return bisect_right(SHIFTS_KMH, speed_kmh) + 1


@dataclass(slots=True)
class Counter:
    distance_km: float = 0.0
    seconds: float = 0.0
    fuel_l: float = 0.0

    def report(self):
        km, s = self.distance_km, self.seconds
        return dict(distance_km=km, time_s=round(s, 3), fuel_l=self.fuel_l,
                    mean_kmh=3600 * km / s if s and km else None,
                    mean_l_100km=100 * self.fuel_l / km if km >= 0.1 else None)


class Car:
    """One car. Positive speed is forward, positive grade climbs in that direction."""

    CONTROLS = ("ignition", "selector", "throttle", "brake", "target_kmh", "drive_mode", "grade_pct",
                "ambient_c", "start_stop", "refuel_l", "reset_trip")

    def __init__(self, *, fuel_l=INITIAL_L, ambient_c=AMBIENT_C, coolant_c=None, oil_c=None):
        self.initial = dict(fuel_l=_number("fuel_l", fuel_l, 0, CAPACITY_L),
                            ambient_c=_number("ambient_c", ambient_c, -40, 60))
        for name, value in (("coolant_c", coolant_c), ("oil_c", oil_c)):
            self.initial[name] = self.initial["ambient_c"] if value is None else _number(name, value, -40, 140)
        self.t_ms = 0
        self.ignition = False
        self.engine = "off"  # off, cranking, running, stopped (by start and stop)
        self.selector, self.drive_mode, self.start_stop = "P", "auto", True
        self.throttle = self.brake = self.grade_pct = 0.0
        self.target_kmh, self.trim = None, 0.0
        self.fuel_l, self.ambient_c = self.initial["fuel_l"], self.initial["ambient_c"]
        self.coolant_c, self.oil_c = self.initial["coolant_c"], self.initial["oil_c"]
        self.mps = self.rpm = self.torque = 0.0
        self.gear, self.next_gear = 0, 0
        self.shift_ms = self.pause_ms = self.crank_ms = self.still_ms = 0
        self.shift_from = 0.0
        self.clutch = "open"
        self.wheel_kw = self.flow_l_h = 0.0
        self.trips = {name: Counter() for name in TRIPS}
        # Distance weighted average that drives the range. The seed is an ESTIMATE.
        self.average_l, self.average_km = AVERAGE_L_100KM * AVERAGE_KM / 100, AVERAGE_KM

    @property
    def speed_kmh(self):
        return abs(self.mps) * 3.6

    # Commands ---------------------------------------------------------------

    def command(self, request):
        """Validate the whole request first, then apply it at the current step."""
        if not isinstance(request, dict) or not request or set(request) - set(self.CONTROLS):
            raise ValueError("Expected known vehicle controls")
        new = {}
        for name, low, high in (("throttle", 0, 1), ("brake", 0, 1), ("grade_pct", -30, 30),
                                ("ambient_c", -40, 60), ("refuel_l", 0, CAPACITY_L)):
            if name in request:
                new[name] = _number(name, request[name], low, high)
        if request.get("target_kmh") is not None:
            new["target_kmh"] = _number("target_kmh", request["target_kmh"], 0, 230)
        elif "target_kmh" in request:
            new["target_kmh"] = None
        for name, choices in (("drive_mode", PEDAL_GAIN), ("selector", SELECTORS),
                              ("ignition", ("off", "on", "start")), ("reset_trip", TRIPS)):
            if name in request:
                if type(request[name]) is not str or request[name] not in choices:
                    raise ValueError(f"Unknown {name}")
                new[name] = request[name]
        if "start_stop" in request:
            if type(request["start_stop"]) is not bool:
                raise ValueError("start_stop must be a boolean")
            new["start_stop"] = request["start_stop"]
        if new.get("target_kmh") is not None and {"throttle", "brake"} & set(new):
            raise ValueError("Use either the pedals or the speed assistant")

        key, kmh = new.get("ignition"), self.mps * 3.6
        ignition = self.ignition if key is None else key != "off"
        held = new.get("brake", self.brake) >= 0.1
        selector = new.get("selector", self.selector)
        if new.get("target_kmh") is not None and (selector not in ("D", "S") or not ignition):
            raise ValueError("The speed assistant needs ignition and D or S")
        if key == "start":
            if self.engine in ("off", "stopped"):
                if not held or self.selector not in ("P", "N"):
                    raise ValueError("Start needs the brake and P or N")
                if not self.fuel_l:
                    raise ValueError("The tank is empty")
        if selector != self.selector:
            if not ignition:
                raise ValueError("The selector needs ignition")
            if self.selector == "P" and not held:
                raise ValueError("Leaving P needs the brake")
            if selector == "P" and abs(kmh) > 1:
                raise ValueError("Stop before selecting P")
            if selector == "R" and kmh > 5 or selector in ("D", "S") and kmh < -5:
                raise ValueError("Stop before changing direction")

        for name in ("throttle", "brake", "grade_pct", "ambient_c", "drive_mode", "start_stop"):
            if name in new:
                setattr(self, name, new[name])
        if "target_kmh" in new:
            self.target_kmh = new["target_kmh"]
        elif {"throttle", "brake"} & set(new):
            self.target_kmh = None
        if selector != self.selector:
            self.selector = selector
            self.gear = self.next_gear = {"R": -1, "D": 1, "S": 1}.get(selector, 0)
            if self.gear == 1:
                self.gear = self.next_gear = self._gear_for(self.throttle)
            self.shift_ms = 0
            if selector not in ("D", "S"):
                self.target_kmh = None
        if key is not None:
            self._key(key)
        if new.get("refuel_l"):
            self.fuel_l = min(CAPACITY_L, self.fuel_l + new["refuel_l"])
            self.trips["refuel"] = Counter()
        if "reset_trip" in new:
            self.trips[new["reset_trip"]] = Counter()

    def _key(self, key):
        if key == "off":
            self.ignition, self.engine, self.target_kmh = False, "off", None
            self.throttle = 0.0
            # The electric selector falls back to P at rest, otherwise to N.
            self.selector = "P" if abs(self.mps) < 0.3 else "N"
            self.gear = self.next_gear = self.shift_ms = 0
        else:
            self.ignition = True
            if key == "start" and self.engine in ("off", "stopped"):
                self._crank(CRANK_MS)

    def _crank(self, ms):
        self.engine, self.crank_ms = "cranking", ms

    # Fixed step -------------------------------------------------------------

    def advance(self, steps=1):
        if type(steps) is not int or steps < 0:
            raise ValueError("Expected a whole number of steps")
        for _ in range(steps):
            self._step()

    def _gear_for(self, throttle):
        pairs, kmh = shift_speeds(self.selector, throttle), self.speed_kmh
        gear = max(1, self.gear)
        while gear < len(RATIOS) and kmh >= pairs[gear - 1][0]:
            gear += 1
        while gear > 1 and kmh <= pairs[gear - 2][1]:
            gear -= 1
        return gear

    def _resistance(self):
        grade = 9.80665 * MASS_KG * self.grade_pct / hypot(100, self.grade_pct)
        return road_load_n(self.mps), grade

    def _available(self):
        """Peak force at the wheels in the engaged gear with the clutch closed or slipping."""
        ratio = self._ratio(self.gear)
        rpm = max(IDLE_RPM, coupled_rpm(self.speed_kmh, ratio), self.rpm)
        torque = min(MAX_NM * min(1.0, rpm / TORQUE_START_RPM), MAX_W * 60 / (tau * rpm))
        taper = max(0.0, min(1.0, (LIMIT_RPM - rpm) / (LIMIT_RPM - POWER_END_RPM)))
        return taper * min(TRACTION_N, torque * ratio * tau / WHEEL_M * EFFICIENCY)

    @staticmethod
    def _ratio(gear):
        return REVERSE_RATIO if gear < 0 else RATIOS[gear - 1] if gear else 0.0

    def _pedals(self):
        """Throttle and brake after the speed assistant, a deterministic virtual driver."""
        if self.target_kmh is None:
            return self.throttle, self.brake
        error = self.target_kmh - self.mps * 3.6
        if self.target_kmh == 0 and abs(self.mps) < 0.3:
            return 0.0, 0.3
        strong = 2.2 if self.drive_mode == "dynamic" else 1.0 if self.drive_mode == "efficiency" else 1.5
        roll, grade = self._resistance()
        force = MASS_KG * max(-1.8, min(strong, 0.25 * error + self.trim)) + roll + grade
        if force >= 0:
            demand = min(1.0, force / max(1.0, self._available()))
            # Invert the pedal curve demand = p (1 + g (1 - p)).
            gain = PEDAL_GAIN[self.drive_mode]
            if gain:
                root = (1 + gain)**2 - 4 * gain * demand
                demand = ((1 + gain) - max(0.0, root)**0.5) / (2 * gain)
            return min(1.0, max(0.0, demand)), 0.0
        # Overrun may be enough. Leave a small dead band before the brake.
        return 0.0, min(1.0, max(0.0, -force / MASS_KG - 0.15) / BRAKE_MPS2)

    def _engine_state(self, throttle, brake):
        if self.engine == "cranking":
            self.crank_ms -= STEP_MS
            if self.crank_ms <= 0:
                self.engine = "running"
        elif self.engine == "running":
            self.still_ms = self.still_ms + STEP_MS if not self.mps and brake >= 0.1 and not throttle else 0
            if (self.start_stop and self.still_ms >= STOP_DELAY_MS and self.selector in ("D", "S")
                    and self.coolant_c >= STOP_MIN_COOLANT_C):
                self.engine = "stopped"
        elif self.engine == "stopped" and (brake < 0.05 or throttle or self.selector == "R" or not self.start_stop):
            self._crank(RESTART_MS)
        if not self.fuel_l and self.engine != "off":
            self.engine = "off"

    def _shift(self, throttle):
        if self.shift_ms:
            self.shift_ms -= STEP_MS
            if self.shift_ms <= 0:
                self.shift_ms, self.gear, self.pause_ms = 0, self.next_gear, SHIFT_PAUSE_MS
            return
        self.pause_ms = max(0, self.pause_ms - STEP_MS)
        if self.selector not in ("D", "S"):
            return
        want = self._gear_for(throttle)
        if want == self.gear or self.pause_ms and want > self.gear:
            return
        if self.engine != "running" or self.speed_kmh < 1:
            self.gear = self.next_gear = want  # No torque to hand over.
            return
        self.next_gear = self.gear + (1 if want > self.gear else -1)
        self.shift_ms = UPSHIFT_MS if want > self.gear else DOWNSHIFT_MS
        self.shift_from = self.rpm

    def _step(self):
        near = self.target_kmh is not None and abs(self.target_kmh - self.mps * 3.6) < 5
        self.trim = max(-0.5, min(0.5, self.trim + 0.05 * _DT * (self.target_kmh - self.mps * 3.6))) if near else 0.0
        throttle, brake = self._pedals()
        self._engine_state(throttle, brake)
        running = self.engine == "running"
        self._shift(throttle)
        kmh, gear = self.speed_kmh, self.gear
        ratio = self._ratio(gear)
        coupled = coupled_rpm(kmh, ratio)
        backwards = gear and self.mps * gear < 0
        demand = 0.0
        if running and not brake:
            demand = throttle * (1 + PEDAL_GAIN[self.drive_mode] * (1 - throttle))
        self.torque = _approach(self.torque, demand, _DT, TORQUE_TAU_S) if demand > self.torque else demand

        # Engine side force. The clutch slips until the launch speed is reached.
        slip = bool(gear) and (backwards or coupled < IDLE_RPM + LAUNCH_RPM * self.torque)
        drive = 0.0
        if running and gear:
            drive = self.torque * self._available()
            if not slip and self.torque < 1:
                drag = min(1.0, max(0.0, (coupled - IDLE_RPM) / (TORQUE_START_RPM - IDLE_RPM)))
                drive -= (1 - self.torque) * drag * ENGINE_DRAG_NM * ratio * tau / WHEEL_M
            if not brake and not throttle and coupled < IDLE_RPM:
                drive = max(drive, CREEP_N * (1 - coupled / IDLE_RPM))
            if self.shift_ms:
                drive *= SHIFT_TORQUE
            if gear < 0 and kmh >= REVERSE_LIMIT_KMH:
                drive = min(0.0, drive)
        self._move(drive if gear >= 0 else -drive, brake, running)

        # Engine speed follows the wheels, the launch clutch or the free throttle.
        if self.engine == "cranking":
            target = CRANK_RPM
        elif not running:
            target = 0.0
        elif not gear:
            target = IDLE_RPM + throttle * FREE_RPM
        elif self.shift_ms:
            total = UPSHIFT_MS if self.next_gear > gear else DOWNSHIFT_MS
            after = coupled_rpm(self.speed_kmh, self._ratio(self.next_gear))
            target = after + (self.shift_from - after) * self.shift_ms / total
        else:
            target = IDLE_RPM + LAUNCH_RPM * self.torque if slip else coupled_rpm(self.speed_kmh, ratio)
        locked = running and gear and not slip
        self.rpm = max(IDLE_RPM, target) if locked else _approach(self.rpm, target, _DT, RPM_TAU_S)
        if not target and self.rpm < 40:
            self.rpm = 0.0
        self.clutch = "open" if not gear or not self.mps else "slipping" if slip else "engaged"

        self.wheel_kw = max(0.0, min(drive * abs(self.mps), MAX_W * EFFICIENCY)) / 1000 if running else 0.0
        self._account(running, locked and not self.torque and self.rpm > FUEL_CUT_RPM)
        self.t_ms += STEP_MS

    def _move(self, drive, brake, running):
        roll, grade = self._resistance()
        hold = brake * BRAKE_MPS2 * MASS_KG + roll
        # P locks the wheels. D and S hold the car on a hill like the original brake assistant.
        push = drive - grade
        if self.selector == "P":
            self.mps = 0.0
            return
        if not self.mps:
            if abs(push) <= hold or running and self.gear and push * self.gear < 0:
                return
            direction = 1.0 if push > 0 else -1.0
        else:
            direction = 1.0 if self.mps > 0 else -1.0
        after = self.mps + (push - direction * hold) / MASS_KG * _DT
        self.mps = 0.0 if after * direction < 0 else after

    def _account(self, running, cut):
        km = abs(self.mps) * _DT / 1000
        self.flow_l_h = fuel_flow(self.wheel_kw, self.coolant_c) if running and not cut else 0.0
        used = min(self.fuel_l, self.flow_l_h * _DT / 3600)
        self.fuel_l -= used
        self.coolant_c, self.oil_c = thermal_step(
            self.coolant_c, self.oil_c, _DT, running=running, load=min(1.0, self.wheel_kw / 20),
            ambient_c=self.ambient_c)
        fade = exp(-km / AVERAGE_KM)
        self.average_l = self.average_l * fade + used
        self.average_km = self.average_km * fade + km
        for trip in self.trips.values():
            trip.distance_km += km
            trip.fuel_l += used
            if self.ignition:
                trip.seconds += _DT

    # Readout ----------------------------------------------------------------

    def snapshot(self):
        throttle, brake = self._pedals()
        kmh, average = self.speed_kmh, 100 * self.average_l / self.average_km
        return dict(
            source="SIMULATED", t_ms=self.t_ms, t_s=self.t_ms / 1000, ignition=self.ignition,
            engine=self.engine, speed_kmh=kmh, direction=(self.mps > 0) - (self.mps < 0),
            tach_rpm=round(self.rpm), gear=self.gear, next_gear=self.next_gear, shifting=bool(self.shift_ms),
            selector=self.selector, clutch=self.clutch, throttle=throttle, brake=brake,
            target_kmh=self.target_kmh, drive_mode=self.drive_mode, start_stop=self.start_stop,
            grade_pct=self.grade_pct, wheel_power_kw=self.wheel_kw, fuel_l=self.fuel_l,
            level_percent=100 * self.fuel_l / CAPACITY_L, reserve=self.fuel_l <= RESERVE_L,
            flow_l_h=self.flow_l_h, instant_l_100km=100 * self.flow_l_h / kmh if kmh >= MIN_INSTANT_KMH else None,
            average_l_100km=average, range_km=100 * self.fuel_l / average,
            ambient_c=self.ambient_c, coolant_c=self.coolant_c, oil_c=self.oil_c,
            trips={name: trip.report() for name, trip in self.trips.items()})

    def state(self):
        """Every number that decides the future, for exact comparisons."""
        return {k: ({n: asdict(t) for n, t in v.items()} if k == "trips" else v) for k, v in vars(self).items()}
