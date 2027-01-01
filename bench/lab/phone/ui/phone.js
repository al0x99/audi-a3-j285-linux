// The synthetic phone. SIMULATED. It is a separate process that talks a3-phone-link/1 to the car.
import {World} from "./world.js";
import {BUTTONS, central, cluster, fonts, musicCard, ultraMap} from "./screens.js";

const TRACKS = [
  {title: "Marea bassa", artist: "Officina Laguna", album: "Lampare", duration_s: 214},
  {title: "Tetti di rame", artist: "Nina Valsesia", album: "Provinciale 9", duration_s: 187},
  {title: "Argine nord", artist: "Quartetto Diga", album: "Portata", duration_s: 242},
  {title: "Vento di scalo", artist: "Officina Laguna", album: "Lampare", duration_s: 201},
];
const CALLER = "Marta Rinaldi", CALL_AT = 900;
const now = () => (performance.timeOrigin + performance.now()) * 1000;
function panel(display) {
  return new OffscreenCanvas(display === 0 ? 1540 : 1920, 720)
    .getContext("2d", {alpha: false, willReadFrequently: display === 1});
}

function tile(ctx, world, s) {
  const started = now();
  cluster(ctx, world, s, s.area);
  const pixels = ctx.getImageData(...s.window).data, words = new Uint32Array(pixels.buffer);
  for (let i = 0; i < words.length; i++) {
    const p = words[i];
    words[i] = p & 0xff00 | (p & 0xff) << 16 | p >>> 16 & 0xff;
  }
  return {started, drawn: now(), area: s.window, body: pixels};
}

async function picture(ctx, display, world, s) {
  const started = now();
  (display === 0 ? central : ultraMap)(ctx, world, s);
  const drawn = now(), blob = await ctx.canvas.convertToBlob({type: "image/jpeg", quality: .82});
  return {started, drawn, area: [0, 0, ctx.canvas.width, ctx.canvas.height], body: blob};
}

// The page and each worker have a separate FontFaceSet. Load the same weights as screens.js.
async function renderWorker() {
  const display = Number(self.name), ctx = panel(display);
  const world = new World(await (await fetch("/route.json")).json());
  if (display !== 2) {
    for (const [weight, name] of [[400, "Regular"], [500, "Medium"], [600, "SemiBold"]]) {
      const face = new FontFace("Barlow Semi Condensed", `url(/ui/fonts/BarlowSemiCondensed-${name}.ttf)`, {weight});
      self.fonts.add(await face.load());
    }
  }
  self.onmessage = async ({data}) => {
    try {
      if (display === 1) {
        const image = tile(ctx, world, data);
        self.postMessage(image, [image.body.buffer]);
      } else self.postMessage(await picture(ctx, display, world, data));
    } catch (error) {
      self.postMessage({error: error.message});
    }
  };
  self.postMessage("ready");
}

// No work queue. Each worker owns at most one sample, and a late result cannot replace a newer image.
async function renderer(display, publish) {
  let latest = -1;
  async function start() {
    const worker = new Worker(import.meta.url, {type: "module", name: String(display)});
    const slot = {worker, job: null};
    await new Promise((resolve, reject) => {
      worker.onerror = event => reject(new Error(event.message));
      worker.onmessage = resolve;
    });
    worker.onerror = null;
    worker.onmessage = ({data}) => {
      const {seq, sample} = slot.job;
      slot.job = null;
      if (data.error) { console.error("Phone worker", display, data.error); return; }
      if (seq <= latest) return;
      latest = seq;
      publish(display, seq, sample, data);
    };
    return slot;
  }
  const slots = display === 1 ? [await start()] : await Promise.all([start(), start()]);
  return (s, sample) => {
    const slot = slots.find(slot => !slot.job);
    if (!slot) return;
    slot.job = {seq: s.frame, sample};
    slot.worker.postMessage(s);
  };
}

// A missed deadline consumes no extra samples. Use the timestamps of the vehicle itself.
function cadence() {
  let next = 0, rate;
  return (hz, stamp) => {
    if (hz !== rate) { rate = hz; next = stamp; }
    if (!(hz > 0)) return true;
    const period = 1e6 / hz, slack = Math.min(1000, period / 10);
    if (stamp < next - period - slack) next = stamp;
    if (stamp + slack < next) return false;
    next += period * (1 + Math.floor((stamp + slack - next) / period));
    return true;
  };
}

async function phone() {
  const parallel = new URLSearchParams(location.search).get("renderer") === "parallel";
  const clusterDue = cadence(), ultraDue = cadence();
  const contexts = parallel ? [] : [0, 1, 2].map(panel);
  const track = {index: 0, position_s: 41, playing: true};
  const covers = new Map();
  const call = {state: "idle", since: 0, armed: true};
  const world = new World(await (await fetch("/route.json")).json());
  if (!parallel) await fonts();
  const workers = parallel ? await Promise.all([0, 1, 2].map(id => renderer(id, publish))) : [];
  if (parallel) console.info("Parallel JPEG and BGRX workers ready");

  const socket = new WebSocket(`ws://${location.host}/link`);
  socket.binaryType = "arraybuffer";
  let car, busy = false, last = performance.now(), sent = "";

  function act(name) {
    if (name === "play") track.playing = !track.playing;
    if (name === "next" || name === "previous") { track.index = (track.index + (name === "next" ? 1 : 3)) % 4; track.position_s = 0; }
    if (name === "call" && call.state === "idle") Object.assign(call, {state: "ringing", since: performance.now()});
    if (name === "answer" && call.state === "ringing") Object.assign(call, {state: "active", since: performance.now()});
    if (name === "hangup") call.state = "idle";
  }
  function advance(at) {
    const t = performance.now(), dt = (t - last) / 1000;
    last = t;
    if (track.playing && call.state === "idle") track.position_s += dt;
    if (track.position_s >= TRACKS[track.index].duration_s) act("next");
    if (car.scripted_calls) return;
    if (at < CALL_AT) call.armed = true;
    if (at > CALL_AT && call.armed) { call.armed = false; act("call"); }
    const age = (performance.now() - call.since) / 1000;
    if (call.state === "ringing" && age > 7) act("answer");
    else if (call.state === "active" && age > 14) act("hangup");
  }
  function frame(display, format, seq, sample, started, drawn, area, body) {
    const head = new ArrayBuffer(48), v = new DataView(head);
    v.setUint32(0, 0x4133504c); v.setUint8(4, 1); v.setUint8(5, display); v.setUint8(6, format);
    v.setUint32(8, seq, true); v.setBigUint64(12, BigInt(sample), true); v.setBigUint64(20, BigInt(Math.round(started)), true);
    v.setBigUint64(28, BigInt(Math.round(drawn)), true);
    area.forEach((n, i) => v.setUint16(36 + 2 * i, n, true));
    socket.send(new Blob([head, body]));
  }
  function publish(display, seq, sample, {started, drawn, area, body}) {
    if (socket.readyState !== WebSocket.OPEN) return;
    frame(display, display === 1 ? 0 : 1, seq, sample, started, drawn, area, body);
  }
  async function render(v) {
    advance(v.distance_m);
    const place = world.manoeuvre(v.distance_m);
    const s = {at: v.distance_m, frame: v.seq, area: car.cluster_area, window: car.cluster_window,
      night: car.night, content: car.content, package: car.packages[car.layout],
      turn: {...place, eta_s: place.remaining_m / 9.5}, track: {...TRACKS[track.index], ...track},
      call: {state: call.state, name: CALLER, seconds: (performance.now() - call.since) / 1000}};
    // Only the cluster's music page follows LIVI. Keep the local playlist and all controls independent.
    const card = s.content === "music" && v.cluster_music ? {...s, music: v.cluster_music} : s;
    const meta = JSON.stringify({type: "meta", seq: v.seq, content: s.content, turn: s.turn, track: s.track, call: s.call});
    if (meta !== sent) socket.send(sent = meta);
    const showCluster = clusterDue(car.cluster_hz, v.host_us), showUltra = ultraDue(car.ultra_hz, v.host_us);
    if (parallel) {
      workers[0](s, v.host_us);
      // A raw tile is 1.54 MB. Skip it if the preceding send is still backing up the socket.
      if (showCluster && socket.bufferedAmount < 1024 * 1024) workers[1](card, v.host_us);
      if (showUltra) workers[2](s, v.host_us);
      return;
    }
    if (showCluster) publish(1, v.seq, v.host_us, tile(contexts[1], world, card));
    await Promise.all([
      picture(contexts[0], 0, world, s).then(p => publish(0, v.seq, v.host_us, p)),
      showUltra && picture(contexts[2], 2, world, s).then(p => publish(2, v.seq, v.host_us, p)),
    ]);
  }
  socket.onmessage = async event => {
    const message = JSON.parse(event.data);
    // Cache the verified thumbnail even when the renderer skips this tick.
    if (message.cluster_music) message.cluster_music = musicCard(message.cluster_music, covers);
    if (message.type === "car") car = message;
    else if (message.type === "act") act(message.name);
    else if (message.type === "touch") {
      const hit = Object.entries(BUTTONS).find(([, [x, y, w, h]]) => message.x >= x && message.x < x + w && message.y >= y && message.y < y + h);
      if (hit) act(hit[0]);
    } else if (message.type === "vehicle" && car && !busy) {   // A late phone skips samples, it does not queue them
      if (parallel && socket.bufferedAmount > 4 * 1024 * 1024) return;
      busy = true;
      try { await render(message); } finally { busy = false; }
    }
  };
  socket.onopen = async () => {
    const packages = [];
    for (const name of ["orizzonte", "due-archi"]) packages.push(await (await fetch(`/packages/${name}.json`)).text());
    socket.send(JSON.stringify({type: "hello", protocol: "a3-phone-link/1", source: "SIMULATED", streams: ["central", "cluster", "ultra"], packages}));
  };
}

if (typeof document === "undefined") await renderWorker();
else await phone();
