"""Project three synthetic trip samples onto the H26 units. No I/O to the bench."""
import argparse
from decimal import Decimal, ROUND_HALF_UP
import json
import math

if __package__:
    from . import vehicle
else:
    import vehicle


TIMES_S = {"B": (162, 202, 242), "C": (120, 120.5, 120.75)}


def _units(value, scale, maximum):
    """Round once, with exact decimal half steps going up. Never encode absence as zero."""
    if value is None:
        return None
    if type(value) not in (int, float) or not 0 <= value <= maximum / scale:
        raise ValueError("Invalid or unrepresentable physical quantity")
    return int((Decimal(str(value)) * scale).to_integral_value(rounding=ROUND_HALF_UP))


def primary_range(km):
    """Lab quantization followed by the separate source-1 integer conversion."""
    tenths = _units(km, 10, 9990)
    return dict(primary_tenths_km=tenths, expected_km=None if tenths is None else tenths // 10)


def _project(rows, index, step_s):
    state, following = rows[index:index + 2]
    speed, fuel = state["speed_kmh"], state["fuel_l"]
    if (state["source"] != "SIMULATED" or state["ignition"] is not True
            or type(speed) not in (int, float) or not 0 <= speed <= 300 or speed != int(speed)):
        raise ValueError("Expected ignition on and integral speed in the synthetic model")
    # These grids include every change of slope. Integrate the speed trace
    # independently of the model's fuel and range counters.
    distance = math.fsum((rows[i]["speed_kmh"] + rows[i + 1]["speed_kmh"]) * step_s / 7200
                         for i in range(index))
    burned = rows[0]["fuel_l"] - fuel
    mean = state["mean_l_100km"]
    if not (burned > 0 and distance > 0 and mean and math.isclose(mean, 100 * burned / distance)):
        raise ValueError("Trip distance, mean consumption and remaining fuel disagree")
    km = state["range_km"]
    if ((km is None) != (distance < 1)
            or (km is not None and not math.isclose(km, 100 * fuel / mean))):
        raise ValueError("Range disagrees with the trip mean or its warm-up threshold")
    # At rest the distance-based rate is undefined. Reuse the same thermal
    # demand law at the sample instant, including the actual slope at launch.
    slope = (following["speed_kmh"] - speed) / step_s
    _, flow = vehicle._Trip(coolant_c=state["coolant_c"]).demand(speed, slope, True)
    instant = state["instant_l_100km"]
    if ((instant is None) != (speed < vehicle._MIN_INSTANT_KMH)
            or (instant is not None and not math.isclose(flow, instant * speed / 100))):
        raise ValueError("Instantaneous rates disagree")
    return dict(t_s=state["t_s"], speed_kmh=int(speed), tach_rpm=state["tach_rpm"], gear=state["gear"],
                distance_km=distance, fuel_l=fuel, mean_l_100km=mean, instant_l_100km=instant,
                flow_l_h=flow, range_km=km, **primary_range(km),
                model_only=dict(centilitres_per_100km=_units(instant, 100, 65535),
                                centilitres_per_hour=_units(flow, 100, 65535),
                                level_tenths_percent=_units(100 * fuel / 50, 10, 1000)))


def profile(name):
    if name == "urban-shift":
        trip = vehicle.urban_shift_plan()
        rows, step_s = trip["states"], trip["step_s"]
        indices = trip["static_reference"]["model_indices"]
    elif name in TIMES_S:
        step_s = 0.25
        rows = vehicle.scenario(name, step_s)
        indices = [int(t / step_s) for t in TIMES_S[name]]
    else:
        raise ValueError("Expected B, C or urban-shift")
    return dict(scenario=name, source="SIMULATED", offline_only=True, clock="elapsed", step_s=step_s,
                first_range_s=next(r["t_s"] for r in rows if r["range_km"] is not None),
                states=[_project(rows, i, step_s) for i in indices])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--scenario", choices=[*TIMES_S, "urban-shift"], required=True)
    print(json.dumps(profile(parser.parse_args().scenario), indent=2, allow_nan=False))
