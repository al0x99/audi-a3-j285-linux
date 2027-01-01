import {mainPixel} from './main-pixel.mjs';
import {windowDisplay} from './apple-window.js';

const $ = id => document.getElementById(id);
const all = selector => [...document.querySelectorAll(selector)];
const text = (id, value) => {
  const node = $(id);
  if (node.textContent !== String(value)) node.textContent = value;
};
const press = (node, active) => node.setAttribute('aria-pressed', String(active));
const decimal = (n, digits = 0) => n == null ? '—' : Number(n).toFixed(digits).replace('.', ',');
const wsURL = path => 'ws://' + location.host + path;
const mode = () => document.body.dataset.mode;
const liveA1 = () => mode() === 'hybrid' && Boolean(planeId);
const native = () => ['livi', 'drive'].includes(mode()) || liveA1();
// The first session message distinguishes an A1 stream from the offline recording.
const replay = () => mode() === 'audi' || (mode() === 'hybrid' && planeId === null);
let link, run, state, media = {}, road, concept, route, speaker, context, retryTimer;
let planeId, pairedRoad, planeSocket, planeTimer;
let online = false, drawing = false;
let latest = {}, paint = {}, noticeTimer;
const g04 = windowDisplay(showStatus);
function notify(s, error = false) {
  text('notice', s);
  $('notice').dataset.error = String(error);
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => text('notice', ''), error ? 8500 : 4900);
}

function showStatus() {
  const status = replay() ? 'Registrazione' : mode() === 'apple' ?
    (g04.active() ? 'Finestra attiva' : 'In attesa') : online ? 'Banco attivo' : 'Banco spento';
  text('status', status);
  document.body.dataset.ready = String(mode() === 'apple' ? g04.active() : online);
  $('controls').disabled = !online;
  $('capture').disabled = !online || !native() || liveA1();
  $('disconnected').hidden = online;
}

const pending = {control:Promise.resolve(), desk:Promise.resolve(), driver:Promise.resolve()};
let independentDriver = false;
function dispatch(action) {
  if (!online) return;
  const stamp = performance.now(), identity = run;
  const desk = action.op === 'sim_call' || action.op === 'cluster_source';
  const driving = independentDriver && (action.op === 'drive' || action.op === 'scenario');
  const channel = desk ? 'desk' : driving ? 'driver' : 'control';
  const task = pending[channel].then(async () => {
    if (!online || identity !== run) return;
    if (performance.now() - stamp > (action.op === 'drive' ? 350 : 1200)) {
      notify('Comando scaduto, nessun invio.', true);
      return;
    }
    const response = await fetch('/control', {method:'POST',
      headers:{'Content-Type':'application/json','X-Audi-Lab':'control','X-Audi-Run':identity},
      body:JSON.stringify(action)});
    if (!response.ok) throw new Error('Il banco ha rifiutato il comando.');
    const reply = await response.json();
    if (reply.event === 'wheel') {
      const r = reply.result;
      if (r.applied) notify('Volume confermato nel core · ' + r.after_pct + '%');
      else if (r.status === 'already_at_target') notify('Volume già impostato');
      else if (r.received) notify('Tasto ricevuto da LIVI');
      else notify('Comando non disponibile in questa vista', true);
    } else if (reply.event === 'readback') {
      notify((reply.total - reply.different.length) + ' di ' + reply.total + ' segnali confermati dal core',
             !!reply.different.length);
    } else if (reply.event === 'media') {
      showMedia(reply);
    } else if (reply.event === 'cluster_source') {
      notify(reply.shown === reply.requested ? 'Selezione ricevuta dal simulatore' : 'Selezione in attesa');
    } else if (reply.event === 'sim_call') {
      notify({ringing:'Chiamata simulata in arrivo',active:'Risposta confermata',idle:'Chiamata terminata'}[reply.call]);
    } else if (reply.event === 'snapshot') {
      notify('Cattura salvata · ' + identity + '/data/' + reply.file);
    } else if (reply.event === 'touch') {
      notify('Tocco inviato al display · ' + reply.result.x + ', ' + reply.result.y);
    }
    return reply;
  }).catch(error => notify(error.message, true));
  pending[channel] = task;
  return task;
}

function showMedia(data) {
  media = data;
  text('play', data.playing ? 'Pausa' : 'Riproduci');
  const seconds = Math.floor(data.position_ms / 1000);
  text('track', data.track ? data.track + ' · ' + Math.floor(seconds/60) + '∶' +
    String(seconds%60).padStart(2,'0') : 'Lettore locale');
  if (document.activeElement !== $('volume') && data.volume != null) {
    $('volume').value = Math.round(data.volume * .4);
    text('volumeText', data.volume + '%');
  }
}

function showState(data) {
  state = data;
  if (held.size && state.scenario_id !== pedalSession) {
    held.clear();
    clearInterval(pulse);
    for (const button of all('[data-pedal]')) button.classList.remove('active');
  }
  const car = state.vehicle;
  $('projection').hidden = !(liveA1() && state.host_control);
  document.querySelector('[data-source="video"]').disabled = car?.selector !== 'P' || car.speed_kmh !== 0;
  if (!$('projection').hidden) {
    const phone = state.sim_call, visible = state.cluster_content !== 'instruments';
    const allowed = {call: phone === 'idle' && visible, answer: phone === 'ringing',
      hangup: phone === 'ringing' || phone === 'active'};
    for (const node of all('[data-call]')) node.disabled = !allowed[node.dataset.call];
    for (const node of all('[data-source]')) press(node, state.cluster_content === node.dataset.source);
    text('callHint', {idle: visible ? 'Telefono simulato pronto' : 'Scegli una sorgente per vedere la chiamata.',
      ringing: 'Chiamata in arrivo · Risposta automatica dopo 7 s', active: 'Chiamata simulata attiva · Durata massima 14 s'
    }[phone] || 'Telefono simulato in attesa');
  }
  const following = state.scenario === 'road' || state.host_control;
  for (const node of all('[data-scenario]')) {
    const name = node.dataset.scenario;
    node.disabled = state.host_control ? !['manual', 'park'].includes(name)
      : following || !!planeId || Boolean(state.parked_video && name !== 'park');
  }
  const manualLighting = state.host_control && state.scenario === 'manual';
  $('night').disabled = following && !manualLighting;
  $('night').title = $('night').disabled ? (state.host_control ? 'Seleziona Manuale per cambiare la scena' :
    'La scena segue la guida registrata') : 'Cambia la luce nella scena simulata';
  $('readback').disabled = !car;
  if (!car) {
    for (const id of ['kmh','rpm','gear','fuel','range','oil','limit','place']) text(id,'—');
    text('driveNote', state.closed ? 'Guida Audi conclusa' : 'In attesa di dati dalla guida Audi');
    road?.renderer.clear();
    return;
  }
  text('kmh', decimal(car.speed_kmh));
  text('rpm', decimal(car.tach_rpm));
  text('gear', car.selector + (['D','S'].includes(car.selector) && car.gear > 0 ? car.gear : ''));
  text('range', decimal(car.range_km));
  text('fuel', decimal(car.fuel_l,1));
  text('oil', decimal(car.oil_c));
  for (const button of all('[data-scenario]')) press(button,button.dataset.scenario === state.scenario);
  for (const button of all('[data-gear]')) press(button,button.dataset.gear === car.selector);
  const c = state.controls;
  press($('door'), !!c['door.FL']);
  press($('night'), !!state.night);
  text('temp', decimal(c.target_c ?? 21.5, 1) + '°');
  if (document.activeElement !== $('fan')) {
    $('fan').value = c.fan_step ?? 3;
    text('fanText', $('fan').value + '/6');
  }
  text('comfort', (state.night ? 'Notte' : 'Giorno') + ' · Portiera ' + (c['door.FL'] ? 'aperta' : 'chiusa'));
  $('manual').hidden = state.scenario !== 'manual';
  $('trip').hidden = !$('manual').hidden;
  $('progress').style.width = (state.seconds ? Math.min(100, state.elapsed_ms / (10*state.seconds)) : 0) + '%';
  const label = {city:'Ciclo urbano',highway:'Autostrada',
    park:state.host_control ? 'Guida Audi · Scegli Manuale per iniziare'
      : state.parked_video ? 'Video disponibile in sosta' : 'Veicolo in sosta',
    road:'Guida Audi ' + state.road_run + ' · ' + decimal(state.age_us/1000) + ' ms alla lettura',
    manual:'Seleziona D o S e usa le frecce'}[state.scenario];
  text('driveNote', label + (state.finished ? ' · concluso' : state.seconds ? ' · ' +
        Math.floor(state.elapsed_ms/1000) + ' / ' + state.seconds + ' s' : ''));
  if (state.world) {
    text('limit', state.world.limit_kmh);
    text('place', {city:'Città',motorway:'Autostrada',country:'Extraurbana'}[state.world.place] || '');
  }
  if (mode() === 'drive' || mode() === 'ultra') scheduleDraw();
}

let prev;
function scheduleDraw() {
  if (drawing || !online) return;
  drawing = true;
  requestAnimationFrame(now => {
    drawing = false;
    if (!state?.world || !online) return;
    if (mode() === 'drive' && road) {
      const [green, yellow, red, shift] = route.phases;
      const signal = index => {
        const pos = (state.world.t_s + shift * index) % (green + yellow + red);
        return pos < green ? 'green' : pos < green + yellow ? 'yellow' : 'red';
      };
      road.draw({world:state.world, lamps:state.lamps, mps:state.vehicle.speed_kmh/3.6 * state.vehicle.direction,
        signal}, prev ? Math.min(.25, (now-prev)/1000) : .016);
      prev = now;
    }
    if (mode() === 'ultra' && concept) concept(state, media);
  });
}

function resizeRoad() {
  if (!road || $('roadView').hidden) return;
  const canvas = $('windshield');
  road.resize(canvas.clientWidth, canvas.clientHeight, Math.min(1.25,devicePixelRatio));
  scheduleDraw();
}

const recordings = [
  {id:'compact', name:'Video e mappa', run:'L9825', dual:true, title:'Virtual Cockpit e LIVI',
   desc:'Il quadro mostra un video locale sulla mappa simulata. A destra vedi il Main di LIVI nello stesso istante. Il ritardo e le pause del J285 sono quelli registrati. Veicolo in P.',
   scenes:[[26,'Classic'],[32,'Compact'],[52,'Mappa']]},
  {id:'compact-a1', name:'Solo quadro', run:'L9825', title:'Virtual Cockpit · Piano A1',
   desc:'Piano A1 del J285 emulato, 1920 × 720. Il comando VIEW riduce i quadranti. La sorgente video è LIVI e le indicazioni di svolta sono simulate. Registrazione senza audio.',
   scenes:[[26,'Classic'],[32,'Compact'],[52,'Mappa']]},
  {id:'drive', name:'Guida e musica', run:'L9856', dual:true, title:'Guida manuale con LIVI',
   desc:'Il modello della vettura alimenta il J285 emulato e LIVI. Il telefono, la chiamata e la mappa sono simulati. La musica proviene da due brani locali.',
   scenes:[[35,'Avvio'],[100,'Guida'],[217,'Chiamata']]},
  {id:'tour', name:'Viaggio di prova', run:'L9853', dual:true, title:'P3853, J285 e LIVI',
   desc:'Prova automatica del banco Audi. A sinistra vedi il quadro emulato con sorgenti simulate. A destra LIVI segue la stessa guida. Le sorgenti audio sono indipendenti.',
   scenes:[[25,'Avvio'],[90,'Percorso'],[160,'Guida']]},
  {id:'hybrid', name:'Prima prova Navi', run:'L9802', title:'LIVI nel Virtual Cockpit',
   desc:'Piano A1 originale con il riquadro di LIVI sul canale Navi simulato. Veicolo fermo, dati sintetici. La registrazione conserva una pausa di 5,57 s.',
   scenes:[]}
];
const original = {id:'audi',run:'L8554',title:'Virtual Cockpit · P3853 e J285',scenes:[],
  desc:'Registrazione del piano A1 del J285 emulato, collegato al P3853. La sorgente multimediale è simulata. La mappa arriva tramite il lettore USB.'};
let selectedClip;
function showRecording(clip) {
  const film = $('film');
  $('archive').hidden = !clip || clip === original;
  if (!clip) {
    film.removeAttribute('src');
    film.removeAttribute('poster');
    film.load();
    text('runLabel','');
    text('replayTitle','Audi Hybrid');
    text('replayDesc','Nessuna registrazione verificata su questo banco.');
    return;
  }
  if (clip !== original) selectedClip = clip;
  text('replayTitle', clip.title);
  text('runLabel', (clip === original ? 'ORIGINAL AUDI' : 'HYBRID') + ' · ' + clip.run);
  text('replayDesc', clip.desc);
  film.classList.toggle('dual', Boolean(clip.dual));
  const src = '/' + clip.id + '.mp4';
  if (film.getAttribute('src') !== src) {
    film.pause();
    film.poster = '/' + clip.id + '.png';
    film.src = src;
  }
  $('chapters').replaceChildren(...clip.scenes.map(([time, label]) => {
    const button = document.createElement('button');
    const stamp = document.createElement('time');
    stamp.dateTime = 'PT' + time + 'S';
    stamp.textContent = Math.floor(time / 60) + '∶' + String(time % 60).padStart(2, '0');
    button.append(stamp, label);
    button.onclick = () => {
      film.currentTime = time;
      film.play().catch(() => { if (film.getAttribute('src') === src) notify('Premi Play per avviare il video'); });
    };
    return button;
  }));
}

async function listRecordings() {
  let available = [];
  try {
    const response = await fetch('/recordings', {cache:'no-store'});
    if (response.ok) available = await response.json();
  } catch { /* The local lab can shut down between frames. */ }
  if (mode() !== 'hybrid' || !replay()) return;
  const clips = recordings.filter(clip => available.includes('/' + clip.id + '.mp4'));
  const select = $('recording');
  select.replaceChildren(...clips.map(c => new Option(c.name + ' · ' + c.run, c.id)));
  const current = clips.includes(selectedClip) ? selectedClip : clips[0];
  if (current) select.value = current.id;
  select.onchange = () => showRecording(clips.find(c => c.id === select.value));
  showRecording(current);
}

async function changeMode(name) {
  if (!all('nav button').some(node => node.dataset.mode === name)) return;
  if (mode() !== name) release();
  if (name !== 'apple') g04.close();
  document.body.dataset.mode = name;
  history.replaceState(null, '', '#' + name);
  for (const node of all('nav button')) press(node,node.dataset.mode === name);
  $('replay').hidden = !replay();
  $('apple').hidden = name !== 'apple';
  $('workbench').hidden = !native() && name !== 'ultra';
  $('roadView').hidden = name !== 'drive';
  $('steering').hidden = name === 'ultra';
  $('simulation').hidden = name !== 'ultra';
  $('projection').hidden = !(liveA1() && state?.host_control);
  $('cluster').hidden = name === 'ultra' || liveA1();
  $('main').hidden = name === 'ultra';
  $('plane').hidden = !liveA1();
  $('concept').hidden = $('navigator').hidden = name !== 'ultra';
  $('film').pause();
  showStatus();
  text('pairTitle',name === 'ultra' ? 'Proiezione indipendente' : 'Strumentazione LIVI');
  text('origin',name === 'ultra' ? 'SIMULATED · GRAFICA DEL LABORATORIO' : 'LIVI NATIVE · SIMULATED');
  text('clusterLabel',name === 'ultra' ? 'Quadro simulato' : 'Cluster · ' + $('cluster').width + ' × 720');
  text('mainLabel',name === 'ultra' ? 'Display simulato' : 'Main · 1280 × 720');
  text('clusterRate', ''); text('mainRate', '');
  closePlane();
  if (liveA1()) {
    text('pairTitle', 'Virtual Cockpit e LIVI');
    text('origin', 'HYBRID · ' + planeId + (pairedRoad ? ' · P3853 + J285' : ' · J285 + NAVI SIMULATA'));
    text('clusterLabel', 'J285 · A1 · 1920 × 720');
    text('clusterRate', 'Attendo A1');
    openPlane();
  }
  if (replay() || name === 'apple') mute();
  if (replay()) {
    if (name === 'hybrid') await listRecordings();
    else showRecording(original);
  }
  if (name === 'drive') {
    try {
      if (!road) {
        const {RoadScene} = await import('./scene.js');
        route = await (await fetch('/route.json')).json();
        road = new RoadScene($('windshield'),route);
        new ResizeObserver(resizeRoad).observe($('windshield'));
      }
      resizeRoad();
    } catch {
      $('windshield').hidden = true;
      $('noRoad').hidden = false;
    }
  }
  if (name === 'ultra') {
    if (!concept) concept = await (await import('./concept.js')).makeConcept(dispatch);
    scheduleDraw();
  }
  if (native()) {
    for (const screen of ['main','cluster']) {
      if (paint[screen]) $(screen).getContext('2d').drawImage(paint[screen],0,0);
    }
  }
}
const decode = new TextDecoder();
function blankPlane() {
  $('plane').getContext('2d').clearRect(0,0,1920,720);
  if (liveA1()) text('clusterRate','Attendo A1');
}
function closePlane() {
  clearTimeout(planeTimer);
  const ws = planeSocket;
  planeSocket = null;
  ws?.close();
  blankPlane();
}
function openPlane() {
  if (!liveA1() || document.hidden) return;
  const ws = planeSocket = new WebSocket(wsURL('/plane?session=' + encodeURIComponent(run)));
  ws.binaryType = 'arraybuffer';
  ws.onmessage = async e => {
    if (ws !== planeSocket) return;
    try {
      const bytes = new Uint8Array(e.data), end = bytes.indexOf(10);
      const meta = JSON.parse(decode.decode(bytes.subarray(0,end)));
      const bitmap = await createImageBitmap(new Blob([bytes.subarray(end+1)], {type:'image/png'}));
      try {
        if (ws !== planeSocket) return;
        if (meta.run !== planeId || bitmap.width !== 1920 || bitmap.height !== 720) throw Error();
        $('plane').getContext('2d').drawImage(bitmap, 0, 0);
      } finally { bitmap.close(); }
      text('clusterRate','Piano A1 · ' + meta.frame);
      $('plane').dataset.frame = meta.frame;
      clearTimeout(planeTimer);
      planeTimer = setTimeout(blankPlane,2500);
      requestAnimationFrame(() => {
        if (ws === planeSocket && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({draw:meta.frame}));
      });
    } catch { ws.close(); }
  };
  ws.onclose = () => {
    if (ws !== planeSocket) return;
    closePlane();
    planeTimer = setTimeout(openPlane,1000);
  };
}
const verifyVideo = new URLSearchParams(location.search).has('verify-video');
function videoMarker(canvas) {
  // Zaffiro30 uses 32 gray tiles with a 10-bit index, checksum and complementary word.
  const row = canvas.getContext('2d').getImageData(113,242,31*34+1,1).data;
  let word = 0;
  for (let i=0; i<32; i++) {
    const level = row[i*34*4+1];
    if (level > 95 && level < 160) return null;
    word = word*2 + Number(level >= 160);
  }
  return word;
}
async function receiveFrame(socket, buffer) {
  const bytes = new Uint8Array(buffer);
  const pos = bytes.indexOf(10);
  const frame = JSON.parse(decode.decode(bytes.subarray(0,pos)));
  const {screen,seq,width,height} = frame;
  const startup = verifyVideo && $('listen').audioStartup;
  const stamp = startup && startup.frames.length < 100 ?
    {screen, seq, receivedMs:performance.now()} : null;
  if (stamp) startup.frames.push(stamp);
  const ack = state => {
    if (socket !== link || socket.readyState !== WebSocket.OPEN) return;
    const packet = {screen,seq,state};
    if (verifyVideo && state === 'draw' && screen === 'main' && Number.isInteger(frame.video_id)) {
      packet.marker = videoMarker($(screen));
    }
    if (stamp) Object.assign(stamp, {state, ackMs:performance.now()});
    socket.send(JSON.stringify(packet));
  };
  let bitmap;
  try {
    bitmap = await createImageBitmap(new Blob([bytes.subarray(pos+1)],{type:'image/jpeg'}));
    if (stamp) stamp.decodedMs = performance.now();
  } catch {
    ack('discard');
    return;
  }
  if (socket !== link || document.hidden || seq <= (latest[screen] || 0) ||
      bitmap.width !== width || bitmap.height !== height) {
    bitmap.close();
    ack('discard');
    return;
  }
  latest[screen] = seq;
  paint[screen]?.close();
  paint[screen] = bitmap;
  if (!native() || (liveA1() && screen === 'cluster')) {
    ack('discard');
    return;
  }
  $(screen).getContext('2d').drawImage(bitmap, 0, 0);
  if (stamp) stamp.drawnMs = performance.now();
  requestAnimationFrame(() => ack(native() && !document.hidden && latest[screen] === seq ? 'draw' : 'discard'));
}

function clearSession() {
  online = false;
  closePlane();
  release();
  const restore = mode() === 'hybrid' && planeId !== null;
  planeId = null;
  pairedRoad = false;
  run = null;
  road?.renderer.clear();
  showStatus();
  mute();
  for (const screen of ['main','cluster','navigator','concept','windshield']) {
    if (screen !== 'windshield') $(screen).getContext('2d').clearRect(0,0,$(screen).width,$(screen).height);
    paint[screen]?.close();
  }
  for (const id of ['clusterRate','mainRate','track','driveNote','comfort','kmh','rpm','gear','fuel','range','oil']) text(id,'—');
  latest = {}; paint = {}; state = null; media = {};
  if (restore) changeMode('hybrid');
}

async function connect() {
  clearTimeout(retryTimer);
  try {
    const status = await (await fetch('/status',{cache:'no-store'})).json();
    g04.configure(status.g04);
    if (!status.active) throw new Error('Offline');
    const ws = link = new WebSocket(wsURL('/stream'));
    ws.binaryType = 'arraybuffer';
    ws.onmessage = event => {
      if (ws !== link) return;
      if (typeof event.data !== 'string') {
        receiveFrame(ws,event.data).catch(() => ws.close());
        return;
      }
      const data = JSON.parse(event.data);
      if (data.type === 'session') {
        run = data.run;
        independentDriver = data.independent_driver === true;
        planeId = data.a1;
        pairedRoad = data.paired_road;
        $('cluster').width = data.width;
        document.body.dataset.width = data.width;
        document.body.dataset.log = data.log;
        if (native()) text('clusterLabel', 'Cluster · ' + data.width + ' × 720');
        if (mode() === 'hybrid') changeMode('hybrid');
      }
      if (data.type === 'state') {
        if (!online) { online = true; showStatus(); }
        showState(data.state);
      }
      if (data.type === 'media') showMedia(data.media);
      if (data.type === 'metrics' && native()) {
        for (const [screen,v] of Object.entries(data.metrics)) {
          if (screen === 'cluster' && liveA1()) continue;
          text(screen+'Rate', (v.changes ? decimal(v.changes,1)+' cambi/s · '+decimal(v.elapsed.p95)+' ms p95' : 'Immagine ferma'));
        }
        if (data.limit.length) notify('Limite della registrazione raggiunto · ' + data.limit.join(', '));
      }
    };
    ws.onclose = () => {
      if (link !== ws) return;
      clearSession();
      retryTimer = setTimeout(connect,1200);
    };
  } catch {
    clearSession();
    retryTimer = setTimeout(connect,1500);
  }
}

let player;
function mute() {
  const socket = speaker, audio = context;
  speaker = context = null;
  socket?.close();
  if (player) {
    player.port.close();
    player.disconnect();
    player = null;
  }
  if (audio) audio.close().catch(() => {});
  for (const key of Object.keys($('listen').dataset)) delete $('listen').dataset[key];
  delete $('listen').audioStartup;
  press($('listen'),false);
  text('listen','Ascolta');
}
$('listen').onclick = async () => {
  if (context) return mute();
  let audio;
  const fail = () => {
    if (audio && context !== audio) return;
    mute();
    notify('Ascolto interrotto',true);
  };
  try {
    audio = context = new AudioContext({latencyHint:'interactive'});
    await Promise.all([audio.resume(), audio.audioWorklet.addModule('/audio-worklet.js')]);
    if (context !== audio) return;
    if (audio.state !== 'running') return fail();
    const node = player = new AudioWorkletNode(audio, 'lab-audio',
      {numberOfInputs:0, numberOfOutputs:1, outputChannelCount:[2],
        processorOptions:{holdInitial:verifyVideo && new URLSearchParams(location.search).has('hold-audio')}});
    node.onprocessorerror = fail;
    node.connect(audio.destination);
    audio.onstatechange = () => { if (audio.state !== 'running') fail(); };
    // A resumed context can still have a stalled output clock. Subscribe after the first render report.
    await new Promise((resolve, reject) => {
      const timer = setTimeout(reject, 4000);
      node.port.onmessage = () => { clearTimeout(timer); resolve(); };
    });
    if (context !== audio) return;
    let previous;
    const readyAt = performance.now();
    const gaps = new Float64Array(128);
    const arrival = {wsPackets:0, wsFirstPacketUs:0, wsMaxGapUs:0, wsMaxGapPacket:0,
      wsReturnPacket:0, wsReturnGapUs:0};
    node.port.onmessage = e => {
      if (context !== audio) return;
      const last = e.data.lastStarvePacket;
      if (last && !e.data.invalidPackets && arrival.wsPackets > last && arrival.wsPackets - last <= gaps.length) {
        arrival.wsReturnPacket = last + 1;
        arrival.wsReturnGapUs = gaps[last % gaps.length];
      }
      Object.assign($('listen').dataset, e.data, arrival);
    };
    const socket = speaker = new WebSocket(wsURL('/sound'));
    socket.binaryType = 'arraybuffer';
    const trace = verifyVideo && new URLSearchParams(location.search).has('trace-audio') ?
      {readyAtMs:readyAt, frames:[], wsUs:[], longTasksUs:null} : null;
    if (trace) {
      $('listen').audioStartup = trace;
      if (globalThis.PerformanceObserver?.supportedEntryTypes?.includes('longtask')) {
        trace.longTasksUs = [];
        const observer = new PerformanceObserver(list => {
          for (const entry of list.getEntries()) {
            if (trace.longTasksUs.length >= 128) break;
            trace.longTasksUs.push([Math.round((entry.startTime-readyAt)*1000), Math.round(entry.duration*1000)]);
          }
        });
        observer.observe({entryTypes:['longtask']});
        socket.addEventListener('close', () => observer.disconnect(), {once:true});
      }
    }
    socket.onmessage = ({data}) => {
      if (speaker !== socket) return;
      const now = performance.now();
      if (trace && trace.wsUs.length < 250) trace.wsUs.push(Math.round((now-readyAt)*1000));
      if (!arrival.wsPackets) arrival.wsFirstPacketUs = Math.round((now - readyAt) * 1000);
      const gap = previous == null ? 0 : Math.round((now - previous) * 1000);
      previous = now;
      gaps[arrival.wsPackets % gaps.length] = gap;
      arrival.wsPackets++;
      if (gap > arrival.wsMaxGapUs) {
        arrival.wsMaxGapUs = gap;
        arrival.wsMaxGapPacket = arrival.wsPackets;
      }
      if (data instanceof ArrayBuffer) node.port.postMessage(data, [data]);
      else node.port.postMessage(null);
    };
    socket.onopen = () => {
      if (speaker !== socket) return;
      press($('listen'),true);
      text('listen','Silenzia');
    };
    socket.onclose = fail;
  } catch { fail(); }
};

for (const node of all('nav button')) node.onclick = () => changeMode(node.dataset.mode);
for (const node of all('[data-key]')) node.onclick = () => dispatch({op:'wheel',key:node.dataset.key});
for (const node of all('[data-source]')) node.onclick = () => {
  if (liveA1() && state?.host_control) dispatch({op:'cluster_source',value:node.dataset.source});
};
for (const node of all('[data-call]')) node.onclick = () => {
  if (liveA1() && state?.host_control) dispatch({op:'sim_call',value:node.dataset.call});
};
for (const node of all('[data-scenario]')) node.onclick = () => {
  release();
  dispatch({op:'scenario',name:node.dataset.scenario});
};
$('capture').onclick = () => dispatch({op:'snapshot'});
$('readback').onclick = () => dispatch({op:'check'});
$('play').onclick = () => {
  if (typeof media.playing !== 'boolean') return notify('In attesa dello stato del lettore.', true);
  return dispatch({op:'media',action:media.playing ? 'pause' : 'play'});
};
$('volume').oninput = () => text('volumeText',Math.round(2.5*$('volume').value)+'%');
$('volume').onchange = () => dispatch({op:'wheel',key:'volume',level:Number($('volume').value)});
$('main').onclick = e => {
  const p = mainPixel({screen:'main',width:1280,height:720},$('main').getBoundingClientRect(),
    {screen:'main',clientX:e.clientX,clientY:e.clientY});
  if (p && native()) dispatch({op:'touch',x:p.x,y:p.y});
};
const cabin = controls => dispatch({op:'cabin',controls});
$('fan').oninput = () => text('fanText',$('fan').value+'/6');
$('fan').onchange = () => cabin({fan_step:Number($('fan').value)});
$('night').onclick = () => {
  const lighting = {night:!state.night};
  if (state.host_control) {
    if (state.scenario === 'manual') drive(lighting);
  } else cabin(lighting);
};
$('door').onclick = () => cabin({'door.FL':!state.controls['door.FL']});
const target = by => cabin({target_c:Math.min(30,Math.max(16,(state.controls.target_c ?? 21.5)+by))});
$('tempUp').onclick = () => target(.5);
$('tempDown').onclick = () => target(-.5);

const drive = controls => dispatch({op:'drive',scenario_id:state?.scenario_id,controls});
for (const node of all('[data-gear]')) node.onclick = () => {
  const selector = node.dataset.gear;
  if (['P','R'].includes(selector) && state.vehicle.speed_kmh > .2) return notify('Ferma il veicolo prima di cambiare.', true);
  drive({selector,brake:.4,throttle:0,steer:0});
};
const held = new Set();
const moves = {ArrowUp:'gas',ArrowDown:'brake',ArrowLeft:'left',ArrowRight:'right'};
let pulse, pedalSession;
function pedals() {
  if (state?.scenario !== 'manual' || !online) return;
  drive({throttle:held.has('gas') && !held.has('brake') ? .8 : 0,
    brake:held.has('brake') ? .65 : 0,steer:(Number(held.has('right')) - Number(held.has('left')))*.65});
}
function setPedals() {
  clearInterval(pulse);
  pedalSession = state?.scenario_id;
  if (held.size) pulse = setInterval(pedals, 200);
  for (const button of all('[data-pedal]')) button.classList.toggle('active', held.has(button.dataset.pedal));
  pedals();
}
function input(name, active) {
  if (!name || held.has(name) === active) return;
  if (active && (state?.scenario !== 'manual' || !native() || !online)) return;
  if (active) held.add(name);
  else held.delete(name);
  setPedals();
}
function release() {
  if (!held.size) return;
  held.clear();
  setPedals();
}
for (const button of all('[data-pedal]')) {
  button.onpointerdown = e => {button.setPointerCapture(e.pointerId); input(button.dataset.pedal,true);};
  button.onlostpointercapture = () => input(button.dataset.pedal,false);
}
window.addEventListener('keydown', e => {
  if (state?.scenario === 'manual' && native() && moves[e.key] && e.target.tagName !== 'INPUT') {
    e.preventDefault(); input(moves[e.key],true);
  }
});
window.addEventListener('keyup', e => input(moves[e.key],false));
window.addEventListener('blur',release);
window.addEventListener('pagehide', () => {release(); mute(); link?.close();});
document.addEventListener('visibilitychange', () => {
  if (document.hidden) { release(); mute(); closePlane(); }
  else if (liveA1() && online) openPlane();
});
$('film').onerror = () => text('replayDesc','Registrazione non disponibile in questo banco.');
$('capture').setAttribute('aria-label','Cattura i display LIVI');
if (verifyVideo) $('main').getContext('2d', {willReadFrequently:true});
await changeMode(location.hash.slice(1) || 'livi');
connect();
