"""SIMULATED Audi road snapshots to LIVI 11.1.0, VSS 6.1 and VISS 3.3.

Use signals(state) for the native feed body and encode_viss(values) to
compare a readback. Keep SOURCE and ESTIMATED_PATHS beside the feed, never
inside it. This module has no I/O, clock, retained state or credentials.

Based on LIVI by Lasse Heitgres (https://github.com/f-io/LIVI)
"""

from decimal import Decimal
from math import isfinite

SOURCE = "SIMULATED"
MISSING = "viss-inline:Data-not-available"
_ENGINE = "Vehicle.Powertrain.CombustionEngine."
_FUEL = "Vehicle.Powertrain.FuelSystem."
_BOX = "Vehicle.Powertrain.Transmission."
_LIGHTS = "Vehicle.Body.Lights."
_RANGES = ("Vehicle.Powertrain.Range", _FUEL + "Range")
ESTIMATED_PATHS = frozenset(_RANGES)
_SELECTED = {"P": 126, "R": -1, "N": 0, "D": 127, "S": 127}
_SWITCH = {"off": "OFF", "parking": "POSITION", "low": "BEAM"}


def _section(row: dict, key: str, default: dict | None = None) -> dict:
    value = row.get(key, {} if default is None else default)
    if not isinstance(value, dict):
        raise ValueError(f"{key} must be an object")
    return value


def _number(key: str, value, low=0, high=3.4028234663852886e38) -> int | float:
    if type(value) not in (int, float) or not low <= value <= high:
        raise ValueError(f"{key} must be a finite number in [{low}, {high}]")
    return value


def _flag(row: dict, key: str) -> bool:
    if type(row[key]) is not bool:
        raise ValueError(f"{key} must be a boolean")
    return row[key]


def _metres(key: str, km) -> int:
    return round(_number(key, km, high=0xFFFFFFFF / 1000) * 1000)


def _powertrain(car: dict, out: dict) -> None:
    if "speed_kmh" in car:
        speed = _number("speed_kmh", car["speed_kmh"])
        out["Vehicle.Speed"] = speed
        out["Vehicle.IsMoving"] = speed > 0
    if "tach_rpm" in car:
        rpm = _number("tach_rpm", car["tach_rpm"])
        out[_ENGINE + "Speed"] = rpm
        # VSS defines running by rotation, including cranking and spin-down.
        out[_ENGINE + "IsRunning"] = rpm > 0
    if "ignition" in car:
        on = _flag(car, "ignition")
        engine = car.get("engine")
        if engine not in (None, "off", "cranking", "running", "stopped"):
            raise ValueError("Unknown engine state")
        if not on and engine not in (None, "off"):
            raise ValueError("Active engine state with ignition off")
        out["Vehicle.LowVoltageSystemState"] = "START" if engine == "cranking" else "ON" if on else "OFF"

    selector = car.get("selector")
    if "selector" in car:
        if type(selector) is not str or selector not in _SELECTED:
            raise ValueError("Expected selector P, R, N, D or S")
        if selector == "P" and out.get("Vehicle.IsMoving"):
            raise ValueError("Park selected while moving")
        out[_BOX + "SelectedGear"] = _SELECTED[selector]
        out[_BOX + "GearChangeMode"] = "AUTOMATIC"
        out[_BOX + "PerformanceMode"] = "SPORT" if selector == "S" else "NORMAL"
        out[_BOX + "IsParkLockEngaged"] = selector == "P"
    if "gear" in car:
        gear = car["gear"]
        if type(gear) is not int or not -1 <= gear <= 7:
            raise ValueError("Expected current gear -1 through 7")
        # Trip can report an open clutch (gear 0) in R, D or S at a stop.
        if gear and selector is not None and selector not in (("R",) if gear < 0 else ("D", "S")):
            raise ValueError("Current gear conflicts with selector")
        out[_BOX + "CurrentGear"] = gear


def _energy(car: dict, trip: dict, trips: dict, out: dict) -> None:
    for key, path in (("ambient_c", "Vehicle.Exterior.AirTemperature"),
                      ("coolant_c", _ENGINE + "EngineCoolant.Temperature"),
                      ("oil_c", _ENGINE + "EngineOil.Temperature")):
        if key in car:
            out[path] = _number(key, car[key], low=-273.15)
    if "level_percent" in car:
        out[_FUEL + "RelativeLevel"] = round(_number("level_percent", car["level_percent"], high=100))
    if "fuel_l" in car:
        out[_FUEL + "AbsoluteLevel"] = _number("fuel_l", car["fuel_l"], high=50)
    if "range_km" in car:
        km = car["range_km"]
        # TripMotion substitutes 0 for an unknown estimate before its first km.
        unknown = km is None or (type(km) in (int, float) and km == 0 and car.get("fuel_l", 0) > 0)
        metres = None if unknown else _metres("range_km", km)
        for path in _RANGES:
            out[path] = metres
    if "flow_l_h" in car:
        out[_FUEL + "ConsumptionRate"] = _number("flow_l_h", car["flow_l_h"])
    for key, path in (("reserve", "IsFuelLevelLow"), ("start_stop", "IsEngineStopStartEnabled")):
        if key in car:
            out[_FUEL + path] = _flag(car, key)
    for row, key, path in ((car, "instant_l_100km", _FUEL + "InstantConsumption"),
                           (trip, "mean_l_100km", _FUEL + "AverageConsumption"),
                           (trip, "mean_kmh", "Vehicle.AverageSpeed")):
        if key in row:
            out[path] = None if row[key] is None else _number(key, row[key])
    if "distance_km" in trip:
        metres = _metres("distance_km", trip["distance_km"])
        out["Vehicle.TraveledDistanceSinceStart"] = metres
        out["Vehicle.TripMeterReading"] = metres
    if "fuel_l" in trip:
        out[_FUEL + "ConsumptionSinceStart"] = _number("fuel_l", trip["fuel_l"])
    refuel = _section(trips, "refuel")
    # Only Car's independent Counter has time_s. TripMotion aliases all three.
    if "time_s" in refuel and "fuel_l" in refuel:
        out[_FUEL + "ConsumptionSinceLastRefuel"] = _number("fuel_l", refuel["fuel_l"])


def _lighting(lamps: dict, ignition: bool | None, out: dict) -> None:
    if "lights" in lamps:
        switch = lamps["lights"]
        if type(switch) is not str or switch not in _SWITCH:
            raise ValueError("Unknown light switch position")
        out[_LIGHTS + "LightSwitch"] = _SWITCH[switch]
        out[_LIGHTS + "Parking.IsOn"] = switch != "off"
        if ignition is not None:
            out[_LIGHTS + "Beam.Low.IsOn"] = ignition and switch == "low"
    if "high" in lamps:
        high = _flag(lamps, "high")
        if high and "lights" in lamps and lamps["lights"] != "low":
            raise ValueError("High beam requires the low beam switch")
        out[_LIGHTS + "IsHighBeamSwitchOn"] = high
        if ignition is not None:
            out[_LIGHTS + "Beam.High.IsOn"] = ignition and high
    for side in ("left", "right"):
        if side in lamps:
            out[_LIGHTS + f"DirectionIndicator.{side.title()}.IsSignaling"] = _flag(lamps, side)
    if "left" in lamps and "right" in lamps:
        out[_LIGHTS + "Hazard.IsSignaling"] = lamps["left"] and lamps["right"]


def signals(state: dict) -> dict:
    """Return one native feed patch from a road state, machine row or flat car.

    Missing fields are omitted. Explicitly unavailable consumption, average
    speed and range clear old data with JSON null. Invalid inputs raise
    ValueError before any partial result can leave the adapter.
    """
    if not isinstance(state, dict) or state.get("type", "state") != "state":
        raise ValueError("Expected a road state object")
    car = _section(state, "car", state)
    inputs = _section(state, "inputs", car)
    trips = _section(car, "trips")
    trip = _section(state, "trip", _section(trips, "start"))
    if not trip and "distance_km" in car:
        trip = {k: car[k] for k in ("distance_km", "mean_l_100km") if k in car}
        if "burned_l" in car:
            trip["fuel_l"] = car["burned_l"]
    weather = _section(_section(state, "world"), "weather")
    out = {}
    _powertrain(car, out)
    _energy(car, trip, trips, out)
    for key, name in (("throttle", "Accelerator"), ("brake", "Brake")):
        if key in inputs:
            out[f"Vehicle.Chassis.{name}.PedalPosition"] = round(100 * _number(key, inputs[key], high=1))
    _lighting(_section(state, "lamps"), car.get("ignition"), out)
    if "wind_kmh" in weather:
        out["Vehicle.Exterior.WindSpeed"] = _number("wind_kmh", weather["wind_kmh"]) / 3.6
    if "night" in weather:
        out["Vehicle.Cabin.Infotainment.HMI.DayNightMode"] = "NIGHT" if _flag(weather, "night") else "DAY"
    return out


def to_viss(value):
    """Format a native scalar or list as in LIVI's to_viss, without a timestamp."""
    if value is None or isinstance(value, str):
        return value
    if type(value) is bool:
        return "true" if value else "false"
    if type(value) is int:
        return str(value)
    if type(value) is float:
        if not isfinite(value):
            raise ValueError("VISS numbers must be finite")
        # serde_json uses fixed notation for f64 exponents -5 through 15.
        text = repr(value)
        if text.endswith("e-05"):
            return format(Decimal(text), "f")
        return text.replace("e-0", "e-")
    if isinstance(value, list):
        return [to_viss(item) for item in value]
    raise ValueError("Expected a VSS scalar or array")


def _readback(value):
    if isinstance(value, list):
        return [_readback(item) for item in value]
    if type(value) is float and isfinite(value):
        # LIVI's serde_json 1.0.157 does not enable float_roundtrip. It rounds
        # the decimal significand to f64 *before* applying the power of ten.
        mantissa, _, exponent = repr(value).partition("e")
        integer, _, fraction = mantissa.partition(".")
        value = float(integer + fraction)
        power = int(exponent or 0) - len(fraction)
        if power < -308:
            value /= 1e308
            power += 308
        scale = float(10 ** abs(power))
        value = value / scale if power < 0 else value * scale
    return to_viss(value)


def encode_viss(values: dict) -> dict:
    """Predict dp.value after a Python JSON feed and a multi-signal LIVI read.

    A request with no available signals yields an error on the server. This
    value-only projection marks each unavailable path, without an envelope.
    """
    return {path: MISSING if value is None else _readback(value) for path, value in values.items()}
