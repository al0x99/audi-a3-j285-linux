// An invented town around route.json, drawn with a plain perspective projection.
// Own artwork. The same module draws the map of every stream, from the same position.
const TAU = Math.PI * 2;

export function noise(n) {
  const v = Math.sin(n * 127.1 + 311.7) * 43758.5453;
  return v - Math.floor(v);
}

function line(route) {
  const corners = [[0, 0], ...route.legs.map(leg => leg.to)];
  const points = [], starts = [0];
  let length = 0;
  corners.forEach(([x, y], i) => { if (i) starts.push(length += Math.hypot(x - corners[i - 1][0], y - corners[i - 1][1])); });
  corners.forEach((p, i) => {
    if (!i || i === corners.length - 1) { points.push({x: p[0], y: p[1], at: starts[i]}); return; }
    const before = corners[i - 1], after = corners[i + 1], r = route.corner_m;
    const a = Math.hypot(p[0] - before[0], p[1] - before[1]), b = Math.hypot(after[0] - p[0], after[1] - p[1]);
    const s = [p[0] + (before[0] - p[0]) * r / a, p[1] + (before[1] - p[1]) * r / a];
    const e = [p[0] + (after[0] - p[0]) * r / b, p[1] + (after[1] - p[1]) * r / b];
    for (let k = 0; k <= 8; k++) {
      const t = k / 8, u = 1 - t;
      points.push({x: u * u * s[0] + 2 * u * t * p[0] + t * t * e[0],
                   y: u * u * s[1] + 2 * u * t * p[1] + t * t * e[1], at: starts[i] - r + 2 * r * t});
    }
  });
  return {points, starts, length, corners};
}

export class World {
  constructor(route) {
    this.route = route;
    Object.assign(this, line(route));
    this.streets = this.grid();
    this.blocks = this.buildings();
  }
  place(at) {
    const p = this.points;
    at = Math.max(0, Math.min(this.length, at));
    let i = 1;
    while (i < p.length - 1 && p[i].at < at) i++;
    const a = p[i - 1], b = p[i], t = (at - a.at) / Math.max(1e-6, b.at - a.at);
    return {x: a.x + (b.x - a.x) * t, y: a.y + (b.y - a.y) * t, heading: Math.atan2(b.x - a.x, b.y - a.y)};
  }
  smooth(at) {                               // Average heading around the car, so that the camera turns gently
    const here = this.place(at);
    let s = 0, c = 0;
    for (let d = -14; d <= 26; d += 4) { const h = this.place(at + d).heading; s += Math.sin(h); c += Math.cos(h); }
    return {...here, heading: Math.atan2(s, c)};
  }
  manoeuvre(at) {
    const legs = this.route.legs;
    let i = legs.findIndex((_, k) => at < this.starts[k + 1] - 1);
    if (i < 0) i = legs.length - 1;
    const next = legs[i + 1], distance = this.starts[i + 1] - at;
    return {street: legs[i].street, turn: next ? next.turn : "arrive", next: next ? next.street : legs[i].street,
            distance_m: Math.max(0, distance), remaining_m: Math.max(0, this.length - at)};
  }
  near(x, y, margin) {
    for (let i = 1; i < this.corners.length; i++) {
      const [ax, ay] = this.corners[i - 1], [bx, by] = this.corners[i], dx = bx - ax, dy = by - ay;
      const t = Math.max(0, Math.min(1, ((x - ax) * dx + (y - ay) * dy) / (dx * dx + dy * dy)));
      if (Math.hypot(x - ax - t * dx, y - ay - t * dy) < margin) return true;
    }
    return false;
  }
  water(x, y, margin = 0) {
    const r = this.route.river;
    for (let i = 1; i < r.length; i++) if (x >= r[i - 1][0] && x <= r[i][0]) {
      const t = (x - r[i - 1][0]) / (r[i][0] - r[i - 1][0]);
      return Math.abs(y - r[i - 1][1] - t * (r[i][1] - r[i - 1][1])) < this.route.river_width_m / 2 + margin;
    }
    return false;
  }
  grid() {
    const out = [];
    for (let x = -650; x <= 2200; x += 145) out.push({a: [x + 20 * noise(x), -300], b: [x + 45 * noise(x + 1), 2300], w: x % 290 ? 7 : 10});
    for (let y = -235; y <= 2250; y += 123) out.push({a: [-700, y + 24 * noise(y)], b: [2300, y + 60 * noise(y + 5)], w: y % 246 ? 7 : 9});
    return out;
  }
  buildings() {
    const out = [];
    for (let x = -640; x < 2200; x += 48) for (let y = -280; y < 2250; y += 44) {
      const n = noise(x * 1.7 + y * 3.1), w = 26 + 12 * noise(x + y), d = 22 + 12 * noise(x - y);
      if (n < .2 || this.near(x, y, 34) || this.water(x, y, 30)) continue;
      if (this.streets.some(s => { const v = s.a[0] === -700 ? Math.abs(y - s.a[1] - (s.b[1] - s.a[1]) * (x + 700) / 3000) : Math.abs(x - s.a[0]); return v < 20; })) continue;
      out.push({x, y, w, d, h: n > .93 ? 34 + 20 * n : 8 + 14 * noise(n * 99), park: n < .27});
    }
    return out;
  }
}

export class Camera {
  constructor(car, view) {
    this.car = car; this.view = view;
    this.sin = Math.sin(view.pitch); this.cos = Math.cos(view.pitch);
    this.hs = Math.sin(car.heading); this.hc = Math.cos(car.heading);
  }
  camera(x, y, z = 0) {                      // Right, up and depth in metres
    const dx = x - this.car.x, dy = y - this.car.y;
    const f = dx * this.hs + dy * this.hc + this.view.back, r = dx * this.hc - dy * this.hs, h = this.view.height - z;
    return [r, f * this.sin - h * this.cos, f * this.cos + h * this.sin];
  }
  screen([r, u, d]) { const k = this.view.zoom / d; return [this.view.cx + r * k, this.view.cy - u * k]; }
  get horizon() { return this.view.cy - this.view.zoom * this.sin / this.cos; }
  polygon(ctx, points) {                     // points in world metres, clipped at the near plane
    const near = 6, c = points.map(p => this.camera(...p)), out = [];
    for (let i = 0; i < c.length; i++) {
      const a = c[i], b = c[(i + 1) % c.length];
      if (a[2] > near) out.push(a);
      if ((a[2] > near) !== (b[2] > near)) { const t = (near - a[2]) / (b[2] - a[2]); out.push(a.map((v, k) => v + (b[k] - v) * t)); }
    }
    if (out.length < 3) return false;
    out.forEach((p, i) => { const [x, y] = this.screen(p); i ? ctx.lineTo(x, y) : ctx.moveTo(x, y); });
    ctx.closePath();
    return true;
  }
  strip(ctx, a, b, width) {
    const l = Math.hypot(b[0] - a[0], b[1] - a[1]) || 1, x = (b[1] - a[1]) / l * width / 2, y = -(b[0] - a[0]) / l * width / 2;
    this.polygon(ctx, [[a[0] + x, a[1] + y], [b[0] + x, b[1] + y], [b[0] - x, b[1] - y], [a[0] - x, a[1] - y]]);
  }
}

// view: {x, y, width, height, cx, cy, zoom, height, back, pitch, reach}
export function drawMap(ctx, world, at, view, ink) {
  const car = world.smooth(at), cam = new Camera(car, view), reach = view.reach;
  const ahead = ([x, y]) => { const c = cam.camera(x, y); return c[2] > -160 && c[2] < reach + 200 && Math.abs(c[0]) < reach; };
  ctx.save();
  ctx.beginPath(); ctx.rect(view.x, view.y, view.width, view.high); ctx.clip();
  ctx.fillStyle = ink.sky; ctx.fillRect(view.x, view.y, view.width, view.high);
  const horizon = Math.max(view.y, cam.horizon);
  ctx.fillStyle = ink.ground; ctx.fillRect(view.x, horizon, view.width, view.y + view.high - horizon);

  ctx.fillStyle = ink.water; ctx.beginPath();
  const river = world.route.river;
  for (let i = 1; i < river.length; i++) cam.strip(ctx, river[i - 1], river[i], world.route.river_width_m);
  ctx.fill();
  const parks = world.blocks.filter(b => b.park && ahead([b.x, b.y]));
  ctx.fillStyle = ink.park; ctx.beginPath();
  for (const b of parks) cam.polygon(ctx, [[b.x - 24, b.y - 22], [b.x + 24, b.y - 22], [b.x + 24, b.y + 22], [b.x - 24, b.y + 22]]);
  ctx.fill();
  ctx.fillStyle = ink.street; ctx.beginPath();
  for (const s of world.streets) cam.strip(ctx, s.a, s.b, s.w);
  ctx.fill();

  const p = world.points;
  for (const [width, colour] of [[17, ink.casing], [13.5, ink.road]]) {
    ctx.fillStyle = colour; ctx.beginPath();
    for (let i = 1; i < p.length; i++) cam.strip(ctx, [p[i - 1].x, p[i - 1].y], [p[i].x, p[i].y], width);
    ctx.fill();
    ctx.lineJoin = "round"; ctx.lineWidth = 1.5; ctx.strokeStyle = colour; ctx.stroke();
  }
  ctx.fillStyle = ink.route; ctx.beginPath();
  let last = [car.x, car.y];
  for (const q of p) if (q.at > at) { cam.strip(ctx, last, [q.x, q.y], 7.5); last = [q.x, q.y]; }
  ctx.fill(); ctx.strokeStyle = ink.route; ctx.lineWidth = 1.5; ctx.stroke();

  const seen = world.blocks.filter(b => !b.park && ahead([b.x, b.y])).map(b => ({b, depth: cam.camera(b.x, b.y)[2]}))
    .sort((m, n) => n.depth - m.depth);
  for (const {b, depth} of seen) {
    if (depth < 24) continue;
    const x0 = b.x - b.w / 2, x1 = b.x + b.w / 2, y0 = b.y - b.d / 2, y1 = b.y + b.d / 2;
    ctx.globalAlpha = Math.min(1, (depth - 24) / 60) * ink.solid;
    const camera = [car.x - cam.hs * view.back, car.y - cam.hc * view.back];
    const wall = (p1, p2, colour) => { ctx.fillStyle = colour; ctx.beginPath(); cam.polygon(ctx, [[...p1, 0], [...p2, 0], [...p2, b.h], [...p1, b.h]]); ctx.fill(); };
    if (camera[1] < y0) wall([x0, y0], [x1, y0], ink.wall); else if (camera[1] > y1) wall([x0, y1], [x1, y1], ink.wall);
    if (camera[0] < x0) wall([x0, y0], [x0, y1], ink.side); else if (camera[0] > x1) wall([x1, y0], [x1, y1], ink.side);
    ctx.fillStyle = ink.roof; ctx.beginPath();
    cam.polygon(ctx, [[x0, y0, b.h], [x1, y0, b.h], [x1, y1, b.h], [x0, y1, b.h]]); ctx.fill();
  }
  ctx.globalAlpha = 1;
  const end = world.points.at(-1), flag = cam.camera(end.x, end.y, 0);
  if (flag[2] > 20 && flag[2] < reach) {
    const [x, y] = cam.screen(flag), [, top] = cam.screen(cam.camera(end.x, end.y, 26));
    ctx.fillStyle = ink.route; ctx.fillRect(x - 1.5, top, 3, y - top);
    ctx.beginPath(); ctx.moveTo(x, top); ctx.lineTo(x + (y - top) * .55, top + (y - top) * .16); ctx.lineTo(x, top + (y - top) * .32); ctx.fill();
  }
  const fog = ctx.createLinearGradient(0, horizon, 0, horizon + view.fog);
  fog.addColorStop(0, ink.sky); fog.addColorStop(1, ink.clear);
  ctx.fillStyle = fog; ctx.fillRect(view.x, horizon - 40, view.width, view.fog + 40);
  if (horizon > view.y) { ctx.fillStyle = ink.sky; ctx.fillRect(view.x, view.y, view.width, horizon - view.y); }

  const real = world.place(at), turn = real.heading - car.heading, [x, y] = cam.screen(cam.camera(car.x, car.y));
  ctx.translate(x, y); ctx.scale(view.marker, view.marker * .82); ctx.rotate(turn);
  ctx.beginPath(); ctx.moveTo(0, -22); ctx.lineTo(16, 17); ctx.lineTo(0, 9); ctx.lineTo(-16, 17); ctx.closePath();
  ctx.lineJoin = "round"; ctx.lineWidth = 7; ctx.strokeStyle = ink.casing; ctx.stroke(); ctx.fillStyle = ink.marker; ctx.fill();
  ctx.restore();
  return cam;
}

export function arrow(ctx, turn, x, y, size, colour) {
  ctx.save(); ctx.translate(x, y); ctx.scale(size / 100, size / 100);
  ctx.strokeStyle = ctx.fillStyle = colour; ctx.lineWidth = 14; ctx.lineJoin = "round"; ctx.lineCap = "butt";
  if (turn === "left") ctx.scale(-1, 1);
  ctx.beginPath();
  if (turn === "arrive") {
    ctx.arc(0, 0, 26, 0, TAU); ctx.stroke(); ctx.beginPath(); ctx.arc(0, 0, 8, 0, TAU); ctx.fill();
  } else if (turn === "slight-right") {
    ctx.moveTo(-14, 46); ctx.lineTo(-14, 8); ctx.lineTo(16, -22); ctx.stroke();
    ctx.beginPath(); ctx.moveTo(36, -42); ctx.lineTo(31, -3); ctx.lineTo(-3, -37); ctx.fill();
  } else {
    ctx.moveTo(-22, 46); ctx.lineTo(-22, 0); ctx.quadraticCurveTo(-22, -16, -6, -16); ctx.lineTo(16, -16); ctx.stroke();
    ctx.beginPath(); ctx.moveTo(46, -16); ctx.lineTo(12, -42); ctx.lineTo(12, 10); ctx.fill();
  }
  ctx.restore();
}
