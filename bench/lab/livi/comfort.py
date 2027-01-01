"""SIMULATED Audi lab.units snapshots to LIVI 11.1.0 VSS 6.1 + overlay.

No transport, clock, files or live inputs. Supply the Audi root on PYTHONPATH.
Only 'signals' or 'updates' belong in a feed. All other fields are lab notes.

Based on LIVI by Lasse Heitgres (https://github.com/f-io/LIVI)
"""
from math import isfinite

from lab.dynamics import STEP_MS
from lab.ecu import DARK_LUX, SEATS, TTL_MS
from lab.units import Network, UNITS
from lab.units.models import J446, J519, J527, J979, Plant

SOURCE = "SIMULATED"
_HVAC = "Vehicle.Cabin.HVAC."
_DRIVER = _HVAC + "Station.Row1.Driver."
_LIGHTS = "Vehicle.Body.Lights."
_WIPE = "Vehicle.Body.Windshield.Front.Wiping."
_NIGHT = "Vehicle.Cabin.Infotainment.HMI.DayNightMode"
_OUTSIDE = "Vehicle.Exterior.AirTemperature"
_LUX = "Vehicle.Exterior.Illuminance"
_SWITCH = {"off": "OFF", "position": "POSITION", "low": "BEAM", "auto": "AUTO"}
_WIPER = {"off": "OFF", "intermittent": "INTERVAL", "low": "SLOW", "high": "FAST"}
_LAMP = {"position": "Parking", "low_beam": "Beam.Low", "high_beam": "Beam.High",
         "rear_fog": "Fog.Rear", "daytime_running": "Running", "reverse": "Backup"}
_LEFT = _LIGHTS + "DirectionIndicator.Left.IsSignaling"
_RIGHT = _LIGHTS + "DirectionIndicator.Right.IsSignaling"
_HAZARD = _LIGHTS + "Hazard.IsSignaling"

# D02 owns these ten paths when its source is a complete lab.road state.
ROAD_SHARED = frozenset({
    _OUTSIDE, _NIGHT, _LEFT, _RIGHT, _HAZARD, _LIGHTS + "LightSwitch",
    _LIGHTS + "IsHighBeamSwitchOn", _LIGHTS + "Parking.IsOn",
    _LIGHTS + "Beam.Low.IsOn", _LIGHTS + "Beam.High.IsOn",
})

# No invented leaves, unsupported controls or provenance tags in the feed.
UNMAPPED = {
    "J979.measured_c": "No measured per-seat temperature. Clear Driver.CabinTemperature.",
    "J979.fan_step": "Request only. VSS uses the effective step.",
    "J979.thermal_enabled": "No corresponding IsAuto setting or compressor feedback.",
    "J979.action": "No exact five-state leaf. Only cooling is projected to A/C active.",
    "J979.passenger": "Single zone. No independent passenger target, fan, sensor or sync.",
    "J979.vents": "No vent selection, recirculation, defrost or automatic distribution.",
    "J519.central_locked": "Not interchangeable with any of the four individual locks.",
    "J519.unlock_scope": "Unlock policy, not door position.",
    "J519.door_contact": "Courtesy switch policy, not the current dome light.",
    "J519.cabin.cockpit_pct": "No matching cockpit area. Not HMI brightness.",
    "J519.phase": "No phase leaf. LIVI times its own blink.",
    "J519.next_blink_ms": "Simulated deadline, not a sensor.",
    "J527.wiper": "Request only. Publish the mode and motion applied by J519.",
    "J285.door_warning": "Use individual contacts, hood and rear trunk.",
    "J285.belt_warnings": "LIVI computes its warning from seats and belts.",
    "J446.tone": "No parking buzzer leaf.",
    "J446.center_left/center_right": "Only one center leaf per end. Use nearest known echo.",
    "J772.picture/streaming": "A frame counter is not a camera image or camera control.",
    "road.world.weather.night": "Binary lighting condition. No measured lux.",
    "road.world.weather.wind_from_deg": "No demonstrated geographic north for the road.",
    "road.world.light": "Traffic signal ahead, not an on-board lamp.",
    "road.inputs.steer": "Normalized input, not a steering wheel angle.",
}


def _object(value, name):
    if not isinstance(value, dict):
        raise ValueError(f"Expected an object for {name}")
    return value


def _data(units, name):
    status = _object(units.get(name, {}), name)
    if status.get("state") in ("off", "missing", "stale", "bus_off", "booting"):
        return {}
    if status.get("state") not in ("ready", "degraded"):
        raise ValueError(f"Unknown unit state for {name}")
    age = status.get("age_ms")
    if type(age) is not int or not 0 <= age <= TTL_MS:
        return {}
    return _object(status.get("data"), name)


def _flag(value):
    if value is not None and type(value) is not bool:
        raise ValueError("Expected a boolean or null")
    return value


def _number(value, low, high, *, integer=False):
    if value is None:
        return None
    if type(value) not in ((int,) if integer else (int, float)) or not low <= value <= high:
        raise ValueError(f"Expected a number in [{low}, {high}]")
    return value


def _choice(value, choices):
    if value is None:
        return None
    if not isinstance(value, str) or value not in choices:
        raise ValueError(f"Expected one of {tuple(choices)}")
    return choices[value]


def _percent(step, maximum):
    step = _number(step, 0, maximum, integer=True)
    return None if step is None else round(100 * step / maximum)


def _climate(hvac, out):
    fan = _percent(hvac.get("effective_fan_step"), 6)
    action = _choice(hvac.get("action"), {"off": False, "ventilating": False,
                                         "idle": False, "heating": False, "cooling": True})
    if fan is not None and (fan == 0) != (hvac.get("action") == "off"):
        raise ValueError("Inconsistent blower and climate action")
    out[_DRIVER + "Temperature"] = _number(hvac.get("target_c"), 16, 30)
    out[_DRIVER + "FanSpeed"] = fan
    out[_HVAC + "IsOn"] = None if fan is None else fan > 0
    out[_HVAC + "IsFanAuto"] = None if fan is None else False  # Only manual steps exist.
    out[_HVAC + "IsAirConditioningActive"] = action
    out[_OUTSIDE] = _number(hvac.get("ambient_c"), -60, 65)
    # Round only the published estimate, never the state used by Plant.advance.
    cabin = _number(hvac.get("cabin_c"), -60, 90)
    out[_HVAC + "AmbientAirTemperature"] = None if cabin is None else round(cabin, 2)
    out[_DRIVER + "CabinTemperature"] = None  # The model has no G1090 measurement.


def _body(body, left_hand_drive, out):
    doors = _object(body.get("doors", {}), "doors")
    locked = _object(body.get("locked", {}), "locked")
    windows = _object(body.get("window_pct", {}), "window_pct")
    occupancy = _object(body.get("occupied", {}), "occupied")
    belts = _object(body.get("belts", {}), "belts")
    cabin = _object(body.get("cabin", {}), "cabin")
    out["Vehicle.Body.Hood.IsOpen"] = _flag(doors.get("hood"))
    out["Vehicle.Body.Trunk.Rear.IsOpen"] = _flag(doors.get("hatch"))
    out["Vehicle.Cabin.Light.IsDomeOn"] = _flag(body.get("courtesy_light"))
    level = _number(cabin.get("doors_pct"), 0, 100, integer=True)
    for seat in SEATS:
        row = 1 if seat[0] == "F" else 2
        driver = (seat[1] == "L") == left_hand_drive
        side = "Middle" if seat == "RC" else "DriverSide" if driver else "PassengerSide"
        place = f"Row{row}.{side}."
        position = "Vehicle.Cabin.Seat." + place
        occupied = _flag(occupancy.get(seat))
        out[position + "OccupancyStatus"] = None if occupied is None else "OCCUPIED" if occupied else "EMPTY"
        out[position + "IsBelted"] = _flag(belts.get(seat))
        if seat == "RC":
            continue
        door = "Vehicle.Cabin.Door." + place
        out[door + "IsOpen"] = _flag(doors.get(seat))
        out[door + "IsLocked"] = _flag(locked.get(seat))
        window = _number(windows.get(seat), 0, 100, integer=True)
        out[door + "Window.Position"] = window
        out[door + "Window.IsOpen"] = None if window is None else window > 0
        light = "Vehicle.Cabin.Light.AmbientLight." + place
        out[light + "IsLightOn"] = None if level is None else level > 0
        out[light + "Intensity"] = level or None  # VSS permits 1..100, never 0.


def _lighting(body, stalk, missing, out):
    lux = _number(body.get("ambient_lux"), 0, 3.4028234663852886e38, integer=True)
    out[_LUX] = lux
    out[_NIGHT] = None if lux is None else "NIGHT" if lux < DARK_LUX else "DAY"
    out[_LIGHTS + "LightSwitch"] = _choice(body.get("light_selector"), _SWITCH)
    out[_LIGHTS + "IsHighBeamSwitchOn"] = _flag(stalk.get("high_beam"))
    lamps = _object(body.get("lamps", {}), "lamps")
    ignition = _flag(body.get("ignition"))
    for key, path in _LAMP.items():
        value = _flag(lamps.get(key))
        if key != "reverse" and body.get("light_selector") is None:
            value = None
        out[_LIGHTS + path + ".IsOn"] = value
    stop = _flag(lamps.get("stop"))
    out[_LIGHTS + "Brake.IsActive"] = None if stop is None else "ACTIVE" if stop else "INACTIVE"
    # Direction is latched. The two lamp bits are only the 500 ms phase.
    hazard = _flag(body.get("hazard"))
    direction = body.get("direction")
    # J519 can still hold a fresh J527 frame after a link fault. Use its own TTL.
    lost_turn = "J527" in missing or ("turn" in stalk and stalk["turn"] is None)
    if hazard is None or (not hazard and (ignition is None or (ignition and lost_turn))):
        direction = None
    sides = _choice(direction, {"left": (True, False), "right": (False, True),
                                "neutral": (False, False), "both": (True, True)})
    out[_LEFT], out[_RIGHT] = sides or (None, None)
    out[_HAZARD] = hazard
    wiper = _object(body.get("wiper", {}), "wiper")
    available = ignition is False or (ignition and wiper.get("requested") is not None)
    out[_WIPE + "Mode"] = _choice(wiper.get("mode"), _WIPER) if available else None
    out[_WIPE + "System.IsWiping"] = _flag(wiper.get("moving")) if available else None
    out["Vehicle.Chassis.SteeringWheel.HeatingCooling"] = _percent(body.get("wheel_heat"), 3)


def _parking(park, out):
    active = _flag(park.get("active"))
    sectors = _object(park["sectors"], "sectors") if active else {}
    for end in ("front", "rear"):
        for side in ("left", "center", "right"):
            path = f"Vehicle.ADAS.ObstacleDetection.{end.title()}.{side.title()}."
            names = ("center_left", "center_right") if side == "center" else (side,)
            samples = [sectors[end + "." + s] for s in names if end + "." + s in sectors]
            enabled = None if active is None else active and bool(samples)
            echoes = []
            if enabled:
                for sample in samples:
                    cm = _number(_object(sample, "sector").get("distance_cm"), 0, 500, integer=True)
                    if cm is not None:
                        if sample.get("zone") not in (None, "slow", "fast", "continuous"):
                            raise ValueError("Invalid parking zone")
                        echoes.append((cm, sample.get("zone")))
            closest = min(echoes, key=lambda pair: pair[0]) if echoes else None
            out[path + "IsEnabled"] = enabled
            out[path + "Distance"] = closest[0] / 100 if closest else None
            out[path + "IsWarning"] = closest[1] is not None if closest else None
            if end == "rear" and side != "center":
                out[path + "IsCritical"] = closest[1] == "continuous" if closest else None


def signals(snapshot: dict, *, left_hand_drive: bool = True) -> dict:
    """Project one detached lab.units revision, including nulls for unavailable paths."""
    if _object(snapshot, "snapshot").get("source") != SOURCE or snapshot.get("sent") is not False:
        raise ValueError("Expected a local SIMULATED lab.units snapshot")
    if type(left_hand_drive) is not bool:
        raise ValueError("Expected a boolean driving side")
    units = _object(snapshot.get("units"), "units")
    if not {"J519", "J527", "J979", "J446"} <= units.keys():
        raise ValueError("Expected the complete lab.units registry")
    body = _data(units, "J519")
    out = {}
    _body(body, left_hand_drive, out)
    _lighting(body, _data(units, "J527"), units["J519"].get("missing", []), out)
    _climate(_data(units, "J979"), out)
    _parking(_data(units, "J446"), out)
    return out


class RoadComfort:
    """Complement D02's vss.signals(state) for one sequence of full SIMULATED road states.

    The car prescribes motion to the same Plant that owns the thermal state.
    No second Trip advances. A new instance starts a new recording.
    """

    _controls = J519.controls | J527.controls | J979.controls | J446.controls
    _road = {"ignition", "ambient_c", "ambient_lux", "light_selector", "turn", "hazard", "high_beam"}

    def __init__(self, *, left_hand_drive: bool = True):
        if type(left_hand_drive) is not bool:
            raise ValueError("Expected a boolean driving side")
        self._lhd = left_hand_drive
        self._network = Network(UNITS, Plant())
        self._origin = None
        # A simulated driver, belted by default. Road has no seat samples.
        driver = "FL" if left_hand_drive else "FR"
        for key in ("occupied.", "belt."):
            self._network.command(0, key + driver, True)

    def signals(self, state: dict, controls: dict | None = None) -> dict:
        """Return only D05 leaves. Optional comfort controls latch at this same model tick."""
        state = _object(state, "road state")
        world = _object(state.get("world"), "world")
        car = _object(state.get("car"), "car")
        if (state.get("type", "state") != "state" or world.get("source") != SOURCE
                or car.get("source", SOURCE) != SOURCE or state.get("source", SOURCE) != SOURCE
                or state.get("sent", False) is not False):
            raise ValueError("Expected a full SIMULATED lab.road state")
        lamps = _object(state.get("lamps"), "lamps")
        inputs = _object(state.get("inputs"), "inputs")
        weather = _object(world.get("weather"), "weather")
        t_ms = car.get("t_ms")
        if type(t_ms) is not int or t_ms < 0 or t_ms % STEP_MS:
            raise ValueError(f"Expected car.t_ms on the {STEP_MS} ms grid")
        brake = _number(inputs.get("brake"), 0, 1)
        if brake is None or car.get("selector") not in ("P", "R", "N", "D", "S"):
            raise ValueError("Expected brake input and confirmed selector")
        prescribed = dict(source=SOURCE, ignition=car.get("ignition"), speed_kmh=car.get("speed_kmh"),
                          tach_rpm=car.get("tach_rpm"), selector=car["selector"], brake_pressed=brake > 0)
        self._network.plant.check(prescribed)
        left, right, high = (_flag(lamps.get(key)) for key in ("left", "right", "high"))
        switch = _choice(lamps.get("lights"), {"off": "off", "parking": "position", "low": "low"})
        night = _flag(weather.get("night"))
        if None in (left, right, high, switch, night) or (high and switch != "low"):
            raise ValueError("Incomplete or inconsistent road lighting")
        # Only the side of the threshold matters. Never publish this proxy as measured lux.
        commands = dict(ambient_c=car.get("ambient_c"), ambient_lux=DARK_LUX - int(night),
                        light_selector=switch, high_beam=high, hazard=left and right,
                        turn="left" if left and not right else "right" if right and not left else "neutral")
        extra = {} if controls is None else _object(controls, "comfort controls")
        if extra.keys() & self._road:
            raise ValueError("Road controls must have a single owner")
        commands.update(extra)
        for name, value in commands.items():
            if name not in self._controls or not self._controls[name][1](value):
                raise ValueError(f"Invalid comfort control: {name}")
        if self._origin is None:
            self._origin = t_ms
        elapsed = t_ms - self._origin
        snapshot = self._network.command(elapsed, "vehicle", prescribed)
        for name, value in commands.items():
            if self._network.values[name] != value:
                snapshot = self._network.command(elapsed, name, value)
        values = signals(snapshot, left_hand_drive=self._lhd)
        values[_LUX] = None
        return {path: value for path, value in values.items() if path not in ROAD_SHARED}


def publish_args(values: dict) -> list[str]:
    """Format native scalar patches for argv after 'api publish'. Skip empty patches."""
    args = []
    for path, value in _object(values, "values").items():
        if not isinstance(path, str) or not path.startswith("Vehicle.") or not all(
                item.isidentifier() and item.isascii() for item in path.split(".")):
            raise ValueError("Expected a full VSS path")
        if value is None:
            raw = "null"
        elif type(value) is bool:
            raw = "true" if value else "false"
        elif type(value) is int or (type(value) is float and isfinite(value)):
            raw = str(value)
        elif isinstance(value, str) and value.isidentifier() and value.isascii() and value.isupper():
            raw = value
        else:
            raise ValueError(f"Unsupported publish value for {path}")
        args.append(f"{path}={raw}")
    return args


def changes(previous: dict, current: dict) -> dict:
    """One coherent patch, including explicit clears even on the first frame."""
    return {path: value for path, value in current.items()
            if path not in previous or previous[path] != value or type(previous[path]) is not type(value)}


def scenario(*, left_hand_drive: bool = True):
    """Yield stationary, deterministic simulated samples. Time is elapsed ms, no sleep."""
    if type(left_hand_drive) is not bool:
        raise ValueError("Expected a boolean driving side")
    driver = "FL" if left_hand_drive else "FR"
    door, belt = "door." + driver, "belt." + driver
    parked = dict(source=SOURCE, ignition=True, speed_kmh=0, tach_rpm=0,
                  selector="P", gear=0, brake_pressed=False)
    steps = (
        (0, "day", {"vehicle": parked, "ambient_c": 26.0, "ambient_lux": 1000, "doors_pct": 35,
                    "occupied." + driver: True, belt: True, "fan_step": 0, "thermal_enabled": False}),
        (1000, "door_open", {belt: False, door: True}),
        (2000, "door_closed", {door: False}),
        (3000, "belt_fastened", {belt: True}),
        (4000, "ventilation", {"fan_step": 3}),
        (5000, "cooling", {"target_c": 18.0, "thermal_enabled": True, "fan_step": 6}),
        (6000, "night", {"ambient_lux": 30}),
        (7000, "high_beam", {"high_beam": True}),
        (8000, "left", {"high_beam": False, "turn": "left"}),
        (9000, "hazards", {"hazard": True, "turn": "neutral"}),
        (10000, "right", {"turn": "right", "hazard": False}),
        (11000, "rear_fog", {"turn": "neutral", "rear_fog": True}),
        (12000, "day_return", {"rear_fog": False, "ambient_lux": 1000}),
        (13000, "heating", {"target_c": 24.0, "fan_step": 2}),
        (14000, "off", {"fan_step": 0, "thermal_enabled": False, "target_c": 21.5}),
    )
    network = Network(UNITS, Plant())
    previous = {}
    for t_ms, label, commands in steps:
        for key, value in commands.items():
            snapshot = network.command(t_ms, key, value)
        current = signals(snapshot, left_hand_drive=left_hand_drive)
        patch = changes(previous, current)
        previous = current.copy()
        yield dict(source=SOURCE, sent=False, t_ms=t_ms, revision=snapshot["revision"],
                   label=label, signals=current, updates=patch)
