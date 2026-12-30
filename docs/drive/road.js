import { Cluster } from './cluster.js';
import { RoadScene } from './scene.js';

const $ = id => document.getElementById(id);
const number = (value, digits = 0) => value.toLocaleString('en-GB', { minimumFractionDigits: digits, maximumFractionDigits: digits });
const PLACES = { city: 'Town', country: 'Country road', motorway: 'Motorway' };
const DELAY_MS = 80;    // The view interpolates between two 20 Hz states.

const asked = Number(new URLSearchParams(location.search).get('quality'));
let quality = asked || Math.min(2, devicePixelRatio);
let scene, cluster, route, latest;
let states = [];

// Vehicle model ------------------------------------------------------------------

const worker = new Worker(new URL('./worker.js', import.meta.url), { type: 'module' });
const failed = () => { if (!latest) $('loading').textContent = 'The vehicle model did not load. Check your connection and reload the page.'; };
worker.onerror = failed;
worker.onmessage = ({ data }) => {
  if (data.type === 'route') start(data.route);
  else if (data.type === 'state') {
    states.push({ ...data.state, at: performance.now() });
    if (states.length > 40) states.shift();
    latest = data.state;
    panel(latest);
  }
};
function start(value) {
  route = value;
  try {
    scene = new RoadScene($('view'), route, quality >= 1);
  } catch {
    $('loading').textContent = 'This browser has no WebGL. Turn on hardware acceleration or try another browser.';
    return;
  }
  cluster = new Cluster($('plane'), route);
  $('loading').hidden = true;
  new ResizeObserver(resize).observe($('road'));
  resize();
  weather();
}
const command = (name, value) => worker.postMessage({ type: 'command', name, value });
// Starting and leaving P need the brake, as in the car. At a standstill the foot goes there by itself.
let footUntil = 0;
function withBrake(name, value) {
  if (latest && latest.car.speed_kmh < 1) { footUntil = performance.now() + 1200; pedals(); }
  command(name, value);
}

// Panel ----------------------------------------------------------------------------

function text(id, value) { if ($(id).textContent !== value) $(id).textContent = value; }
function press(selector, name, value) {
  for (const button of document.querySelectorAll(selector)) {
    const on = String(button.dataset[name] === value);
    if (button.getAttribute('aria-pressed') !== on) button.setAttribute('aria-pressed', on);
  }
}

function panel(state) {
  const { world, car, lamps, trip } = state;
  text('limit', String(world.limit_kmh));
  $('limit').dataset.over = car.speed_kmh > world.limit_kmh + 5;
  text('place', PLACES[world.place]);
  const slope = Math.round(world.grade_pct), wind = Math.round(world.headwind_kmh), notes = [];
  notes.push(slope ? `${slope > 0 ? 'climb' : 'descent'} ${Math.abs(slope)}%` : 'level');
  if (wind) notes.push(`${wind > 0 ? 'headwind' : 'tailwind'} ${Math.abs(wind)} km/h`);
  if (world.light && world.light.distance_m < 160) {
    notes.push(`${world.light.state} light in ${Math.round(world.light.distance_m / 5) * 5} m`);
  }
  text('terrain', notes.join(', '));
  text('note', state.note || (world.off_road ? 'You are off the road.' : ''));
  press('[data-selector]', 'selector', car.selector);
  press('[data-blink]', 'blink', state.blink);
  press('[data-lights]', 'lights', lamps.lights);
  $('high').setAttribute('aria-pressed', lamps.high);
  const flash = car.t_ms % 666 < 333;
  for (const button of document.querySelectorAll('[data-blink]')) {
    button.dataset.lit = flash && (button.dataset.blink === state.blink || state.blink === 'hazard');
  }
  const running = car.engine !== 'off';
  text('ignition', running ? 'Stop engine' : 'Start engine');
  $('ignition').dataset.running = running;
  $('brake-bar').firstChild.style.transform = `scaleX(${state.inputs.brake})`;
  $('throttle-bar').firstChild.style.transform = `scaleX(${state.inputs.throttle})`;
  $('steer-bar').firstChild.style.left = `${44 + 44 * world.steer}%`;
  text('rate', !running ? '–' : car.instant_l_100km == null ? `${number(car.flow_l_h, 1)} L/h` : `${number(car.instant_l_100km, 1)} L/100`);
  text('distance', `${number(trip.distance_km, 1)} km`);
  text('mean', trip.mean_l_100km == null ? '–' : `${number(trip.mean_l_100km, 1)} L/100`);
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
};
const nextLights = () => command('lights', { off: 'parking', parking: 'low', low: 'off' }[latest?.lamps.lights ?? 'low']);
const typing = target => target.closest?.('dialog, select') ;

addEventListener('keydown', event => {
  const key = event.key.toLowerCase();
  if (event.ctrlKey || event.metaKey || event.altKey || typing(event.target) || !latest) return;
  if (HOLD[key]) { event.preventDefault(); if (!held.has(HOLD[key])) { held.add(HOLD[key]); pedals(); } }
  else if (TAP[key] && !event.repeat) TAP[key]();
});
addEventListener('keyup', event => { if (held.delete(HOLD[event.key.toLowerCase()])) pedals(); });
addEventListener('blur', () => { held.clear(); Object.assign(pointer, { active: false, throttle: 0, brake: 0, steer: 0 }); touch.throttle = touch.brake = 0; });

$('view').addEventListener('pointerdown', event => {
  if (!latest) return;
  $('view').setPointerCapture(event.pointerId);
  Object.assign(pointer, { active: true, x: event.clientX, y: event.clientY });
});
$('view').addEventListener('pointermove', event => {
  if (!pointer.active) return;
  const span = Math.min(260, innerWidth * 0.3), rise = (pointer.y - event.clientY) / 130;
  pointer.steer = Math.max(-1, Math.min(1, (event.clientX - pointer.x) / span));
  pointer.throttle = Math.max(0, Math.min(1, rise - 0.08));
  pointer.brake = Math.max(0, Math.min(1, -rise - 0.08));
  pedals();
});
for (const name of ['pointerup', 'pointercancel']) $('view').addEventListener(name, () => {
  Object.assign(pointer, { active: false, throttle: 0, brake: 0, steer: 0 }); pedals();
});
for (const button of document.querySelectorAll('[data-pedal]')) {
  const name = button.dataset.pedal;
  button.addEventListener('pointerdown', event => { button.setPointerCapture(event.pointerId); touch[name] = name === 'brake' ? 0.5 : 0.55; pedals(); });
  for (const end of ['pointerup', 'pointercancel']) button.addEventListener(end, () => { touch[name] = 0; pedals(); });
  button.addEventListener('contextmenu', event => event.preventDefault());
}
const touchMode = matchMedia('(pointer: coarse), (max-width: 900px)');
function syncPedals() {
  $('touch').hidden = !touchMode.matches;
  if (!touchMode.matches && (touch.throttle || touch.brake)) {
    touch.throttle = touch.brake = 0;
    pedals();
  }
}
touchMode.addEventListener('change', syncPedals);
syncPedals();

const PAD_TAP = {
  1: () => shift(1), 2: () => shift(-1),
  4: () => command('blink', 'left'), 5: () => command('blink', 'right'), 9: () => withBrake('ignition'), 11: () => nextLights(),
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
      pedals();
    }
    return;
  }
  const steer = found.axes[0], dead = 0.08;
  const read = { throttle: found.buttons[7].value, brake: found.buttons[6].value, steer: Math.abs(steer) < dead ? 0 : (steer - Math.sign(steer) * dead) / (1 - dead) };
  const moved = Object.keys(read).some(k => Math.abs(read[k] - pad[k]) > 0.01);
  Object.assign(pad, read);
  found.buttons.forEach((button, k) => { if (button.pressed && !pad.buttons[k]) PAD_TAP[k]?.(); pad.buttons[k] = button.pressed; });
  if (moved) pedals();
}

// A key is a foot that keeps pushing: 30% at once, then up to the floor in 1.4 s.
const ramp = { throttle: 0, brake: 0 };
let beat = 0;
const pedals = () => push(0, true);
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
  if (changed || beat > 0.1) { beat = 0; worker.postMessage({ type: 'pedals', ...now }); }
}

for (const name of ['selector', 'blink', 'lights']) {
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
$('restart').addEventListener('click', () => { command('restart'); command('weather', weather()); command('assist', form.assist.checked); $('conditions').close(); });

// Frame loop ---------------------------------------------------------------------------

function between(rows, at) {
  let k = rows.length - 2;
  while (k > 0 && rows[k].at > at) k--;
  const before = rows[k], after = rows[k + 1], width = after.at - before.at;
  return { before, after, t: width ? Math.max(0, Math.min(1.5, (at - before.at) / width)) : 1 };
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
function resize() {
  const box = $('road').getBoundingClientRect();
  scene.resize(Math.max(2, Math.round(box.width)), Math.max(2, Math.round(box.height)), quality);
}

function loop(time) {
  requestAnimationFrame(loop);
  const dt = Math.min(0.2, (time - last) / 1000);
  last = time;
  gamepad();
  push(dt);
  if (scene && states.length > 1) {
    const pair = between(states, performance.now() - DELAY_MS), view = blend(pair), { car, lamps } = pair.after;
    scene.draw(view, dt);
    cluster.draw({ lamps, world: view.world, flash: car.t_ms % 666 < 333, car: { ...car,
      speed_kmh: Math.abs(view.mps) * 3.6, tach_rpm: lerp(pair.before.car.tach_rpm, car.tach_rpm, Math.min(1, pair.t)) } });
    frames++;
  }
  if (time - counted >= 1000) {
    // A machine without a graphics card gets fewer pixels instead of a slow road.
    const fps = frames * 1000 / (time - counted);
    slow = scene && fps < 24 && !document.hidden ? slow + 1 : 0;
    if (slow === 4 && !asked && quality > 0.5) { quality = Math.max(0.5, quality * 0.7); slow = 0; resize(); }
    frames = 0; counted = time;
  }
}
requestAnimationFrame(loop);
