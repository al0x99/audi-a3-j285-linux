"""The simulated road: one repeating route, lane keeping, wind, traffic lights and traffic.

Everything here is SIMULATED and needs no vehicle model. A caller owns the
speed: World.advance() receives the metres that the car model covered and moves
the car along the route. Distances are metres, angles radians, lateral offsets
are positive to the right of the line that divides the two directions.
"""
from bisect import bisect_right
from functools import cache
from math import cos, pi, radians, sin, tan
import random


STEP_M = 4.0
WHEELBASE_M = 2.64
MAX_STEER = radians(32)
GRIP_MPS2 = 8.0
CAR_M, LANE_GAP_M = 4.5, 1.9
SIGHT_M = 650.0

# length, radius (0 straight, positive right), grade in percent, speed limit
CITY, COUNTRY, MOTORWAY = "city", "country", "motorway"
SECTIONS = (
    (CITY, 260, 0, 0.0, 50), (CITY, 110, 130, 0.0, 50), (CITY, 240, 0, 1.0, 50), (CITY, 110, -130, 1.0, 50),
    (COUNTRY, 220, 0, 2.0, 70), (COUNTRY, 230, -260, 5.0, 90), (COUNTRY, 220, 240, 6.5, 90),
    (COUNTRY, 160, 0, 3.0, 90), (COUNTRY, 170, 140, -3.0, 70), (COUNTRY, 190, -150, -6.0, 70),
    (COUNTRY, 260, 380, -4.0, 90), (COUNTRY, 260, 0, -1.0, 90), (COUNTRY, 200, -400, 0.0, 90),
    (MOTORWAY, 500, 0, 0.0, 130), (MOTORWAY, 700, 1400, 1.5, 130), (MOTORWAY, 800, -1300, 3.0, 130),
    (MOTORWAY, 700, 0, -2.0, 130), (MOTORWAY, 600, 1800, -2.0, 130),
    (COUNTRY, 220, 0, -1.0, 90), (COUNTRY, 220, -300, 0.0, 70),
)
LENGTH_M = float(sum(row[1] for row in SECTIONS))
LIGHTS = (230.0, 590.0)  # Stop lines within one lap.
GREEN_S, YELLOW_S, RED_S = 16.0, 3.0, 11.0
LIGHT_SHIFT_S = 9.0
CITY_LANE, COUNTRY_LANE = 1.65, 1.8
FAST_LANE, SLOW_LANE = 3.2, 6.9
PAINTS = 8
CRUISE = {CITY: 44, COUNTRY: 74, MOTORWAY: 112}
WEATHER = dict(wind_kmh=0.0, wind_from_deg=0.0, traffic=True, night=False)


def _smooth(values, half):
    """Centred moving average on the closed lap."""
    count, width = len(values), 2 * half + 1
    total = sum(values[i % count] for i in range(-half, half + 1))
    result = []
    for i in range(count):
        result.append(total / width)
        total += values[(i + half + 1) % count] - values[(i - half) % count]
    return result


@cache
def route():
    """Sampled centre line of one lap. The end joins the start by a rigid motion."""
    count = round(LENGTH_M / STEP_M)
    ends, total = [], 0
    for row in SECTIONS:
        total += row[1]
        ends.append(total)
    rows = [SECTIONS[bisect_right(ends, i * STEP_M)] for i in range(count)]
    curvature = _smooth([1 / r[2] if r[2] else 0.0 for r in rows], 7)
    grade = _smooth([r[3] for r in rows], 12)
    mean = sum(grade) / count
    grade = [g - mean for g in grade]
    motorway = _smooth([float(r[0] == MOTORWAY) for r in rows], 22)
    city = _smooth([float(r[0] == CITY) for r in rows], 5)
    x = y = z = heading = 0.0
    line = []
    for i in range(count + 1):
        line.append((x, y, z, heading))
        k = curvature[i % count]
        middle = heading + k * STEP_M / 2
        x, z = x + sin(middle) * STEP_M, z - cos(middle) * STEP_M
        y += grade[i % count] / 100 * STEP_M
        heading += k * STEP_M
    return dict(step_m=STEP_M, length_m=LENGTH_M, line=line, curvature=curvature, grade=grade,
                motorway=motorway, city=city, limit=[r[4] for r in rows], kind=[r[0] for r in rows],
                lights=list(LIGHTS), phases=[GREEN_S, YELLOW_S, RED_S, LIGHT_SHIFT_S], lanes=dict(city=CITY_LANE, country=COUNTRY_LANE, fast=FAST_LANE, slow=SLOW_LANE))


def at(name, s):
    values = route()[name]
    place = (s % LENGTH_M) / STEP_M
    i = int(place) % len(values)
    if name in ("limit", "kind"):
        return values[i]
    return values[i] + (values[(i + 1) % len(values)] - values[i]) * (place - int(place))


def lanes(s):
    """Lane centres of our direction, the slow lane first."""
    wide, town = at("motorway", s), at("city", s)
    narrow = COUNTRY_LANE + (CITY_LANE - COUNTRY_LANE) * town
    slow = narrow + (SLOW_LANE - narrow) * wide
    return (slow, FAST_LANE) if wide > 0.97 else (slow,)


def edges(s):
    """Paved limits, left and right. Two way roads include the opposite lane."""
    wide = at("motorway", s)
    return (-3.7 if wide < 0.5 else 1.0), 3.9 + 5.5 * wide


def light_state(t_s, index):
    phase = (t_s + LIGHT_SHIFT_S * index) % (GREEN_S + YELLOW_S + RED_S)
    if phase < GREEN_S:
        return "green", GREEN_S - phase
    if phase < GREEN_S + YELLOW_S:
        return "yellow", GREEN_S + YELLOW_S - phase
    return "red", GREEN_S + YELLOW_S + RED_S - phase


def next_light(s, t_s):
    """Distance, state and remaining seconds of the first light ahead."""
    lap = s % LENGTH_M
    for shift in (0, LENGTH_M):
        for index, stop in enumerate(LIGHTS):
            if stop + shift > lap:
                state, left = light_state(t_s, index)
                return dict(distance_m=stop + shift - lap, index=index, state=state, left_s=left)


class Other:
    """One simulated car. Direction 1 drives with us, -1 comes towards us."""

    def __init__(self, number, s, direction, lane, rng):
        self.number, self.s, self.direction, self.lane = number, s, direction, lane
        self.factor = rng.uniform(0.92, 1.08) * (1.13 if lane else 1.0)
        self.paint = rng.randrange(PAINTS)
        self.shape = rng.choice(("car", "car", "car", "van"))
        self.mps, self.brakes = self.wanted(), False

    def wanted(self):
        slow = min(1.0, (9.0 / max(1e-3, abs(at("curvature", self.s)) * 1000)) ** 0.5)
        return CRUISE[at("kind", self.s)] / 3.6 * self.factor * max(0.45, slow)

    def offset(self):
        row = lanes(self.s)
        return self.direction * row[min(self.lane, len(row) - 1)]

    def follow(self, gap, ahead_mps, dt):
        """Intelligent driver model with the usual textbook comfort values."""
        wanted = self.wanted()
        push = 1 - (self.mps / wanted) ** 4
        if gap is not None:
            desired = 2.5 + max(0.0, 1.4 * self.mps + self.mps * (self.mps - ahead_mps) / (2 * (1.6 * 2.2) ** 0.5))
            push -= (desired / max(0.5, gap)) ** 2
        accel = max(-7.0, 1.6 * push)
        self.mps = max(0.0, self.mps + accel * dt)
        self.brakes = accel < -0.6 or self.mps < 0.2
        self.s += self.direction * self.mps * dt


class World:
    def __init__(self, seed=8, start_m=20.0):
        self.rng = random.Random(seed)
        self.t_s, self.s = 0.0, start_m
        self.d, self.yaw, self.steer = lanes(start_m)[0], 0.0, 0.0
        self.assist = True
        self.weather = dict(WEATHER)
        self.others, self.count = [], 0
        self.contact_s = -10.0
        self.red_lights = self.contacts = 0
        self.events = []
        self._populate(first=True)

    # Car ---------------------------------------------------------------------

    def headwind_mps(self):
        """Component against the car, with a slow deterministic gust of 20%."""
        speed = self.weather["wind_kmh"] / 3.6 * (1 + 0.2 * sin(self.t_s / 3.1) * sin(self.t_s / 7.7))
        heading = route()["line"][int((self.s % LENGTH_M) / STEP_M)][3]
        return speed * cos(radians(self.weather["wind_from_deg"]) - heading)

    def grade_pct(self):
        return at("grade", self.s)

    def advance(self, dt, metres, steer):
        """Move by the signed metres of the car model. steer is -1 (left) to 1 (right)."""
        self.t_s += dt
        mps = metres / dt
        # The wheel turns at a finite rate and gets heavier with speed.
        limit = min(MAX_STEER, 1.35 * GRIP_MPS2 * WHEELBASE_M / max(1.0, mps * mps))
        self.steer += max(-2.6 * dt, min(2.6 * dt, steer - self.steer))
        angle = self.steer * abs(self.steer) ** 0.4 * limit * (0.6 if self.assist else 1.0)
        road = at("curvature", self.s)
        if self.assist:
            row = lanes(self.s)
            target = min(row, key=lambda lane: abs(lane - self.d)) if self.d > 0.3 else row[0]
            pull = 0.0 if abs(steer) > 0.05 else 1.0
            aim = max(-0.12, min(0.12, 0.9 * (target - self.d) / max(6.0, abs(mps) * 1.4))) * pull
            angle += WHEELBASE_M * (road + (aim - self.yaw) / max(5.0, abs(mps) * 0.7) * (1 if mps >= 0 else -1))
        turn = tan(max(-MAX_STEER, min(MAX_STEER, angle))) / WHEELBASE_M
        if mps * mps * abs(turn) > GRIP_MPS2:
            turn = GRIP_MPS2 / (mps * mps) * (1 if turn > 0 else -1)
        before = self.s
        along = metres * cos(self.yaw) / max(0.3, 1 - road * self.d)
        self.s = max(0.0, self.s + along)
        self.d += metres * sin(self.yaw)
        self.yaw = (self.yaw + metres * turn - along * road + pi) % (2 * pi) - pi
        self.yaw = max(-1.2, min(1.2, self.yaw))
        self._lights(before)
        self._drive_others(dt, mps)
        return self.ground()

    def ground(self):
        """Rolling brake demand of whatever the wheels touch: 0 on tarmac."""
        left, right = edges(self.s)
        out = max(left - self.d, self.d - right)
        if out <= 0:
            return 0.0
        if out > 1.6:  # Barrier or wall
            self.d = min(right + 1.6, max(left - 1.6, self.d))
            self.yaw *= 0.5
            return 0.35
        return 0.12

    def off_road(self):
        left, right = edges(self.s)
        return not left <= self.d <= right

    def _lights(self, before):
        for index, stop in enumerate(LIGHTS):
            lap = before // LENGTH_M * LENGTH_M
            if any(before < line <= self.s for line in (lap + stop, lap + LENGTH_M + stop)):
                if light_state(self.t_s, index)[0] == "red":
                    self.red_lights += 1
                    self.events.append("Semaforo rosso superato")

    # Traffic -----------------------------------------------------------------

    def _populate(self, first=False):
        self.others = [o for o in self.others if -260 < o.s - self.s < SIGHT_M + 60]
        if not self.weather["traffic"]:
            self.others = []
            return
        wide = at("motorway", self.s + 200) > 0.9
        for direction, wanted in ((1, 7 if wide else 4), (-1, 8 if wide else 5)):
            row = [o for o in self.others if o.direction == direction]
            while len(row) < wanted:
                s = self.s + (self.rng.uniform(70, SIGHT_M) if first else self.rng.uniform(SIGHT_M - 120, SIGHT_M + 40))
                if s < 5 or any(abs(o.s - s) < 45 for o in row):
                    if self.rng.random() < 0.3:
                        break
                    continue
                self.count += 1
                lane = int(at("motorway", s) > 0.97 and self.rng.random() < 0.35)
                other = Other(self.count, s, direction, lane, self.rng)
                self.others.append(other)
                row.append(other)

    def _gap(self, other):
        """Bumper distance and speed of the closest obstacle in the lane of another car."""
        best = None
        for item in self.others:
            ahead = (item.s - other.s) * other.direction
            if item is not other and item.direction == other.direction and 0 < ahead < 160 \
                    and abs(item.offset() - other.offset()) < LANE_GAP_M:
                if best is None or ahead - CAR_M < best[0]:
                    best = ahead - CAR_M, item.mps
        ahead = (self.s - other.s) * other.direction
        if 0 < ahead < 160 and abs(self.d - other.offset()) < LANE_GAP_M and (best is None or ahead - CAR_M < best[0]):
            best = ahead - CAR_M, max(0.0, self.mps * other.direction)
        lap = other.s % LENGTH_M
        for index, stop in enumerate(LIGHTS):
            # Oncoming cars stop on the far side of the same junction.
            line = stop if other.direction > 0 else stop + 24
            ahead = (line - lap) * other.direction
            if 0 < ahead < 90 and light_state(self.t_s, index)[0] != "green" \
                    and (light_state(self.t_s, index)[0] == "red" or ahead > other.mps * 1.6):
                gap = max(0.3, ahead - 1.5)
                if best is None or gap < best[0]:
                    best = gap, 0.0
        return best or (None, 0.0)

    mps = 0.0

    def _drive_others(self, dt, mps):
        self.mps = mps
        for other in self.others:
            other.follow(*self._gap(other), dt)
        for other in self.others:
            if abs(other.s - self.s) < CAR_M and abs(other.offset() - self.d) < LANE_GAP_M - 0.1:
                if self.t_s - self.contact_s > 3:
                    self.contacts += 1
                    self.events.append("Contatto con un altro veicolo")
                self.contact_s = self.t_s
                other.s = self.s + (CAR_M + 0.2) * (1 if other.s >= self.s else -1)
        self._populate()

    def contact(self):
        return self.t_s - self.contact_s < 1.2

    def ahead(self):
        """Distance and speed of the car in front in our lane, as a driver sees it."""
        rows = [(o.s - self.s - CAR_M, o.mps) for o in self.others
                if o.direction > 0 and 0 < o.s - self.s < 200 and abs(o.offset() - self.d) < LANE_GAP_M]
        return min(rows) if rows else None

    def snapshot(self):
        return dict(source="SIMULATED", t_s=round(self.t_s, 3), s=round(self.s, 3), d=round(self.d, 3),
                    yaw=round(self.yaw, 4), steer=round(self.steer, 3), grade_pct=round(self.grade_pct(), 2),
                    headwind_kmh=round(self.headwind_mps() * 3.6, 1), limit_kmh=at("limit", self.s),
                    place=at("kind", self.s), off_road=self.off_road(), contact=self.contact(),
                    light=next_light(self.s, self.t_s), weather=self.weather, assist=self.assist,
                    traffic=[[o.number, round(o.s, 2), round(o.offset(), 2), round(o.mps, 2), o.direction,
                              o.shape, o.paint, int(o.brakes)] for o in self.others])
