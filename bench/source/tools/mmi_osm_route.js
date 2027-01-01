
// Map, route and simulation stay distinct from the Audi navigation process.
const find = id => document.getElementById(id);
const planner = find('planner'), guidance = find('guidance'), plan = find('plan');
const message = planner.querySelector('[role=status]'), matches = find('matches');
const fields = [find('from'), find('to')], pins = [null,null];
const errors = {
  no_graph:'Rete stradale locale non disponibile.',
  no_route:'Nessun percorso in auto fra questi punti.',
  off_network:'Scegli un punto più vicino alla rete stradale.',
  too_close:'I due punti sono troppo vicini.',
  busy:'Calcolo già in corso. Riprova tra poco.',
  routing:'Calcolo non disponibile. Riprova.'
};
const pretty = metres => metres < 1000 ? Math.round(metres) + ' m' :
  (metres / 1000).toLocaleString('it-IT', {maximumFractionDigits:1}) + ' km';
function duration(seconds) {
  const min = Math.max(1, Math.round(seconds / 60));
  return min < 60 ? min + ' min' : Math.floor(min / 60) + ' h ' + min % 60 + ' min';
}
async function request(path, data, signal) {
  const response = await fetch('/osm/' + path, {method:'POST',
    headers:{'X-MMI-Control':'osm', 'Content-Type':'application/json'},
    body:JSON.stringify(data), signal});
  if (!response.ok) throw Error('routing');
  const result = await response.json();
  if (result.error) throw Error(result.error);
  return result;
}
// Match GraphHopper signs to the P3853 navigation glyphs. Short and long
// turns use the same seven angular sectors as the PC application's road icons.
const bends = {'-7':'20', '-3':'60', '-2':'40', '-1':'20', 0:'00', 1:'e0', 2:'c0', 3:'a0', 7:'e0'};
function directionIcon(step) {
  const turn = step.turn;
  if (turn === 4 || turn === 5) return 'E0BE_zwischenzielflagge';
  if (turn === -8 || turn === 8 || turn === -98) return 'E814_uturn_' + (turn === 8 ? 'c0' : '40');
  if (turn === 6 && Number.isInteger(step.heading)) {
    const sectors = ['00','10-30','40','50-70','80','90-b0','c0','d0-f0','00'];
    const index = [13,80,103,170,193,263,283,350,361].findIndex(end => step.heading < end);
    if (index >= 0) return 'E814_roundabouttrsright_' + sectors[index];
  }
  return Object.hasOwn(bends, turn) ? 'E814_standardturn_' + bends[turn] : null;
}
function direction(step, distance) {
  const icon = find('turn'), name = directionIcon(step);
  if (icon.dataset.name !== (name || '')) {
    icon.dataset.name = name || '';
    icon.hidden = !name;
    if (name) icon.src = '/icons/navigation_map/' + name + '.webp';
  }
  let label = cockpit && step.exit ? 'Uscita ' + step.exit : step.text;
  if (step.turn === 4 && distance !== 'Arrivo') label = 'Destinazione';
  if (cockpit && name) {
    // Keep the road name readable when the arrow already shows the manoeuvre.
    label = label.replace(/^(?:continua|gira (?:leggermente |decisamente )?a (?:destra|sinistra)) su /i, '');
  }
  if (find('step').textContent !== label) find('step').textContent = label;
  find('distance').textContent = distance;
}
find('turn').onerror = () => { find('turn').hidden = true; };

const line = L.layerGroup().addTo(map), picked = L.layerGroup().addTo(map);
const dot = (point, color, size=6) => L.circleMarker(point, {
  radius:size, fillColor:color, weight:2, color:'#fff', opacity:1, fillOpacity:1, interactive:false
});
let current, cursor, simulation, editing = 0, debounce, search, calculating;
let routeLayer, tracking = false, inMotion = false;
const camera = find('tracking');
function fitRoute() {
  if (!routeLayer || !map.getSize().x) return;
  const {x,y} = map.getSize();
  const panel = cockpit ? x * 0.34 : Math.min(x * 0.44, guidance.offsetWidth + 18);
  map.fitBounds(routeLayer.getBounds(), {animate:false, maxZoom:16,
    paddingTopLeft: [panel, cockpit ? y * .24 : 30],
    paddingBottomRight: [cockpit ? panel : 33, cockpit ? y * .41 : 32]});
}
function routeShape(data) {
  current = data;
  tracking = inMotion = false;
  line.clearLayers();
  picked.clearLayers();
  cursor = routeLayer = null;
  if (cockpit) guidance.hidden = !data;
  if (!data) return;
  if (cockpit) summary();
  L.polyline(data.points,{color:'#031524',opacity:.88,weight:8,interactive:false}).addTo(line);
  routeLayer = L.polyline(data.points,{color:'#1cd8ff',weight:5,opacity:1,interactive:false}).addTo(line);
  dot(data.points[0],'#09a279').addTo(line);
  dot(data.points.at(-1),'#d73739').addTo(line);
  fitRoute();
}
function followPosition(initial) {
  if (!tracking || !cursor || (window.frameElement && !window.frameElement.getClientRects().length)) return;
  const {x,y} = map.getSize();
  if (!x || !y) return;
  const point = cursor.getLatLng();
  const offset = cockpit ? [0, -y * .11] : [Math.min(x * .23, guidance.offsetWidth / 2), 0];
  if (initial) {
    // A faster replay covers more ground. Limit the amount of map detail requested in transit.
    const zoom = Math.max(9, Math.min(16, 16 - Math.ceil(Math.log2(current.factor / 4)),
      Math.floor(Math.log2(320000000 / current.metres))));
    map.setView(map.unproject(map.project(point,zoom).subtract(offset),zoom),zoom,{animate:false});
    return;
  }
  const delta = map.latLngToContainerPoint(point).subtract([x/2,y/2]).subtract(offset);
  if (Math.abs(delta.x) > 8 || Math.abs(delta.y) > 8) map.panBy(delta,{animate:false});
}
function setTracking(active, overview = false) {
  tracking = active;
  camera.textContent = tracking ? 'Panoramica' : 'Segui';
  if (tracking) followPosition(true);
  else if (overview) fitRoute();
  notify('triptracking', {active, overview});
}
function refreshRoute() {
  if (tracking) followPosition(false);
  else if (current) fitRoute();
}
map.on('resize', refreshRoute);
map.on('dragstart', () => { if (tracking) setTracking(false); });
picker.addEventListener('change', () => { if (tracking) setTracking(false); });
find('italy').addEventListener('click', () => { if (tracking) setTracking(false); });
camera.onclick = () => setTracking(!tracking, tracking);
function tripFrame(data) {
  if (!current) return;
  if (!data) {
    cursor?.remove();
    cursor = null;
    tracking = inMotion = false;
    fitRoute();
    summary();
    return;
  }
  if (!cursor) cursor = dot(data.position,'#087ff8',8).addTo(line);
  else cursor.setLatLng(data.position);
  if (data.done) {
    inMotion = tracking = false;
    fitRoute();
  } else if (!inMotion) {
    inMotion = true;
    setTracking(true);
  } else {
    followPosition(false);
  }
  direction(current.steps[data.next], data.done ? 'Arrivo' : 'Tra ' + pretty(data.toTurn));
}
// The host passes the local route and time samples to its own sibling iframe.
window.routeView = {
  route: routeShape, frame: tripFrame,
  refresh() { map.invalidateSize({animate:false}); refreshRoute(); },
  track: setTracking,
  stop() { endDrive(); }
};
function notify(name, data) {
  if (central) window.dispatchEvent(new CustomEvent(name,{detail:data}));
}
function endDrive(arrived = false) {
  if (simulation) {
    simulation.close();
    simulation = null;
    if (!arrived) {
      tripFrame(null);
      notify('tripframe',null);
    }
  }
  find('route-start').textContent = 'Simula';
  camera.hidden = true;
  find('edit').hidden = false;
}
function resetRoute() {
  endDrive();
  routeShape(null);
  notify('triproute',null);
  guidance.hidden = true;
}
function pinMarkers() {
  picked.clearLayers();
  pins.forEach((p,i) => { if (p) dot(p,i ? '#d73739' : '#09a279').addTo(picked); });
}
function clearSearch() {
  clearTimeout(debounce);
  search?.abort();
  search = null;
  matches.replaceChildren();
}
function choose(index, coords, label, zoom) {
  clearSearch();
  pins[index] = coords;
  fields[index].value = label;
  pinMarkers();
  editing = 1 - index;
  if (zoom) map.setView(coords, 14, {animate:false});
  message.textContent = pins.every(Boolean) ? 'Pronto per il calcolo.' :
    'Scegli ' + (editing ? 'la destinazione.' : 'la partenza.');
}
function edit() {
  calculating?.abort();
  calculating = null;
  clearSearch();
  resetRoute();
  planner.hidden = false;
  plan.setAttribute('aria-pressed','true');
  editing = pins[0] ? 1 : 0;
  pinMarkers();
  message.textContent = 'Cerca una località o scegli due punti sulla mappa.';
}
plan.onclick = () => {
  if (planner.hidden && guidance.hidden) return edit();
  clearSearch();
  calculating?.abort();
  calculating = null;
  resetRoute();
  planner.hidden = true;
  plan.setAttribute('aria-pressed','false');
};
find('clear').onclick = () => {
  pins.fill(null);
  for (const field of fields) field.value = '';
  edit();
};
find('edit').onclick = edit;
map.on('click', event => {
  if (planner.hidden || calculating) return;
  const {lat,lng} = event.latlng;
  choose(editing,[lat,lng],lat.toFixed(5) + ', ' + lng.toFixed(5),false);
});
fields.forEach((field,index) => {
  field.onfocus = () => { editing = index; clearSearch(); field.select(); };
  field.oninput = () => {
    clearSearch();
    pins[index] = null;
    pinMarkers();
    const q = field.value.trim();
    if (q.length < 2) return;
    const here = map.getCenter();
    const query = search = new AbortController();
    debounce = setTimeout(async () => {
      try {
        const response = await request('search',{q, lat:here.lat, lon:here.lng},query.signal);
        if (search !== query) return;
        message.textContent = response.length ? 'Scegli un risultato.' : 'Nessun risultato. Seleziona un punto sulla mappa.';
        for (const [name,kind,lat,lon] of response) {
          const option = document.createElement('button'), about = document.createElement('small');
          option.type = 'button';
          option.textContent = name;
          about.textContent = ['Città','Località','Stazione o aeroporto','Strada'][kind] +
            ' · ' + pretty(here.distanceTo([lat,lon])) + ' dal centro mappa';
          option.append(about);
          option.onclick = () => choose(index,[lat,lon],name,true);
          matches.append(option);
        }
      } catch (e) {
        if (search === query) message.textContent = errors[e.message] || 'Ricerca non disponibile.';
      }
    },250);
  };
  field.onkeydown = event => {
    if (event.key === 'Enter' && matches.firstChild) matches.firstChild.click();
    else if (event.key === 'Escape') clearSearch();
  };
});
function summary() {
  direction(current.steps[0], pretty(current.metres) + ' · ' + duration(current.seconds));
  find('clock').textContent = 'GraphHopper · ' + current.steps.length + ' indicazioni';
}
find('calculate').onclick = async () => {
  if (calculating) return;
  if (!pins.every(Boolean)) {
    message.textContent = 'Scegli partenza e destinazione dai risultati o sulla mappa.';
    return;
  }
  clearSearch();
  const job = calculating = new AbortController();
  message.textContent = 'Calcolo del percorso in auto…';
  fields.forEach(field => { field.disabled = true; });
  try {
    const data = await request('route',pins.flat(),job.signal);
    if (calculating !== job) return;
    planner.hidden = true;
    guidance.hidden = false;
    routeShape(data);
    summary();
    notify('triproute', data);
  } catch (e) {
    if (calculating === job) message.textContent = errors[e.message] || errors.routing;
  } finally {
    if (calculating === job) calculating = null;
    fields.forEach(field => { field.disabled = false; });
  }
};
find('route-start').onclick = () => {
  if (simulation) {
    endDrive();
    return;
  }
  if (!current) return;
  const stream = simulation = window.routeView.openDrive
    ? window.routeView.openDrive(current.trip) : new EventSource('/osm/drive/' + current.trip);
  find('route-start').textContent = 'Ferma';
  camera.hidden = false;
  find('edit').hidden = true;
  stream.onmessage = event => {
    if (simulation !== stream) return;
    const sample = JSON.parse(event.data);
    tripFrame(sample);
    notify('tripframe',sample);
    find('clock').textContent = sample.done ? 'Simulazione conclusa' :
      'Prova ×' + current.factor + ' · ' + pretty(sample.metres) + ' · ' + duration(sample.seconds);
    if (sample.done) endDrive(true);
  };
  stream.onerror = () => {
    if (simulation !== stream) return;
    endDrive();
    find('clock').textContent = 'Ricalcola il percorso per riprovare.';
  };
  if (window.routeView.openDrive) stream.onclose = event => {
    if (simulation !== stream) return;
    endDrive();
    if (event.reason === 'busy') find('clock').textContent = 'Un altro itinerario è già in corso.';
    else if (event.code !== 1000) find('clock').textContent = 'Itinerario non disponibile. Ricalcola il percorso.';
  };
};
if (!cockpit && (['3853', '3856'].includes(location.port) || (central && location.port === '29734'))) plan.hidden = false;
if (central) {
  find('here').hidden = false;
  find('here').onclick = () => { endDrive(); notify('showhere'); };
}
window.addEventListener('pagehide', () => endDrive());
