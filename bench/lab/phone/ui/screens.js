// What the synthetic phone draws. SIMULATED, own artwork and invented names.
import {arrow, drawMap} from "./world.js";

const FONT = "Barlow Semi Condensed";
export const INK = {
  night: {sky: "#0b1419", clear: "#0b141900", ground: "#13232b", water: "#0f3344", park: "#17332c", street: "#22363f", casing: "#0b1419",
          road: "#48606b", route: "#ffa54a", wall: "#1c313a", side: "#182a32", roof: "#26404b", solid: .94, marker: "#f3f1ea",
          panel: "#101c22", text: "#f3f1ea", soft: "#9fb0b6", line: "#2d424b"},
  day: {sky: "#e9ebe6", clear: "#e9ebe600", ground: "#dde1da", water: "#a9c9d4", park: "#c3d6bd", street: "#f4f4ef", casing: "#8b9a9e",
        road: "#ffffff", route: "#c8590a", wall: "#c3c9c4", side: "#b5bdb9", roof: "#d3d8d2", solid: .9, marker: "#14252d",
        panel: "#f4f4ef", text: "#14252d", soft: "#53666e", line: "#c4ccc9"},
};

export async function fonts() {
  for (const [weight, name] of [[400, "Regular"], [500, "Medium"], [600, "SemiBold"]]) {
    const face = new FontFace(FONT, `url(/ui/fonts/BarlowSemiCondensed-${name}.ttf)`, {weight});
    document.fonts.add(await face.load());
  }
}
export function text(ctx, value, x, y, size, colour, {weight = 500, align = "left", width} = {}) {
  ctx.font = `${weight} ${size}px "${FONT}"`; ctx.fillStyle = colour; ctx.textAlign = align; ctx.textBaseline = "alphabetic";
  value = String(value);
  while (width && value.length > 4 && ctx.measureText(value).width > width) value = value.slice(0, -2).trimEnd() + "…";
  ctx.fillText(value, x, y);
  return ctx.measureText(value).width;
}
export const metres = d => d >= 950 ? `${(d / 1000).toFixed(1).replace(".", ",")} km` : d >= 100 ? `${Math.round(d / 50) * 50} m` : `${Math.max(0, Math.round(d / 10) * 10)} m`;
export const clock = s => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}`;

export function cover(ctx, seed, x, y, size) {       // Generated from the track number: tide lines under a disc
  const sets = [["#17414f", "#ffa54a", "#f3f1ea"], ["#5b2f2a", "#f0d9a8", "#e2513f"], ["#20443a", "#d8e06b", "#f3f1ea"], ["#33384f", "#9fd2e4", "#ffa54a"]];
  const [back, one, two] = sets[seed % sets.length];
  ctx.save(); ctx.beginPath(); ctx.rect(x, y, size, size); ctx.clip();
  ctx.fillStyle = back; ctx.fillRect(x, y, size, size);
  ctx.fillStyle = one; ctx.beginPath(); ctx.arc(x + size * (.35 + .1 * (seed % 4)), y + size * .4, size * .22, 0, 7); ctx.fill();
  ctx.strokeStyle = two; ctx.lineWidth = size * .022;
  for (let k = 0; k < 6; k++) {
    ctx.beginPath();
    for (let i = 0; i <= 24; i++) ctx.lineTo(x + size * i / 24, y + size * (.58 + k * .075 + .025 * Math.sin(i * (.5 + seed * .13) + k)));
    ctx.stroke();
  }
  ctx.restore();
}

// Twelve frame bits, four check bits, then white and black references.
export const MARK = {bits: 18, cell: 10};
export function mark(ctx, frame, x, y) {
  const n = frame & 4095, word = n | ((n ^ n >> 4 ^ n >> 8) & 15) << 12 | 1 << 16;
  ctx.fillStyle = "#000"; ctx.fillRect(x - 4, y - 4, MARK.bits * MARK.cell + 8, MARK.cell + 8);
  ctx.fillStyle = "#fff";
  for (let i = 0; i < MARK.bits; i++) if (word >> i & 1) ctx.fillRect(x + i * MARK.cell, y, MARK.cell, MARK.cell);
}

function player(ctx, s, ink, x, y, width) {
  const t = s.track;
  cover(ctx, t.index, x, y, 170);
  text(ctx, t.title, x + 194, y + 50, 40, ink.text, {weight: 600, width: width - 194});
  text(ctx, t.artist, x + 194, y + 90, 28, ink.soft, {width: width - 194});
  text(ctx, t.album, x + 194, y + 124, 24, ink.soft, {width: width - 194});
  text(ctx, t.playing ? "In riproduzione" : "In pausa", x + 194, y + 166, 24, t.playing ? ink.route : ink.soft);
  ctx.fillStyle = ink.line; ctx.fillRect(x, y + 200, width, 6);
  ctx.fillStyle = ink.route; ctx.fillRect(x, y + 200, width * t.position_s / t.duration_s, 6);
  text(ctx, clock(t.position_s), x, y + 238, 24, ink.soft);
  text(ctx, clock(t.duration_s), x + width, y + 238, 24, ink.soft, {align: "right"});
}

export const BUTTONS = {                               // Touch areas of the central page
  previous: [1070, 306, 130, 84], play: [1220, 306, 130, 84], next: [1370, 306, 130, 84],
  answer: [1070, 588, 205, 84], hangup: [1295, 588, 205, 84],
};
function button(ctx, name, label, fill, ink) {
  const [x, y, w, h] = BUTTONS[name];
  ctx.fillStyle = fill; ctx.beginPath(); ctx.roundRect(x, y, w, h, 6); ctx.fill();
  if (label) { text(ctx, label, x + w / 2, y + h / 2 + 10, 30, ink, {weight: 600, align: "center"}); return; }
  ctx.save(); ctx.translate(x + w / 2, y + h / 2); ctx.fillStyle = ink;
  if (name === "play" && button.playing) { ctx.fillRect(-14, -18, 10, 36); ctx.fillRect(4, -18, 10, 36); }
  else { if (name === "previous") ctx.scale(-1, 1); ctx.beginPath(); ctx.moveTo(-14, -18); ctx.lineTo(16, 0); ctx.lineTo(-14, 18); ctx.fill(); if (name !== "play") ctx.fillRect(16, -18, 5, 36); }
  ctx.restore();
}

export function central(ctx, world, s) {
  const ink = INK[s.night ? "night" : "day"], turn = s.turn;
  drawMap(ctx, world, s.at, {x: 0, y: 0, width: 1030, high: 720, cx: 515, cy: 400, zoom: 760, height: 105, back: 110, pitch: .56, reach: 1000, fog: 90, marker: 1.35}, ink);
  ctx.fillStyle = ink.panel; ctx.fillRect(0, 0, 470, 176); ctx.fillRect(0, 652, 1030, 68); ctx.fillRect(1030, 0, 510, 720);
  arrow(ctx, turn.turn, 78, 88, 104, ink.route);
  text(ctx, turn.turn === "arrive" && turn.distance_m < 5 ? "Sei arrivato" : metres(turn.distance_m), 150, 82, 60, ink.text, {weight: 600});
  text(ctx, turn.next, 150, 128, 30, ink.soft, {width: 304});
  text(ctx, turn.street, 32, 696, 30, ink.text, {weight: 600});
  text(ctx, `${metres(turn.remaining_m)}, arrivo tra ${Math.max(1, Math.round(turn.eta_s / 60))} min`, 998, 696, 28, ink.soft, {align: "right"});
  ctx.fillStyle = ink.line; ctx.fillRect(1030, 0, 2, 720);
  player(ctx, s, ink, 1070, 40, 430);
  button.playing = s.track.playing;
  for (const name of ["previous", "play", "next"]) button(ctx, name, "", ink.line, ink.text);
  ctx.fillRect(1070, 424, 430, 2);
  const call = s.call;
  if (call.state === "idle") {
    text(ctx, "Telefono", 1070, 476, 26, ink.soft);
    text(ctx, "Nessuna chiamata", 1070, 520, 34, ink.text, {weight: 600});
  } else {
    text(ctx, call.state === "ringing" ? "Chiamata in arrivo" : `In linea ${clock(call.seconds)}`, 1070, 476, 26, ink.route);
    text(ctx, call.name, 1070, 524, 42, ink.text, {weight: 600});
    if (call.state === "ringing") button(ctx, "answer", "Rispondi", "#1d7a47", "#fff");
    button(ctx, "hangup", call.state === "ringing" ? "Rifiuta" : "Chiudi", "#b8271a", "#fff");
  }
  text(ctx, "SIMULATO", 1500, 706, 20, ink.soft, {align: "right"});
}

export function musicCard(music, covers) {
  if (typeof music.cover === "string") {
    const pixels = Uint8ClampedArray.from(atob(music.cover), c => c.charCodeAt(0));
    covers.set(music.title, new ImageData(pixels, 170, 170));
  }
  return {...music, cover: music.cover ? covers.get(music.title) : null};
}

// The area of the original cluster that shows the picture. Everything readable stays inside it.
export function cluster(ctx, world, s, area) {
  const ink = INK.night, [x, y, w, h] = area, cx = x + w / 2, turn = s.turn;
  ctx.fillStyle = ink.sky; ctx.fillRect(0, 0, 1920, 720);
  if (s.content === "music" && s.music) {
    const t = s.music;
    if (!t.title) {
      text(ctx, "Musica non disponibile", cx, y + 168, 30, ink.soft, {align: "center", width: w - 60});
    } else {
      const base = y + (t.cover ? 244 : 128);
      if (t.cover) ctx.putImageData(t.cover, cx - 85, y + 28);
      text(ctx, t.title, cx, base, 34, ink.text, {weight: 600, align: "center", width: w - 60});
      const status = t.playing ? "In riproduzione" : "In pausa";
      text(ctx, `${status} · ${clock(t.position_s)} / ${clock(t.duration_s)}`, cx, base + 36, 24, ink.soft,
           {align: "center", width: w - 60});
      ctx.fillStyle = ink.line; ctx.fillRect(cx - 150, base + 58, 300, 5);
      ctx.fillStyle = ink.route; ctx.fillRect(cx - 150, base + 58, 300 * t.position_s / t.duration_s, 5);
    }
  } else if (s.content === "music") {
    const t = s.track;
    cover(ctx, t.index, cx - 85, y + 28, 170);
    text(ctx, t.title, cx, y + 244, 34, ink.text, {weight: 600, align: "center", width: w - 60});
    text(ctx, t.artist, cx, y + 280, 24, ink.soft, {align: "center", width: w - 60});
    ctx.fillStyle = ink.line; ctx.fillRect(cx - 150, y + 302, 300, 5);
    ctx.fillStyle = ink.route; ctx.fillRect(cx - 150, y + 302, 300 * t.position_s / t.duration_s, 5);
  } else if (s.content === "phone") {
    const call = s.call, ringing = call.state === "ringing";
    text(ctx, call.state === "idle" ? "Telefono" : ringing ? "Chiamata in arrivo" : "In linea", cx, y + 110, 26, ink.route, {align: "center"});
    text(ctx, call.state === "idle" ? "Nessuna chiamata" : call.name, cx, y + 170, 46, ink.text, {weight: 600, align: "center", width: w - 60});
    if (call.state === "active") text(ctx, clock(call.seconds), cx, y + 220, 34, ink.soft, {align: "center"});
  } else {
    drawMap(ctx, world, s.at, {x: 0, y: 0, width: 1920, high: 720, cx, cy: y + h * .5, zoom: 640, height: 115, back: 114, pitch: .66, reach: 1000, fog: 70, marker: 1.15}, ink);
    ctx.fillStyle = ink.panel; ctx.fillRect(cx - 200, y + 10, 400, 84);
    arrow(ctx, turn.turn, cx - 158, y + 52, 58, ink.route);
    text(ctx, metres(turn.distance_m), cx - 112, y + 47, 34, ink.text, {weight: 600});
    text(ctx, turn.next, cx - 112, y + 79, 25, ink.soft, {width: 300});
  }
  text(ctx, "SIMULATO", cx + 96, y + h - 23, 18, ink.soft);
  mark(ctx, s.frame, Math.floor(cx) - MARK.bits * MARK.cell / 2, y + h - 36);
}

export function ultraMap(ctx, world, s) {
  const view = s.package.map, ink = INK[s.night ? "night" : "day"];
  ctx.fillStyle = ink.sky; ctx.fillRect(0, 0, 1920, 720);
  drawMap(ctx, world, s.at, view, ink);
}
