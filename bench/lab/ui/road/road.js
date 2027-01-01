import { RoadScene } from './scene.js';

const $ = id => document.getElementById(id);
const number = (value, digits = 0) => value.toLocaleString('it-IT', { minimumFractionDigits: digits, maximumFractionDigits: digits });
const PLACES = { city: 'Città', country: 'Strada extraurbana', motorway: 'Autostrada' };
const DELAY_US = 80_000;    // The view interpolates between two 20 Hz states.
const TILE = 40, COLUMNS = 48;

const route = await (await fetch('/route.json')).json();
const query = new URLSearchParams(location.search);
const asked = Number(query.get('quality'));
const divisor = Number(query.get('sceneDivisor'));
const sceneDivisor = [2, 3, 6].includes(divisor) ? divisor : 1;
let quality = asked || Math.min(2, devicePixelRatio);
const scene = new RoadScene($('view'), route, quality >= 1);
const plane = $('plane').getContext('2d', { alpha: false });
const film = $('film');
let socket, latest, link, live = false, drawn = false;
let states = [], offsetUs = null, bestTrip = Infinity;
let replay = null, hasReplay = false, replayError = '';
const send = data => socket?.readyState === 1 && socket.send(JSON.stringify(data));
const command = (name, value) => { if (!replay) send({ type: 'command', name, value }); };
// Starting and leaving P need the brake, as in the car. At a standstill the foot goes there by itself.
let footUntil = 0;
function withBrake(name, value) {
  if (replay) return;
  if (latest && latest.car.speed_kmh < 1) { footUntil = performance.now() + 1200; pedals(device); }
  command(name, value);
}

// Connection ---------------------------------------------------------------------

function connect() {
  fetch('/replays.json').then(response => response.json())
    .then(rows => { hasReplay = rows.length > 0; })
    .catch(() => { hasReplay = false; });
  socket = new WebSocket(`ws://${location.host}/drive`);
  socket.binaryType = 'arraybuffer';
  socket.onopen = () => { bestTrip = Infinity; offsetUs = null; states = []; for (let k = 0; k < 8; k++) setTimeout(ping, 60 * k); };
  socket.onmessage = event => typeof event.data === 'string' ? receive(JSON.parse(event.data)) : paint(event.data);
  socket.onclose = () => {
    live = drawn = false; latest = null;
    idle('Il server della guida non risponde. Avvialo con lab/road.py.');
    setTimeout(connect, 1500);
  };
}
const ping = () => send({ type: 'clock', at: performance.now() });
setInterval(ping, 5000);

function receive(message) {
  if (message.type === 'clock') {
    const now = performance.now(), trip = now - message.at;
    if (trip <= bestTrip * 1.2) {
      bestTrip = Math.min(trip, bestTrip);
      offsetUs = message.host_us - (message.at + trip / 2) * 1000;
      send({ type: 'offset', offset_us: offsetUs, trip_us: trip * 1000 });
    }
  } else if (message.type === 'blank') {
    live = drawn = false;
  } else if (message.type === 'state') {
    states.push(message);
    if (states.length > 40) states.shift();
    latest = message; link = message.link;
    if (!replay) panel(message, link);
  }
}

// Only tiles that changed arrive. The acknowledgement follows the real paint.
function paint(buffer) {
  if (!drawn) plane.clearRect(0, 0, plane.canvas.width, plane.canvas.height);
  const head = new Uint32Array(buffer, 0, 2), count = head[1], tiles = new Uint32Array(buffer, 8, count);
  const source = new Uint32Array(buffer, 8 + 4 * count), image = plane.createImageData(TILE, TILE);
  const pixels = new Uint32Array(image.data.buffer), size = TILE * TILE;
  for (let k = 0; k < count; k++) {
    for (let i = 0, j = k * size; i < size; i++, j++) {
      const v = source[j];
      pixels[i] = 0xff000000 | (v & 0xff) << 16 | v & 0xff00 | v >>> 16 & 0xff;
    }
    plane.putImageData(image, tiles[k] % COLUMNS * TILE, Math.floor(tiles[k] / COLUMNS) * TILE);
  }
  live = drawn = true;
  if (!replay) { $('idle').hidden = true; $('plane').hidden = false; }
  const frame = head[0];
  if (document.hidden || replay) return send({ type: 'received', frame });
  const channel = new MessageChannel();
  channel.port1.onmessage = () => {
    send({ type: document.hidden || replay ? 'received' : 'painted', frame, at: performance.now() });
    channel.port1.close();
    channel.port2.close();
  };
  requestAnimationFrame(() => channel.port2.postMessage(0));
}

function idle(text, actions = false) {
  $('idle').hidden = false;
  $('plane').hidden = true;
  $('tag').hidden = true;
  $('idle-text').textContent = text;
  $('idle-actions').hidden = !actions;
}

// Panel ----------------------------------------------------------------------------

function text(id, value) { if ($(id).textContent !== value) $(id).textContent = value; }
function press(selector, name, value) {
  for (const button of document.querySelectorAll(selector)) {
    const on = String(button.dataset[name] === value);
    if (button.getAttribute('aria-pressed') !== on) button.setAttribute('aria-pressed', on);
  }
}

function panel(state, link) {
  const { world, car, lamps, trip } = state;
  text('limit', String(world.limit_kmh));
  $('limit').dataset.over = car.speed_kmh > world.limit_kmh + 5;
  text('place', PLACES[world.place]);
  const slope = Math.round(world.grade_pct), wind = Math.round(world.headwind_kmh), notes = [];
  notes.push(slope ? `${slope > 0 ? 'salita' : 'discesa'} ${Math.abs(slope)}%` : 'in piano');
  if (wind) notes.push(`vento ${wind > 0 ? 'contro' : 'a favore'} ${Math.abs(wind)} km/h`);
  if (world.light && world.light.distance_m < 160) {
    notes.push(`semaforo ${{ green: 'verde', yellow: 'giallo', red: 'rosso' }[world.light.state]} a ${Math.round(world.light.distance_m / 5) * 5} m`);
  }
  text('terrain', notes.join(', '));
  text('note', state.note || (world.off_road ? 'Sei fuori dalla carreggiata.' : ''));
  press('[data-selector]', 'selector', car.selector);
  press('[data-blink]', 'blink', state.blink);
  press('[data-lights]', 'lights', lamps.lights);
  $('high').setAttribute('aria-pressed', lamps.high);
  const flash = car.t_ms % 666 < 333;
  for (const button of document.querySelectorAll('[data-blink]')) {
    button.dataset.lit = flash && (button.dataset.blink === state.blink || state.blink === 'hazard');
  }
  $('without').hidden = live || !!replay;
  text('sim-speed', number(car.speed_kmh));
  text('sim-rpm', number(car.tach_rpm));
  text('sim-gear', car.selector === 'D' || car.selector === 'S' ? `${car.selector}${car.gear || ''}` : car.selector);
  const running = car.engine !== 'off';
  text('ignition', running ? 'Spegni motore' : 'Avvia motore');
  $('ignition').dataset.running = running;
  $('brake-bar').firstChild.style.transform = `scaleX(${state.inputs.brake})`;
  $('throttle-bar').firstChild.style.transform = `scaleX(${state.inputs.throttle})`;
  $('steer-bar').firstChild.style.left = `${44 + 44 * world.steer}%`;
  text('rate', !running ? '–' : car.instant_l_100km == null ? `${number(car.flow_l_h, 1)} l/h` : `${number(car.instant_l_100km, 1)} l/100`);
  text('distance', `${number(trip.distance_km, 1)} km`);
  text('mean', trip.mean_l_100km == null ? '–' : `${number(trip.mean_l_100km, 1)} l/100`);
  if (!link) return;
  const shown = replay || live;
  text('origin', replay ? 'REPLAY' : live ? link.origin : link.offline ? 'OFFLINE' : 'SPENTO');
  const fps = replay ? replay.about.fps : link.a1_fps;
  text('cluster-fps', shown && fps != null ? `${number(fps, 1)} fps` : '–');
  text('pedal-ms', shown && link.pedal_median_ms != null ? `${number(link.pedal_median_ms)} ms` : '–');
  if (!replay) {
    if (!live) {
      const state = link.offline ? 'Guida senza quadro collegato.' : link.run ? 'Il quadro si sta avviando.' : 'Nessun quadro in funzione.';
      const reason = { stale: 'Il quadro non manda immagini da oltre due secondi.', error: 'Immagine del quadro non valida.' };
      idle(replayError || reason[link.plane] || state, !link.run && hasReplay);
    }
    $('tag').hidden = !live;
    $('tag').dataset.replay = false;
    text('tag', !live ? '' : link.origin === 'NATIVE' ? 'NATIVE · firmware originale, segnali simulati' : 'HYBRID · firmware originale con video del banco');
    for (const button of document.querySelectorAll('[data-key]')) button.disabled = !link.keys;
  }
}

// Controls ---------------------------------------------------------------------------

const held = new Set();
const pointer = { active: false, throttle: 0, brake: 0, steer: 0 };
const touch = { throttle: 0, brake: 0 };
const pad = { throttle: 0, brake: 0, steer: 0, buttons: [] };
const now = { throttle: 0, brake: 0, steer: 0 };
const HOLD = { w: 'throttle', arrowup: 'throttle', s: 'brake', arrowdown: 'brake', a: 'left', arrowleft: 'left', d: 'right', arrowright: 'right' };
const TAP = {
  m: () => withBrake('ignition'), 1: () => withBrake('selector', 'P'), 2: () => withBrake('selector', 'R'), 3: () => withBrake('selector', 'N'),
  4: () => withBrake('selector', 'D'), 5: () => withBrake('selector', 'S'), q: () => command('blink', 'left'), e: () => command('blink', 'right'),
  x: () => command('blink', 'hazard'), b: () => nextLights(), n: () => command('high', !latest?.lamps.high),
  i: () => command('key', 'up'), k: () => command('key', 'down'), j: () => command('key', 'left'), l: () => command('key', 'right'),
  o: () => command('key', 'ok'), v: () => command('key', 'view'),
};
const nextLights = () => command('lights', { off: 'parking', parking: 'low', low: 'off' }[latest?.lamps.lights ?? 'low']);
const typing = target => target.closest?.('dialog, select') || (target.matches?.('input') && target.id === 'seek');

addEventListener('keydown', event => {
  const key = event.key.toLowerCase();
  if (event.ctrlKey || event.metaKey || event.altKey || typing(event.target) || replay) return;
  if (HOLD[key]) { event.preventDefault(); if (!held.has(HOLD[key])) { held.add(HOLD[key]); pedals('tastiera'); } }
  else if (TAP[key] && !event.repeat) TAP[key]();
});
addEventListener('keyup', event => { if (held.delete(HOLD[event.key.toLowerCase()])) pedals('tastiera'); });
addEventListener('blur', () => { held.clear(); Object.assign(pointer, { active: false, throttle: 0, brake: 0, steer: 0 }); touch.throttle = touch.brake = 0; });

$('view').addEventListener('pointerdown', event => {
  if (replay) return;
  $('view').setPointerCapture(event.pointerId);
  Object.assign(pointer, { active: true, x: event.clientX, y: event.clientY });
});
$('view').addEventListener('pointermove', event => {
  if (!pointer.active) return;
  const span = Math.min(260, innerWidth * 0.3), rise = (pointer.y - event.clientY) / 130;
  pointer.steer = Math.max(-1, Math.min(1, (event.clientX - pointer.x) / span));
  pointer.throttle = Math.max(0, Math.min(1, rise - 0.08));
  pointer.brake = Math.max(0, Math.min(1, -rise - 0.08));
  pedals('mouse');
});
for (const name of ['pointerup', 'pointercancel']) $('view').addEventListener(name, () => {
  Object.assign(pointer, { active: false, throttle: 0, brake: 0, steer: 0 }); pedals('mouse');
});
for (const button of document.querySelectorAll('[data-pedal]')) {
  const name = button.dataset.pedal;
  button.addEventListener('pointerdown', event => { button.setPointerCapture(event.pointerId); touch[name] = name === 'brake' ? 0.5 : 0.55; pedals('tocco'); });
  for (const end of ['pointerup', 'pointercancel']) button.addEventListener(end, () => { touch[name] = 0; pedals('tocco'); });
  button.addEventListener('contextmenu', event => event.preventDefault());
}
const touchMode = matchMedia('(pointer: coarse), (max-width: 900px)');
function syncPedals() {
  $('touch').hidden = !touchMode.matches;
  if (!touchMode.matches && (touch.throttle || touch.brake)) {
    touch.throttle = touch.brake = 0;
    pedals('tocco');
  }
}
touchMode.addEventListener('change', syncPedals);
syncPedals();

const PAD_TAP = {
  0: () => command('key', 'ok'), 1: () => shift(1), 2: () => shift(-1), 3: () => command('key', 'view'),
  4: () => command('blink', 'left'), 5: () => command('blink', 'right'), 9: () => withBrake('ignition'), 11: () => nextLights(),
  12: () => command('key', 'up'), 13: () => command('key', 'down'), 14: () => command('key', 'left'), 15: () => command('key', 'right'),
};
function shift(step) {
  const next = 'PRNDS'['PRNDS'.indexOf(latest?.car.selector ?? 'P') + step];
  if (next) withBrake('selector', next);
}
function gamepad() {
  const found = navigator.getGamepads?.().find(item => item?.connected && item.mapping === 'standard');
  if (!found) {
    if (pad.buttons.length) {
      Object.assign(pad, { throttle: 0, brake: 0, steer: 0, buttons: [] });
      pedals('gamepad');
    }
    return;
  }
  const steer = found.axes[0], dead = 0.08;
  const read = { throttle: found.buttons[7].value, brake: found.buttons[6].value, steer: Math.abs(steer) < dead ? 0 : (steer - Math.sign(steer) * dead) / (1 - dead) };
  const moved = Object.keys(read).some(k => Math.abs(read[k] - pad[k]) > 0.01);
  Object.assign(pad, read);
  found.buttons.forEach((button, k) => { if (button.pressed && !pad.buttons[k]) PAD_TAP[k]?.(); pad.buttons[k] = button.pressed; });
  if (moved) pedals('gamepad');
}

// A key is a foot that keeps pushing: 30% at once, then up to the floor in 1.4 s.
const ramp = { throttle: 0, brake: 0 };
let device = 'tastiera', beat = 0;
function pedals(from) { device = from; push(0, true); }
function push(dt, changed = false) {
  for (const name of ['throttle', 'brake']) {
    ramp[name] = held.has(name) ? Math.min(1, Math.max(0.3, ramp[name] + dt * 0.5)) : 0;
    const foot = name === 'brake' && performance.now() < footUntil ? 0.4 : 0;
    const value = Math.max(ramp[name], pointer[name], touch[name], pad[name], foot);
    changed ||= Math.abs(value - now[name]) > 0.02 || (!value && now[name]);
    now[name] = value;
  }
  const steer = (held.has('right') - held.has('left')) * 0.62 || pointer.steer || pad.steer;
  changed ||= Math.abs(steer - now.steer) > 0.02;
  now.steer = steer;
  beat += dt;
  if (!replay && (changed || beat > 0.1)) { beat = 0; send({ type: 'pedals', ...now, at: performance.now(), changed: !!changed, device }); }
}

for (const name of ['selector', 'blink', 'lights', 'key']) {
  for (const button of document.querySelectorAll(`[data-${name}]`)) button.addEventListener('click', () => (name === 'selector' ? withBrake : command)(name, button.dataset[name]));
}
$('ignition').addEventListener('click', () => withBrake('ignition'));
$('high').addEventListener('click', () => command('high', !latest?.lamps.high));
for (const button of document.querySelectorAll('[data-open]')) button.addEventListener('click', () => $(button.dataset.open).showModal());

const form = $('conditions').firstElementChild;
function weather() {
  form.wind_text.value = `${form.wind_kmh.value} km/h`;
  form.ambient_text.value = `${number(Number(form.ambient_c.value))} °C`;
  return { wind_kmh: Number(form.wind_kmh.value), wind_from_deg: Number(form.wind_from_deg.value), ambient_c: Number(form.ambient_c.value),
    night: form.night.checked, traffic: form.traffic.checked };
}
form.addEventListener('input', event => event.target.name === 'assist' ? command('assist', form.assist.checked) : command('weather', weather()));
weather();
$('restart').addEventListener('click', () => { command('restart'); command('weather', weather()); command('assist', form.assist.checked); $('conditions').close(); });

// Replay ------------------------------------------------------------------------------

async function openReplay(name) {
  const doc = await (await fetch(`/replay/${name}/replay.json`)).json();
  const blob = await (await fetch(`/replay/${name}/cluster.webm`)).blob();
  const digest = new Uint8Array(await crypto.subtle.digest('SHA-256', await blob.arrayBuffer()));
  if (Array.from(digest, value => value.toString(16).padStart(2, '0')).join('') !== doc.about.sha256) {
    throw new Error('Replay checksum mismatch');
  }
  film.src = URL.createObjectURL(blob);
  replay = { ...doc, at: 0, playing: true, name };
  held.clear();
  $('seek').max = doc.about.seconds;
  $('replay').hidden = film.hidden = false;
  $('idle').hidden = $('plane').hidden = true;
  $('tag').hidden = false;
  $('tag').dataset.replay = true;
  const when = new Date(doc.about.utc).toLocaleString('it-IT', { timeZone: 'Europe/Rome', dateStyle: 'short', timeStyle: 'short' });
  const rate = doc.about.fps ? ` · copia a ${doc.about.fps} fps` : '';
  text('tag', `REPLAY · guida del ${when}, prova ${doc.about.run}${rate}`);
  for (const button of document.querySelectorAll('.controls button:not([data-open]), #touch button')) button.disabled = true;
  text('play', 'Pausa');
  await film.play();
  $('play').focus();
}
function closeReplay() {
  URL.revokeObjectURL(film.src);
  film.removeAttribute('src');
  film.load();
  replay = null;
  $('replay').hidden = film.hidden = true;
  for (const button of document.querySelectorAll('.controls button, #touch button')) button.disabled = false;
  if (live && drawn) { $('idle').hidden = true; $('plane').hidden = false; }
  if (latest) panel(latest, link);
  $(live || link?.run ? 'ignition' : 'watch').focus();
}
$('watch').addEventListener('click', async () => {
  $('watch').disabled = true;
  replayError = '';
  try {
    const [first] = await (await fetch('/replays.json')).json();
    await openReplay(first.name);
  } catch {
    replayError = 'La registrazione non si apre.';
    if (replay) closeReplay();
  } finally {
    $('watch').disabled = false;
    if (!replay) $('watch').focus();
  }
});
$('leave').addEventListener('click', closeReplay);
$('play').addEventListener('click', () => {
  replay.playing = !replay.playing;
  if (replay.playing) film.play(); else film.pause();
  text('play', replay.playing ? 'Pausa' : 'Riprendi');
});
$('seek').addEventListener('input', () => { film.currentTime = replay.at = Number($('seek').value); });

function replayFrame(dt) {
  // The film is the clock. Road and panel follow the same instant.
  replay.at = film.readyState >= 2 ? film.currentTime : replay.at + (replay.playing ? dt : 0);
  if (film.ended) { film.currentTime = 0; film.play(); }
  const minutes = t => replay.about.seconds < 10 ? `${number(t, 1)} s` : `${Math.floor(t / 60)}:${String(Math.floor(t % 60)).padStart(2, '0')}`;
  if (document.activeElement !== $('seek')) $('seek').value = replay.at;
  text('clock', `${minutes(replay.at)} / ${minutes(replay.about.seconds)}`);
  const us = replay.at * 1e6, view = between(replay.states, us, row => row.us);
  const row = replay.links[Math.max(0, search(replay.links, us, item => item.us))];
  panel(view.after, row);
  return view;
}

// Frame loop ---------------------------------------------------------------------------

function search(rows, at, stamp) {
  let low = 0, high = rows.length;
  while (low < high) { const middle = (low + high) >> 1; if (stamp(rows[middle]) <= at) low = middle + 1; else high = middle; }
  return low - 1;
}
function between(rows, at, stamp) {
  const k = Math.max(0, Math.min(rows.length - 2, search(rows, at, stamp))), before = rows[k], after = rows[Math.min(k + 1, rows.length - 1)];
  const width = stamp(after) - stamp(before);
  return { before, after, t: width ? Math.max(0, Math.min(1.5, (at - stamp(before)) / width)) : 1 };
}
const lerp = (a, b, t) => a + (b - a) * t;
function blend({ before, after, t }) {
  const old = new Map(before.world.traffic.map(row => [row[0], row])), a = before.world, b = after.world;
  if (Math.abs(b.s - a.s) > 40) t = 1;   // Restart
  const world = { ...b, s: lerp(a.s, b.s, t), d: lerp(a.d, b.d, t), yaw: lerp(a.yaw, b.yaw, t), steer: lerp(a.steer, b.steer, t),
    traffic: b.traffic.map(row => { const from = old.get(row[0]); return from ? [row[0], lerp(from[1], row[1], t), lerp(from[2], row[2], t), ...row.slice(3)] : row; }) };
  const [green, yellow, red, shiftS] = route.phases, at = lerp(a.t_s, b.t_s, t);
  return { world, lamps: after.lamps, mps: lerp(before.car.speed_kmh, after.car.speed_kmh, t) / 3.6 * (after.car.direction || 1),
    signal: index => { const phase = (at + shiftS * index) % (green + yellow + red); return phase < green ? 'green' : phase < green + yellow ? 'yellow' : 'red'; } };
}

let last = performance.now(), frames = 0, counted = last, slow = 0;
let sceneTick = 0, sceneDt = 0;
function resize() {
  const box = $('road').getBoundingClientRect();
  scene.resize(Math.max(2, Math.round(box.width)), Math.max(2, Math.round(box.height)), quality);
}
new ResizeObserver(resize).observe($('road'));
resize();

function loop(time) {
  requestAnimationFrame(loop);
  const dt = Math.min(0.2, (time - last) / 1000);
  last = time;
  gamepad();
  push(dt);
  let view = null;
  if (replay) view = replayFrame(dt);
  else if (states.length > 1 && offsetUs != null) view = between(states, performance.now() * 1000 + offsetUs - DELAY_US, row => row.host_us);
  // Only reduce synthetic WebGL work. Input, A1 paints and replay retain their own clocks.
  if (view) {
    sceneDt = Math.min(0.2, sceneDt + dt);
    if (replay || sceneTick++ % sceneDivisor === 0) {
      scene.draw(scene.lastView = blend(view), replay ? dt : sceneDt);
      sceneDt = 0;
      frames++;
    }
  }
  if (time - counted >= 1000) {
    const fps = frames * 1000 / (time - counted);
    text('road-fps', `${number(fps)} fps`);
    // A machine without a graphics card gets fewer pixels instead of a slow road.
    slow = fps * sceneDivisor < 24 && !document.hidden ? slow + 1 : 0;
    if (slow === 4 && !asked && quality > 0.5) { quality = Math.max(0.5, quality * 0.7); slow = 0; resize(); }
    if (!replay) send({ type: 'road', fps: Math.round(fps * 10) / 10, width: $('view').width, height: $('view').height });
    frames = 0; counted = time;
  }
}
requestAnimationFrame(loop);
connect();
// For the scripted driver: what a person would read on this page.
globalThis.drivingView = () => latest && { ...latest, live, replay: !!replay, sceneDivisor };
globalThis.scene_ = scene;
