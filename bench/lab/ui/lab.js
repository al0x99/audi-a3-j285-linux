(() => {
  const field = id => document.getElementById(id);
  const track = field("event-list");
  const plot = field("rates");
  const ctx = plot.getContext("2d");
  const samples = [];
  const format = new Intl.NumberFormat("it-IT", {maximumFractionDigits: 2});
  const rome = new Intl.DateTimeFormat("it-IT", {timeZone: "Europe/Rome", timeStyle: "medium"});
  const image = document.querySelector(".screen img");
  const menu = field("lab-contexts"), message = field("menu-status");
  const isDriver = new URLSearchParams(location.search).get("fpk") === "1";
  let link, busy = false, pending;
  let count = 0, last = performance.now(), lastLoad = 0, run;
  image.addEventListener("load", () => { count++; lastLoad = performance.now(); });

  const difference = field("difference"), mask = field("changed-pixels");
  const pin = field("pin-frame"), compare = field("compare-frame"), reset = field("reset-frame");
  let reference;
  function replayFrame() {
    if (field("plane").getAttribute("aria-pressed") !== "true" || image.hidden || !image.complete ||
        !image.dataset.record || image.naturalWidth !== 1920 || image.naturalHeight !== 720 ||
        image.currentSrc !== field("save").href) return null;
    const record = JSON.parse(image.dataset.record);
    return record.run === field("runs").value && record.index === field("seek").valueAsNumber ? record : null;
  }
  function clearComparison() {
    reference = null;
    delete mask.dataset.frame;
    field("compare-result").hidden = true;
    field("compare-caption").textContent = "";
    mask.getContext("2d").clearRect(0, 0, mask.width, mask.height);
  }
  function comparisonState() {
    difference.hidden = field("plane").getAttribute("aria-pressed") !== "true";
    const record = replayFrame();
    const playing = field("play").getAttribute("aria-pressed") === "true";
    if (reference && (difference.hidden || field("runs").value !== reference.run)) clearComparison();
    if (!record || playing || mask.dataset.frame !== String(record.frame)) field("compare-result").hidden = true;
    pin.disabled = playing || !record;
    compare.disabled = pin.disabled || !reference || reference.frame === record.frame;
    reset.disabled = !reference;
    field("compare-status").textContent = playing ? "Metti in pausa per confrontare due fotogrammi." :
      !record ? "In attesa della cattura A1." :
      reference ? "Prova " + reference.run + ". Riferimento " + reference.frame + ", selezione " + record.frame + "." :
      "Fissa un riferimento, poi scegli un altro fotogramma della stessa prova.";
  }
  function snapshot() {
    const canvas = document.createElement("canvas");
    canvas.width = mask.width;
    canvas.height = mask.height;
    const pixels = canvas.getContext("2d", {willReadFrequently: true});
    pixels.drawImage(image, 0, 0);
    return pixels.getImageData(0, 0, canvas.width, canvas.height);
  }
  pin.onclick = () => {
    const record = replayFrame();
    if (pin.disabled || !record) return;
    clearComparison();
    reference = {...record, pixels: snapshot().data};
    comparisonState();
  };
  reset.onclick = () => { clearComparison(); comparisonState(); };
  compare.onclick = () => {
    const record = replayFrame();
    if (compare.disabled || !record || reference?.run !== record.run || reference.frame === record.frame) return;
    const result = snapshot(), a = reference.pixels, b = result.data;
    let changes = 0;
    for (let i = 0; i < a.length; i += 4) {
      const changed = a[i] !== b[i] || a[i + 1] !== b[i + 1] || a[i + 2] !== b[i + 2];
      if (changed) changes++;
      b[i] = b[i + 1] = b[i + 2] = changed ? 255 : 0;
      b[i + 3] = 255;
    }
    mask.getContext("2d").putImageData(result, 0, 0);
    mask.dataset.frame = String(record.frame);
    field("compare-caption").textContent = record.run + " (" + reference.frame + " → " + record.frame +
      "). In bianco i pixel RGB diversi, " + format.format(changes) + " su " + format.format(a.length / 4) + ".";
    field("compare-result").hidden = false;
  };
  const observer = new MutationObserver(comparisonState);
  for (const id of ["plane", "play"]) observer.observe(field(id), {attributeFilter: ["aria-pressed"]});
  observer.observe(image, {attributeFilter: ["src", "hidden", "data-record"]});
  image.addEventListener("load", comparisonState);
  field("runs").addEventListener("change", comparisonState);
  comparisonState();

  function state(id, text, utc, warn = false) {
    const node = field(id);
    if (node.textContent === text) return;
    node.textContent = text;
    node.dataset.alert = warn;
    if (!utc) return;
    const row = document.createElement("li"), time = document.createElement("time");
    time.dateTime = new Date(utc * 1000).toISOString();
    time.textContent = rome.format(new Date(utc * 1000));
    row.append(time, node.previousElementSibling.textContent + " · " + text);
    track.prepend(row);
    while (track.children.length > 30) track.lastElementChild.remove();
  }

  function plotRate(now, value) {
    samples.push({now, value});
    while (samples.length && samples[0].now <= now - 60000) samples.shift();
    ctx.clearRect(0, 0, plot.width, plot.height);
    ctx.fillStyle = getComputedStyle(plot).getPropertyValue("--data");
    const max = Math.max(...samples.map(s => s.value), 1);
    for (const s of samples) {
      ctx.fillRect(885 - (now - s.now) * 0.015, 100, 12, -96 * s.value / max);
    }
  }

  function context(s) {
    if (!s.fpk) return s.run ? "In attesa" : "OFFLINE";
    if (!s.fpk.ready) return s.fpk.J285.ack && s.fpk.P3853.ack ? "Solo ACK" : "Avvio";
    if (s.paired_context === 176) return "Quadro";
    if (s.paired_context === 32) return "Audio";
    const labels = [s.fpk.J285, s.fpk.P3853].map(({display}) =>
      display ? display.context + "/" + display.focus : "—");
    return labels.join(" · ");
  }

  function showReply(action) {
    const node = field("menu-reply");
    if (!node) return;
    const reply = action?.rudi;
    node.hidden = !reply;
    if (node.hidden) return;
    const label = {BC: "Quadro", Audio: "Audio", Phone: "Telefono", Navi: "Navigazione"}[action.menu];
    const detail = {
      missing_request: "Richiesta non osservata",
      ambiguous_request: "Richiesta ambigua",
      uncertain_subscription: "Sottoscrizione incerta",
      missing_response: "Nessuna risposta osservata",
      ambiguous_response: "Risposta ambigua",
      incomplete_response: "Risposta incompleta",
      uncertain_insert: "Ricevuta di invio incerta",
      context_mismatch: "Contesto diverso da quello richiesto (" + reply.context + ")",
      unavailable: "Diagnostica non disponibile",
    };
    let text = detail[reply.status] || "Finestra non verificata";
    if (reply.status === "observed") {
      const elapsed = Math.round((reply.response_us - reply.insert_us) / 1000);
      text = "Sessione HMI " + reply.sent + ", sessione nel 200 " + reply.received +
        ", contesto " + reply.context + " (" + elapsed + " ms)";
    }
    const line = "Ultimo esito RUDI per " + label + " · " + text;
    if (node.textContent !== line) node.textContent = line;
  }

  function showMenu(s) {
    if (link?.instance !== s?.instance || link?.run !== s?.run) {
      pending = null;
      busy = false;
      message.textContent = "";
      message.dataset.alert = false;
    }
    link = s;
    menu.hidden = isDriver || !s?.instance || !s.browser?.driver;
    showReply(menu.hidden ? null : s.browser.last_observation || s.browser.last_menu);
    if (menu.hidden) return;
    const agreed = ({176: "BC", 16: "Navi", 32: "Audio", 48: "Phone"})[s.fpk?.ready && s.paired_context];
    const reserved = s.browser.reserved || !s.browser.available;
    const lastMenu = s.browser.last_menu;
    const issued = pending?.requested;
    const clicked = issued && lastMenu?.requested_us === issued && lastMenu.menu === pending.key;
    if (reserved || (issued && lastMenu?.requested_us > issued)) {
      pending = null;
      message.dataset.alert = false;
    } else if (issued && ((clicked && !lastMenu.clicked_us) || s.browser.host_us - issued > 10000000)) {
      message.dataset.alert = true;
      message.textContent = (clicked && !lastMenu.clicked_us ?
        "Comando rifiutato per " : "Manca la conferma FPK per ") + pending.label;
      pending = null;
    } else if (clicked && s.fpk?.host_us > lastMenu.clicked_us && agreed === pending.key) {
      pending = null;
      message.dataset.alert = false;
    }
    for (const button of menu.querySelectorAll("button")) {
      button.disabled = busy || reserved || s.browser.menu_waiting === true || (!!pending && !clicked);
      button.setAttribute("aria-pressed", String(agreed === button.dataset.menu));
    }
    if (reserved) {
      message.textContent = s.browser.reserved ? "Prova automatica in corso" : "In attesa del MMI";
    } else if (pending) {
      message.textContent = pending.label + " · " + (clicked ? "in attesa dei due contesti FPK" :
        issued ? "richiesta inviata" : "invio…");
    } else if (message.dataset.alert !== "true") {
      message.textContent = agreed ? "Contesti FPK concordi" : "In attesa dei due contesti FPK";
    }
  }

  menu.addEventListener("click", async event => {
    const button = event.target.closest("button[data-menu]");
    if (!button || button.disabled || menu.hidden || busy || !link?.instance ||
        field("live").getAttribute("aria-pressed") !== "true") return;
    const {instance, run} = link;
    const key = button.dataset.menu;
    busy = true;
    message.dataset.alert = false;
    const request = {key, label: button.textContent};
    pending = request;
    showMenu(link);
    try {
      const response = await fetch("/lab/context", {
        method: "POST", mode: "same-origin", redirect: "error", cache: "no-store",
        headers: {"X-MMI-Control": "fpk", "X-J285-Instance": instance, "Content-Type": "application/json"},
        body: JSON.stringify({run, menu: key}), signal: AbortSignal.timeout(2500)
      });
      if (response.status !== 204) throw Error();
      request.requested = Number(response.headers.get("X-FPK-Requested-Us"));
      if (!Number.isSafeInteger(request.requested) || request.requested <= 0) throw Error();
      await new Promise(resolve => setTimeout(resolve, 2500));
    } catch {
      if (instance === link?.instance && run === link?.run) {
        pending = null;
        message.dataset.alert = true;
        message.textContent = "Invio non confermato · controlla la sessione";
      }
    } finally {
      if (instance === link?.instance && run === link?.run) {
        busy = false;
        showMenu(link);
      }
    }
  });
  new MutationObserver(() => {
    if (field("live").getAttribute("aria-pressed") !== "true") showMenu(null);
  }).observe(field("live"), {attributes: true, attributeFilter: ["aria-pressed"]});

  async function update() {
    try {
      const response = await fetch("/lab/state", {cache: "no-store", signal: AbortSignal.timeout(2400)});
      if (!response.ok) throw Error();
      const s = await response.json();
      const now = performance.now(), rate = count * 1000 / (now - last);
      count = 0; last = now;
      const playback = field("live").getAttribute("aria-pressed") !== "true";
      if (run !== s.run) {
        run = s.run;
        samples.length = 0;
        lastLoad = 0;
      }
      const provenance = image.dataset.source;
      const current = !image.hidden && lastLoad && now - lastLoad < 2500;
      const live = current && s.scanout?.status === "LIVE" && ["HYBRID", "NATIVE"].includes(provenance);
      const offline = s.scanout?.status === "ERROR" ? "ERROR" :
        s.run && (s.scanout?.latch || lastLoad) ? "STALE" : "OFFLINE";
      const mmi = document.querySelector("main > iframe");
      const ready = !!mmi.contentDocument?.querySelector("iframe")?.contentDocument?.querySelector("au3-screen");
      const recorded = playback && replayFrame();
      state("run-name", playback ? recorded?.run || "—" : s.run || "OFFLINE", s.utc);
      state("plane-state", playback ? (image.hidden ? "OFFLINE" : "REPLAY") : live ? "LIVE · " + provenance : offline, s.utc,
        !!s.run && !live && !playback);
      state("mmi-state", playback ? "—" : !s.mmi ? "OFFLINE" : mmi.hidden ? "Nascosto" : ready ? "Angular caricato" : "Avvio", s.utc);
      state("uart-state", playback ? "—" : context(s), s.utc, !playback && !!s.run && !(s.fpk?.ready && s.paired_context));
      field("uart-state").title = "J285 e P3853 · contesto/focus";
      const fps = !playback && s.scanout?.status === "LIVE" ? s.scanout.fps : null;
      state("presentation", fps ? format.format(fps) + " fps" : "—");
      state("throughput", playback ? "REPLAY" : current ? format.format(rate) + " fps" : "—");
      state("conversion", current && !playback && s.encoded ? format.format(s.encoding_ms) + " ms" : "—");
      plotRate(now, fps || 0);
      showMenu(playback ? null : s);
      window.labAudio?.(playback ? null : s);
    } catch {
      state("plane-state", "ERROR", null, true);
      state("uart-state", "Nessun dato", null, true);
      showMenu(null);
      for (const key of ["presentation", "throughput", "conversion", "mmi-state"]) state(key, "—");
      window.labAudio?.(null);
    } finally {
      setTimeout(update, 1000);
    }
  }
  update();
})();
