"""One synthetic drive along route.json. Only speed and engine speed reach the original cluster.

SIMULATED. The speed follows the limits, slows for each corner and stops at the end.
Gears and engine speed come from lab/vehicle.py. Every other value is prescribed.
"""
import json
from math import sqrt
from pathlib import Path

import vehicle

ROUTE = json.loads(Path(__file__).with_name("route.json").read_bytes())
ACCELERATION, BRAKING = 1.5, 1.4             # m/s2
CORNER_KMH = {"right": 22, "left": 24, "slight-right": 42}
SIGNAL_M, CLEAR_M = 70, 16                   # Turn signal before and after the corner
REST_S = 4


class Journey:
    def __init__(self):
        self.limits, self.corners, start, point = [], [], 0.0, (0, 0)
        for leg in ROUTE["legs"]:
            if "turn" in leg:
                self.corners.append((start, leg["turn"], CORNER_KMH[leg["turn"]] / 3.6))
            length = sqrt((leg["to"][0] - point[0]) ** 2 + (leg["to"][1] - point[1]) ** 2)
            self.limits.append((start, start + length, leg["limit_kmh"] / 3.6))
            start, point = start + length, leg["to"]
        self.length = start
        self.running = False
        self.restart()

    def restart(self):
        self.at = self.speed = 0.0           # m, m/s
        self.rest = REST_S
        self.gear, self.rpm = 0, vehicle._IDLE_RPM
        self.fuel_l, self.coolant_c = 31.0, 82.0

    def advance(self, dt):
        if self.at >= self.length - .5:
            self.speed = 0.0
            self.rest -= dt
            if self.rest <= 0:
                self.restart()
        elif self.running or self.speed:
            target = next(v for a, b, v in self.limits if self.at < b) if self.running else 0.0
            allowed = [(self.length - self.at, 0.0)] + [(c - self.at - 8, v) for c, _, v in self.corners]
            for distance, speed in allowed:
                if -24 < distance:
                    target = min(target, sqrt(speed * speed + 2 * BRAKING * max(0.0, distance)))
            change = target - self.speed
            self.speed += max(-2.5 * dt, min(ACCELERATION * (1 - self.speed / 45) * dt, change))
            self.speed = max(0.0, self.speed if self.speed > .15 or self.running else 0.0)
            self.at = min(self.length, self.at + self.speed * dt)
        self.gear, self.rpm = vehicle._driveline(self.speed * 3.6, True)
        self.fuel_l -= dt * (0.00022 + self.speed * 1.7e-6)
        self.coolant_c += (90 - self.coolant_c) * dt / 120

    @property
    def signal(self):
        for corner, side, _ in self.corners:
            if corner - SIGNAL_M < self.at < corner + CLEAR_M and self.speed:
                return "left" if side == "left" else "right"
        return None

    def state(self):
        limit = next((v for a, b, v in self.limits if self.at < b), self.limits[-1][2])
        return dict(distance_m=round(self.at, 2), speed_kmh=round(self.speed * 3.6, 2), tach_rpm=self.rpm,
                    gear=self.gear, signal=self.signal, limit_kmh=round(limit * 3.6),
                    fuel_l=round(self.fuel_l, 2), range_km=round(self.fuel_l / .052),
                    coolant_c=round(self.coolant_c, 1), ambient_c=11.5)
