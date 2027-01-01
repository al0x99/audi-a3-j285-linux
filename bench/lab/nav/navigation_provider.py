#!/usr/bin/env python3
"""Offline route guidance on the open map of the kit, tied to the simulated speed.

  lab/navigation_provider.py                      print the manoeuvres of the default route
  lab/navigation_provider.py --from LAT,LON --to LAT,LON --json

Origin of every value: SIMULATED. The map is an OpenStreetMap extract
((c) OpenStreetMap contributors, ODbL 1.0). No licensed navigation data is read.
"""
import argparse
from bisect import bisect_right
from datetime import datetime, timedelta
import gzip
import heapq
import json
import math
from pathlib import Path
from zoneinfo import ZoneInfo

MAP = Path(__file__).with_name("navigation_map") / "lucca.json.gz"
# Railway station to Piazza Anfiteatro.
START, DESTINATION = (43.8376, 10.5060), (43.8457, 10.5057)
ZONE = ZoneInfo("Europe/Rome")
MINOR = {"service", "living_street"}
ITALIAN = {
    "depart": "Partenza", "straight": "Prosegui dritto", "arrive": "Arrivo a destinazione",
    "slight-left": "Tieni la sinistra", "left": "Svolta a sinistra", "sharp-left": "Svolta stretta a sinistra",
    "slight-right": "Tieni la destra", "right": "Svolta a destra", "sharp-right": "Svolta stretta a destra",
    "uturn": "Inversione a U", "roundabout": "Rotonda, uscita {exit}",
}


def turn_kind(angle):
    """Name a clockwise change of heading in degrees, -180..180."""
    side = "right" if angle > 0 else "left"
    size = abs(angle)
    if size < 22:
        return "straight"
    if size > 168:
        return "uturn"
    return ("slight-" if size < 48 else "sharp-" if size > 125 else "") + side


def difference(a, b):
    return (a - b + 180) % 360 - 180


class OpenMap:
    """Local coordinates in metres, x to the east and y to the north."""

    def __init__(self, path=MAP):
        self.data = data = json.loads(gzip.decompress(Path(path).read_bytes()))
        if data["unit"] != "dm" or data["licence"] != "ODbL 1.0":
            raise ValueError("Unexpected map file")
        flat = data["nodes"]
        self.nodes = [(flat[i] / 10, flat[i + 1] / 10) for i in range(0, len(flat), 2)]
        self.roads = data["roads"]
        self.edges = [[] for _ in self.nodes]
        self.degree = [set() for _ in self.nodes]
        for number, road in enumerate(self.roads):
            for a, b in zip(road["n"], road["n"][1:]):
                self.degree[a].add(b)
                self.degree[b].add(a)
                if road.get("closed"):
                    continue
                length = max(.1, math.dist(self.nodes[a], self.nodes[b]))
                if road.get("one", 0) >= 0:
                    self.edges[a].append((b, length, number))
                if road.get("one", 0) <= 0:
                    self.edges[b].append((a, length, number))

    def local(self, lat, lon):
        (lat0, lon0), (kx, ky) = self.data["origin"], self.data["scale"]
        return (lon - lon0) * kx, (lat - lat0) * ky

    def geographic(self, x, y):
        (lat0, lon0), (kx, ky) = self.data["origin"], self.data["scale"]
        return lat0 + y / ky, lon0 + x / kx

    def bearing(self, a, b):
        (ax, ay), (bx, by) = self.nodes[a], self.nodes[b]
        return math.degrees(math.atan2(bx - ax, by - ay)) % 360

    def nearest(self, point):
        candidates = (n for n, out in enumerate(self.edges)
                      if any(self.roads[r]["k"] not in MINOR for _, _, r in out))
        return min(candidates, key=lambda n: math.dist(self.nodes[n], point))

    def shortest(self, start, goal):
        """Fastest path. Small roads cost more, as a car navigator prefers main roads."""
        best, previous, queue = {start: 0.0}, {}, [(0.0, start)]
        while queue:
            cost, node = heapq.heappop(queue)
            if node == goal:
                break
            if cost > best[node]:
                continue
            for peer, length, number in self.edges[node]:
                road = self.roads[number]
                factor = 2 if road["k"] in MINOR else 1
                total = cost + length * 3.6 / road["v"] * factor + (2 if len(self.degree[peer]) > 2 else 0)
                if total < best.get(peer, math.inf):
                    best[peer], previous[peer] = total, (node, number)
                    heapq.heappush(queue, (total, peer))
        if goal not in best:
            raise ValueError("The two points are not connected on this map")
        path, roads = [goal], []
        while path[-1] != start:
            node, number = previous[path[-1]]
            path.append(node)
            roads.append(number)
        return path[::-1], roads[::-1]


class Route:
    def __init__(self, area, start=START, destination=DESTINATION):
        self.map = area
        self.path, self.along = area.shortest(area.nearest(area.local(*start)), area.nearest(area.local(*destination)))
        self.points = [area.nodes[n] for n in self.path]
        self.bearings = [area.bearing(a, b) for a, b in zip(self.path, self.path[1:])]
        self.at = [0.0]
        self.time = [0.0]
        for a, b, number in zip(self.points, self.points[1:], self.along):
            length = max(.1, math.dist(a, b))
            self.at.append(self.at[-1] + length)
            # Free flow at 85 % of the limit. The remaining time later follows the real speed.
            self.time.append(self.time[-1] + length * 3.6 / (area.roads[number]["v"] * .85))
        self.length = self.at[-1]
        self.manoeuvres = self.guidance()
        self.corners = self.corner_speeds()

    def road(self, i):
        return self.map.roads[self.along[min(i, len(self.along) - 1)]]

    def street(self, i):
        road = self.road(i)
        return road.get("name") or road.get("ref") or ""

    def ahead(self, i, metres, back=False):
        """Mean heading over a few metres. Junctions often have very short segments."""
        total = x = y = 0
        while 0 <= i < len(self.bearings) and total < metres:
            length = self.at[i + 1] - self.at[i]
            x += math.sin(math.radians(self.bearings[i])) * length
            y += math.cos(math.radians(self.bearings[i])) * length
            total += length
            i += -1 if back else 1
        return math.degrees(math.atan2(x, y)) % 360

    def guidance(self):
        rows, i, last = [], 1, len(self.path) - 1
        while i < last:
            if self.road(i).get("round") and not self.road(i - 1).get("round"):
                end, exits = i, 0
                while end < last and self.road(end).get("round"):
                    end += 1
                    here = self.path[end]
                    if any(not self.map.roads[r].get("round") for _, _, r in self.map.edges[here]):
                        exits += 1
                angle = difference(self.ahead(min(end, last - 1), 20), self.ahead(i - 1, 20, True))
                rows.append(self.entry(i, "roundabout", angle, end, exit=max(1, exits)))
                i = end + 1
                continue
            node, before = self.path[i], self.path[i - 1]
            others = [self.map.bearing(node, p) for p in self.map.degree[node] if p not in (before, self.path[i + 1])]
            if others:
                angle = difference(self.ahead(i, 14), self.ahead(i - 1, 14, True))
                kind = turn_kind(angle)
                # Going straight is only worth an instruction when another road is straighter.
                # The heading is measured at the node itself: a bend of the main road is no turn.
                sharp = difference(self.bearings[i], self.bearings[i - 1])
                rival = min(abs(difference(b, self.bearings[i - 1])) for b in others)
                same = self.street(i) and self.street(i) == self.street(i - 1)
                if (kind != "straight" and not (same and rival > abs(sharp) + 25)
                        and not (abs(angle) < 48 and rival > abs(sharp) + 40)):
                    rows.append(self.entry(i, kind, angle, i))
            i += 1
        rows.append(self.entry(last, "arrive", 0, last))
        # Two nodes of one wide junction give one instruction.
        merged = []
        for row in rows:
            if (merged and row["at"] - merged[-1]["end"] < 12 and row["kind"] != "arrive"
                    and merged[-1]["kind"] != "roundabout" and row["kind"] != "roundabout"):
                angle = difference(merged[-1]["angle"] + row["angle"], 0)
                merged[-1].update(kind=turn_kind(angle), angle=angle, end=row["end"], street=row["street"])
                if merged[-1]["kind"] == "straight":
                    merged.pop()
                continue
            merged.append(row)
        return merged

    def entry(self, i, kind, angle, end, **extra):
        node, after = self.path[i], self.path[min(i + 1, len(self.path) - 1)]
        came = self.ahead(i - 1, 14, True)
        side = [round(difference(self.map.bearing(node, p), came)) for p in self.map.degree[node]
                if p not in (self.path[i - 1], after)]
        lanes = self.road(i - 1).get("lanes")
        return dict(at=self.at[i], end=self.at[end], kind=kind, angle=round(angle), index=i,
                    street=self.street(end) if kind != "arrive" else self.street(i), others=side,
                    lanes=[lane.split(";") for lane in lanes.split("|")] if lanes else [], **extra)

    def corner_speeds(self):
        """Comfortable speed in km/h at each bend and lower limit, for the simulated driver."""
        rows = [(self.length, 0)]
        for i in range(1, len(self.bearings)):
            bend = abs(difference(self.ahead(i, 8), self.ahead(i - 1, 8, True)))
            if bend > 15:
                rows.append((self.at[i], max(12, 62 - bend * .6)))
        for i in range(1, len(self.along)):
            if self.road(i)["v"] < self.road(i - 1)["v"]:
                rows.append((self.at[i], self.road(i)["v"]))
        for row in self.manoeuvres:
            if row["kind"] == "roundabout":
                rows.extend((at, 24) for at in (row["at"], (row["at"] + row["end"]) / 2, row["end"]))
        return sorted(rows)

    def recommended(self, metres, brake=1.7):
        """Speed limit, reduced so that a normal brake reaches the next bends in time."""
        i = min(bisect_right(self.at, metres) - 1, len(self.along) - 1)
        speed = self.map.roads[self.along[i]]["v"] / 3.6
        for at, corner in self.corners:
            if at >= metres - 4:
                speed = min(speed, math.sqrt((corner / 3.6) ** 2 + 2 * brake * max(0, at - metres - 3)))
        return speed * 3.6

    def locate(self, metres):
        metres = min(max(metres, 0), self.length)
        i = min(bisect_right(self.at, metres) - 1, len(self.along) - 1)
        part = (metres - self.at[i]) / (self.at[i + 1] - self.at[i])
        (ax, ay), (bx, by) = self.points[i], self.points[i + 1]
        return i, part, (ax + (bx - ax) * part, ay + (by - ay) * part)


class Trip:
    """Position on the route. Only the speed that the cluster confirms moves the car."""

    def __init__(self, route):
        self.route = route
        self.metres = 0.0
        self.heading = route.bearings[0]
        self.speed = 0.0

    def advance(self, speed_kmh, seconds):
        seconds = min(max(seconds, 0), 1)  # a stalled source never makes the car jump
        # Trapezoid between two confirmed speeds.
        self.metres = min(self.route.length, self.metres + (self.speed + speed_kmh) / 7.2 * seconds)
        self.speed = speed_kmh
        i, part, _ = self.route.locate(self.metres)
        target = self.route.ahead(i, 9)
        # About 60 degrees per second at town speed. The map turns with the car, not in steps.
        limit = 25 * seconds + speed_kmh / 3.6 * seconds * 7
        turn = difference(target, self.heading)
        self.heading = (self.heading + max(-limit, min(limit, turn * min(1, seconds * 5)))) % 360

    def state(self, now=None):
        route = self.route
        i, part, (x, y) = route.locate(self.metres)
        upcoming = [m for m in route.manoeuvres if m["end"] >= self.metres - 1]
        following = upcoming[0] if upcoming else route.manoeuvres[-1]
        spent = route.time[i] + part * (route.time[i + 1] - route.time[i])
        seconds = max(0, route.time[-1] - spent)
        now = now or datetime.now(ZONE)
        lat, lon = route.map.geographic(x, y)
        left = max(0, following["at"] - self.metres)
        return dict(
            origin="SIMULATED", active=self.metres < route.length, x=x, y=y, lat=round(lat, 6), lon=round(lon, 6),
            heading=round(self.heading, 1), compass="N NE E SE S SO O NO".split()[round(self.heading / 45) % 8],
            speed_kmh=self.speed, limit_kmh=route.road(i)["v"], street=route.street(i), travelled_m=round(self.metres, 1),
            manoeuvre={k: following[k] for k in ("kind", "angle", "street", "others", "lanes", "exit") if k in following},
            text=ITALIAN[following["kind"]].format(**following), to_manoeuvre_m=round(left, 1),
            then=[dict(kind=m["kind"], street=m["street"], after_m=round(m["at"] - following["end"])) for m in upcoming[1:3]],
            remaining_m=round(route.length - self.metres), remaining_s=round(seconds),
            arrival=(now + timedelta(seconds=seconds)).strftime("%H:%M"), zone=ZONE.key,
            recommended_kmh=round(route.recommended(self.metres), 1))


def point(text):
    lat, lon = map(float, text.split(","))
    return lat, lon


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--from", dest="start", type=point, default=START)
    parser.add_argument("--to", type=point, default=DESTINATION)
    parser.add_argument("--json", action="store_true", help="simulate the whole drive and print one state per second")
    args = parser.parse_args()
    route = Route(OpenMap(), args.start, args.to)
    if args.json:
        trip, speed, clock = Trip(route), 0.0, 0
        while trip.metres < route.length - 1 and clock < 7200:
            for _ in range(10):
                wanted = route.recommended(trip.metres)
                speed = min(wanted, speed + .55) if wanted > speed else max(wanted, speed - .9)
                trip.advance(max(speed, 3), .1)
            clock += 1
            print(json.dumps(dict(trip.state(), t=clock), ensure_ascii=False))
        return
    data = route.map.data
    print(f"{data['name']}  {data['attribution']}, {data['licence']}, {data['timestamp']}")
    print(f"{route.length:.0f} m, {route.time[-1] / 60:.1f} min, {len(route.manoeuvres)} manoeuvres")
    for row in route.manoeuvres:
        print(f"{row['at']:7.0f} m  {ITALIAN[row['kind']].format(**row):32} {row['angle']:5}  {row['street']}"
              f"{'  ' + str(row['lanes']) if row['lanes'] else ''}")


if __name__ == "__main__":
    main()
