"""Synthetic H01/H02 drivetrain. Wheel ratios and load estimates are documented in H2 and H5."""

import math

if __package__:
    from . import vehicle
else:
    import vehicle


# H2 lists peak values and the edges of the respective operating bands.
# They constrain the model but do not describe an engine map.
_MAX_NM = 360.0
_MAX_W = 110_000.0
_TORQUE_START_RPM = 1600
_POWER_END_RPM = 4200

# H2 assumes a shared 4/R final drive. The reverse speed envelope is synthetic.
_REVERSE_RATIO = 2.900 * 4.167
_REVERSE_LIMIT_KMH = 40.0
_HYSTERESIS_KMH = 5.0

# Synthetic flat-road parameters shared with the H5 calculation in lab.vehicle.
_MASS_KG = 1500.0
_ROLL_N = 150.0
_DRAG_N_PER_MPS2 = 0.40

# H01 estimates and simulation limits. No calibration to an individual car.
_EFFICIENCY = 0.90
_MAX_TRACTION_N = 7500.0
_ENGINE_DRAG_NM = 15.0
_BRAKE_MPS2 = 8.0
_LIMIT_RPM = 4500
_PEDAL_GAIN = {"efficiency": -0.5, "comfort": -0.25, "auto": 0.0,
               "individual": 0.0, "dynamic": 0.5}
_SUBSTEP_S = 0.025
_SPEED_LIMIT_KMH = 300.0  # Instrument input envelope, not a road speed prediction.


def _bounded(name: str, value: float, low: float, high: float) -> None:
    if type(value) not in (int, float) or not low <= value <= high:
        raise ValueError(f"{name} must be a finite number in [{low}, {high}]")


def advance_engine(speed_kmh: float, *, ignition: bool, throttle: float, brake: float,
                   gear: int, grade_pct: float, drive_mode: str, dt_s: float) -> dict:
    """Return a fresh SIMULATED sample. Feed its unrounded speed into the next call.

    Gear is the available ratio (1..7 forward, -1 reverse, 0 disconnected).
    Select a ratio to launch. Positive grade is uphill along travel. Pedals are in
    [0, 1] and any braking suppresses propulsion. Elapsed time is in [0, 1] s.
    A zero interval samples kinematics only. Wheel power averages positive net
    shaft output over the interval. slope_kmh_s is speed change per second.
    """
    _bounded("speed_kmh", speed_kmh, 0, _SPEED_LIMIT_KMH)
    _bounded("throttle", throttle, 0, 1)
    _bounded("brake", brake, 0, 1)
    _bounded("grade_pct", grade_pct, -30, 30)
    _bounded("dt_s", dt_s, 0, 1)
    if type(ignition) is not bool:
        raise ValueError("ignition must be a boolean")
    if type(gear) is not int or not -1 <= gear <= len(vehicle._RATIOS):
        raise ValueError("gear must be an integer in [-1, 7]")
    if type(drive_mode) is not str or drive_mode not in _PEDAL_GAIN:
        raise ValueError("unknown drive_mode")

    limit = _REVERSE_LIMIT_KMH if gear == -1 else _SPEED_LIMIT_KMH
    if speed_kmh > limit:
        raise ValueError("speed exceeds the reverse model limit")
    ratio = 0.0
    if ignition and gear:
        ratio = _REVERSE_RATIO if gear == -1 else vehicle._RATIOS[gear - 1]
        limit = min(limit, _LIMIT_RPM * 60 * vehicle._WHEEL_M / (1000 * ratio))
        if speed_kmh > limit:
            raise ValueError("gear would overspeed the engine at the initial speed")

    demand = 0.0 if brake else throttle * (1 + _PEDAL_GAIN[drive_mode] * (1 - throttle))
    grade_mps2 = 9.80665 * grade_pct / math.hypot(100, grade_pct)
    leverage = ratio * math.tau / vehicle._WHEEL_M

    def forces(kmh: float) -> tuple[float, float]:
        """Return net acceleration (m/s²) and positive net wheel force (N)."""
        rpm = max(vehicle._IDLE_RPM, kmh * 1000 * ratio / (60 * vehicle._WHEEL_M))
        torque = min(_MAX_NM * min(1.0, rpm / _TORQUE_START_RPM),
                     _MAX_W * 60 / (math.tau * rpm))
        taper = max(0.0, min(1.0, (_LIMIT_RPM - rpm) / (_LIMIT_RPM - _POWER_END_RPM)))
        drive = demand * taper * min(_MAX_TRACTION_N, torque * leverage * _EFFICIENCY)
        coupled = min(1.0, (rpm - vehicle._IDLE_RPM) / (_TORQUE_START_RPM - vehicle._IDLE_RPM))
        overrun = (1 - demand) * coupled * _ENGINE_DRAG_NM * leverage
        wheel = drive - overrun
        road = _ROLL_N + _DRAG_N_PER_MPS2 * (kmh / 3.6) ** 2
        return (wheel - road) / _MASS_KG - grade_mps2 - brake * _BRAKE_MPS2, max(0.0, wheel)

    # Explicit midpoint integration. Never clip the initial speed to fake a downshift.
    start = speed_kmh
    mean_w = 0.0
    if dt_s:
        steps = math.ceil(dt_s / _SUBSTEP_S)
        h = dt_s / steps
        for _ in range(steps):
            a, _ = forces(speed_kmh)
            mid = min(limit, max(0.0, speed_kmh + 1.8 * h * a))
            a, drive_n = forces(mid)
            if speed_kmh + 3.6 * h * a > limit:
                # Discard requested propulsion above the speed envelope.
                excess = a - (limit - speed_kmh) / (3.6 * h)
                drive_n = max(0.0, drive_n - _MASS_KG * excess)
                speed_kmh = limit
            else:
                speed_kmh = max(0.0, speed_kmh + 3.6 * h * a)
            mean_w += drive_n * mid / (3.6 * steps)

    active, clutch, tach = 0, "open", vehicle._IDLE_RPM if ignition else 0
    if ratio and speed_kmh:
        rpm = speed_kmh * 1000 * ratio / (60 * vehicle._WHEEL_M)
        active = gear
        clutch = "slipping" if rpm < vehicle._IDLE_RPM else "engaged"
        tach = max(vehicle._IDLE_RPM, round(rpm))
    return dict(source="SIMULATED", ignition=ignition, speed_kmh=speed_kmh,
                gear=active, clutch=clutch, tach_rpm=tach,
                slope_kmh_s=(speed_kmh - start) / dt_s if dt_s else 0.0,
                wheel_power_kw=min(mean_w, _MAX_W * _EFFICIENCY) / 1000)


def _automatic(selector: str, speed_kmh: float, previous_gear: int, throttle: float) -> int:
    # Estimates: keep the original D map through light throttle. Delay shifts
    # by up to 20% under load and another 25% in S. Both modes reach seventh.
    load = max(0.0, (throttle - 0.25) / 0.75)
    # Multiply before dividing to keep 114 at 120% on the 136.8 threshold.
    percent = (125 if selector == "S" else 100) + 20 * load
    gear = max(1, previous_gear)
    shifts = vehicle._SHIFTS_KMH
    # Sparse observations can cross several thresholds in either direction.
    while gear <= len(shifts) and speed_kmh >= shifts[gear - 1] * percent / 100:
        gear += 1
    while gear > 1 and speed_kmh <= shifts[gear - 2] * percent / 100 - _HYSTERESIS_KMH:
        gear -= 1
    return gear


def transmission_step(selector: str, speed_kmh: float, previous_gear: int = 0, *,
                      throttle: float = 0.0, ignition: bool = True) -> dict:
    """Return one simulated sample. Feed its gear into the next call.

    Speed is a magnitude. R uses -1, an open clutch uses 0. Start with 0
    to select the acceleration map. Throttle (0 = lift, 1 = full) affects
    shift points only. No free revving, shift duration or fuel model.
    """
    if selector not in ("P", "R", "N", "D", "S"):
        raise ValueError("Expected selector P, R, N, D or S")
    if type(speed_kmh) not in (int, float) or not 0 <= speed_kmh <= 300:
        raise ValueError("Expected a speed magnitude in 0..300 km/h")
    if type(previous_gear) is not int or not -1 <= previous_gear <= len(vehicle._RATIOS):
        raise ValueError("Invalid previous gear")
    if type(throttle) not in (int, float) or not 0 <= throttle <= 1:
        raise ValueError("Expected throttle in 0..1")
    if type(ignition) is not bool:
        raise ValueError("Expected boolean ignition")
    if selector == "P" and speed_kmh:
        raise ValueError("Park requires a standstill")
    if selector == "R" and speed_kmh > _REVERSE_LIMIT_KMH:
        raise ValueError("Reverse model limited to 40 km/h")
    if speed_kmh and ((selector == "R" and previous_gear > 0)
                      or (selector in ("D", "S") and previous_gear == -1)):
        raise ValueError("Stop before reversing direction")

    gear, clutch = 0, "open"
    rpm = vehicle._IDLE_RPM if ignition else 0
    if ignition and speed_kmh and selector in ("R", "D", "S"):
        if selector == "R":
            gear, ratio = -1, _REVERSE_RATIO
        else:
            gear = _automatic(selector, speed_kmh, previous_gear, throttle)
            ratio = vehicle._RATIOS[gear - 1]
        coupled_rpm = speed_kmh * 1000 * ratio / (60 * vehicle._WHEEL_M)
        clutch = "slipping" if coupled_rpm < vehicle._IDLE_RPM else "engaged"
        rpm = max(vehicle._IDLE_RPM, round(coupled_rpm))
    return dict(source="SIMULATED", selector=selector, ignition=ignition, speed_kmh=speed_kmh,
                throttle=throttle, gear=gear, clutch=clutch, tach_rpm=rpm)
