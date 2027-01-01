"""Build and query the local GraphHopper car graph. No remote geocoding or routing."""

import argparse
from bisect import bisect_right
from collections import OrderedDict
import hashlib
import json
import math
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import tempfile
import threading
import unicodedata

from mmi_telemetry import drivetrain

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent / ".local-mmi/osm"
GRAPH = ROOT / "car"
JAR = "graphhopper-web-10.2.jar"
ARTIFACT = "https://repo.maven.apache.org/maven2/com/graphhopper/graphhopper-web/10.2/" + JAR
CHECKSUM = "ead763749c395ea0cc45b3fd10092d6de84d62fb5cbaf7d416ba6cc142c5716c"
SLOTS = threading.BoundedSemaphore(2)
_TRIPS = OrderedDict()
_LOCK = threading.Lock()


def key(name):
    value = unicodedata.normalize("NFKD", name.casefold())
    return " ".join(re.findall("[a-z0-9]+", "".join(c for c in value if not unicodedata.combining(c))))


def add_local_names(db):
    """Keep the original bilingual label but index each spelling independently."""
    rows = db.execute("""
        SELECT kind, cell, name, lat, lon FROM places
        WHERE kind < 3 AND (instr(name, '/') OR instr(name, ' - ') OR instr(name, ' – '))
    """).fetchall()
    db.executemany("INSERT OR IGNORE INTO places VALUES(?,?,?,?,?,?)", (
        (term, *row) for row in rows
        for part in re.split(r"/| [–-] ", row[2])
        if len(term := key(part)) >= 2
    ))


def make_index(directory):
    source = directory / "places.tsv"

    def places():
        with source.open(encoding="utf-8") as stream:
            for line in stream:
                kind, lat, lon, name = line.rstrip("\n").split("\t", 3)
                # Retain one representative point per ~600 m cell on long streets.
                grid = int(float(lat) * 180) * 10000 + int(float(lon) * 140)
                yield key(name), int(kind), grid, name, float(lat), float(lon)

    db = sqlite3.connect(directory / "places.sqlite")
    try:
        # This is a new, private staging directory. Publish it only after import.
        db.execute("PRAGMA journal_mode=OFF")
        db.execute("PRAGMA cache_size=-262144")
        db.execute("CREATE TABLE places (term TEXT, kind INTEGER, cell INTEGER, name TEXT, "
                   "lat REAL, lon REAL, PRIMARY KEY(term,kind,cell)) WITHOUT ROWID")
        db.executemany("INSERT OR IGNORE INTO places VALUES(?,?,?,?,?,?)", places())
        add_local_names(db)
        db.commit()
        counts = db.execute("SELECT kind, count(*) FROM places GROUP BY kind").fetchall()
        if not counts:
            raise RuntimeError("The extract contains no searchable places")
        print("Local index by type", counts, flush=True)
    finally:
        db.close()
    source.unlink()


def engine(directory, source=None):
    building = source is not None
    return ["java", "-Djava.awt.headless=true", "-Dfile.encoding=UTF-8",
            "-XX:ActiveProcessorCount=4" if building else "-XX:ActiveProcessorCount=2",
            "-Xmx12g" if building else "-Xmx1g", "-cp", f"{directory}:{directory / JAR}",
            "RouteLab", directory / "graph", *([source] if building else [])]


def prepare(source):
    if GRAPH.exists():
        raise FileExistsError(f"Existing graph left untouched: {GRAPH}")
    if not source.name.endswith(".osm.pbf") or not source.is_file():
        raise ValueError("Expected a local Geofabrik .osm.pbf extract")
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=ROOT, prefix="build-") as tmp:
        work = Path(tmp) / "car"
        work.mkdir(mode=0o700)
        jar = work / JAR
        subprocess.run(["curl", "-fsS", "--proto", "=https", "--max-time", "180",
                        "--max-filesize", "50000000", "-o", jar, ARTIFACT], check=True)
        if hashlib.sha256(jar.read_bytes()).hexdigest() != CHECKSUM:
            raise RuntimeError("Unexpected GraphHopper artifact")
        subprocess.run(["javac", "--release", "17", "-encoding", "UTF-8", "-proc:none",
                        "-cp", jar, "-d", work, TOOLS / "RouteLab.java"], check=True, timeout=60)
        subprocess.run(engine(work, source.resolve()), check=True)
        make_index(work / "graph")
        work.rename(GRAPH)


def available():
    return all((GRAPH / name).is_file() for name in
               ("RouteLab.class", JAR, "graph/places.sqlite", "graph/properties"))


def point(lat, lon):
    return (type(lat) in (float, int) and type(lon) in (float, int)
            and 35.0 <= lat <= 48.0 and 5.0 <= lon <= 20.0)


def search(value):
    if (not isinstance(value, dict) or not isinstance(value.get("q"), str)
            or len(value["q"]) > 90 or not point(value.get("lat"), value.get("lon"))):
        raise ValueError("Invalid place search")
    text = key(value["q"])
    if len(text) < 2:
        return []
    db = sqlite3.connect((GRAPH / "graph/places.sqlite").as_uri() + "?mode=ro", uri=True)
    try:
        # Prefer exact names, then places or roads near the visible map center.
        rows = db.execute("""
            SELECT name,kind,lat,lon FROM places
            WHERE term >= ? AND term < ? AND (kind != 3 OR ? >= 5)
            ORDER BY term != ?, kind != 0, (lat-?)*(lat-?) + 0.55*(lon-?)*(lon-?), kind, term
            LIMIT 30
        """, (text, text + "\uffff", len(text), text, value["lat"], value["lat"],
              value["lon"], value["lon"])).fetchall()
    finally:
        db.close()
    unique = []
    for name, kind, lat, lon in rows:
        if not any(n == name and math.hypot(lat - y, lon - x) < 0.025 for n, _, y, x in unique):
            unique.append([name, kind, lat, lon])
    return unique[:7]


def calculate(coords):
    if (not isinstance(coords, list) or len(coords) != 4 or
            not point(*coords[:2]) or not point(*coords[2:])):
        raise ValueError("Invalid route coordinates")
    if not SLOTS.acquire(blocking=False):
        return {"error": "busy"}
    try:
        result = subprocess.run(engine(GRAPH), input=json.dumps(coords) + "\n", text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=28, check=True)
    finally:
        SLOTS.release()
    data = json.loads(result.stdout)
    if "error" in data:
        return data
    trip = Trip(data)
    token = secrets.token_hex(16)
    with _LOCK:
        _TRIPS[token] = trip
        if len(_TRIPS) > 6:
            _TRIPS.popitem(last=False)
    return dict(data, trip=token, factor=trip.factor)


def get_trip(token):
    with _LOCK:
        return _TRIPS.get(token)


class Trip:
    """Interpolate along the calculated road geometry using the engine's step times."""

    def __init__(self, data):
        self.points = data["points"]
        self.distances = [0.0]
        for (lat, lon), (y, x) in zip(self.points, self.points[1:]):
            scale = math.cos(math.radians((lat + y) / 2))
            length = 111195 * math.hypot(y - lat, (x - lon) * scale)
            self.distances.append(self.distances[-1] + length)
        self.times = [0.0]
        self.ends = []
        steps = data["steps"]
        for index, (current, following) in enumerate(zip(steps, steps[1:])):
            end = self.distances[following["point"]]
            self.ends.append((end, index + 1))
            self.times.append(self.times[-1] + max(current["seconds"], 1))
        if not self.ends or self.distances[-1] < 1:
            raise ValueError("Route missing geometry")
        self.factor = min(60, max(1, math.ceil(self.times[-1] / 90)))
        self.duration = self.times[-1] / self.factor

    def sample(self, elapsed):
        t = self.times[-1] if elapsed >= self.duration else max(0, elapsed * self.factor)
        i = min(len(self.ends) - 1, bisect_right(self.times, t) - 1)
        end, next_step = self.ends[i]
        start = self.ends[i-1][0] if i else 0
        speed = (end - start) / (self.times[i+1] - self.times[i])
        offset = start + speed * (t - self.times[i])
        done = t >= self.times[-1]
        if done:
            offset = self.distances[-1]
        j = min(len(self.points) - 2, bisect_right(self.distances, offset) - 1)
        before, after = self.points[j:j+2]
        length = self.distances[j+1] - self.distances[j]
        ratio = (offset - self.distances[j]) / length if length else 1
        position = [a + (b - a) * ratio for a, b in zip(before, after)]
        # Direction along the current road segment, clockwise from geographic north.
        east = (after[1] - before[1]) * math.cos(math.radians((before[0] + after[0]) / 2))
        course = round(math.degrees(math.atan2(east, after[0] - before[0])), 2) % 360
        return dict(**drivetrain(0 if done else min(160, round(speed * 3.6))), position=position,
                    course=course if length and not done else None,
                    next=next_step, toTurn=max(0, round(end-offset)), done=done,
                    metres=round(self.distances[-1] - offset), seconds=round(self.times[-1] - t))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Local .osm.pbf to import once")
    prepare(parser.parse_args().source)
