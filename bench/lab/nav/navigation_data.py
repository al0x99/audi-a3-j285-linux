#!/usr/bin/env python3
"""Prepare the offline map extract of the navigation laboratory from an Overpass answer.

  python3 -I lab/navigation_data.py raw.json lab/navigation_map/lucca.json.gz "Lucca, Toscana"

The kit already contains the result. Run this again only for another area. The query is
in lab/navigation_map/README.md. Data (c) OpenStreetMap contributors, ODbL 1.0.
"""
import gzip
import json
import math
import sys
from pathlib import Path

BBOX = (43.8300, 10.4800, 43.8560, 10.5250)  # south, west, north, east
MARGIN = 150  # metres kept around the area
# Driving speed in km/h when the way has no maxspeed. Italian defaults inside a town.
ROADS = {"motorway": 130, "motorway_link": 60, "trunk": 90, "trunk_link": 50, "primary": 50,
         "primary_link": 40, "secondary": 50, "secondary_link": 40, "tertiary": 50, "tertiary_link": 40,
         "unclassified": 50, "residential": 30, "living_street": 20, "service": 20}
PATHS = {"pedestrian", "footway", "path", "cycleway", "track", "steps"}
GREEN = {"park", "garden", "pitch", "grass", "forest", "cemetery", "recreation_ground", "wood", "scrub",
         "grassland", "meadow"}


def number(text, default):
    try:
        return int(str(text).split()[0])
    except ValueError:
        return default


def prepare(raw, name):
    south, west, north, east = BBOX
    lat0, lon0 = (south + north) / 2, (west + east) / 2
    ky = 111132.95 - 559.85 * math.cos(2 * math.radians(lat0))
    kx = 111412.88 * math.cos(math.radians(lat0)) - 93.5 * math.cos(3 * math.radians(lat0))
    half = ((east - west) * kx / 2 + MARGIN, (north - south) * ky / 2 + MARGIN)

    def local(p):
        # Decimetres, x to the east and y to the north of the centre.
        return round((p["lon"] - lon0) * kx * 10), round((p["lat"] - lat0) * ky * 10)

    def inside(p):
        return abs(p[0]) <= half[0] * 10 and abs(p[1]) <= half[1] * 10

    nodes, index, roads, areas, lines = [], {}, [], [], []
    for way in raw["elements"]:
        tags = way.get("tags", {})
        points = [local(p) for p in way["geometry"]]
        if not any(map(inside, points)):
            continue
        kind = tags.get("highway")
        if kind in ROADS:
            if tags.get("access") in ("private", "no") or tags.get("area") == "yes":
                continue
            # Split at the border, so that a road never continues outside the map.
            run = []
            for node, p in [*zip(way["nodes"], points), (None, None)]:
                if p is not None and inside(p):
                    run.append((node, p))
                    continue
                if len(run) > 1:
                    row = []
                    for n, q in run:
                        if n not in index:
                            index[n] = len(nodes)
                            nodes.append(q)
                        row.append(index[n])
                    turn = tags.get("junction") in ("roundabout", "circular")
                    oneway = tags.get("oneway")
                    road = dict(k=kind, n=row, v=number(tags.get("maxspeed"), ROADS[kind]))
                    if tags.get("name"):
                        road["name"] = tags["name"]
                    if tags.get("ref"):
                        road["ref"] = tags["ref"]
                    if oneway in ("yes", "1", "true") or turn or kind.startswith("motorway"):
                        road["one"] = 1
                    elif oneway == "-1":
                        road["one"] = -1
                    if turn:
                        road["round"] = 1
                    if tags.get("turn:lanes") and oneway == "yes":
                        road["lanes"] = tags["turn:lanes"]
                    if tags.get("motor_vehicle") in ("no", "private") or tags.get("access") == "customers":
                        road["closed"] = 1
                    roads.append(road)
                run = []
            continue
        flat = [v for p in points for v in p]
        if kind in PATHS:
            lines.append(dict(k="path", p=flat))
        elif tags.get("railway") == "rail":
            lines.append(dict(k="rail", p=flat))
        elif "city_wall" in tags.get("barrier", "") or tags.get("historic") == "citywalls":
            lines.append(dict(k="wall", p=flat))
        elif tags.get("waterway") in ("river", "canal", "stream"):
            lines.append(dict(k=tags["waterway"], p=flat))
        elif len(points) > 3 and points[0] == points[-1]:
            flat = flat[:-2]
            value = tags.get("natural") or tags.get("leisure") or tags.get("landuse")
            if "building" in tags:
                areas.append(dict(k="building", p=flat))
            elif value == "water":
                areas.append(dict(k="water", p=flat))
            elif value in GREEN:
                areas.append(dict(k="green", p=flat))
            elif value == "industrial":
                areas.append(dict(k="industrial", p=flat))
    return dict(name=name, attribution="© OpenStreetMap contributors", licence="ODbL 1.0",
                timestamp=raw["osm3s"]["timestamp_osm_base"], bbox=BBOX, origin=[lat0, lon0],
                scale=[kx, ky], unit="dm", nodes=[v for p in nodes for v in p],
                roads=roads, areas=areas, lines=lines)


def main():
    source, target, name = sys.argv[1:]
    data = prepare(json.loads(Path(source).read_bytes()), name)
    body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
    Path(target).write_bytes(gzip.compress(body, 9, mtime=0))
    print(f"{len(data['nodes']) // 2} nodes, {len(data['roads'])} roads, {len(data['areas'])} areas, "
          f"{len(data['lines'])} lines, {Path(target).stat().st_size} bytes")


if __name__ == "__main__":
    main()
