// The SIMULATED road seen from the driver seat. Geometry is generated from
// /route.json in chunks, nothing is loaded from the network.
import * as THREE from './vendor/three.module.js';

const CHUNK = 24;          // Route steps of 4 m
const AHEAD = 8, BEHIND = 1;
const EYE = { height: 1.24, side: -0.36 };
const SKY = {
  day: { top: 0x6f9cc4, low: 0xd3dde2, fog: 0xc6d2d8, near: 180, far: 760, hemi: 1.9, sun: 2.4, ground: 0x7c8460 },
  night: { top: 0x04060b, low: 0x101722, fog: 0x0b1018, near: 40, far: 430, hemi: 0.16, sun: 0.1, ground: 0x0a0c0e },
};
const FACADES = [0xd8b988, 0xc99a72, 0xe2d6bd, 0xb9a48c, 0xcfa79a, 0xd9cbb0];
const LEAVES = [0x4f6b34, 0x5d7a3b, 0x3f5a30, 0x6d8544];
const PAINTS = [0x8f2323, 0xd6d8d8, 0x23272b, 0x5d6b75, 0x2c4b73, 0xb8b2a4, 0x3e5642, 0x90969a];
const tint = hex => { const c = new THREE.Color(hex); return [c.r, c.g, c.b]; };
const mix = (a, b, t) => a + (b - a) * t;

function random(seed) {            // Mulberry32, the same scenery on every visit
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}
const noise = (i, j) => random(i * 7919 + j * 104729)();

class Builder {
  constructor() { this.position = []; this.normal = []; this.color = []; }

  triangle(a, b, c, color) {
    const ux = b[0] - a[0], uy = b[1] - a[1], uz = b[2] - a[2];
    const vx = c[0] - a[0], vy = c[1] - a[1], vz = c[2] - a[2];
    let nx = uy * vz - uz * vy, ny = uz * vx - ux * vz, nz = ux * vy - uy * vx;
    const length = Math.hypot(nx, ny, nz) || 1;
    nx /= length; ny /= length; nz /= length;
    this.position.push(...a, ...b, ...c);
    this.normal.push(nx, ny, nz, nx, ny, nz, nx, ny, nz);
    this.color.push(...color, ...color, ...color);
  }

  // Corners counter-clockwise from the visible side.
  quad(a, b, c, d, color) { this.triangle(a, b, c, color); this.triangle(a, c, d, color); }

  // A box in a local frame: origin at the centre of its floor.
  box(frame, w, h, l, color, roof = color) {
    const p = (x, y, z) => frame(x * w / 2, y * h, z * l / 2);
    this.quad(p(-1, 0, 1), p(1, 0, 1), p(1, 1, 1), p(-1, 1, 1), color);
    this.quad(p(1, 0, -1), p(-1, 0, -1), p(-1, 1, -1), p(1, 1, -1), color);
    this.quad(p(1, 0, 1), p(1, 0, -1), p(1, 1, -1), p(1, 1, 1), color);
    this.quad(p(-1, 0, -1), p(-1, 0, 1), p(-1, 1, 1), p(-1, 1, -1), color);
    this.quad(p(-1, 1, 1), p(1, 1, 1), p(1, 1, -1), p(-1, 1, -1), roof);
  }

  cone(frame, radius, from, to, color, sides = 6) {
    for (let i = 0; i < sides; i++) {
      const a = 2 * Math.PI * i / sides, b = 2 * Math.PI * (i + 1) / sides;
      this.triangle(frame(Math.sin(a) * radius, from, Math.cos(a) * radius),
        frame(Math.sin(b) * radius, from, Math.cos(b) * radius), frame(0, to, 0), color);
    }
  }

  mesh(material) {
    const geometry = new THREE.BufferGeometry();
    geometry.setAttribute('position', new THREE.Float32BufferAttribute(this.position, 3));
    geometry.setAttribute('normal', new THREE.Float32BufferAttribute(this.normal, 3));
    geometry.setAttribute('color', new THREE.Float32BufferAttribute(this.color, 3));
    return new THREE.Mesh(geometry, material);
  }
}

export class RoadScene {
  constructor(canvas, route, antialias = true) {
    this.route = route;
    this.steps = route.curvature.length;
    this.laps = [{ x: 0, y: 0, z: 0, heading: 0 }];
    this.renderer = new THREE.WebGLRenderer({ canvas, antialias, powerPreference: 'high-performance' });
    this.scene = new THREE.Scene();
    this.scene.fog = new THREE.Fog(0xffffff, 100, 700);
    this.camera = new THREE.PerspectiveCamera(48, 2, 0.1, 1400);
    this.camera.rotation.order = 'YXZ';
    this.solid = new THREE.MeshLambertMaterial({ vertexColors: true });
    this.glow = new THREE.MeshBasicMaterial({ vertexColors: true });
    this.hemisphere = new THREE.HemisphereLight(0xffffff, 0x606050, 1);
    this.sun = new THREE.DirectionalLight(0xfff1d8, 1);
    this.sun.position.set(-0.5, 0.8, 0.35);
    this.beam = new THREE.SpotLight(0xfff3dc, 0, 170, 0.5, 0.7, 1.1);
    this.scene.add(this.hemisphere, this.sun, this.beam, this.beam.target);
    this.chunks = new Map();
    this.cars = new Map();
    this.signals = new Map();
    this.sway = { pitch: 0, roll: 0, mps: 0 };
    this.night = null;
    this.buildSky();
    this.buildBonnet();
    this.setNight(false);
  }

  // Route ---------------------------------------------------------------------

  lap(number) {
    while (this.laps.length <= number) {
      const from = this.laps.at(-1), [x, y, z, heading] = this.route.line.at(-1);
      const cos = Math.cos(from.heading), sin = Math.sin(from.heading);
      this.laps.push({ x: from.x + x * cos - z * sin, y: from.y + y, z: from.z + x * sin + z * cos,
        heading: from.heading + heading });
    }
    return this.laps[number];
  }

  // Centre line at any distance, continuous over the laps.
  line(s) {
    const lap = Math.floor(s / this.route.length_m), base = this.lap(Math.max(0, lap));
    const at = (s - lap * this.route.length_m) / this.route.step_m, i = Math.min(this.steps - 1, Math.floor(at));
    const a = this.route.line[i], b = this.route.line[i + 1], t = at - i;
    const x = mix(a[0], b[0], t), z = mix(a[2], b[2], t);
    const cos = Math.cos(base.heading), sin = Math.sin(base.heading);
    return { x: base.x + x * cos - z * sin, y: base.y + mix(a[1], b[1], t), z: base.z + x * sin + z * cos,
      heading: base.heading + mix(a[3], b[3], t) };
  }

  point(s, d, h = 0) {
    const p = this.line(s);
    return [p.x + Math.cos(p.heading) * d, p.y + h, p.z + Math.sin(p.heading) * d];
  }

  value(name, s) {
    const rows = this.route[name], at = (s % this.route.length_m) / this.route.step_m, i = Math.floor(at);
    if (typeof rows[0] === 'string') return rows[i % rows.length];
    return mix(rows[i % rows.length], rows[(i + 1) % rows.length], at - i);
  }

  // Local axes at a place beside the road: x to the right, y up, z backwards.
  frame(s, d, h = 0, turn = 0) {
    const p = this.line(s), heading = p.heading + turn;
    const x = p.x + Math.cos(p.heading) * d, z = p.z + Math.sin(p.heading) * d, y = p.y + h;
    const cos = Math.cos(heading), sin = Math.sin(heading);
    return (u, v, w) => [x + u * cos - w * sin, y + v, z + u * sin + w * cos];
  }

  // Scenery -------------------------------------------------------------------

  buildChunk(number) {
    const step = this.route.step_m, first = number * CHUNK, solid = new Builder(), glow = new Builder();
    const rnd = random(number * 31 + 5);
    const asphalt = [tint(0x43474a), tint(0x474b4e), tint(0x404447)], line = tint(0xe6e6df), yellow = tint(0xd9d7cf);
    const grass = [tint(0x6d7a45), tint(0x74814b), tint(0x7d8450), tint(0x667341)], pavement = tint(0x9a968d);
    const kerb = tint(0xb9b5ab), metal = tint(0x8d9396), dark = tint(0x2b2d2e), lamp = tint(0xffd9a0);
    const strip = (a, b, d0, d1, h, color, h1 = h) => solid.quad(
      this.point(a, d0, h), this.point(a, d1, h1), this.point(b, d1, h1), this.point(b, d0, h), color);
    for (let i = first; i < first + CHUNK; i++) {
      const a = i * step, b = a + step, lap = i % this.steps;
      const wide = this.value('motorway', a), next = this.value('motorway', b), town = this.value('city', a);
      const half = 3.9 + 5.5 * wide, halfNext = 3.9 + 5.5 * next, kind = this.route.kind[lap];
      const curvature = this.route.curvature[lap];
      const ribbon = (d0, d1, e0, e1, h, color) => solid.quad(
        this.point(a, d0, h), this.point(a, d1, h), this.point(b, e1, h), this.point(b, e0, h), color);
      ribbon(-half, 0, -halfNext, 0, 0, asphalt[i % 3]);
      ribbon(0, half, 0, halfNext, 0, asphalt[(i + 1) % 3]);
      // Lines sit slightly above the tarmac to avoid flicker far away.
      for (const side of [-1, 1]) {
        if (town < 0.5) {
          const e = side * (half - 0.32), f = side * (halfNext - 0.32);
          ribbon(e - 0.07, e + 0.07, f - 0.07, f + 0.07, 0.018, line);
        }
        if (wide > 0.97) {
          if (i % 3 === 0) strip(a, b, side * 5.05 - 0.07, side * 5.05 + 0.07, 0.018, line);
          strip(a, b, side * 1.1 - 0.07, side * 1.1 + 0.07, 0.018, line);
        }
      }
      if (wide < 0.5) {
        if (Math.abs(curvature) > 1 / 320 || i % 2 === 0) strip(a, b, -0.07, 0.07, 0.018, yellow);
      } else if (wide > 0.8) {
        solid.box(this.frame(a + step / 2, 0), 0.55, 0.85, step, tint(0xa7a59d));
      }
      this.terrain(solid, i, a, b, half, halfNext, town, curvature, grass);
      for (const side of [-1, 1]) {
        if (town > 0.5) {
          const inner = side * half, outer = side * (half + 2.6);
          const [l, r] = side > 0 ? [inner, outer] : [outer, inner];
          strip(a, b, l, r, 0.13, pavement);
          strip(a, b, inner - (side > 0 ? 0 : 0.001), inner + (side > 0 ? 0.16 : -0.16), 0.135, kerb);
          if (side > 0) solid.quad(this.point(a, inner, 0), this.point(a, inner, 0.13), this.point(b, inner, 0.13), this.point(b, inner, 0), kerb);
          else solid.quad(this.point(b, inner, 0), this.point(b, inner, 0.13), this.point(a, inner, 0.13), this.point(a, inner, 0), kerb);
          if (i % 8 === (side > 0 ? 0 : 4)) this.streetLamp(solid, glow, a, side * (half + 1.9), side, metal, lamp);
        } else if (i % 12 === (side > 0 ? 0 : 6) && wide < 0.5) {
          solid.box(this.frame(a, side * (half + 0.9)), 0.12, 0.95, 0.12, tint(0xeceae2), dark);
          glow.box(this.frame(a, side * (half + 0.9), 0.72), 0.13, 0.12, 0.14, tint(side > 0 ? 0xa02b1c : 0xbfc3c0));
        }
        const outside = Math.abs(curvature) > 1 / 420 && Math.sign(curvature) !== side && town < 0.5;
        if (wide > 0.6 || outside) {
          const d = side * (half + 0.8);
          solid.box(this.frame(a + step / 2, d, 0.45), 0.07, 0.32, step + 0.05, metal);
          if (i % 2 === 0) solid.box(this.frame(a, d), 0.1, 0.62, 0.1, metal);
        }
        if (town < 0.4 && wide < 0.6) {
          for (let k = 0; k < 2; k++) {
            if (rnd() < 0.24) this.tree(solid, a + rnd() * step, side * (half + 5 + rnd() ** 2 * 55), rnd, curvature);
          }
        } else if (wide >= 0.6 && rnd() < 0.2) this.tree(solid, a, side * (half + 9 + rnd() * 50), rnd, curvature);
      }
      if (kind === 'city' && i % 5 === 0) {
        for (const side of [-1, 1]) if (rnd() < 0.86) this.building(solid, glow, a + step * 2.5, side, half, rnd);
      }
    }
    this.signs(solid, first);
    const group = new THREE.Group();
    const shapes = solid.mesh(this.solid), lights = glow.mesh(this.glow);
    lights.userData.glow = true;
    group.add(shapes, lights, ...this.boards(first));
    for (const stop of this.route.lights) {
      const s = Math.floor(first * step / this.route.length_m) * this.route.length_m + stop;
      if (s >= first * step && s < (first + CHUNK) * step) group.add(this.trafficLight(s, this.route.lights.indexOf(stop)));
    }
    this.scene.add(group);
    this.light(group);
    return group;
  }

  terrain(solid, i, a, b, half, halfNext, town, curvature, grass) {
    const relief = (k, column) => {
      const flat = 1 - Math.min(1, this.value('city', k * this.route.step_m) * 1.2);
      const wave = Math.sin(k / 19 + column) * 0.5 + Math.sin(k / 7.3) * 0.2;
      return [0, -0.25, 0.4 + wave, 2.5 + 3 * wave, 7 + 9 * wave][column] * (column < 2 ? 1 : flat) + (town > 0.5 && column ? 0.05 : 0);
    };
    for (const side of [-1, 1]) {
      const inner = Math.sign(curvature) === side && curvature ? 0.8 / Math.abs(curvature) : 1e9;
      const edge = [0, 1.6, 12, 42, 150].map(o => Math.min(inner, half + o)), far = [0, 1.6, 12, 42, 150].map(o => Math.min(inner, halfNext + o));
      for (let c = 0; c < 4; c++) {
        const p = this.point(a, side * edge[c], relief(i, c)), q = this.point(a, side * edge[c + 1], relief(i, c + 1));
        const r = this.point(b, side * far[c + 1], relief(i + 1, c + 1)), t = this.point(b, side * far[c], relief(i + 1, c));
        const color = grass[Math.floor(noise(i, c * side + 9) * 4)];
        if (side > 0) solid.quad(p, q, r, t, color); else solid.quad(q, p, t, r, color);
      }
    }
  }

  tree(solid, s, d, rnd, curvature) {
    if (Math.sign(d) === Math.sign(curvature) && Math.abs(d) > 0.7 / Math.abs(curvature || 1e-6)) return;
    const scale = 0.8 + rnd() * 0.7, color = tint(LEAVES[Math.floor(rnd() * 4)]);
    const frame = this.frame(s, d, Math.abs(d) > 20 ? 0.6 : -0.3, rnd() * 3);
    solid.box(frame, 0.32 * scale, 2.2 * scale, 0.32 * scale, tint(0x5b4a38));
    if (rnd() < 0.35) solid.cone(frame, 1.0 * scale, 0.7 * scale, 9.5 * scale, color);
    else {
      solid.cone(frame, 2.5 * scale, 1.7 * scale, 6.2 * scale, color, 7);
      solid.cone(frame, 1.9 * scale, 3.3 * scale, 7.6 * scale, color.map(v => v * 1.15), 7);
    }
  }

  building(solid, glow, s, side, half, rnd) {
    const width = 13 + rnd() * 6, depth = 11, floors = 2 + Math.floor(rnd() * 4), height = floors * 3.1 + 0.9;
    const d = side * (half + 3.2 + depth / 2), frame = this.frame(s, d);
    const wall = tint(FACADES[Math.floor(rnd() * 6)]), pane = tint(0x3a4348), shutter = tint(0x5d6b52);
    solid.box(frame, depth, height, width, wall, tint(0x9b5f43));
    solid.box((u, v, w) => frame(u, v + height, w), depth + 0.7, 0.35, width + 0.5, tint(0xa3664a));
    for (let floor = 0; floor < floors; floor++) {
      for (let k = -2; k <= 2; k++) {
        const x = -side * (depth / 2 + 0.03), w0 = k * width / 5.4, y = 1.1 + floor * 3.1, lit = rnd() < 0.42;
        const pane4 = (o, target, color, grow) => {
          const f = (dw, dy) => frame(x + -side * o, y + dy, w0 + dw);
          const e = 0.52 + grow, corners = [f(-e, 0), f(e, 0), f(e, 1.45), f(-e, 1.45)];
          if (side < 0) corners.reverse();
          target.quad(...corners, color);
        };
        pane4(0, solid, shutter, 0.3);
        pane4(0.02, solid, pane, 0);
        if (lit) pane4(0.04, glow, tint(rnd() < 0.7 ? 0xe8b765 : 0xcfd6da), 0);
      }
    }
  }

  streetLamp(solid, glow, s, d, side, metal, lamp) {
    const frame = this.frame(s, d);
    solid.box(frame, 0.14, 6.6, 0.14, metal);
    solid.box((u, v, w) => frame(u - side * 0.9, v + 6.5, w), 1.9, 0.09, 0.1, metal);
    glow.box((u, v, w) => frame(u - side * 1.7, v + 6.38, w), 0.55, 0.1, 0.24, lamp);
    // The pool of light on the road is part of the glow mesh, only at night.
    for (let k = 0; k < 8; k++) {
      const a = Math.PI * k / 4, b = Math.PI * (k + 1) / 4, at = (t, r) => frame(-side * 1.9 + Math.sin(t) * r, 0.03, Math.cos(t) * r * 1.5);
      glow.triangle(at(0, 0), at(a, 2.6), at(b, 2.6), tint(0x4b4334));
    }
  }

  signs(solid, first) {
    for (const [s] of this.limitChanges(first)) {
      solid.box(this.frame(s, 4.9 + 5.5 * this.value('motorway', s)), 0.08, 2.3, 0.08, tint(0x8d9396));
    }
  }

  *limitChanges(first) {
    const rows = this.route.limit;
    for (let i = first; i < first + CHUNK; i++) {
      const k = i % this.steps, limit = rows[k];
      if (limit !== rows[(k + this.steps - 1) % this.steps]) yield [i * this.route.step_m, limit];
    }
  }

  boards(first) {
    return [...this.limitChanges(first)].map(([s, limit]) => {
      this.faces ??= new Map();
      if (!this.faces.has(limit)) {
        const canvas = document.createElement('canvas');
        canvas.width = canvas.height = 128;
        const g = canvas.getContext('2d');
        g.fillStyle = '#c1272d'; g.beginPath(); g.arc(64, 64, 63, 0, 7); g.fill();
        g.fillStyle = '#f4f4f0'; g.beginPath(); g.arc(64, 64, 48, 0, 7); g.fill();
        g.fillStyle = '#15171a'; g.font = '700 56px sans-serif'; g.textAlign = 'center'; g.textBaseline = 'middle';
        g.fillText(limit, 64, 67, 84);
        const texture = new THREE.CanvasTexture(canvas);
        texture.colorSpace = THREE.SRGBColorSpace;
        this.faces.set(limit, new THREE.MeshLambertMaterial({ map: texture, transparent: true, emissive: 0x222222 }));
      }
      const board = new THREE.Mesh(this.disc ??= new THREE.CircleGeometry(0.46, 24), this.faces.get(limit));
      board.position.set(...this.point(s, 4.9 + 5.5 * this.value('motorway', s), 2.35));
      board.rotation.y = -this.line(s).heading;
      return board;
    });
  }

  trafficLight(s, index) {
    const group = new THREE.Group(), solid = new Builder(), dark = tint(0x1c1f21), half = 3.9;
    const frame = this.frame(s + 1.5, half + 0.8);
    solid.box(frame, 0.14, 4.9, 0.14, tint(0x6e7478));
    solid.box((u, v, w) => frame(u - 1.6, v + 4.8, w), 3.4, 0.1, 0.1, tint(0x6e7478));
    solid.box((u, v, w) => frame(u, v + 2.2, w), 0.34, 1.05, 0.3, dark);
    solid.box((u, v, w) => frame(u - 3.1, v + 3.95, w), 0.42, 1.25, 0.3, dark);
    const line = tint(0xe6e6df);
    solid.quad(this.point(s, 0.15, 0.02), this.point(s, half - 0.2, 0.02), this.point(s + 0.5, half - 0.2, 0.02), this.point(s + 0.5, 0.15, 0.02), line);
    for (let d = -half + 0.4; d < half - 0.4; d += 1) {
      solid.quad(this.point(s + 2, d, 0.02), this.point(s + 2, d + 0.5, 0.02), this.point(s + 5, d + 0.5, 0.02), this.point(s + 5, d, 0.02), line);
    }
    group.add(solid.mesh(this.solid));
    const lamps = ['red', 'yellow', 'green'].flatMap((state, k) => [[0, 3.05 - k * 0.32, 0.12], [-3.1, 4.98 - k * 0.39, 0.155]].map(([u, v, radius]) => {
      const lamp = new THREE.Mesh(new THREE.CircleGeometry(radius, 16), new THREE.MeshBasicMaterial({ fog: false }));
      lamp.position.set(...frame(u, v, 0.17));
      lamp.rotation.y = -this.line(s).heading;
      lamp.userData.state = state;
      return lamp;
    }));
    group.add(...lamps);
    this.signals.set(group, { index, lamps });
    return group;
  }

  // Cars ----------------------------------------------------------------------

  car(shape, paint) {
    const body = new Builder(), glow = new Builder(), color = tint(PAINTS[paint]), glass = tint(0x1d2529), tyre = tint(0x141516);
    const at = (x, y, z) => (u, v, w) => [x + u, y + v, z + w];
    const van = shape === 'van', length = van ? 5.1 : 4.3, height = van ? 1.75 : 0.72;
    body.box(at(0, 0.28, 0), 1.8, height, length, color);
    if (!van) {
      const y0 = 1.0, y1 = 1.46, ring = (y, w, front, back) => [[-w, y, back], [w, y, back], [w, y, front], [-w, y, front]];
      const low = ring(y0, 0.86, -0.75, 1.75), top = ring(y1, 0.68, -0.05, 1.1);
      for (let k = 0; k < 4; k++) body.quad(low[k], low[(k + 1) % 4], top[(k + 1) % 4], top[k], glass);
      body.quad(top[0], top[1], top[2], top[3], color);
    } else body.box(at(0, 1.2, -length / 2 - 0.01), 1.55, 0.6, 0.06, glass), body.box(at(0, 1.25, length / 2 + 0.01), 1.4, 0.55, 0.06, glass);
    for (const x of [-0.82, 0.82]) for (const z of [-length * 0.31, length * 0.3]) body.box(at(x, 0, z), 0.24, 0.62, 0.64, tyre);
    body.box(at(0, 0.48, length / 2 + 0.02), 0.52, 0.12, 0.03, tint(0xdcdcd4));
    for (const x of [-0.72, 0.72]) glow.box(at(x, 0.66, -length / 2 - 0.02), 0.34, 0.14, 0.05, tint(0xfff4dc));
    const rear = () => new Builder(), tail = rear();
    for (const x of [-0.7, 0.7]) tail.box(at(x, van ? 0.9 : 0.72, length / 2 + 0.02), 0.36, 0.13, 0.05, [1, 1, 1]);
    const group = new THREE.Group(), lights = glow.mesh(this.glow);
    const red = tail.mesh(new THREE.MeshBasicMaterial({ color: 0x5a0d0a }));
    group.add(body.mesh(this.solid), lights, red);
    group.userData = { red: red.material, shape, paint };
    return group;
  }

  buildSky() {
    this.sky = new THREE.Mesh(new THREE.SphereGeometry(1200, 24, 12), new THREE.MeshBasicMaterial({
      vertexColors: true, side: THREE.BackSide, fog: false, depthWrite: false }));
    this.sky.geometry.setAttribute('color', new THREE.Float32BufferAttribute(new Float32Array(this.sky.geometry.attributes.position.count * 3), 3));
    this.sky.renderOrder = -2;
    const hills = new Builder();
    for (let ring = 0; ring < 2; ring++) {
      const radius = 1050 - ring * 130, n = 96, top = k => (ring ? 26 : 62) + (Math.sin(k * 0.52 + ring) * 16 + Math.sin(k * 1.31) * 9 + Math.sin(k * 0.196) * 12) * (ring ? 0.6 : 1);
      for (let k = 0; k < n; k++) {
        const a = 2 * Math.PI * k / n, b = 2 * Math.PI * (k + 1) / n;
        const p = (t, y) => [Math.sin(t) * radius, y, -Math.cos(t) * radius];
        hills.quad(p(b, -80), p(a, -80), p(a, top(k)), p(b, top((k + 1) % n)), ring ? [0.62, 0.62, 0.62] : [1, 1, 1]);
      }
    }
    this.hills = hills.mesh(new THREE.MeshBasicMaterial({ vertexColors: true, side: THREE.DoubleSide, fog: false }));
    this.hills.renderOrder = -1;
    this.scene.add(this.sky, this.hills);
  }

  buildBonnet() {
    const shape = new Builder(), paint = tint(0x2f3438), n = 14;
    const edge = (t, z) => [(t * 2 - 1) * (0.94 - 0.06 * z), -0.37 - 0.07 * (t * 2 - 1) ** 2 - 0.05 * z, -1.15 - z * 0.8];
    for (let k = 0; k < n; k++) for (let z = 0; z < 2; z++) {
      shape.quad(edge(k / n, z), edge((k + 1) / n, z), edge((k + 1) / n, z + 1), edge(k / n, z + 1), paint);
    }
    this.bonnet = shape.mesh(this.solid);
    this.bonnet.position.x = -EYE.side;
    this.camera.add(this.bonnet);
    this.scene.add(this.camera);
  }

  setNight(night) {
    if (this.night === night) return;
    this.night = night;
    const look = night ? SKY.night : SKY.day, top = new THREE.Color(look.top), low = new THREE.Color(look.low);
    const { position, color } = this.sky.geometry.attributes, blend = new THREE.Color();
    for (let i = 0; i < position.count; i++) {
      blend.copy(low).lerp(top, Math.min(1, Math.max(0, position.getY(i) / 1200) ** 0.6 * 1.3));
      color.setXYZ(i, blend.r, blend.g, blend.b);
    }
    color.needsUpdate = true;
    this.hills.material.color.set(night ? 0x0b1119 : 0x8fa3ae);
    this.scene.fog.color.set(look.fog);
    this.scene.fog.near = look.near;
    this.scene.fog.far = look.far;
    this.hemisphere.intensity = look.hemi;
    this.hemisphere.groundColor.set(look.ground);
    this.sun.intensity = look.sun;
    for (const group of this.chunks.values()) this.light(group);
  }

  light(group) {
    for (const child of group.children) if (child.userData.glow) child.visible = this.night;
  }

  resize(width, height, ratio) {
    this.renderer.setPixelRatio(ratio);
    this.renderer.setSize(width, height, false);
    this.camera.aspect = width / height;
    // Keep about 68 degrees across on wide screens without a fisheye on a phone.
    this.camera.fov = Math.min(62, 2 * Math.atan(Math.tan(0.62) / this.camera.aspect) * 180 / Math.PI);
    this.camera.updateProjectionMatrix();
  }

  // Frame ---------------------------------------------------------------------

  draw(view, dt) {
    const { world, lamps, mps } = view, here = Math.floor(world.s / (CHUNK * this.route.step_m));
    this.setNight(world.weather.night);
    let built = 0;
    for (let k = Math.max(0, here - BEHIND); k <= here + AHEAD; k++) {
      if (!this.chunks.has(k) && (built++ < 1 || this.chunks.size < AHEAD)) this.chunks.set(k, this.buildChunk(k));
    }
    for (const [k, group] of this.chunks) {
      if (k >= here - BEHIND && k <= here + AHEAD) continue;
      group.traverse(item => { if (item.geometry && item.geometry !== this.disc) item.geometry.dispose(); });
      for (const child of group.children) this.signals.delete(child);
      this.scene.remove(group);
      this.chunks.delete(k);
    }
    const [x, y, z] = this.point(world.s, world.d + EYE.side), centre = this.line(world.s), ahead = this.line(world.s + 3);
    const accel = dt > 0 ? Math.max(-9, Math.min(5, (mps - this.sway.mps) / dt)) : 0, ease = Math.min(1, dt * 5);
    this.sway.mps = mps;
    this.sway.pitch += (accel * 0.0022 - this.sway.pitch) * ease;
    this.sway.roll += (world.steer * Math.min(1, mps / 12) * 0.018 - this.sway.roll) * ease;
    const heading = centre.heading + world.yaw, slope = Math.atan2(ahead.y - centre.y, 3);
    this.camera.position.set(x, y + EYE.height, z);
    this.camera.rotation.set(slope - 0.035 + this.sway.pitch, -heading, -this.sway.roll);
    this.sky.position.copy(this.camera.position);
    this.hills.position.set(x, y - 10, z);
    const power = { off: 0, parking: 4, low: 260 }[lamps.lights] + (lamps.high ? 700 : 0);
    this.beam.intensity = this.night ? power : 0;
    const reach = lamps.high ? 60 : 26, nose = this.point(world.s, world.d, 0.7);
    this.beam.position.set(...nose);
    this.beam.target.position.set(nose[0] + Math.sin(heading) * reach, nose[1] - 0.6 + Math.sin(slope) * reach, nose[2] - Math.cos(heading) * reach);
    for (const { index, lamps: rows } of this.signals.values()) {
      const state = view.signal(index);
      for (const lamp of rows) lamp.material.color.set(lamp.userData.state !== state ? 0x191b1b : { red: 0xff2a1c, yellow: 0xffb000, green: 0x2fe08a }[state]);
    }
    this.traffic(world.traffic);
    this.renderer.render(this.scene, this.camera);
  }

  traffic(rows) {
    const seen = new Set();
    for (const [number, s, d, , direction, shape, paint, brakes] of rows) {
      seen.add(number);
      let car = this.cars.get(number);
      if (!car) this.scene.add(car = this.car(shape, paint)), this.cars.set(number, car);
      const p = this.line(s), front = this.line(s + 2);
      car.position.set(...this.point(s, d));
      car.rotation.set(0, 0, 0);
      car.rotation.order = 'YXZ';
      car.rotation.y = -p.heading + (direction < 0 ? Math.PI : 0);
      car.rotation.x = Math.atan2(front.y - p.y, 2) * direction;
      car.userData.red.color.set(brakes ? 0xff2416 : this.night ? 0x8c1710 : 0x5a0d0a);
      car.children[1].visible = this.night;
    }
    for (const [number, car] of this.cars) if (!seen.has(number)) {
      car.traverse(item => item.geometry?.dispose());
      this.scene.remove(car);
      this.cars.delete(number);
    }
  }
}
