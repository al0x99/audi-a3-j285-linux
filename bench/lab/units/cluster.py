"""Boundary between the SIMULATED units and the original J285 firmware.

LINKS lists every value the expected cluster (unit J285) knows about. Only a
link with level A1 may leave this module, for the values its proof covers.
HMI means the value reached the firmware memory without distinct pixels.
OFFLINE means no record or no proof. Promote a link only with new evidence.
"""
from dataclasses import dataclass
from struct import pack
from typing import Callable


LEVELS = ("A1", "HMI", "OFFLINE")
KEY_RECORD = 0xcc


@dataclass(frozen=True, slots=True)
class Link:
    signal: str
    unit: str
    level: str
    proof: str
    record: int | None = None
    encode: Callable | None = None  # value to payload, without the L4C status byte
    covers: Callable = lambda value: True
    scope: str = ""  # the covered values, in words
    value: Callable | None = None  # from the expected levels, by default the signal itself

    def read(self, levels):
        return self.value(levels) if self.value else levels.get(self.signal)


def _shift(levels):
    pair = levels.get("selector"), levels.get("gear")
    return None if None in pair else pair


def _gear(value):
    # H25 WBA_03: requested ratio, engaged ratio, current selector and target selector.
    selector, gear = value
    data = bytearray(24)
    data[0] = data[1] = max(gear, 0)
    data[2] = data[8] = "PRNDS".index(selector) + 1
    return bytes(data)


def _range(value):
    # H26: source 1, kilometres. Values and maxima in tenths of a kilometre.
    tenths = round(value * 10)
    return pack(">6I10B", tenths, 6000, tenths, 6000, 0, 0, 0, 0, 0, 0, 1, 0, 0, 0, 0, 0)


LINKS = (
    Link("speed_kmh", "J104", "A1", "M07 L079, M08 L101", 0xf0, lambda v: pack(">H", v * 100),
         lambda v: v <= 280),
    Link("tach_rpm", "J623", "A1", "M07 L079, M08 L101", 0xf6, lambda v: pack(">HH", v, 2),
         lambda v: v <= 8000),
    Link("gear", "J743", "A1", "H34 L120, H35 L115", 0x101, _gear, lambda v: v in (("D", 3), ("D", 4)), "D3 D4", _shift),
    Link("range_km", "J285", "A1", "H37 L116", 0x23, _range, lambda v: v <= 999),
    Link("key.view", "J453", "A1", "B39 L106 L110", KEY_RECORD),
    *(Link("key." + key, "J453", "HMI", "H40 H41 L121 L122", KEY_RECORD) for key in ("up", "down", "ok")),
    *(Link("key." + key, "J453", "OFFLINE", "H1", KEY_RECORD) for key in ("left", "right")),
    Link("oil_c", "J623", "HMI", "H33 L114", 0xe1, lambda v: pack(">hBB", round(v) + 60, 0, 1),
         lambda v: 50 <= v <= 120),
    *(Link(signal, unit, "OFFLINE", "") for signal, unit in (
        ("coolant_c", "J623"), ("fuel_l", "J285"), ("open_doors", "J519"),
        ("belt_warnings", "J519"), ("lamps", "J519"), ("wheel_heat", "J527"), ("drive_mode", "J533"))),
)


def outgoing(snapshot: dict, trial=()) -> dict:
    """Split the expected cluster levels by what may reach the original firmware.

    records maps an L4C ID to its complete payload, including status zero.
    A proven link without a value is listed in unavailable and its record is
    left out: a held or zero level would claim data that no unit sent. Signals
    named in trial go out regardless of their level, to produce new evidence.
    """
    unknown = set(trial) - {link.signal for link in LINKS if link.record}
    if unknown:
        raise ValueError(f"No record for {sorted(unknown)}")
    levels = snapshot["units"]["J285"]["data"] or {}
    records, key, withheld = {}, None, {}
    unavailable = []
    for link in LINKS:
        allowed = link.level == "A1" or link.signal in trial
        if link.signal.startswith("key."):
            if levels.get("pressed") != link.signal[4:]:
                continue
            if allowed:
                key = link.signal[4:]
                continue
        elif allowed:
            value = link.read(levels)
            if value is None:
                unavailable.append(link.signal)
            elif link.covers(value) or link.signal in trial:
                records[link.record] = link.encode(value) + b"\0"
            else:
                withheld[link.signal] = "value outside the proof"
            continue
        withheld[link.signal] = link.level
    return dict(source="SIMULATED", records=records, key=key, unavailable=unavailable, withheld=withheld)
