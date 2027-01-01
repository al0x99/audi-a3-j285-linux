"""A synthetic car park with our car, its four cameras and eight distance sensors. SIMULATED.

The pose is the middle of the rear axle: x, y in metres and the heading clockwise from +y.
Speed and gear come from lab/road_dynamics.py, the pose from a bicycle model with a steering wheel
that turns at a finite rate. Nothing here knows about the cluster.
"""
from functools import cache

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

if __package__ == "live":
    import road_dynamics as dynamics
else:
    from .. import road_dynamics as dynamics

from . import render
from .render import BLEND, Camera, Mesh, Textures, bar, box, crown, disc, fill, stroke, tube, write

STEP_S = dynamics.STEP_MS / 1000
WHEELBASE, FRONT, REAR, HALF = 2.64, 3.52, .98, .91   # From the rear axle, matches render.SALOON
MIDDLE = (FRONT - REAR) / 2
MAX_STEER, STEER_RATE = np.radians(36), np.radians(34)
BAY, AISLE, DEEP, SPAN = 2.5, 3.25, 5.1, 20.48
OURS = 0                                              # Index of the free bay on the north side
GOAL_X = BAY * (OURS + .5)
TURN = 4.35                                           # Radius of the reverse path
PARKED = {(1, k): p for k, p in ((-6, (4, "car")), (-5, (0, "car")), (-3, (5, "van")), (-2, (1, "car")), (-1, (3, "car")),
                                 (1, (2, "car")), (2, (0, "car")), (4, (7, "car")), (5, (6, "van")))}
PARKED.update({(-1, k): p for k, p in ((-6, (2, "car")), (-4, (3, "car")), (-3, (1, "car")), (-1, (0, "van")),
                                       (0, (6, "car")), (2, (4, "car")), (3, (5, "car")), (5, (1, "car")))})
SENSORS = [("rear", x, -REAR, a) for x, a in ((-.78, -28), (-.30, -6), (.30, 6), (.78, 28))] \
    + [("front", x, FRONT, a) for x, a in ((-.76, -28), (-.28, -6), (.28, 6), (.76, 28))]
REACH = dict(rear=1.8, front=1.2)
COLOURS = ((.35, "#ff3b30"), (.70, "#ff8a1f"), (1.15, "#ffd23c"), (9, "#5bd07a"))


def colour_of(metres):
    return next(c for limit, c in COLOURS if metres < limit)


# Scene --------------------------------------------------------------------------

def ground_image():
    """Asphalt, bays, arrows and a hatched field, 2 cm per pixel. North is up."""
    size = 2048
    rng = np.random.default_rng(4)
    noise = 9 * rng.standard_normal((size, size), np.float32)
    for step in (4, 16, 64, 256):
        coarse = rng.normal(0, 5, (size // step + 1,) * 2).astype(np.float32)
        noise += np.asarray(Image.fromarray(coarse).resize((size, size), Image.BICUBIC))
    paint = Image.new("L", (size, size))
    draw = ImageDraw.Draw(paint)
    p = lambda x, y: ((x + SPAN) * 50, (SPAN - y) * 50)
    for side in (-1, 1):
        for k in range(-7, 8):
            draw.line([p(k * BAY, side * AISLE), p(k * BAY, side * (AISLE + DEEP))], 225, 6)
        draw.line([p(-7 * BAY, side * (AISLE + DEEP)), p(7 * BAY, side * (AISLE + DEEP))], 225, 6)
    for x, way in ((-11, 1), (6, 1), (-4, 1)):
        a = [(-1.4, -.09), (.4, -.09), (.4, -.34), (1.4, 0), (.4, .34), (.4, .09), (-1.4, .09)]
        draw.polygon([p(x + way * u, -.6 + v) for u, v in a], 200)
    x0 = 3 * BAY                              # Hatched bay, a loading zone
    for k in range(9):
        a = np.array([[x0, AISLE + .62 * k], [x0 + BAY, AISLE + .62 * k + 1.5]])
        a[:, 1] = np.minimum(a[:, 1], AISLE + DEEP)
        draw.line([p(*a[0]), p(*a[1])], 215, 8)
    wear = np.asarray(paint.filter(ImageFilter.GaussianBlur(.7)), np.float32) / 255 * np.clip(1.05 - np.abs(noise) / 34, .35, 1)
    base = np.repeat(np.clip(92 + noise, 40, 160)[..., None], 3, 2)
    base += (np.array([228, 226, 215], np.float32) - base) * wear[..., None]
    stains = Image.new("L", (size, size))
    draw = ImageDraw.Draw(stains)
    for _ in range(46):
        x, y, r = *rng.uniform(0, size, 2), rng.uniform(8, 34)
        draw.ellipse((x - r, y - r * .8, x + r, y + r * .8), int(rng.uniform(30, 110)))
    base *= 1 - np.asarray(stains.filter(ImageFilter.GaussianBlur(5)), np.float32)[..., None] / 400
    lines = Image.new("L", (size, size))     # Tar joints
    draw = ImageDraw.Draw(lines)
    for x in (-14.2, 1.9, 13.1):
        draw.line([p(x, -SPAN), p(x + .5, SPAN)], 120, 3)
    base *= 1 - np.asarray(lines, np.float32)[..., None] / 400
    return Image.fromarray(base.clip(0, 255).astype(np.uint8))


def brick_image():
    size, rng = 256, np.random.default_rng(2)
    image = Image.new("RGB", (size, size), (150, 142, 132))
    draw = ImageDraw.Draw(image)
    for row in range(16):
        for k in range(-1, 5):
            x, tone = k * 64 + 32 * (row & 1), rng.uniform(.82, 1.12)
            draw.rectangle((x + 2, row * 16 + 2, x + 61, row * 16 + 13), tuple(int(c * tone) for c in (158, 92, 72)))
    return image


def sign_image():
    image = Image.new("RGB", (128, 128), (22, 88, 170))
    ImageDraw.Draw(image).text((64, 66), "P", (255, 255, 255), render.font(104), anchor="mm")
    return image


@cache
def textures():
    return Textures(dict(ground=ground_image(), brick=brick_image(), sign=sign_image(), shadow=render.shadow_image()))


def parked():
    """Pose of every parked car: middle of the body, heading, paint and shape."""
    rng = np.random.default_rng(12)
    for (side, k), (paint, shape) in PARKED.items():
        y = side * (AISLE + .15 + rng.uniform(2.25, 2.5))
        yield (k + .5) * BAY + rng.uniform(-.08, .08), y, (0 if side > 0 else np.pi) + rng.uniform(-.02, .02) + (np.pi if rng.random() < .3 else 0), paint, shape


@cache
def scenery():
    names = textures().names
    far = 260
    ground = np.array([[-SPAN, -SPAN, 0, 0, 1], [SPAN, -SPAN, 0, 1, 1], [SPAN, SPAN, 0, 1, 0], [-SPAN, SPAN, 0, 0, 0]])
    parts = [Mesh(np.column_stack([ground, np.full((4, 3), .92)]), [(0, 1, 2, names["ground"]), (0, 2, 3, names["ground"])])]
    for x0, y0, x1, y1, c in ((-far, SPAN, far, far, (.36, .43, .27)), (-far, -far, far, -SPAN, (.36, .43, .27)),
                              (-far, -SPAN, -SPAN, SPAN, (.33, .34, .35)), (SPAN, -SPAN, far, SPAN, (.33, .34, .35))):
        parts.append(Mesh([[x0, y0, 0, 0, 0, *c], [x1, y0, 0, 0, 0, *c], [x1, y1, 0, 0, 0, *c], [x0, y1, 0, 0, 0, *c]],
                          [(0, 1, 2, -1), (0, 2, 3, -1)]))
    edge = AISLE + DEEP
    parts += [box(-SPAN, edge + .10, 0, SPAN, edge + .25, .13, (.72, .72, .70)),
              box(-SPAN, edge + .25, 0, SPAN, edge + 2.05, .12, (.60, .58, .55)),
              box(-SPAN, -edge - .55, 0, SPAN, -edge - .30, 2.3, (1, 1, 1), names["brick"]),
              box(-SPAN, 15.6, 0, 9.5, 24, 6.8, (.95, .88, .78), names["brick"], 3.2),
              box(11.5, 17, 0, 20, 25, 9.5, (.74, .73, .70))]
    for k in range(9):                       # Windows of the two buildings
        parts.append(box(-19.5 + 3.2 * k, 15.54, 1.0, -18 + 3.2 * k, 15.6, 2.5, (.16, .20, .25)))
        parts.append(box(-19.5 + 3.2 * k, 15.54, 4.0, -18 + 3.2 * k, 15.6, 5.5, (.16, .20, .25)))
    for i, x in enumerate(np.arange(-19.6, 20, 1.15)):
        if not -1.2 < x < 3.4:
            parts.append(crown(x, edge + 2.9, .05, .78, 1.35 + .2 * (i % 3), (.20, .36, .16), i))
    for i, (x, y) in enumerate(((-14, 13.2), (-7.4, 12.8), (6.6, 13), (13.8, 12.6), (-9, -14), (3, -13.4), (12, -14.6))):
        parts += [tube(x, y, 0, 2.3, .14, .10, (.32, .25, .19)), crown(x, y, 1.7, 1.7, 3.4, (.24, .40, .18), 40 + i)]
    for x in (-10, 7.5):
        parts += [tube(x, edge + .6, .1, 5.2, .06, .05, (.55, .56, .58)), box(x - .12, edge - .5, 5.1, x + .12, edge + .6, 5.2, (.5, .5, .5))]
    parts += [tube(GOAL_X + .62, edge - .22, 0, .92, .055, .055, (.95, .78, .12)),
              tube(GOAL_X + .62, edge - .22, .60, .72, .058, .058, (.1, .1, .1)),
              tube(5.0 * BAY, edge + .5, .1, 2.6, .035, .035, (.6, .6, .6)),
              box(5.0 * BAY - .30, edge + .44, 2.0, 5.0 * BAY + .30, edge + .47, 2.6, (1, 1, 1), names["sign"], .6)]
    shade = []
    for x, y, heading, paint, shape in parked():
        body, dark, _ = render.car(shape, paint)
        parts.append(body.moved(x, y, heading))
        dark = dark.moved(x, y, heading)
        dark.triangles = dark.triangles + np.array([0, 0, 0, names["shadow"]])
        shade.append(dark)
    return Mesh.join(parts + shade)


def outline(half, front, back, step=.06):
    """Points around a rectangle, seen from above."""
    x, y = np.arange(-half, half + step, step), np.arange(-back, front + step, step)
    return np.concatenate([np.stack([x, np.full_like(x, front)], 1), np.stack([x, np.full_like(x, -back)], 1),
                           np.stack([np.full_like(y, half), y], 1), np.stack([np.full_like(y, -half), y], 1)])


@cache
def obstacles():
    """What the distance sensors can hit, as points on the ground plan."""
    rows, edge = [], AISLE + DEEP
    for x, y, heading, _, shape in parked():
        _, _, (half, front) = render.car(shape, 0)
        p = outline(half * .97, front, front)
        rows.append(np.stack([x + p[:, 0] * np.cos(heading) + p[:, 1] * np.sin(heading),
                              y - p[:, 0] * np.sin(heading) + p[:, 1] * np.cos(heading)], 1))
    line = np.arange(-SPAN, SPAN, .06)
    rows.append(np.stack([line, np.full_like(line, -edge - .30)], 1))
    rows.append(np.stack([line, np.full_like(line, edge + 2.15)], 1))
    turn = np.linspace(0, 2 * np.pi, 9)
    rows.append(np.stack([GOAL_X + .62 + .055 * np.cos(turn), edge - .22 + .055 * np.sin(turn)], 1))
    return np.concatenate(rows)


class Walker:
    """A pedestrian on the footpath behind the bays."""

    def __init__(self):
        self.x, self.way, self.t = 9.0, -1, 0.0

    def advance(self, dt):
        self.t += dt
        self.x += self.way * 1.15 * dt
        if abs(self.x) > 13:
            self.way = -self.way
            self.x = 13 * np.sign(self.x)

    def mesh(self):
        y, swing = AISLE + DEEP + 1.1, .26 * np.sin(self.t * 5.6)
        parts = [tube(0, 0, .82, 1.42, .17, .20, (.72, .24, .16)), crown(0, 0, 1.47, .11, .27, (.80, .60, .48), 3),
                 crown(0, .01, 1.56, .12, .20, (.18, .12, .09), 5)]
        for side in (-1, 1):
            leg = tube(side * .09, 0, .12, .84, .07, .085, (.14, .17, .26))
            leg.vertices[:, 1] += side * swing * np.clip((.84 - leg.vertices[:, 2]) / .72, 0, 1)
            arm = tube(side * .25, 0, .82, 1.38, .045, .05, (.66, .22, .15))
            arm.vertices[:, 1] -= side * swing * np.clip((1.38 - arm.vertices[:, 2]) / .56, 0, 1)
            parts += [leg, arm]
        return Mesh.join(parts).moved(self.x, y, self.way * np.pi / 2)

    def points(self):
        turn = np.linspace(0, 2 * np.pi, 9)
        return np.stack([self.x + .2 * np.cos(turn), AISLE + DEEP + 1.1 + .2 * np.sin(turn)], 1)


# Our car ------------------------------------------------------------------------

def path():
    """The reverse path: along the aisle, a quarter circle and straight into the bay."""
    y0, stop = -1.0, AISLE + DEEP - REAR - .52
    turn = np.linspace(0, np.pi / 2, 40)
    return np.concatenate([np.stack([np.linspace(GOAL_X + TURN + 5, GOAL_X + TURN, 60, endpoint=False), np.full(60, y0)], 1),
                           np.stack([GOAL_X + TURN - TURN * np.sin(turn), y0 + TURN - TURN * np.cos(turn)], 1),
                           np.stack([np.full(80, GOAL_X), np.linspace(y0 + TURN, stop + 4, 81)[1:]], 1)]), stop


class Parking:
    """Our car in the car park. The automatic manoeuvre is a small state machine over real pedals and selector."""

    def __init__(self, car):
        self.car, self.walker = car, Walker()
        self.steer = self.want = 0.0          # Wheel angle, positive to the right
        self.automatic, self.speed = True, 0.0
        self.line, self.end = path()
        self.enter()
        self.distances = {}

    def enter(self):
        self.x, self.y, self.heading = -15.0, -1.0, np.pi / 2
        self.phase, self.since = "arrive", 0.0

    @property
    def pose(self):
        return self.x, self.y, self.heading

    def follow(self, points, back):
        """Pure pursuit towards a point ahead of, or behind, the rear axle. Return the wheel angle."""
        gap = np.hypot(points[:, 0] - self.x, points[:, 1] - self.y)
        near, reach = gap.argmin(), 1.5
        later = np.flatnonzero(gap[near:] > reach)
        target = points[near + later[0]] if len(later) else points[-1]
        dx, dy = target[0] - self.x, target[1] - self.y
        side = dx * np.cos(self.heading) - dy * np.sin(self.heading)
        along = dx * np.sin(self.heading) + dy * np.cos(self.heading)
        bend = 2 * side / max(dx * dx + dy * dy, .2)
        return float(np.clip(np.arctan(WHEELBASE * bend), -MAX_STEER, MAX_STEER)) if (along < 0) == back else 0.0

    def pedals(self, kmh):
        """Hold a walking pace against creep and the engine idle."""
        error = kmh - self.car.speed_kmh
        if kmh <= 0:
            return dict(throttle=0.0, brake=.35)
        return dict(throttle=float(np.clip(.03 * error, 0, .12)), brake=float(np.clip(-.07 * error, 0, .35)))

    def drive(self):
        """One decision of the simulated driver."""
        car, went = self.car, self.since > 1.0
        still = car.speed_kmh < .05
        go = lambda phase: (setattr(self, "phase", phase), setattr(self, "since", 0.0))
        kmh = 0.0
        if self.phase == "arrive":
            self.want, goal = 0.0, GOAL_X + TURN + .9
            kmh = min(11.0, max(0.0, 5.5 * (goal - self.x)))
            if still and self.x > goal - .8:
                go("stopped")
        elif self.phase == "stopped" and went:
            car.command(dict(selector="R", brake=.35))
            go("reverse")
        elif self.phase == "reverse" and went:
            self.want, left = self.follow(self.line, True), self.end - self.y
            kmh = min(3.6, max(0.0, 3.2 * left)) if self.heading > np.pi * .8 else 3.6
            if still and left < .15 or min((d for n, d in self.distances.items() if n[0] == "rear"), default=9) < .30:
                go("parked")
        elif self.phase == "parked":
            self.want = 0.0
            if self.since > 4.0:
                car.command(dict(selector="D", brake=.35))
                go("leave")
        elif self.phase == "leave" and went:
            way = np.concatenate([self.line[60:][::-1], [[self.line[60, 0] + 12, self.line[60, 1]]]])
            self.want, kmh = self.follow(way, False), 9.0
            if self.x > 17.5:
                self.enter()
        car.command(self.pedals(kmh))

    def manual(self, steer=None, pace=None):
        """Selector and pace come from the page. Without a pace the brake holds the car."""
        self.automatic = False
        if steer is not None:
            self.want = float(np.clip(steer, -1, 1)) * MAX_STEER
        if pace is not None:
            self.speed = float(np.clip(pace, 0, 8))

    def advance(self):
        if self.automatic:
            self.drive()
        else:
            blocked = min((d for n, d in self.distances.items() if n[0] == ("rear" if self.car.selector == "R" else "front")), default=9) < .22
            self.car.command(self.pedals(0 if blocked or self.car.selector in "PN" else self.speed))
        self.since += STEP_S
        before = self.car.mps
        self.car.advance(1)
        metres = (before + self.car.mps) / 2 * STEP_S
        self.steer += float(np.clip(self.want - self.steer, -STEER_RATE * STEP_S, STEER_RATE * STEP_S))
        turn = metres * np.tan(self.steer) / WHEELBASE
        self.x += metres * np.sin(self.heading + turn / 2)
        self.y += metres * np.cos(self.heading + turn / 2)
        self.heading += turn
        self.walker.advance(STEP_S)
        self.distances = self.sense()

    def sense(self):
        """Closest point inside the 70 degree cone of every sensor, 1 cm steps."""
        points = np.concatenate([obstacles(), self.walker.points()])
        dx, dy = points[:, 0] - self.x, points[:, 1] - self.y
        c, s = np.cos(self.heading), np.sin(self.heading)
        x, y = dx * c - dy * s, dx * s + dy * c
        close = (np.abs(x) < 3.2) & (y > -REAR - 2) & (y < FRONT + 2)
        x, y, found = x[close], y[close], {}
        for i, (end, sx, sy, angle) in enumerate(SENSORS):
            way = -1 if end == "rear" else 1
            a = np.radians(angle)
            ex, ey = np.sin(a), way * np.cos(a)
            gx, gy = x - sx, y - sy
            gap = np.hypot(gx, gy)
            seen = gap[(gx * ex + gy * ey > gap * .82) & (gap < REACH[end])]
            if len(seen):
                found[end, i % 4] = round(float(seen.min()), 2)
        return found

    def state(self):
        return dict(phase=self.phase if self.automatic else "manual", x=round(self.x, 3), y=round(self.y, 3),
                    heading=round(self.heading, 4), steer_deg=round(float(np.degrees(self.steer)), 1),
                    distances={f"{end}{i}": d for (end, i), d in self.distances.items()})


# Pictures -----------------------------------------------------------------------

class Pictures:
    """Cameras of our car. Every picture is a new raytrace of the current pose, never a copy."""

    def __init__(self):
        self.rear = Camera((0, -REAR - .03, .98), np.pi, np.radians(-33), (1280, 720), 138, face=(576, 576), mirror=True, tall=112)
        small = dict(size=(640, 480), field=184, face=(512, 512), tall=124, vignette=0, k=-.02)
        self.around = [Camera((0, FRONT + .03, .62), 0, np.radians(-42), **small),
                       Camera((HALF + .16, 1.92, 1.02), np.pi / 2, np.radians(-52), **small),
                       Camera((0, -REAR - .03, .98), np.pi, np.radians(-42), **small),
                       Camera((-HALF - .16, 1.92, 1.02), -np.pi / 2, np.radians(-52), **small)]
        self.scale, self.bird_size = 52, (400, 720)
        self.table, self.weight = self._stitch()
        self.sources = np.zeros((4, 480, 640), np.uint32)
        self.bird = np.zeros((720, 400), np.uint32)
        self.model, self.cover = self._model()

    def _ground(self, px, py):
        """Bird view pixel to the car frame, the middle of the body in the middle."""
        return (px - self.bird_size[0] / 2) / self.scale, (self.bird_size[1] / 2 - py) / self.scale + MIDDLE

    def _stitch(self):
        w, h = self.bird_size
        y, x = np.mgrid[:h, :w].astype(float)
        gx, gy = self._ground(x + .5, y + .5)
        side = np.maximum(np.abs(gx) - HALF, 0)
        ends = np.where(gy > MIDDLE, gy - FRONT, -REAR - gy)
        angle = np.degrees(np.arctan2(np.maximum(ends, 0), np.maximum(side, 1e-6)))
        share = np.clip((angle - 34) / 16, 0, 1)
        first = np.where(gy > MIDDLE, 0, 2)
        second = np.where(gx > 0, 1, 3)
        table = np.full((h, w, 8), -1, np.int32)
        for k, (ox, oy) in enumerate(((.25, .25), (.75, .25), (.25, .75), (.75, .75))):
            sx, sy = self._ground(x + ox, y + oy)
            points = np.stack([sx, sy, np.zeros_like(sx)], -1)
            for i, camera in enumerate(self.around):
                uv, _ = camera.project(points)
                u, v = uv[..., 0].astype(int), uv[..., 1].astype(int)
                good = (u >= 0) & (v >= 0) & (u < 640) & (v < 480)
                index = np.where(good, i * 640 * 480 + v * 640 + u, -1)
                table[..., k] = np.where(first == i, index, table[..., k])
                table[..., 4 + k] = np.where(second == i, index, table[..., 4 + k])
        for half in (table[..., :4], table[..., 4:]):
            half[(half < 0).any(-1)] = -1
        share = np.where(table[..., 0] < 0, 0, np.where(table[..., 4] < 0, 1, share))
        return np.ascontiguousarray(table), (share * 255).astype(np.uint8)

    def _model(self):
        """Our own car from far above, drawn once."""
        w, h = self.bird_size
        far = 200.0
        body, _, _ = render.car("car", 2)
        face = dict(fx=self.scale * far, fy=self.scale * far, cx=w / 2, cy=h / 2, w=w, h=h)
        out, depth = np.zeros((h, w), np.uint32), np.zeros((h, w), np.float32)
        view = np.array([[1, 0, 0, 0], [0, -1, 0, 0], [0, 0, -1, far]], float)
        render.draw(body, textures(), view, face, dict(render.DAY, fog=0), out, depth)
        return out, depth > 0

    def world(self, parking):
        names = textures().names
        lamps = parking.car.brake > .05
        body, dark, _ = render.car("car", 2, lamps, parking.car.selector == "R")
        x, y, heading = parking.pose
        at = x + MIDDLE * np.sin(heading), y + MIDDLE * np.cos(heading), heading
        dark = dark.moved(*at)
        dark.triangles = dark.triangles + np.array([0, 0, 0, names["shadow"]])
        return Mesh.join([parking.walker.mesh(), body.moved(*at), scenery(), dark])

    def rear_view(self, parking, mesh=None):
        image = self.rear.shoot(mesh or self.world(parking), textures(), parking.pose, render.DAY).copy()
        self.guides(image, parking)
        return image

    def bird_view(self, parking, mesh=None):
        mesh = mesh or self.world(parking)
        for i, camera in enumerate(self.around):
            self.sources[i] = camera.shoot(mesh, textures(), parking.pose, render.DAY)
        render.library().blend_map(self.sources.ctypes.data, self.table.ctypes.data, self.weight.ctypes.data,
                                   self.bird.size, self.bird.ctypes.data)
        image = np.where(self.cover, self.model, self.bird)
        self.sectors(image, parking.distances)
        return image

    def track(self, steer, side, metres):
        """Ground points that a rear corner passes when the car reverses with this wheel angle."""
        bend = np.tan(steer) / WHEELBASE
        d = np.asarray(metres, float)
        if abs(bend) < 1e-4:
            return np.stack([np.full_like(d, side), -REAR - d], 1)
        # The corner turns around the same centre as the rear axle.
        cx, radius = 1 / bend, np.hypot(1 / bend - side, REAR)
        start = np.arctan2(-REAR, side - cx)
        turn = start + np.sign(bend) * d / radius
        return np.stack([cx + radius * np.cos(turn), radius * np.sin(turn)], 1)

    def guides(self, image, parking):
        def show(points, half, colour, alpha=1.0):
            uv, angle = self.rear.project(np.column_stack([points, np.full(len(points), .01)]))
            good = angle < np.radians(80)
            if good.sum() > 1:
                stroke(image, uv[good], half, colour, alpha)
        wide, metres = HALF + .06, np.linspace(.12, 3.2, 40)
        for side in (-wide, wide):
            show(self.track(0, side, metres), 1.3, "#ffffff", .55)
        for side in (-wide, wide):
            line = self.track(parking.steer, side, metres)
            show(line, 4.2, "#000000", .35)
            show(line, 2.7, "#ffb000")
        for metre, colour in ((.4, "#ff3b30"), (1.0, "#ffb000"), (2.0, "#ffb000"), (3.0, "#ffb000")):
            across = np.concatenate([self.track(parking.steer, side, [metre]) for side in np.linspace(-wide, wide, 12)])
            if metre < 1:
                show(across, 2.7, colour)
            else:
                show(across[:3], 2.2, colour)
                show(across[-3:], 2.2, colour)

    def sectors(self, image, distances):
        """Coloured arcs around our car in the bird view, the nearer the redder."""
        for i, (end, sx, sy, angle) in enumerate(SENSORS):
            metres = distances.get((end, i % 4))
            if metres is None:
                continue
            way = -1 if end == "rear" else 1
            a = np.radians(np.linspace(angle - 19, angle + 19, 9))
            # Arc centres sit inside the bumper so that the four pieces join.
            ox, oy = sx * .55, sy - way * .55
            points = lambda r: np.stack([self.bird_size[0] / 2 + self.scale * (ox + (r + .55) * np.sin(a)),
                                         self.bird_size[1] / 2 - self.scale * (oy - MIDDLE + way * (r + .55) * np.cos(a))], 1)
            colour = colour_of(metres)
            fill(image, np.concatenate([points(.10), points(metres)[::-1]]), colour, .30)
            stroke(image, points(metres), 2.6, colour, .95)


def tone_interval(distances):
    """Seconds between two sound starts, 0 for a steady tone and None for silence. End of the car second."""
    rear = min((d for (end, _), d in distances.items() if end == "rear"), default=None)
    front = min((d for (end, _), d in distances.items() if end == "front"), default=None)
    best = min((d for d in (rear, front) if d is not None), default=None)
    if best is None:
        return None, None
    end = "rear" if rear == best else "front"
    return 0.0 if best < .30 else .12 + .75 * (best - .30) / 1.5, end
