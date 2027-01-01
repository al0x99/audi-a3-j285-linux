// The second, virtual cluster. SIMULATED. Our own design, drawn on the car side.
// Layers from back to front: phone map picture, gauges and texts from the layout package, warning lights of the car.
// Without a phone the gauges and the warning lights keep running from the last accepted package.
import {arrow} from "./world.js";
import {clock, cover, metres, text} from "./screens.js";

const RAD = Math.PI / 180, shown = new Map();
let previous = performance.now();

// Between two samples the car smooths what it draws. The phone never does it.
function smooth(state, dt) {
  const k = 1 - Math.exp(-dt / 70);
  for (const name of ["speed_kmh", "tach_rpm", "fuel_l", "coolant_c"]) {
    const now = shown.get(name) ?? state[name];
    shown.set(name, now + (state[name] - now) * k);
  }
  shown.set("gear", state.gear);
}
const share = (g, v) => Math.max(0, Math.min(1, (v - (g.min ?? 0)) / (g.max - (g.min ?? 0))));

const draw = {
  ribbon(ctx, g, v, ink, flat) {
    const x = n => g.x + g.width * n / g.max, end = x(Math.min(g.max, v));
    if (!flat) { ctx.fillStyle = ink.back; ctx.globalAlpha = .55; ctx.fillRect(0, g.y - 8, 1920, 16); ctx.globalAlpha = 1; }
    ctx.fillStyle = ink.line; ctx.fillRect(g.x, g.y - 3, g.width, 6);
    ctx.fillStyle = ink.limit; ctx.fillRect(x(g.limit), g.y - 3, x(g.max) - x(g.limit), 6);
    ctx.fillStyle = v >= g.limit ? ink.limit : ink.text; ctx.fillRect(g.x, g.y - 8, end - g.x, 16);
    ctx.fillStyle = ink.accent; ctx.fillRect(end - 4, g.y - 46, 8, 54);
    for (let n = 0; n <= g.max; n += g.step / 2) {
      const major = n % g.step === 0, near = Math.max(0, 1 - Math.abs(n - v) / 1100);
      ctx.fillStyle = n >= g.limit ? ink.limit : n <= v ? ink.text : ink.soft;
      ctx.fillRect(x(n) - 1.5, g.y - (major ? 24 : 16), 3, major ? 16 : 8);
      if (major) text(ctx, n / g.step, x(n), g.y - 34 - 8 * near, 26 + 16 * near, ctx.fillStyle, {align: "center", weight: near > .5 ? 600 : 500});
    }
    text(ctx, g.unit, g.x + g.width, g.y - 78, 20, ink.soft, {align: "right"});
  },
  arc(ctx, g, v, ink) {
    const angle = n => (g.from + (g.to - g.from) * Math.min(1, n / g.max)) * RAD;
    const arc = (a, b, colour, width) => { ctx.strokeStyle = colour; ctx.lineWidth = width; ctx.beginPath(); ctx.arc(g.x, g.y, g.radius, angle(a), angle(b)); ctx.stroke(); };
    arc(0, g.max, ink.line, 6);
    if (g.limit) arc(g.limit, g.max, ink.limit, 6);
    if (v > 0) arc(0, v, g.limit && v >= g.limit ? ink.limit : ink.text, 18);
    for (let n = 0; n <= g.max; n += g.step) {
      const a = angle(n), c = Math.cos(a), s = Math.sin(a), major = (n / g.step) % g.every === 0, r = g.radius;
      ctx.strokeStyle = g.limit && n >= g.limit ? ink.limit : ink.soft; ctx.lineWidth = 3;
      ctx.beginPath(); ctx.moveTo(g.x + c * (r - 14), g.y + s * (r - 14)); ctx.lineTo(g.x + c * (r - (major ? 30 : 22)), g.y + s * (r - (major ? 30 : 22))); ctx.stroke();
      if (major) text(ctx, n / (g.scale ?? 1), g.x + c * (r + 34), g.y + s * (r + 34) + 9, 26, ctx.strokeStyle, {align: "center"});
    }
    const a = angle(v), c = Math.cos(a), s = Math.sin(a);
    ctx.strokeStyle = ink.accent; ctx.lineWidth = 8;
    ctx.beginPath(); ctx.moveTo(g.x + c * (g.radius - 46), g.y + s * (g.radius - 46)); ctx.lineTo(g.x + c * (g.radius + 10), g.y + s * (g.radius + 10)); ctx.stroke();
  },
  digits(ctx, g, v, ink) {
    const value = g.value === "gear" ? (v || "N") : Math.round(v);
    const width = text(ctx, value, g.x, g.y, g.size, ink.text, {weight: 600, align: g.align});
    if (g.beside) text(ctx, g.unit, g.x + (g.align === "center" ? width / 2 : 0) + 16, g.y, 28, ink.soft);
    else text(ctx, g.unit, g.x, g.y + 38, 24, ink.soft, {align: g.align});
  },
  bar(ctx, g, v, ink) {
    text(ctx, g.label, g.x, g.y - 14, 24, ink.soft);
    text(ctx, `${Math.round(v)} ${g.unit}`, g.x + g.width, g.y - 14, 28, ink.text, {align: "right", weight: 600});
    ctx.fillStyle = ink.line; ctx.fillRect(g.x, g.y, g.width, 6);
    ctx.fillStyle = ink.text; ctx.fillRect(g.x, g.y, g.width * share(g, v), 6);
  },
};

function turnBlock(ctx, turn, [x, y, width], ink) {
  arrow(ctx, turn.turn, x + 44, y + 52, 92, ink.accent);
  text(ctx, turn.turn === "arrive" && turn.distance_m < 5 ? "Sei arrivato" : metres(turn.distance_m), x + 108, y + 54, 58, ink.text, {weight: 600, width: width - 108});
  text(ctx, turn.next, x + 108, y + 92, 26, ink.soft, {width: width - 108});
}
function mediaBlock(ctx, meta, [x, y, width], ink) {
  const {call, track} = meta;
  if (call.state !== "idle") {
    text(ctx, call.state === "ringing" ? "Chiamata in arrivo" : `In linea ${clock(call.seconds)}`, x, y + 28, 26, ink.accent);
    text(ctx, call.name, x, y + 76, 44, ink.text, {weight: 600, width});
    return;
  }
  cover(ctx, track.index, x, y, 104);
  text(ctx, track.title, x + 124, y + 42, 34, ink.text, {weight: 600, width: width - 124});
  text(ctx, track.artist, x + 124, y + 76, 24, ink.soft, {width: width - 124});
  ctx.fillStyle = ink.line; ctx.fillRect(x + 124, y + 98, width - 124, 6);
  ctx.fillStyle = ink.accent; ctx.fillRect(x + 124, y + 98, (width - 124) * track.position_s / track.duration_s, 6);
}

// Always drawn by the car, over everything, at a fixed place that a package cannot move.
function warnings(ctx, vehicle, ink, now) {
  const lit = Math.floor(now / 380) % 2 === 0;
  for (const [side, x] of [["left", 740], ["right", 1180]]) {
    if (vehicle.signal !== side || !lit) continue;
    ctx.save(); ctx.translate(x, 56); if (side === "left") ctx.scale(-1, 1);
    ctx.fillStyle = ink.good; ctx.beginPath();
    for (const [px, py] of [[-26, -12], [2, -12], [2, -28], [32, 0], [2, 28], [2, 12], [-26, 12]]) ctx.lineTo(px, py);
    ctx.fill(); ctx.restore();
  }
  const over = vehicle.speed_kmh > vehicle.limit_kmh + 2;
  ctx.fillStyle = "#fff"; ctx.beginPath(); ctx.arc(1310, 104, 41, 0, 7); ctx.fill();
  ctx.lineWidth = over ? 12 : 8; ctx.strokeStyle = "#b8271a"; ctx.beginPath(); ctx.arc(1310, 104, 36, 0, 7); ctx.stroke();
  text(ctx, vehicle.limit_kmh, 1310, 118, 40, "#14252d", {align: "center", weight: 600});
}

export function drawUltra(ctx, {layout, night, vehicle, meta, picture}) {
  const now = performance.now();
  smooth(vehicle, Math.min(200, now - previous)); previous = now;
  const ink = layout.palettes[night ? "night" : "day"], view = layout.map;
  ctx.fillStyle = ink.back; ctx.fillRect(0, 0, 1920, 720);
  if (picture) {
    ctx.drawImage(picture, view.x, view.y, view.width, view.high, view.x, view.y, view.width, view.high);
    const veil = (x0, y0, x1, y1, x, y, w, h) => {
      const g = ctx.createLinearGradient(x0, y0, x1, y1); g.addColorStop(0, ink.back); g.addColorStop(1, ink.back + "00");
      ctx.fillStyle = g; ctx.fillRect(x, y, w, h);
    };
    if (view.width === 1920) { veil(0, 0, 700, 0, 0, 0, 700, 720); veil(1920, 0, 1220, 0, 1220, 0, 700, 720); }
    else { veil(view.x, 0, view.x + 90, 0, view.x, view.y, 90, view.high); veil(view.x + view.width, 0, view.x + view.width - 90, 0, view.x + view.width - 90, view.y, 90, view.high);
      veil(0, view.y + view.high, 0, view.y + view.high - 60, view.x, view.y + view.high - 60, view.width, 60); }
  }
  for (const gauge of layout.gauges) draw[gauge.type](ctx, gauge, shown.get(gauge.value), ink, !picture);
  if (meta?.turn && layout.blocks.turn) {
    if (view.width !== 1920) { ctx.fillStyle = ink.back; const [x, y, w] = layout.blocks.turn; ctx.fillRect(x - 20, y - 20, w + 20, 126); }
    turnBlock(ctx, meta.turn, layout.blocks.turn, ink);
  }
  if (meta?.track && layout.blocks.media) mediaBlock(ctx, meta, layout.blocks.media, ink);
  if (!picture) text(ctx, "Telefono scollegato", 960, 470, 34, ink.soft, {align: "center"});
  warnings(ctx, vehicle, ink, now);
  text(ctx, "SIMULATO", 960, 700, 18, ink.soft, {align: "center"});
}
