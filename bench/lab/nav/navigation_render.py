#!/usr/bin/env python3
"""Draw the offline map for the video input of the cluster, 1920 x 720.

  lab/navigation_render.py OUTPUT.png [--at METRES] [--style day|night] [--view 1|2]

Heading up, with a light tilt. Map data (c) OpenStreetMap contributors, ODbL 1.0.
The drawing is ours. It never imitates a native page: the evidence marks it HYBRID.
"""
import argparse
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
import math
from pathlib import Path
import threading

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from navigation_provider import OpenMap, Route, Trip

WIDTH, HEIGHT = 1920, 720
BASE = 2.5                  # pixels per metre of the north-up tiles
TILE = 1024                 # pixels, about 410 m
AROUND = 2                  # tiles kept on each side of the car
CAR = (960, 505)            # position of the car on the picture
HORIZON = -700              # row where parallel lines meet, above the picture
SCALE = 3.2                 # pixels per metre at the car
TILT = .8                   # foreshortening at the car
WALL = "#8d6e55"
FONT = Path(__file__).with_name("navigation_map") / "NotoSans-Regular.ttf"
STYLES = {
    "day": dict(ground="#ece9e1", green="#cfe2bd", water="#a5cbe2", industrial="#e2ddd6", building="#d9d2c6",
                edge="#b9b1a4", minor="#ffffff", main="#ffe9a8", casing="#bdb5a6", path="#d3c7b4", rail="#9a9a9a",
                route="#1769d6", border="#0d4796", text="#2a2d31", halo="#f6f4ef", panel=(245, 246, 247, 225),
                ink="#15181c", dim="#7c828a", accent="#c8102e"),
    "night": dict(ground="#14171b", green="#17251c", water="#15303f", industrial="#191c21", building="#20252b",
                  edge="#2b3139", minor="#454d57", main="#6b7077", casing="#0c0e11", path="#2a2e33", rail="#50545a",
                  route="#3b9bff", border="#0b3f7a", text="#d5dade", halo="#14171b", panel=(12, 14, 17, 215),
                  ink="#f2f4f6", dim="#767d86", accent="#e4384c"),
}
ROAD = {"motorway": 15, "trunk": 13, "primary": 12, "secondary": 11, "tertiary": 9.5, "unclassified": 7.5,
        "residential": 7, "living_street": 5.5, "service": 3.6}
MAIN = {"motorway", "trunk", "primary", "secondary", "tertiary"}


@lru_cache(maxsize=32)
def font(size):
    return ImageFont.truetype(FONT, size)


def pairs(flat):
    return [(flat[i] / 10, flat[i + 1] / 10) for i in range(0, len(flat), 2)]


class Tiles:
    """North-up tiles of one style, drawn when needed and kept in memory."""

    def __init__(self, area, route, style):
        self.colors, self.route = STYLES[style], route
        self.cache, self.lock = OrderedDict(), threading.Lock()
        self.shapes = {}
        self.half = max(max(abs(x), abs(y)) for x, y in area.nodes)
        for row in area.data["areas"]:
            self.add(row["k"], pairs(row["p"]), 0)
        for row in area.data["lines"]:
            self.add(row["k"], pairs(row["p"]), 14)
        for road in area.roads:
            self.add("road", ([area.nodes[n] for n in road["n"]], road), 20)

    def add(self, kind, shape, margin):
        points = shape[0] if kind == "road" else shape
        x, y = [p[0] for p in points], [p[1] for p in points]
        size = TILE / BASE
        for tx in range(math.floor((min(x) - margin) / size), math.floor((max(x) + margin) / size) + 1):
            for ty in range(math.floor((min(y) - margin) / size), math.floor((max(y) + margin) / size) + 1):
                self.shapes.setdefault((tx, ty), {}).setdefault(kind, []).append(shape)

    def tile(self, key):
        with self.lock:
            if key in self.cache:
                self.cache.move_to_end(key)
                return self.cache[key]
        image = self.draw(key)
        with self.lock:
            self.cache[key] = image
            while len(self.cache) > 60:
                self.cache.popitem(last=False)
        return image

    def draw(self, key):
        c, shapes, k = self.colors, self.shapes.get(key, {}), 2 * BASE  # drawn at twice the size
        image = Image.new("RGB", (TILE * 2, TILE * 2), c["ground"])
        pen = ImageDraw.Draw(image)
        left, top = key[0] * TILE / BASE, (key[1] + 1) * TILE / BASE

        def put(points):
            return [((x - left) * k, (top - y) * k) for x, y in points]

        def line(points, metres, color):
            width = max(1, round(metres * k))
            points = put(points)
            pen.line(points, fill=color, width=width, joint="curve")
            if width > 5:
                r = width / 2 - .5
                for x, y in (points[0], points[-1]):
                    pen.ellipse((x - r, y - r, x + r, y + r), fill=color)

        for kind in ("industrial", "green", "water"):
            for shape in shapes.get(kind, ()):
                pen.polygon(put(shape), fill=c[kind])
        for kind, width in (("stream", 2.5), ("canal", 5), ("river", 24)):
            for shape in shapes.get(kind, ()):
                line(shape, width, c["water"])
        for shape in shapes.get("building", ()):
            pen.polygon(put(shape), fill=c["building"], outline=c["edge"])
        for shape in shapes.get("wall", ()):
            line(shape, 3.5, WALL)
        for shape in shapes.get("path", ()):
            line(shape, 1.4, c["path"])
        for shape in shapes.get("rail", ()):
            line(shape, 1.8, c["rail"])
        roads = sorted(shapes.get("road", ()), key=lambda s: ROAD.get(s[1]["k"].removesuffix("_link"), 6))
        for extra, color in ((2.2, None), (0, 1)):
            for points, road in roads:
                kind = road["k"].removesuffix("_link")
                width = ROAD.get(kind, 6) * (.8 if road["k"].endswith("_link") else 1)
                line(points, width + extra, c["casing"] if color is None else c["main" if kind in MAIN else "minor"])
        if self.route:
            line(self.route.points, 9, c["border"])
            line(self.route.points, 6.5, c["route"])
        return image.reduce(2)


def polar(angle, radius, centre):
    a = math.radians(angle)
    return centre[0] + math.sin(a) * radius, centre[1] - math.cos(a) * radius


def arrow_head(pen, tip, angle, size, color):
    base = polar(angle + 180, size, tip)
    pen.polygon([polar(angle, size * .25, tip), polar(angle - 90, size * .72, base), polar(angle + 90, size * .72, base)],
                fill=color)


@lru_cache(maxsize=64)
def turn_sign(kind, angle, others, leave, size, ink, dim):
    """Picture of the junction, with the way to follow on top of the other roads."""
    s, big = size * 4, Image.new("RGBA", (size * 4, size * 4), (0, 0, 0, 0))
    pen = ImageDraw.Draw(big)
    c, w = (s / 2, s * .55), round(s * .12)
    if kind == "arrive":
        pen.line([(s * .34, s * .9), (s * .34, s * .12)], fill=ink, width=round(w * .55))
        for i in range(12):
            x, y = s * .34 + (i % 4) * s * .115, s * .12 + i // 4 * s * .115
            pen.rectangle((x, y, x + s * .115, y + s * .115), fill=ink if (i + i // 4) % 2 == 0 else dim)
        return big.reduce(4)

    def stroke(points, color, width):
        pen.line(points, fill=color, width=width, joint="curve")
        for x, y in (points[0], points[-1]):
            pen.ellipse((x - width / 2, y - width / 2, x + width / 2, y + width / 2), fill=color)

    if kind == "roundabout":
        r = s * .2
        c = (s / 2, s * .45)
        pen.ellipse((c[0] - r - w / 2, c[1] - r - w / 2, c[0] + r + w / 2, c[1] + r + w / 2), outline=dim, width=w)
        end = angle if abs(angle) > 8 else 0
        # Right-hand traffic: enter from below and drive counterclockwise to the exit.
        sweep = (180 - end) % 360 or 360
        arc = [polar(180 - sweep * i / 40, r, c) for i in range(41)]
        stroke([(c[0], s * .95), *arc, polar(end, s * .34, c)], ink, w)
        arrow_head(pen, polar(end, s * .43, c), end, s * .17, ink)
        if leave:
            pen.text(c, str(leave), font=font(round(s * .2)), fill=ink, anchor="mm")
        return big.reduce(4)
    for other in others:
        stroke([c, polar(other, s * .34, c)], dim, w)
    stroke([(c[0], s * .95), c, polar(angle, s * .3, c)], ink, w)
    arrow_head(pen, polar(angle, s * .42, c), angle, s * .19, ink)
    return big.reduce(4)


def distance_text(metres):
    if metres >= 1000:
        return f"{metres / 1000:.1f}".replace(".", ",") + " km"
    step = 10 if metres < 300 else 50
    return f"{max(0, round(metres / step) * step)} m"


class MapRenderer:
    def __init__(self, route, style="night"):
        self.route, self.area = route, route.map
        self.styles = {}
        self.pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="map")
        self.window = None
        self.style = style
        self.labels, self.texts = {}, OrderedDict()
        for number, road in enumerate(self.area.roads):
            if "name" in road and road["k"] != "service":
                points = [self.area.nodes[n] for n in road["n"]]
                a, b = max(zip(points, points[1:]), key=lambda s: math.dist(*s))
                if math.dist(a, b) > 18:
                    self.labels[number] = (road["name"], (a[0] + b[0]) / 2, (a[1] + b[1]) / 2,
                                           math.degrees(math.atan2(b[0] - a[0], b[1] - a[1])), road["k"] in MAIN)

    def tiles(self, style):
        if style not in self.styles:
            self.styles[style] = Tiles(self.area, self.route, style)
        return self.styles[style]

    def ground(self, x, y, style):
        """Mosaic around the car. The next ring of tiles is prepared in the background."""
        tiles, size = self.tiles(style), TILE / BASE
        key = (style, math.floor(x / size), math.floor(y / size))
        if self.window is None or self.window[0] != key:
            names = [(key[1] + dx, key[2] - dy) for dy in range(-AROUND, AROUND + 1) for dx in range(-AROUND, AROUND + 1)]
            mosaic = Image.new("RGB", (TILE * (2 * AROUND + 1),) * 2)
            for i, image in enumerate(self.pool.map(tiles.tile, names)):
                mosaic.paste(image, (i % (2 * AROUND + 1) * TILE, i // (2 * AROUND + 1) * TILE))
            self.window = (key, mosaic, (key[1] - AROUND) * size, (key[2] + AROUND + 1) * size)
            for dx in range(-AROUND - 1, AROUND + 2):
                for dy in range(-AROUND - 1, AROUND + 2):
                    if max(abs(dx), abs(dy)) > AROUND:
                        self.pool.submit(tiles.tile, (key[1] + dx, key[2] + dy))
        return self.window[1:]

    def project(self, x, y, state, zoom):
        """Screen position of a map point, or None behind the camera."""
        a = math.radians(state["heading"])
        dx, dy = x - state["x"], y - state["y"]
        right, forward = dx * math.cos(a) - dy * math.sin(a), dx * math.sin(a) + dy * math.cos(a)
        near = CAR[1] - HORIZON
        depth = forward + near / (SCALE * zoom * TILT)
        if depth <= 1:
            return None
        row = near * (near / (SCALE * zoom * TILT)) / depth
        return CAR[0] + right * SCALE * zoom * row / near, HORIZON + row

    def draw(self, state, style=None, view=1):
        style = style or self.style
        zoom = 1.25 - min(state["speed_kmh"], 90) / 180
        c = STYLES[style]
        mosaic, left, top = self.ground(state["x"], state["y"], style)
        a = math.radians(state["heading"])
        near = CAR[1] - HORIZON
        d0, m = near / (SCALE * zoom * TILT), near / (SCALE * zoom)
        # right = (u - cx) m / (v - vh), forward = d0 near / (v - vh) - d0. Then rotate into the mosaic.
        sin, cos = math.sin(a), math.cos(a)
        cx, cy = (state["x"] - left) * BASE, (top - state["y"]) * BASE
        # x = cx + BASE (right cos + forward sin), y = cy + BASE (right sin - forward cos)
        w0 = -HORIZON
        coefficients = [
            BASE * m * cos, cx - BASE * d0 * sin, -BASE * m * cos * CAR[0] + BASE * sin * d0 * near + (cx - BASE * d0 * sin) * w0,
            BASE * m * sin, cy + BASE * d0 * cos, -BASE * m * sin * CAR[0] - BASE * cos * d0 * near + (cy + BASE * d0 * cos) * w0,
            0, 1]
        image = mosaic.transform((WIDTH, HEIGHT), Image.Transform.PERSPECTIVE, [v / w0 for v in coefficients],
                                 Image.Resampling.BILINEAR, fillcolor=c["ground"])
        self.names(image, state, zoom, c)
        self.car(image, c)
        self.panel(image, state, c)
        return image

    def names(self, image, state, zoom, c):
        taken, used = [(700, 0, 1220, 262), (890, 430, 1030, 570), (640, 566, 1280, 720)], set()
        rows = []
        for name, x, y, angle, main in self.labels.values():
            if abs(x - state["x"]) > 420 or abs(y - state["y"]) > 420 or name == state["street"]:
                continue
            at = self.project(x, y, state, zoom)
            if at and 60 < at[0] < WIDTH - 60 and 20 < at[1] < HEIGHT - 20:
                rows.append((not main, abs(at[0] - CAR[0]) + abs(at[1] - 330), name, at, angle))
        for _, _, name, at, angle in sorted(rows):
            if name in used or len(used) > 9:
                continue
            turned = (angle - state["heading"] - 90 + 90) % 180 - 90
            turned = round(math.degrees(math.atan(math.tan(math.radians(turned)) * TILT)) / 3) * 3 if abs(turned) < 89 else 90
            text = self.text(name, turned, c)
            box = (at[0] - text.width / 2, at[1] - text.height / 2, at[0] + text.width / 2, at[1] + text.height / 2)
            if any(box[0] < t[2] and t[0] < box[2] and box[1] < t[3] and t[1] < box[3] for t in taken):
                continue
            taken.append(box)
            used.add(name)
            image.paste(text, (round(box[0]), round(box[1])), text)

    def text(self, name, angle, c):
        key = (name, angle, c["text"])
        if key not in self.texts:
            face = font(19)
            left, top, right, bottom = face.getbbox(name, stroke_width=3)
            picture = Image.new("RGBA", (right - left + 4, bottom - top + 4), c["halo"] + "00")
            ImageDraw.Draw(picture).text((2 - left, 2 - top), name, font=face, fill=c["text"], stroke_width=3, stroke_fill=c["halo"])
            self.texts[key] = picture.rotate(-angle, Image.Resampling.BICUBIC, expand=True)
            if len(self.texts) > 400:
                self.texts.popitem(last=False)
        return self.texts[key]

    @staticmethod
    @lru_cache(maxsize=4)
    def marker(ink, accent):
        s = 4
        big = Image.new("RGBA", (76 * s, 76 * s), (0, 0, 0, 0))
        pen = ImageDraw.Draw(big)
        pen.ellipse((4 * s, 4 * s, 72 * s, 72 * s), fill=(255, 255, 255, 60), outline=(255, 255, 255, 150), width=2 * s)
        shape = [(38, 10), (58, 58), (38, 47), (18, 58)]
        pen.polygon([(x * s, y * s) for x, y in shape], fill=accent)
        pen.line([(x * s, y * s) for x, y in [*shape, *shape[:2]]], fill="#ffffff", width=3 * s, joint="curve")
        return big.reduce(s)

    def car(self, image, c):
        mark = self.marker(c["ink"], c["accent"])
        image.paste(mark, (CAR[0] - 38, CAR[1] - 38), mark)

    def panel(self, image, state, c):
        """Guidance strip under the native tab bar and trip strip above the native footer."""
        layer = Image.new("RGBA", (520, 112), (0, 0, 0, 0))
        pen = ImageDraw.Draw(layer)
        pen.rounded_rectangle((0, 0, 519, 111), 10, fill=c["panel"])
        turn, metres = state["manoeuvre"], state["to_manoeuvre_m"]
        sign = turn_sign(turn["kind"], turn["angle"], tuple(turn["others"]), turn.get("exit"), 92, c["ink"], c["dim"])
        layer.alpha_composite(sign, (12, 10))
        pen.text((122, 4), "Ora" if metres < 12 else distance_text(metres), font=font(40), fill=c["ink"])
        street = turn["street"] or state["text"]
        face = font(23)
        while face.getlength(street) > 350 and len(street) > 4:
            street = street.removesuffix("…")[:-1].rstrip() + "…"
        pen.text((122, 64), street, font=face, fill=c["ink"])
        lanes = turn["lanes"]
        if lanes and metres < 350:
            wanted = turn["kind"].replace("-", " ").split()
            for i, lane in enumerate(lanes[:5]):
                good = any(wanted[-1] in part or (wanted == ["straight"] and part == "through") for part in lane)
                part = next((p for p in lane if wanted[-1] in p), lane[0])
                angle = {"left": -70, "right": 70}.get(part.split("_")[-1], 0) * (.55 if "slight" in part else 1)
                small = turn_sign("lane", round(angle), (), None, 40, c["ink"] if good else c["dim"], c["dim"])
                layer.alpha_composite(small, (478 - 42 * min(5, len(lanes)) + 42 * i - 6, 12))
        if metres < 300:
            pen.rounded_rectangle((498, 12, 508, 100), 4, fill=c["dim"])
            pen.rounded_rectangle((498, 12 + round(88 * metres / 300), 508, 100), 4, fill=c["route"])
        image.paste(layer, (700, 150), layer)
        strip = Image.new("RGBA", (520, 44), (0, 0, 0, 0))
        pen = ImageDraw.Draw(strip)
        pen.rounded_rectangle((0, 0, 519, 43), 8, fill=c["panel"])
        pen.text((14, 22), state["street"] or "Strada senza nome", font=font(21), fill=c["ink"], anchor="lm")
        pen.text((506, 22), f"{state['arrival']}  {distance_text(state['remaining_m'])}", font=font(21), fill=c["ink"], anchor="rm")
        image.paste(strip, (700, 572), strip)
        note = ImageDraw.Draw(image)
        note.text((960, 708), "© OpenStreetMap contributors", font=font(14), fill=c["text"], anchor="mb",
                  stroke_width=2, stroke_fill=c["halo"])


def bgrx(image):
    """Bytes of the video input: blue, green, red and a zero byte."""
    out = np.zeros((HEIGHT, WIDTH, 4), np.uint8)
    out[..., :3] = np.asarray(image)[..., ::-1]
    return out.tobytes()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("output", type=Path)
    parser.add_argument("--at", type=float, default=0, help="metres already driven")
    parser.add_argument("--speed", type=float, default=40)
    parser.add_argument("--style", choices=STYLES, default="night")
    args = parser.parse_args()
    trip = Trip(Route(OpenMap()))
    trip.metres = args.at
    trip.heading = trip.route.ahead(trip.route.locate(args.at)[0], 9)
    trip.speed = args.speed
    MapRenderer(trip.route, args.style).draw(trip.state()).save(args.output)


if __name__ == "__main__":
    main()
