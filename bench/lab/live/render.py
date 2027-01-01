"""Python side of render.c: textures, meshes, lenses and overlay drawing.

World axes: x right, y forward, z up, metres. A camera looks along its own z axis.
The C file is compiled once per change into .local-mmi/linux/live-render.
"""
import ctypes
from functools import cache
import hashlib
import os
from pathlib import Path
import platform
import subprocess

import numpy as np
from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).resolve().parent
BLEND = 65536


class _Texture(ctypes.Structure):
    _fields_ = [("texels", ctypes.c_void_p), ("bits", ctypes.c_int32), ("levels", ctypes.c_int32)]


class _Face(ctypes.Structure):
    _fields_ = [("view", ctypes.c_float * 12), ("fx", ctypes.c_float), ("fy", ctypes.c_float), ("cx", ctypes.c_float),
                ("cy", ctypes.c_float), ("w", ctypes.c_int32), ("h", ctypes.c_int32), ("fog", ctypes.c_float),
                ("sun", ctypes.c_float), ("mist", ctypes.c_uint8 * 4), ("sky", ctypes.c_uint8 * 4)]


@cache
def library():
    source = HERE / "render.c"
    # -march=native ties the file to this processor.
    model = next((line for line in Path("/proc/cpuinfo").read_text().splitlines() if line.startswith("model name")), "")
    key = hashlib.sha256(source.read_bytes() + (platform.machine() + model).encode()).hexdigest()[:16]
    folder = HERE.parents[1] / ".local-mmi/linux/live-render"
    path = folder / f"{key}.so"
    if not path.exists():
        folder.mkdir(parents=True, exist_ok=True)
        draft = folder / f".{key}.{os.getpid()}"
        subprocess.run(["gcc", "-O3", "-march=native", "-ffast-math", "-fno-finite-math-only", "-fopenmp", "-shared",
                        "-fPIC", "-o", draft, source, "-lm"], check=True)
        draft.replace(path)
    lib = ctypes.CDLL(str(path))
    lib.stroke.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_int, ctypes.c_float,
                           ctypes.c_uint32, ctypes.c_float]
    lib.fill.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_int, ctypes.c_uint32,
                         ctypes.c_float]
    lib.place.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int] + [ctypes.c_float] * 4 + [ctypes.c_void_p] \
        + [ctypes.c_int] * 5
    lib.mesh_draw.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p,
                              ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    lib.lens_map.argtypes = lib.blend_map.argtypes = [ctypes.c_void_p] * 3 + [ctypes.c_int, ctypes.c_void_p]
    return lib


# Textures -----------------------------------------------------------------------

def mipmapped(image):
    """Mip chain of one square power-of-two RGBA picture as BGRA words."""
    size, levels = image.width, []
    assert image.height == size and size & size - 1 == 0
    level = np.asarray(image.convert("RGBA"), np.float32)[..., [2, 1, 0, 3]]
    while True:
        levels.append((level + .5).astype(np.uint8).reshape(-1, 4))
        if len(level) == 1:
            break
        level = level.reshape(len(level) // 2, 2, len(level) // 2, 2, 4).mean((1, 3))
    return np.concatenate(levels).reshape(-1).view("<u4").copy(), size.bit_length() - 1


class Textures:
    def __init__(self, images):
        self.names = {name: i for i, name in enumerate(images)}
        self.data = [mipmapped(image) for image in images.values()]
        self.table = (_Texture * len(images))(*(_Texture(d.ctypes.data, bits, bits + 1) for d, bits in self.data))


# Meshes -------------------------------------------------------------------------

class Mesh:
    """Vertices x y z u v r g b and triangles a b c texture."""

    def __init__(self, vertices, triangles):
        self.vertices = np.ascontiguousarray(vertices, np.float32).reshape(-1, 8)
        self.triangles = np.ascontiguousarray(triangles, np.int32).reshape(-1, 4)

    @staticmethod
    def join(parts):
        parts, vertices, triangles, base = [p for p in parts if p], [], [], 0
        for part in parts:
            vertices.append(part.vertices)
            moved = part.triangles.copy()
            moved[:, :3] += base
            triangles.append(moved)
            base += len(part.vertices)
        return Mesh(np.concatenate(vertices), np.concatenate(triangles))

    def moved(self, x, y, heading=0.0, z=0.0, tint=None):
        """Turn clockwise by heading from +y, then shift. Light is baked, the turn is good enough for a camera."""
        vertices, c, s = self.vertices.copy(), np.cos(heading), np.sin(heading)
        vertices[:, 0] = x + self.vertices[:, 0] * c + self.vertices[:, 1] * s
        vertices[:, 1] = y - self.vertices[:, 0] * s + self.vertices[:, 1] * c
        vertices[:, 2] += z
        if tint is not None:
            vertices[:, 5:] *= tint
        return Mesh(vertices, self.triangles)


SUN = np.array([.45, -.35, .82]) / np.linalg.norm([.45, -.35, .82])


def lit(normals, colour):
    """Sky from above plus one sun. Colours are 0 to 1 and may exceed it a little."""
    normals = np.asarray(normals, float)
    normals = normals / np.maximum(np.linalg.norm(normals, axis=-1, keepdims=True), 1e-9)
    light = .42 + .18 * normals[..., 2:] + .55 * np.maximum(0, normals @ SUN)[..., None]
    return np.asarray(colour, float) * light


def grid_mesh(points, colour, texture=-1, uv=None, closed=False):
    """Quads between the rows of points[rows, columns, 3] with smooth normals."""
    points = np.asarray(points, float)
    rows, columns = points.shape[:2]
    along = np.gradient(points, axis=0) if rows > 1 else np.zeros_like(points)
    across = np.gradient(points, axis=1)
    normals = np.cross(across, along)
    colour = lit(normals, np.broadcast_to(np.asarray(colour, float), points.shape))
    vertices = np.zeros((rows, columns, 8))
    vertices[..., :3], vertices[..., 5:] = points, colour
    if uv is not None:
        vertices[..., 3:5] = uv
    index = np.arange(rows * columns).reshape(rows, columns)
    a, b, c, d = (index[:-1, :-1], index[1:, :-1], index[1:, 1:], index[:-1, 1:])
    triangles = np.stack([np.stack([a, b, c], -1), np.stack([a, c, d], -1)], 2).reshape(-1, 3)
    return Mesh(vertices, np.column_stack([triangles, np.full(len(triangles), texture)]))


def box(x0, y0, z0, x1, y1, z1, colour, texture=-1, metres=2.0):
    """Six flat faces. A texture repeats every given metres on the sides."""
    parts = []
    corners = lambda *rows: np.array(rows, float).reshape(2, 2, 3)
    sides = (
        (corners((x0, y0, z0), (x0, y0, z1), (x1, y0, z0), (x1, y0, z1)), (0, -1, 0), (x1 - x0, z1 - z0)),
        (corners((x1, y1, z0), (x1, y1, z1), (x0, y1, z0), (x0, y1, z1)), (0, 1, 0), (x1 - x0, z1 - z0)),
        (corners((x0, y1, z0), (x0, y1, z1), (x0, y0, z0), (x0, y0, z1)), (-1, 0, 0), (y1 - y0, z1 - z0)),
        (corners((x1, y0, z0), (x1, y0, z1), (x1, y1, z0), (x1, y1, z1)), (1, 0, 0), (y1 - y0, z1 - z0)),
        (corners((x0, y0, z1), (x0, y1, z1), (x1, y0, z1), (x1, y1, z1)), (0, 0, 1), (x1 - x0, y1 - y0)))
    for points, normal, (wide, high) in sides:
        vertices = np.zeros((2, 2, 8))
        vertices[..., :3] = points
        vertices[..., 5:] = lit(np.array(normal, float), colour)
        vertices[..., 3] = np.array([[0, 0], [1, 1]]) * wide / metres
        vertices[..., 4] = -np.array([[0, 1], [0, 1]]) * high / metres
        parts.append(Mesh(vertices, [(0, 1, 3, texture), (0, 3, 2, texture)]))
    return Mesh.join(parts)


def tube(x, y, z0, z1, r0, r1, colour, sides=12, cap=True, texture=-1):
    angle = np.linspace(0, 2 * np.pi, sides + 1)
    rows = [np.stack([x + r * np.cos(angle), y + r * np.sin(angle), np.full(sides + 1, z)], -1)
            for z, r in ((z0, r0), (z1, r1)) + (((z1, 1e-3),) if cap else ())]
    normals = np.stack([np.cos(angle), np.sin(angle), np.full(sides + 1, .1)], -1)
    mesh = grid_mesh(np.array(rows), colour, texture)
    light = np.array([lit(normals, colour), lit(normals, colour)] + ([lit(np.broadcast_to([0, 0, 1.], normals.shape), colour)] if cap else []))
    mesh.vertices[:, 5:] = light.reshape(-1, 3)
    return mesh


def crown(x, y, z, radius, height, colour, seed=0):
    """An irregular rounded shape for bushes and trees."""
    rng = np.random.default_rng(seed)
    polar, around = np.meshgrid(np.linspace(0, np.pi, 8), np.linspace(0, 2 * np.pi, 13), indexing="ij")
    bump = 1 + rng.uniform(-.16, .16, polar.shape)
    bump[:, -1] = bump[:, 0]
    points = np.stack([x + radius * bump * np.sin(polar) * np.cos(around), y + radius * bump * np.sin(polar) * np.sin(around),
                       z + height / 2 + height / 2 * bump * np.cos(polar)], -1)
    mesh = grid_mesh(points, colour)
    normals = points - np.array([x, y, z + height / 2])
    mesh.vertices[:, 5:] = lit(normals, np.asarray(colour) * rng.uniform(.8, 1.15, (*polar.shape, 1))).reshape(-1, 3)
    return mesh


# Side view of a saloon, x is the distance from the front bumper in metres.
SALOON = dict(length=4.50, width=1.82, axles=(.88, 3.52), wheel=.32,
              belt=((0, .58), (.12, .70), (.5, .80), (1.25, .90), (2.2, .93), (3.6, .97), (4.3, .97), (4.44, .93), (4.5, .62)),
              roof=((0, .58), (.12, .70), (.5, .80), (1.25, .92), (2.05, 1.36), (2.6, 1.43), (3.1, 1.40), (3.95, 1.03), (4.3, .99), (4.44, .94), (4.5, .62)),
              glass=(1.30, 3.90), plan=((0, .66), (.15, .82), (.6, .90), (1.4, .91), (3.6, .91), (4.2, .86), (4.5, .72)))
VAN = dict(length=5.10, width=1.95, axles=(.95, 4.05), wheel=.34,
           belt=((0, .60), (.10, .85), (.5, 1.02), (1.1, 1.10), (5.0, 1.12), (5.1, 1.10)),
           roof=((0, .60), (.10, .85), (.5, 1.03), (1.1, 1.30), (1.75, 1.88), (2.2, 1.97), (4.9, 1.95), (5.05, 1.85), (5.1, 1.12)),
           glass=(1.02, 2.35), plan=((0, .80), (.15, .93), (.6, .97), (5.0, .97), (5.1, .93)))
PAINTS = [(.80, .81, .83), (.10, .11, .13), (.45, .47, .50), (.62, .08, .09), (.10, .22, .48), (.90, .90, .88),
          (.16, .30, .27), (.55, .50, .42)]


@cache
def car(shape="car", paint=0, brakes=False, reverse=False):
    """A lofted body, facing +y, its centre between the axles at the origin on the ground."""
    form = VAN if shape == "van" else SALOON
    length, colour = form["length"], np.array(PAINTS[paint % len(PAINTS)])
    stations = np.unique(np.concatenate([np.linspace(0, length, 32), [p[0] for p in form["roof"]], [p[0] for p in form["belt"]]]))
    read = lambda name: np.interp(stations, *zip(*form[name]))
    belt, roof, plan = read("belt"), np.maximum(read("roof"), read("belt")), read("plan")
    y = length / 2 - stations
    rise = np.clip((roof - belt) / .45, 0, 1)
    sill = .22 + .10 * (np.abs(y) > length / 2 - .5)
    top = plan * (1 - .28 * rise)
    # Bottom, sill, shoulder, belt, roof edge, roof middle
    half = np.stack([plan * .90, plan * .985, plan, plan * .975, top, top * .5, top * 0], 1)
    high = np.stack([sill, sill + .10, belt * .62 + .06, belt, roof - .03 * rise, roof + .012, roof + .016], 1)
    points = np.stack([np.concatenate([-half, half[:, ::-1][:, 1:]], 1), np.repeat(y[:, None], 13, 1),
                       np.concatenate([high, high[:, ::-1][:, 1:]], 1)], -1)
    body = grid_mesh(points, colour)
    glass = np.array([.05, .06, .075])
    begin, end = form["glass"]
    column = np.arange(13)
    cover = np.zeros((len(stations) - 1, 12), bool)
    middle = (stations[:-1] + stations[1:]) / 2
    window = (middle > begin) & (middle < end) & (rise[:-1] + rise[1:] > .5)
    pillar = np.isin(np.arange(len(middle)), [np.abs(middle - p).argmin() for p in ((2.35, 3.35) if shape != "van" else (1.75,))])
    cover[window & ~pillar] |= np.isin(column[:-1], (3, 8))
    steep = np.abs(np.diff(roof)) / np.maximum(np.diff(stations), 1e-6) > .28
    screen = (middle > begin - .05) & (middle < end + .05) & steep
    cover[screen] |= np.isin(column[:-1], (4, 5, 6, 7))
    # Flat glass colour needs its own vertices.
    index = np.arange(len(stations) * 13).reshape(-1, 13)
    quads = np.stack([index[:-1, :-1], index[1:, :-1], index[1:, 1:], index[:-1, 1:]], -1)[cover]
    dark = body.vertices[quads.reshape(-1)].copy()
    slope = np.clip(dark[:, 5:] / np.maximum(colour, .05), 0, 1.4)
    dark[:, 5:] = glass * (.5 + 1.3 * slope)
    many = np.arange(len(quads)) * 4
    windows = Mesh(dark, np.concatenate([np.stack([many, many + 1, many + 2, many * 0 - 1], 1),
                                         np.stack([many, many + 2, many + 3, many * 0 - 1], 1)]))
    keep = ~np.concatenate([cover.reshape(-1)[:, None], cover.reshape(-1)[:, None]], 1).reshape(-1)
    body = Mesh(body.vertices, body.triangles[keep])
    w, front, back = form["width"] / 2, length / 2, -length / 2
    parts = [body, windows]
    cap = lambda station: Mesh.join([Mesh(np.column_stack([points[station], np.zeros((13, 2)), lit(np.broadcast_to([0., 1. if station == 0 else -1., .2], (13, 3)), colour * .8)]),
                                          [(0, i, i + 1, -1) for i in range(1, 12)])])
    parts += [cap(0), cap(-1)]
    under = [[-w * .9, front - .1, .22], [w * .9, front - .1, .22]], [[-w * .9, back + .1, .22], [w * .9, back + .1, .22]]
    parts.append(grid_mesh(np.array(under), (.03, .03, .03)))
    for axle in form["axles"]:
        for side in (-1, 1):
            parts.append(_wheel(side * (w - .10), length / 2 - axle, form["wheel"], side))
    hot = lambda x0, x1, yy, z0, z1, rgb: Mesh(np.array([[x0, yy, z0, 0, 0, *rgb], [x1, yy, z0, 0, 0, *rgb], [x1, yy, z1, 0, 0, *rgb],
                                                         [x0, yy, z1, 0, 0, *rgb]]), [(0, 1, 2, -1), (0, 2, 3, -1)])
    tail = (1.0, .10, .08) if brakes else (.45, .03, .03)
    edge = plan[-1]
    for side in (-1, 1):
        a, b = sorted((side * edge * .98, side * edge * .45))
        parts.append(hot(a, b, back - .012, belt[-1] + .10, belt[-1] + .24, tail))
        if reverse:
            c, d = sorted((side * edge * .55, side * edge * .45))
            parts.append(hot(c, d, back - .014, belt[-1] + .10, belt[-1] + .18, (1, 1, .95)))
        a, b = sorted((side * plan[0] * .99, side * plan[0] * .55))
        parts.append(hot(a, b, front + .012, belt[0] - .02, belt[0] + .10, (.95, .97, 1.0)))
    parts.append(hot(-.26, .26, back - .015, belt[-1] - .10, belt[-1] + .01, (.86, .86, .84)))
    parts.append(hot(-.26, .26, front + .013, .36, .47, (.86, .86, .84)))
    parts.append(hot(-.42, .42, front + .010, .50, .57, (.02, .02, .02)))
    if brakes:
        parts.append(hot(-.18, .18, back + .55, belt[-1] + .42, belt[-1] + .45, (1, .1, .08)))
    shadow = np.array([[-w - .55, front + .5, .012, 0, 0, 1, 1, 1], [w + .55, front + .5, .012, 1, 0, 1, 1, 1],
                       [w + .55, back - .5, .012, 1, 1, 1, 1, 1], [-w - .55, back - .5, .012, 0, 1, 1, 1, 1]])
    return Mesh.join(parts), Mesh(shadow, [(0, 1, 2, BLEND), (0, 2, 3, BLEND)]), (w, front)


def _wheel(x, y, radius, side):
    angle = np.linspace(0, 2 * np.pi, 19)
    ring = lambda r, dx: np.stack([np.full(19, x + side * dx), y + r * np.cos(angle), radius + r * np.sin(angle)], -1)
    tyre = grid_mesh(np.array([ring(radius, -.12), ring(radius, .10), ring(radius * .70, .11)]), (.05, .05, .055))
    hub = grid_mesh(np.array([ring(radius * .70, .105), ring(radius * .12, .09), ring(1e-3, .09)]), (.46, .47, .50))
    hub.vertices[19:38:2, 5:] *= .45
    hub.vertices[:19:2, 5:] *= .55
    return Mesh.join([tyre, hub])


def shadow_image(size=128):
    y, x = np.mgrid[:size, :size] / (size - 1) * 2 - 1
    soft = np.clip((1 - np.abs(x)) / .34, 0, 1) * np.clip((1 - np.abs(y)) / .16, 0, 1)
    soft = soft * soft * (3 - 2 * soft)
    return Image.fromarray(np.dstack([np.zeros((size, size, 3)), 165 * soft]).astype(np.uint8), "RGBA")


# Cameras ------------------------------------------------------------------------

def look(yaw, pitch, roll=0.0):
    """Rows of the camera axes in the car frame: right, down, forward. yaw 0 looks ahead, positive to the right."""
    cy, sy, cp, sp = np.cos(yaw), np.sin(yaw), np.cos(pitch), np.sin(pitch)
    forward = np.array([sy * cp, cy * cp, sp])
    right = np.array([cy, -sy, 0.0])
    down = np.cross(forward, right)
    if roll:
        right, down = right * np.cos(roll) + down * np.sin(roll), down * np.cos(roll) - right * np.sin(roll)
    return np.stack([right, down, forward])


class Camera:
    """One lens on the car. A fisheye picture comes from two pinhole faces that look 45 degrees to each side.

    The lens is equidistant with a cubic term: radius = focal * (angle + k * angle^3).
    """

    def __init__(self, position, yaw, pitch, size, field, k=-.03, face=(900, 900), mirror=False, tall=100, vignette=.35):
        self.position, self.size, self.mirror, self.k = np.array(position, float), size, mirror, k
        self.axes = look(yaw, pitch)
        half = np.radians(field) / 2
        self.focal = size[0] / 2 / (half + k * half ** 3)
        w, h = face
        self.faces = []
        turn = np.pi / 4
        for side in (-1, 1):
            c, s = np.cos(side * turn), np.sin(side * turn)
            turned = np.array([[c, 0, -s], [0, 1, 0], [s, 0, c]]) @ self.axes
            self.faces.append(dict(axes=turned, fx=w / 2, fy=h / 2 / np.tan(np.radians(tall) / 2), cx=w / 2, cy=h / 2, w=w, h=h))
        self.pixels = np.zeros((2, h, w), np.uint32)
        self.depth = np.zeros((h, w), np.float32)
        self.table, self.gain = self._table(vignette)
        self.image = np.zeros((size[1], size[0]), np.uint32)

    def rays(self, x, y):
        """Directions in camera axes of picture coordinates, before mirroring."""
        w, h = self.size
        dx, dy = (np.asarray(x, float) - w / 2) / self.focal, (np.asarray(y, float) - h / 2) / self.focal
        if self.mirror:
            dx = -dx
        radius = np.hypot(dx, dy)
        angle = radius.copy()
        for _ in range(6):
            angle -= (angle + self.k * angle ** 3 - radius) / (1 + 3 * self.k * angle ** 2)
        scale = np.where(radius > 1e-9, np.sin(angle) / np.maximum(radius, 1e-9), 1)
        return np.stack([dx * scale, dy * scale, np.cos(angle)], -1)

    def project(self, points):
        """Picture coordinates and depth of points in the car frame."""
        p = (np.asarray(points, float) - self.position) @ self.axes.T
        side = np.hypot(p[..., 0], p[..., 1])
        angle = np.arctan2(side, p[..., 2])
        radius = self.focal * (angle + self.k * angle ** 3)
        scale = radius / np.maximum(side, 1e-9)
        x = p[..., 0] * scale * (-1 if self.mirror else 1)
        return np.stack([self.size[0] / 2 + x, self.size[1] / 2 + p[..., 1] * scale], -1), angle

    def _table(self, vignette):
        w, h = self.size
        y, x = np.mgrid[:h, :w].astype(np.float32)
        table = np.zeros((h, w, 4), np.int32)
        for k, (ox, oy) in enumerate(((.25, .25), (.75, .25), (.25, .75), (.75, .75))):
            ray = self.rays(x + ox, y + oy)
            world = ray @ self.axes
            right = (ray[..., 0] > 0).astype(int)
            index = np.full((h, w), -1)
            for side, face in enumerate(self.faces):
                p = world @ face["axes"].T
                with np.errstate(divide="ignore", invalid="ignore"):
                    fx, fy = face["cx"] + face["fx"] * p[..., 0] / p[..., 2], face["cy"] + face["fy"] * p[..., 1] / p[..., 2]
                good = (right == side) & (p[..., 2] > 1e-3) & (fy >= 0) & (fy < face["h"]) & (fx > -2) & (fx < face["w"] + 1)
                ix = np.clip(np.where(good, fx, 0).astype(int), 0, face["w"] - 1)
                iy = np.where(good, fy, 0).astype(int)
                index = np.where(good, side * face["w"] * face["h"] + iy * face["w"] + ix, index)
            table[..., k] = index
        table[(table < 0).any(-1)] = -1
        radius = np.hypot(x - w / 2, y - h / 2) / np.hypot(w / 2, h / 2)
        return np.ascontiguousarray(table), (255 * (1 - vignette * radius ** 3)).astype(np.uint8)

    def shoot(self, mesh, textures, pose, light):
        """pose is x, y, heading of the car reference and optionally z and pitch on a slope."""
        for i, face in enumerate(self.faces):
            draw(mesh, textures, world_view(face["axes"], self.position, pose), face, light, self.pixels[i], self.depth)
        library().lens_map(self.pixels.ctypes.data, self.table.ctypes.data, self.gain.ctypes.data,
                           self.image.size, self.image.ctypes.data)
        return self.image


def world_view(axes, position, pose):
    """3 by 4 matrix from world to camera axes for a car at x, y, heading, z, pitch."""
    x, y, heading, z, pitch = (*pose, 0, 0)[:5]
    car = look(heading, pitch)                # right, down, forward of the car in the world
    car = np.stack([car[0], car[2], -car[1]])  # right, forward, up
    rotation = axes @ car
    return np.column_stack([rotation, -rotation @ np.array([x, y, z]) - axes @ position])


DAY = dict(fog=.004, mist=(214, 208, 200, 0), sky=(206, 160, 112, 0))


def draw(mesh, textures, view, face, light, out, depth):
    f = _Face((ctypes.c_float * 12)(*view.reshape(-1)), face["fx"], face["fy"], face["cx"], face["cy"], face["w"], face["h"],
              light["fog"], 0, (ctypes.c_uint8 * 4)(*light["mist"]), (ctypes.c_uint8 * 4)(*light["sky"]))
    if library().mesh_draw(mesh.vertices.ctypes.data, len(mesh.vertices), mesh.triangles.ctypes.data, len(mesh.triangles),
                           ctypes.byref(textures.table), ctypes.byref(f), out.ctypes.data, depth.ctypes.data) < 0:
        raise MemoryError


# Overlays -----------------------------------------------------------------------

def rgb(value):
    """#rrggbb to the pixel word."""
    return int(value[1:], 16)


def stroke(image, points, half, colour, alpha=1.0):
    points = np.ascontiguousarray(points, np.float32)
    library().stroke(image.ctypes.data, image.shape[1], image.shape[0], points.ctypes.data, len(points), half, rgb(colour), alpha)


def fill(image, points, colour, alpha=1.0):
    points = np.ascontiguousarray(points, np.float32)
    library().fill(image.ctypes.data, image.shape[1], image.shape[0], points.ctypes.data, len(points), rgb(colour), alpha)


def bar(image, x, y, w, h, colour, alpha=1.0):
    fill(image, [(x, y), (x + w, y), (x + w, y + h), (x, y + h)], colour, alpha)


def disc(image, x, y, radius, colour, alpha=1.0):
    angle = np.linspace(0, 2 * np.pi, 40, endpoint=False)
    fill(image, np.stack([x + radius * np.cos(angle), y + radius * np.sin(angle)], 1), colour, alpha)


def place(source, box_, out, target):
    """Bilinear copy of the source rectangle x0 y0 x1 y1 into left, top, width, height of the target picture."""
    left, top, w, h = target
    if min(left, top) < 0 or left + w > out.shape[1] or top + h > out.shape[0]:
        raise ValueError("Target outside the picture")
    if not source.flags.c_contiguous:
        source = np.ascontiguousarray(source)
    library().place(source.ctypes.data, source.shape[1], source.shape[0], *box_, out.ctypes.data, out.shape[1], left, top, w, h)


def fit(source, w, h, cover=True):
    """Source rectangle with the aspect of the target: cut the edges, or None to letterbox."""
    sh, sw = source.shape
    if sw * h > sh * w:
        wide = sh * w / h
        return (sw - wide) / 2, 0, (sw + wide) / 2, sh
    high = sw * h / w
    return 0, (sh - high) / 2, sw, (sh + high) / 2


@cache
def font(size):
    for path in (HERE.parent / "navigation_map/NotoSans-Regular.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
        if Path(path).exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default(size)


@cache
def _word(text, size):
    left, top, right, bottom = font(size).getbbox(text, anchor="ls")
    mask = Image.new("L", (right - left + 2, bottom - top + 2))
    ImageDraw.Draw(mask).text((1 - left, 1 - top), text, 255, font(size), anchor="ls")
    return np.asarray(mask, np.uint16), left - 1, top - 1


def write(image, x, y, text, size, colour="#ffffff", align="left"):
    """One line with its base line at y."""
    mask, left, top = _word(text, size)
    x = round(x) + left - (mask.shape[1] // 2 if align == "centre" else mask.shape[1] if align == "right" else 0)
    y = round(y) + top
    x0, y0, x1, y1 = max(x, 0), max(y, 0), min(x + mask.shape[1], image.shape[1]), min(y + mask.shape[0], image.shape[0])
    if x0 >= x1 or y0 >= y1:
        return
    part = image[y0:y1, x0:x1]
    under = part.view(np.uint8).reshape(*part.shape, 4) if part.flags.c_contiguous else \
        np.lib.stride_tricks.as_strided(part.view(np.uint8), (*part.shape, 4), (part.strides[0], 4, 1))
    m = mask[y0 - y:y1 - y, x0 - x:x1 - x, None]
    value = rgb(colour)
    ink = np.array([value & 255, value >> 8 & 255, value >> 16], np.uint16)
    under[..., :3] = (under[..., :3] * (255 - m) + ink * m + 127) // 255
