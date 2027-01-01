import {fonts} from "./screens.js";
import {drawUltra} from "./ultra.js";

const $ = id => document.getElementById(id);
const canvases = {0: $("central"), 3: $("a1")}, contexts = {};
for (const [id, canvas] of Object.entries(canvases)) contexts[id] = canvas.getContext("2d", {alpha: false});
const ultra = $("ultra").getContext("2d", {alpha: false});
let state, vehicle, meta, picture, socket;
let receipt = 0;
const painted = new Map();
const film = [];
let movieEpoch = 0;
function resetMovie() {
  ++movieEpoch;
  for (const frame of film.splice(0)) frame.bitmap.close();
}
document.addEventListener("visibilitychange", resetMovie);

const send = message => socket?.readyState === 1 && socket.send(JSON.stringify(message));
const choose = (name, value) => { const input = document.querySelector(`input[name=${name}][value="${value}"]`); if (input) input.checked = true; };

async function image(data) {
  const v = new DataView(data), display = v.getUint8(0), seq = v.getUint32(4, true), sample = Number(v.getBigUint64(8, true));
  const channel = socket, number = ++receipt, received = performance.now(), epoch = movieEpoch;
  const bitmap = await createImageBitmap(new Blob([new Uint8Array(data, 16)], {type: "image/jpeg"}));
  if (channel !== socket || channel.readyState !== 1 || number < (painted.get(display) || 0) ||
      (display !== 3 && !state?.phone)) { bitmap.close(); return; }
  const frame = {display, seq, sample, channel, number, bitmap, received};
  if (display === 0 && seq >>> 31) {  // Standalone movie only.
    if (epoch !== movieEpoch || !state.video_enabled || state.shown !== "video" || document.hidden) {
      bitmap.close(); return;
    }
    film.push(frame);
    film.sort((a, b) => a.number - b.number);
    if (film.length > 3) film.shift().bitmap.close();
    return;
  }
  paint(frame);
}
function paint({display, seq, sample, channel, number, bitmap}) {
  painted.set(display, number);
  if (display === 2) { picture?.bitmap.close(); picture = {bitmap, seq, sample, fresh: true}; return; }
  contexts[display].drawImage(bitmap, 0, 0); bitmap.close();
  requestAnimationFrame(() => {
    if (channel === socket && number === painted.get(display)) send({type: "shown", display, seq, sample_us: sample});
  });
  if (display === 3) $("a1-empty").hidden = true; else if (state?.phone) $("central-empty").hidden = true;
}
function show(next) {
  if (!next.phone || next.shown !== "video" || !next.video_enabled ||
      state?.movie_since_us !== next.movie_since_us) resetMovie();
  state = next;
  document.body.dataset.ready = state.ready;
  if (!$("layout").querySelector("label")) for (const item of Object.values(state.packages)) {
    const label = document.createElement("label"), input = document.createElement("input");
    Object.assign(input, {type: "radio", name: "layout", value: item.name});
    label.append(input, item.title); $("layout").append(label);
  }
  choose("content", state.content); choose("layout", state.layout); choose("light", state.night ? "night" : "day");
  $("drive").textContent = state.running ? "Ferma il viaggio" : "Avvia il viaggio";
  $("drive").hidden = state.road;
  $("drive").setAttribute("aria-pressed", String(state.running));
  $("phone").setAttribute("aria-pressed", String(state.phone));
  $("road").hidden = !state.road;
  $("media").hidden = !state.run;
  $("film").hidden = !state.movie;
  $("default-source").textContent = state.run ? "Lettore" : "Strumenti";
  $("paired").textContent = state.run ? " P3853 · Audio 32" : "";
  const watching = state.shown === "video" && state.video_enabled;
  $("movie-status").hidden = !state.movie;
  $("movie-status").textContent = watching && state.video_on_a1 ? "Video locale rilevato sul quadro." :
    watching ? "Sorgente video attiva. Controlla l’immagine sul quadro." :
    state.shown === "video" ? "Video sospeso. Il quadro deve confermare veicolo fermo e pagina Audio." :
    "Il video locale è disponibile a veicolo fermo.";
  $("central-source").textContent = watching ? "Video locale del banco." : "Immagine del telefono. I tasti rispondono al tocco.";
  $("phone").textContent = state.phone ? "Scollega il telefono" : "Collega il telefono";
  $("phone").disabled = false;
  if (!state.phone) { $("central-empty").hidden = false; picture = meta = undefined; }
  actions();
  const c = state.cluster;
  $("view").disabled = !c?.synchronized || state.road; $("content").disabled = !state.phone;
  $("kombi").textContent = state.offline ? "Quadro non avviato" : !c?.synchronized ? "In attesa" :
    c.confirmed ? "Pagina confermata" : "Pagina in attesa";
  if (state.offline) $("a1-empty").hidden = false;
  const chosen = state.packages[state.layout];
  $("package").textContent = chosen ? `${chosen.title}, ${chosen.sha256.slice(0, 12)}` : "Nessuno";
  $("status").textContent = [state.phone ? "Telefono collegato" : "Telefono scollegato",
    state.road ? `guida interattiva · ${Math.round(state.speed ?? 0)} km/h` :
      state.running || state.speed > 0 ? "auto in viaggio" : "auto ferma",
    state.shown === "phone" && state.content !== "phone" ? "chiamata in corso" : ""].filter(Boolean).join(", ");
  for (const row of document.querySelectorAll("[data-meter]")) {
    const m = state.meters[row.dataset.meter], [fps, delay] = row.querySelectorAll("td");
    fps.textContent = m.fps ? `${m.fps.toFixed(1).replace(".", ",")}` : "–";
    delay.textContent = m.delay_ms == null ? "–" : `${Math.round(m.delay_ms)} ms`;
  }
}
function actions() {
  const call = meta?.call.state, [play, next, start, answer, hangup] = $("actions").children;
  play.textContent = meta?.track.playing === false ? "Riproduci" : "Pausa";
  play.disabled = next.disabled = !meta; start.disabled = call !== "idle";
  answer.disabled = call !== "ringing"; hangup.disabled = !meta || call === "idle";
}
function loop() {
  // Register this draw's existing acknowledgement before scheduling the next draw.
  while (film.length) {
    const frame = film.shift();
    if (frame.channel === socket && socket.readyState === 1 && state?.phone && !document.hidden &&
        state.video_enabled && state.shown === "video" &&
        frame.number > (painted.get(0) || 0) && performance.now() - frame.received < 60) {
      paint(frame);
      break;
    }
    frame.bitmap.close();
  }
  requestAnimationFrame(loop);
  const layout = state?.packages[state.layout];
  if (!layout || !vehicle) return;
  drawUltra(ultra, {layout, night: state.night, vehicle, meta, picture: picture?.bitmap});
  if (picture?.fresh) { picture.fresh = false; send({type: "shown", display: 2, seq: picture.seq, sample_us: picture.sample}); }
}
function connect() {
  socket = new WebSocket(`ws://${location.host}/desk`);
  socket.binaryType = "arraybuffer";
  socket.onmessage = ({data}) => {
    if (data instanceof ArrayBuffer) { image(data); return; }
    const message = JSON.parse(data);
    if (message.type === "state") show(message);
    else if (message.type === "vehicle") vehicle = message;
    else if (message.type === "meta") { meta = message; actions(); }
  };
  socket.onclose = () => {
    resetMovie();
    picture = meta = undefined; vehicle = undefined;
    $("central-empty").hidden = $("a1-empty").hidden = false; actions();
    $("status").textContent = "Collegamento interrotto. Nuovo tentativo tra un secondo."; setTimeout(connect, 1000); };
}
$("drive").onclick = () => send({type: "drive", value: !state.running});
$("phone").onclick = () => { $("phone").disabled = true; send({type: "phone", value: !state.phone}); };
$("view").onclick = () => send({type: "view"});
$("content").onchange = e => send({type: "content", value: e.target.value});
$("layout").onchange = e => send({type: "layout", value: e.target.value});
$("light").onchange = e => send({type: "night", value: e.target.value === "night"});
$("actions").onclick = e => { if (e.target.dataset.act) send({type: "act", value: e.target.dataset.act}); };
$("central").onclick = e => {
  if (state?.shown === "video" && state?.video_enabled) return;
  const r = e.target.getBoundingClientRect();
  send({type: "touch", x: (e.clientX - r.left) / r.width * 1540, y: (e.clientY - r.top) / r.height * 720});
};
await fonts();
connect();
requestAnimationFrame(loop);
