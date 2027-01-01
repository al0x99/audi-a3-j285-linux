// One approved, ephemeral window. No capture, audio, caching or automatic retry.
export function windowDisplay(changed) {
  const panel = document.getElementById('g04');
  const output = document.getElementById('g04Image');
  const action = document.getElementById('g04Action');
  const state = document.getElementById('g04State');
  const label = document.getElementById('g04Origin');
  let config, socket, expires, pulls = 0, last = 0n, requested, visible = false;

  function clear() {
    clearTimeout(expires);
    output.getContext('2d').clearRect(0, 0, output.width, output.height);
    output.hidden = true;
    if (visible) { visible = false; changed(); }
  }

  function close(reason = 'Finestra chiusa') {
    if (!socket) return;
    const ws = socket;
    socket = null;
    ws.close();
    clear();
    state.textContent = reason;
    action.disabled = !config?.simulated;
    action.textContent = action.disabled ? 'Sessione terminata' : 'Avvia la prova';
  }

  function configure(next) {
    if (socket) return;
    if (!next) {
      panel.hidden = true;
      document.getElementById('appleHelp').hidden = false;
      config = null;
      return;
    }
    const updated = !config || config.simulated !== next.simulated || config.closed !== next.closed ||
      config.width !== next.width || config.height !== next.height;
    if (!updated) return;
    config = next;
    panel.hidden = false;
    document.getElementById('appleHelp').hidden = true;
    label.textContent = next.simulated ? 'SIMULATED · Segnale di prova' : 'APPLE SIMULATOR · Origine dichiarata';
    output.width = next.width;
    output.height = next.height;
    action.disabled = next.closed;
    action.textContent = next.closed ? 'Sessione terminata' : next.simulated ? 'Avvia la prova' : 'Richiedi la finestra';
    state.textContent = next.closed ? 'Sorgente chiusa' : next.width + ' × ' + next.height + ' · In attesa';
    document.getElementById('g04Privacy').textContent = next.simulated ?
      'La sequenza nasce nel laboratorio. Nessun iPhone collegato a questa prova.' :
      'Verifica il riferimento nel terminale. La sorgente non è autenticata. Chiudendo la scheda o cambiando modalità termini la sessione.';
  }

  function expire() {
    clear();
    state.textContent = 'Immagine scaduta';
  }

  function next(ws, deadline = Infinity) {
    if (ws !== socket) return;
    if (ws.readyState !== WebSocket.OPEN || document.hidden || document.body.dataset.mode !== 'apple') {
      close();
      return;
    }
    // A paint callback may resume before a delayed timeout.
    if (visible && performance.now() >= deadline) expire();
    requested = performance.now();
    ws.send('next');
  }

  async function receive(ws, data) {
    if (ws !== socket) return;
    if (typeof data === 'string') {
      const row = JSON.parse(data);
      if (row.verify && !config.simulated) {
        state.textContent = 'Conferma nel terminale · ' + row.verify;
      } else if (row.approved && !config.simulated) {
        next(ws);
      } else if (row.simulated !== config.simulated || row.width !== output.width ||
                 row.height !== output.height || row.closed) {
        close('La sorgente è cambiata. Riapri la console.');
      } else if (config.simulated) {
        next(ws);
      }
      return;
    }
    const head = new DataView(data);
    const seq = head.getBigUint64(0);
    const ttl = head.getUint32(8);
    if (seq <= last || ttl > 250 || !ttl) { close('Sequenza interrotta'); return; }
    last = seq;
    const deadline = requested + ttl;
    const image = await createImageBitmap(new Blob([data.slice(12)], {type:'image/jpeg'}));
    try {
      if (socket !== ws) return;
      if (ws.readyState !== WebSocket.OPEN || document.hidden || document.body.dataset.mode !== 'apple' ||
          image.width !== output.width || image.height !== output.height) { close(); return; }
      // Include synchronous drawing in the same budget as transport and decoding.
      if (performance.now() < deadline) output.getContext('2d').drawImage(image, 0, 0);
      const left = deadline - performance.now();
      if (left > 0) {
        clearTimeout(expires);
        output.hidden = false;
        expires = setTimeout(expire, left);
        state.textContent = image.width + ' × ' + image.height + ' · ' + (++pulls) + ' immagini';
        if (!visible) { visible = true; changed(); }
      } else {
        expire();
      }
    } finally { image.close(); }
    requestAnimationFrame(() => next(ws, deadline));
  }

  action.onclick = () => {
    if (socket) { close(); return; }
    if (!config || config.closed || document.hidden || document.body.dataset.mode !== 'apple') return;
    last = 0n;
    pulls = 0;
    const ws = socket = new WebSocket('ws://' + location.host + '/g04');
    ws.binaryType = 'arraybuffer';
    state.textContent = 'Richiesta in corso';
    action.textContent = 'Chiudi finestra';
    ws.onmessage = event => receive(ws, event.data).catch(() => {
      if (ws === socket) close('Immagine non valida');
    });
    ws.onclose = () => { if (ws === socket) close('Flusso terminato o già in uso'); };
  };
  window.addEventListener('pagehide', () => close());
  document.addEventListener('visibilitychange', () => { if (document.hidden) close(); });
  return {configure, close, active: () => visible};
}
