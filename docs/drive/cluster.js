// An original instrument cluster for the demo: engine speed ribbon, speed, and the road ahead from above.
const W = 1920, H = 720, FONT = '"Barlow Semi Condensed", "Avenir Next Condensed", "Roboto Condensed", system-ui, sans-serif';
const C = { text: '#e9eaea', muted: '#a3aab0', rule: '#30363b', amber: '#f0b45a', red: '#e5484d', green: '#55d17f', blue: '#7ea2ff', road: '#2b3136' };
const TACH = { left: 90, right: 1830, y: 118, max: 5000, red: 4500 };
const x = rpm => TACH.left + (TACH.right - TACH.left) * Math.min(1, rpm / TACH.max);
const AHEAD_M = 420, MAP = { x: 960, y: 640, scale: 1.02 };

export class Cluster {
  constructor(canvas, route) {
    this.g = canvas.getContext('2d', { alpha: false });
    this.route = route;
  }

  text(value, at, y, size, { color = C.text, align = 'left', weight = 600, width } = {}) {
    const g = this.g;
    g.font = `${weight} ${size}px ${FONT}`;
    g.fillStyle = color; g.textAlign = align; g.textBaseline = 'alphabetic';
    width ? g.fillText(value, at, y, width) : g.fillText(value, at, y);
  }

  draw({ car, lamps, world, flash }) {
    const g = this.g, on = car.ignition;
    this.small = g.canvas.clientWidth < 600;   // On a phone fewer values stay, at a readable size.
    const minor = this.small ? 62 : 46;
    g.fillStyle = '#000'; g.fillRect(0, 0, W, H);
    this.ahead(world, on);
    this.tach(on ? car.tach_rpm : 0, on);
    if (!on) {
      this.text('Engine off', 960, 350, this.small ? 90 : 64, { align: 'center' });
      this.text(this.small ? 'Tap Start engine, then D' : 'Press M or Start engine, then 4 for D', 960, this.small ? 440 : 412, this.small ? 66 : 38, { align: 'center', color: C.muted, weight: 500 });
      return;
    }
    this.text(String(Math.round(car.speed_kmh)), 560, 476, 250, { align: 'right', width: 480 });
    this.text('km/h', 584, 476, minor, { color: C.muted, weight: 500 });
    const gear = { P: 'P', R: 'R', N: 'N' }[car.selector] ?? `${car.selector}${car.gear || ''}`;
    this.text(gear, 1830, 476, 220, { align: 'right' });
    this.row(90, [['Range', `${Math.round(car.range_km)} km`], ['Fuel', `${Math.round(car.fuel_l)} l`]]);
    this.row(1350, [['Coolant', `${Math.round(car.coolant_c)} °C`], ['Oil', `${Math.round(car.oil_c)} °C`]]);
    if (lamps.left && flash) this.arrow(790, -1);
    if (lamps.right && flash) this.arrow(1130, 1);
    if (lamps.lights !== 'off') this.text(lamps.high ? 'High beam' : lamps.lights === 'low' ? 'Low beam' : 'Side lights', 1830, this.small ? 250 : 240, this.small ? 58 : 34, { align: 'right', color: lamps.high ? C.blue : C.green });
  }

  row(left, items) {
    if (this.small) { this.text(items[0][1], left > 960 ? left + 480 : left, 640, 78, { align: left > 960 ? 'right' : 'left' }); return; }
    items.forEach(([name, value], k) => {
      this.text(name, left + 270 * k, 600, 34, { color: C.muted, weight: 500 });
      this.text(value, left + 270 * k, 652, 50);
    });
  }

  tach(rpm, on) {
    const g = this.g, { left, right, y, red, max } = TACH;
    g.fillStyle = C.rule; g.fillRect(left, y, right - left, 26);
    g.fillStyle = '#6b2427'; g.fillRect(x(red), y, right - x(red), 26);
    g.fillStyle = rpm >= red ? C.red : C.text; g.fillRect(left, y, x(rpm) - left, 26);
    if (on) { g.fillStyle = C.amber; g.fillRect(x(rpm) - 5, y - 18, 10, 44); }
    for (let k = 0; k <= max / 1000; k++) {
      const near = on && Math.abs(rpm / 1000 - k) < 0.35;
      this.text(String(k), x(k * 1000), y - 32, (near ? 52 : 40) * (this.small ? 1.45 : 1), { align: k === 0 ? 'left' : k === max / 1000 ? 'right' : 'center', color: near ? C.text : C.muted });
    }
    if (!this.small) this.text('rpm × 1000', left, y + 72, 30, { color: C.muted, weight: 500 });
  }

  // The route is drawn heading up. Its curvature is integrated from the car forwards.
  ahead(world, on) {
    const g = this.g, { curvature, step_m: step, length_m: lap, limit } = this.route, points = [];
    let px = -world.d, py = 0, heading = -world.yaw;
    for (let s = world.s; s <= world.s + AHEAD_M; s += step) {
      points.push([px, py, limit[Math.floor(s % lap / step) % limit.length]]);
      heading += curvature[Math.floor(s % lap / step) % curvature.length] * step;
      px += Math.sin(heading) * step; py += Math.cos(heading) * step;
    }
    const at = ([a, b]) => [MAP.x + a * MAP.scale, MAP.y - b * MAP.scale];
    g.save();
    g.beginPath(); g.rect(740, 200, 440, 480); g.clip();
    g.lineCap = g.lineJoin = 'round';
    for (const [width, color] of [[34, C.road], [8, on ? C.amber : C.rule]]) {
      g.beginPath(); points.forEach((p, k) => g[k ? 'lineTo' : 'moveTo'](...at(p)));
      g.lineWidth = width; g.strokeStyle = color; g.stroke();
    }
    if (on) {
      g.fillStyle = C.text; g.beginPath();
      g.moveTo(MAP.x, MAP.y - 26); g.lineTo(MAP.x + 20, MAP.y + 22); g.lineTo(MAP.x, MAP.y + 10); g.lineTo(MAP.x - 20, MAP.y + 22); g.fill();
      const change = points.findIndex(p => p[2] !== points[0][2]);
      if (change > 0) {
        const [cx, cy] = at(points[change]);
        if (cy > 250) {
          g.beginPath(); g.arc(cx + 62, cy, 34, 0, 7); g.fillStyle = '#f5f5f1'; g.fill(); g.lineWidth = 8; g.strokeStyle = '#c5282e'; g.stroke();
          this.text(String(points[change][2]), cx + 62, cy + 12, 34, { align: 'center', color: '#15171a', weight: 700 });
        }
      }
    }
    g.restore();
  }

  arrow(at, side) {
    const g = this.g;
    g.fillStyle = C.green; g.beginPath();
    g.moveTo(at + 38 * side, 240); g.lineTo(at - 14 * side, 204); g.lineTo(at - 14 * side, 276); g.fill();
  }
}
