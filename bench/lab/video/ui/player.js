const $ = id => document.getElementById(id)
const MARGIN_US = 180000                    // Pictures and sound wait for each other this long
let socket, state = {}, offset = 0, best = Infinity, seeking = false
const pending = []

const clock = s => {
  s = Math.max(0, Math.floor(s))
  const two = n => String(n).padStart(2, "0")
  return s >= 3600 ? `${Math.floor(s / 3600)}:${two(Math.floor(s / 60) % 60)}:${two(s % 60)}` : `${Math.floor(s / 60)}:${two(s % 60)}`
}
const number = (n, unit = "") => n == null ? "nessuna misura" : n.toLocaleString("it-IT", { minimumFractionDigits: 1, maximumFractionDigits: 1 }) + unit
const serverUs = () => performance.now() * 1000 + offset
const send = (command, value) => socket?.readyState === 1 && socket.send(JSON.stringify({ command, value }))

function connect() {
  socket = new WebSocket(`ws://${location.host}/live`)
  socket.binaryType = "arraybuffer"
  socket.onopen = () => { best = Infinity; $("error").textContent = ""; if (sound) listen(true) }
  socket.onclose = () => { $("error").textContent = "Il lettore non risponde. Nuovo tentativo in corso."; setTimeout(connect, 1000) }
  socket.onmessage = ({ data }) => {
    if (typeof data !== "string") return data.byteLength && binary(data)
    const message = JSON.parse(data)
    if (message.type === "state") show(message)
    else if (message.type === "clock") sync(message)
    else if (message.type === "error") $("error").textContent = message.text
  }
}

// The shortest round trip gives the best estimate of the host clock
setInterval(() => socket?.readyState === 1 && socket.send(JSON.stringify({ type: "clock", sent: performance.now() })), 500)
function sync({ sent, us }) {
  const trip = performance.now() - sent
  if (trip <= best) { best = trip; offset = us - (sent + trip / 2) * 1000 }
  best *= 1.02
}

async function binary(data) {
  const view = new DataView(data), kind = view.getUint8(0), us = Number(view.getBigUint64(8, true))
  if (kind === 1) {
    const image = await createImageBitmap(new Blob([new Uint8Array(data, 16)], { type: "image/jpeg" }))
    pending.push({ us, image })
    if (pending.length > 30) pending.shift().image.close()
  } else if (sound) play(us, new Int16Array(data, 16))
}
function draw() {
  let chosen
  while (pending.length && pending[0].us + MARGIN_US <= serverUs()) { chosen?.image.close(); chosen = pending.shift() }
  if (chosen) { $("a1").getContext("2d").drawImage(chosen.image, 0, 0); chosen.image.close(); $("empty").hidden = true }
  requestAnimationFrame(draw)
}

let sound, next = 0
function listen(on) {
  if (on && !sound) sound = new AudioContext({ sampleRate: 48000, latencyHint: "interactive" })
  if (!on && sound) { sound.close(); sound = null }
  next = 0
  $("listen").setAttribute("aria-pressed", String(on))
  socket.send(JSON.stringify({ type: "listen", on }))
}
function play(us, samples) {
  const buffer = sound.createBuffer(2, samples.length / 2, 48000)
  for (let c = 0; c < 2; c++) {
    const out = buffer.getChannelData(c)
    for (let i = 0; i < out.length; i++) out[i] = samples[2 * i + c] / 32768
  }
  const heard = sound.getOutputTimestamp()
  const wanted = heard.contextTime + (us + MARGIN_US - (heard.performanceTime * 1000 + offset)) / 1e6
  if (Math.abs(wanted - next) > .02) next = wanted      // First block, or the clocks drifted apart
  if (next > sound.currentTime) {
    const node = sound.createBufferSource()
    node.buffer = buffer
    node.connect(sound.destination)
    node.start(next)
  }
  next += buffer.duration
}

let listed = ""
function show(message) {
  state = message
  const p = message.player, drive = message.drive
  $("label").textContent = message.label
  $("meaning").textContent = message.offline ? "Nessun quadro acceso. Questa è l'immagine che il lettore invierebbe." : "Quadro disegnato dal firmware originale, film fornito dal banco."
  if (!seeking) { $("position").max = p.duration; $("position").value = p.position }
  $("now").textContent = clock(seeking ? $("position").value : p.position)
  $("left").textContent = "-" + clock(p.duration - p.position)
  $("play").textContent = p.paused ? "Riproduci" : "Pausa"
  if (document.activeElement !== $("volume")) $("volume").value = p.volume
  $("mute").setAttribute("aria-pressed", String(p.muted))
  $("bench").checked = drive.bench
  const speed = drive.speed_kmh == null ? "Velocità non disponibile." : `${drive.speed_kmh} km/h.`
  $("drive").textContent = !drive.moving ? `${speed} Immagine attiva.` : drive.locked ? `${speed} Solo titolo e suono sopra 6 km/h.` : `${speed} Opzione da banco attiva, l'immagine resta.`
  $("focus").textContent = message.cluster ? `Ora rispondono al ${message.cluster.focus === "quadro" ? "quadro" : "lettore"}.` : "Senza quadro rispondono al lettore."
  document.querySelector(`[name=mode][value=${p.mode}]`).checked = true
  $("m-source").textContent = message.offline ? "nessuna misura" : number(message.rates.source)
  $("m-new").textContent = message.offline ? "nessuna misura" : number(message.rates.a1_new)
  $("m-a1").textContent = message.offline ? "nessuna misura" : number(message.rates.a1)
  $("m-offset").textContent = number(message.offset_ms, " ms")
  $("m-dropped").textContent = p.dropped.toLocaleString("it-IT")
  const key = JSON.stringify([p.playlist, p.clip])
  if (key !== listed) {
    listed = key
    const focused = [...$("films").querySelectorAll("button")].indexOf(document.activeElement)
    $("films").replaceChildren(...p.playlist.map((film, i) => {
      const button = document.createElement("button"), title = document.createElement("strong"), length = document.createElement("span"), detail = document.createElement("span")
      title.textContent = film.title
      length.textContent = clock(film.duration)
      detail.textContent = [film.artist, `${film.width}x${film.height}`, `${film.fps.toLocaleString("it-IT")} al secondo`, film.sound ? "" : "senza suono"].filter(Boolean).join(", ")
      button.append(title, length, detail)
      button.setAttribute("aria-current", String(i === p.clip))
      button.onclick = () => { send("select", i); send("play") }
      const item = document.createElement("li")
      item.append(button)
      return item
    }))
    if (focused >= 0) $("films").querySelectorAll("button")[focused]?.focus()
  }
}

document.querySelectorAll("[data-command]").forEach(b => b.onclick = () => send(b.dataset.command, b.dataset.value))
$("position").oninput = () => { seeking = true; $("now").textContent = clock($("position").value) }
$("position").onchange = () => { send("position", $("position").value); seeking = false }
$("volume").oninput = () => send("volume", $("volume").value)
$("bench").onchange = () => send("bench", $("bench").checked)
$("mode").onchange = e => send("mode", e.target.value)
$("listen").onclick = () => listen(!sound)
connect()
draw()
