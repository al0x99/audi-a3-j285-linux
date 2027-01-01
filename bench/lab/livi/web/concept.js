// Independent SIMULATED displays. The map is drawn locally from the lab's own route.
import { World } from './world.js';
import { central, ultraMap, fonts, BUTTONS } from './screens.js';
import { drawUltra } from './ultra.js';

const $ = id => document.getElementById(id);
const read = path => fetch(path).then(r => r.json());
export async function makeConcept(dispatch) {
  const [route, rings, ribbon] = await Promise.all([
    read('/phone.json'), read('/due-archi.json'), read('/orizzonte.json'), fonts()
  ]);
  const world = new World(route);
  const surface = document.createElement('canvas');
  surface.width = 1920;
  surface.height = 720;
  const layer = surface.getContext('2d');
  const panel = $('navigator').getContext('2d');
  const instruments = $('concept').getContext('2d');
  let layout = rings, link = true, call = { state: 'idle' };
  const hangup = () => {
    call = { state: 'idle' };
    $('answer').hidden = true;
    $('ring').textContent = 'Simula chiamata';
  };
  $('disconnect').onclick = () => {
    link = !link;
    $('disconnect').textContent = link ? 'Scollega' : 'Ricollega';
    $('ring').disabled = !link;
    hangup();
  };
  $('layout').onclick = () => { layout = layout === rings ? ribbon : rings; };
  $('ring').onclick = () => {
    if (call.state !== 'idle') return hangup();
    call = { state: 'ringing', name: 'Chiamata di prova', seconds: 0 };
    $('ring').textContent = 'Chiudi';
    $('answer').hidden = false;
  };
  $('answer').onclick = () => {
    call.state = 'active';
    call.started = performance.now();
    $('answer').hidden = true;
  };
  $('navigator').onclick = e => {
    if (!link) return;
    const rect = $('navigator').getBoundingClientRect();
    const x = (e.clientX - rect.left) * 1536 / rect.width;
    const y = (e.clientY - rect.top) * 720 / rect.height;
    for (const [command, [l, t, w, h]] of Object.entries(BUTTONS)) {
      if (x < l || x >= l + w || y < t || y >= t + h) continue;
      if (command === 'answer') {
        if (call.state === 'ringing') $('answer').click();
      } else if (command === 'hangup') hangup();
      else if (command === 'play') dispatch({op:'media',action:'toggle'});
      else dispatch({op:'wheel',key:command});
    }
  };
  return (state, media) => {
    const night = state.night;
    const at = state.world.s % world.length;
    const turn = world.manoeuvre(at);
    turn.eta_s = turn.remaining_m / Math.max(8, state.vehicle.speed_kmh / 3.6);
    const track = {index:media.track === 'Via dei Portici' ? 1 : 2, artist:'Audi A3 Virtual Lab',
      title:media.track || 'Nessuna traccia', album:'Audio locale', playing:!!media.playing,
      position_s:(media.position_ms || 0)/1000, duration_s:(media.duration_ms || 60000)/1000};
    if (call.state === 'active') call.seconds = (performance.now() - call.started)/1000;
    const data = {night, at, turn, call, track, package:layout};
    const vehicle = {...state.vehicle, limit_kmh:state.world.limit_kmh,
      signal:state.lamps.left ? 'left' : state.lamps.right ? 'right' : null};
    if (link) {
      central(panel, world, data);
      ultraMap(layer, world, data);
    } else {
      panel.fillStyle = '#0c1114';
      panel.fillRect(0, 0, 1536, 720);
      panel.fillStyle = '#e9eeee';
      panel.font = '44px Barlow';
      panel.textAlign = 'center';
      panel.fillText('Sorgente locale scollegata', 768, 370);
    }
    drawUltra(instruments, {layout, night, vehicle, meta:link ? data : null, picture:link ? surface : null});
    $('clusterRate').textContent = layout.title;
    $('mainRate').textContent = link ? 'Mappa simulata' : 'Scollegato';
  };
}
