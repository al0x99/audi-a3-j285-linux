"""a3-phone-link/1, our own open protocol between the synthetic phone and the simulated head unit.

One WebSocket on 127.0.0.1, no authentication. It carries only invented content.

Phone to car, text:   hello {protocol, streams, packages: [text]}, meta {seq, turn, track, call}
Car to phone, text:   car {cluster_area, cluster_window, content, layout, night, packages},
                      vehicle {seq, host_us, distance_m, speed_kmh, ...}, touch {x, y}, act {name}
Phone to car, binary: 48 byte header, then one picture.

  0  4s   "A3PL"                20  u64  wall clock us, drawing started
  4  u8   version 1             28  u64  wall clock us, drawing finished
  5  u8   0 central 1 cluster 2 ultra
  6  u8   0 BGRX, 1 JPEG        36  4 u16  x, y, width, height on the display
  8  u32  sequence of the vehicle sample that the picture shows
 12  u64  wall clock us of that sample

Every picture answers one vehicle sample. Pictures with the same sequence belong together.
A phone that is late skips samples. Nothing is queued.
"""
import hashlib
import json
import struct

HEADER = struct.Struct("<4sBBBxIQQQ4H4x")
CENTRAL, CLUSTER, ULTRA = 0, 1, 2
BGRX, JPEG = 0, 1
SIZES = {CENTRAL: (1540, 720), CLUSTER: (1920, 720), ULTRA: (1920, 720)}
COLOURS = {"back", "text", "soft", "line", "accent", "limit", "good"}
VALUES = {"speed_kmh", "tach_rpm", "gear", "fuel_l", "coolant_c"}
MAP = {"x", "y", "width", "high", "cx", "cy", "zoom", "height", "back", "pitch", "reach", "fog", "marker"}


def parse(data):
    """Return the header fields and the picture, or raise ValueError."""
    if len(data) <= HEADER.size:
        raise ValueError("Short picture")
    magic, version, display, form, seq, sample, started, drawn, x, y, w, h = HEADER.unpack_from(data)
    if magic != b"A3PL" or version != 1 or display not in SIZES or form not in (BGRX, JPEG):
        raise ValueError("Unknown picture header")
    width, height = SIZES[display]
    if not w or not h or x + w > width or y + h > height:
        raise ValueError("Picture outside the display")
    body = memoryview(data)[HEADER.size:]
    if form == BGRX and len(body) != w * h * 4 or form == JPEG and bytes(body[:2]) != b"\xff\xd8":
        raise ValueError("Picture content does not match its header")
    return dict(display=display, format=form, seq=seq, sample_us=sample, started_us=started, drawn_us=drawn,
                area=(x, y, w, h)), body


def number(value, low=-4000, high=8000):
    if type(value) not in (int, float) or not low <= value <= high:
        raise ValueError("Layout number out of range")
    return value


def package(text):
    """Check one layout package. The car draws only known gauge types with known values."""
    if len(text) > 16384:
        raise ValueError("Layout package too large")
    data = json.loads(text)
    if set(data["map"]) != MAP or set(data["palettes"]) != {"night", "day"}:
        raise ValueError("Layout package incomplete")
    for value in data["map"].values():
        number(value)
    for palette in data["palettes"].values():
        if set(palette) != COLOURS or any(len(c) != 7 or c[0] != "#" or int(c[1:], 16) < 0 for c in palette.values()):
            raise ValueError("Unknown palette")
    if not any(g["value"] == "speed_kmh" and g["type"] == "digits" and g["size"] >= 100 for g in data["gauges"]):
        raise ValueError("The speed in digits is mandatory")
    for gauge in data["gauges"]:
        if gauge["type"] not in ("ribbon", "arc", "digits", "bar") or gauge["value"] not in VALUES:
            raise ValueError("Unknown gauge")
        for value in gauge.values():
            if not isinstance(value, str):
                number(value)
    return dict(data, sha256=hashlib.sha256(text.encode()).hexdigest())
