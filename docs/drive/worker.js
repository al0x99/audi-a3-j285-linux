// Runs the Python vehicle model in the browser. No server takes part in the drive.
import { loadPyodide } from 'https://cdn.jsdelivr.net/pyodide/v314.0.8/full/pyodide.mjs';

const STEP_MS = 25, STATE_STEPS = 2;   // One state every 50 ms
const FILES = ['road_dynamics.py', 'road_world.py', 'session.py'];

const [python, ...sources] = await Promise.all([
  loadPyodide(),
  ...FILES.map(async name => {
    const response = await fetch(new URL(`./model/${name}`, import.meta.url));
    if (!response.ok) throw new Error(`${name}: HTTP ${response.status}`);
    return response.text();
  }),
]);
FILES.forEach((name, k) => python.FS.writeFile(name, sources[k]));
const session = python.pyimport('session');
const drive = session.Session();
const apply = (name, value) => {
  const argument = python.toPy(value ?? null);
  drive.command(name, argument);
  argument?.destroy?.();
};

self.onmessage = ({ data }) => {
  if (data.type === 'pedals') drive.pedals(data.throttle, data.brake, data.steer);
  else if (data.type === 'command') apply(data.name, data.value);
};
self.postMessage({ type: 'route', route: JSON.parse(session.route()) });

// A late timer catches up to 250 ms. A hidden tab pauses instead of jumping ahead.
let due = performance.now();
setInterval(() => {
  const now = performance.now();
  if (now - due > 250) due = now - STEP_MS * STATE_STEPS;
  const steps = Math.floor((now - due) / (STEP_MS * STATE_STEPS)) * STATE_STEPS;
  if (!steps) return;
  due += steps * STEP_MS;
  self.postMessage({ type: 'state', state: JSON.parse(drive.step(steps)) });
}, 10);
