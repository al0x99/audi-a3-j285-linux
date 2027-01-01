// Local monitoring only. Selection and playback commands belong to P3853.
(() => {
  const panel = document.getElementById("listening");
  const button = document.getElementById("listen");
  const output = document.getElementById("audio-result");
  const live = document.getElementById("live");
  let session, monitor;

  function silence(m) {
    if (m.source) {
      m.source.stop();
      m.source.disconnect();
      m.source = null;
    }
  }

  function close(reason = "") {
    if (monitor) {
      monitor.cancel.abort();
      clearTimeout(monitor.timer);
      silence(monitor);
      monitor.context.close().catch(() => {});
      monitor = null;
    }
    output.textContent = reason;
    button.textContent = "Ascolta USB";
    button.setAttribute("aria-pressed", "false");
  }

  function check(m) {
    if (m !== monitor || document.hidden || live.getAttribute("aria-pressed") !== "true" ||
        session?.instance !== m.instance || session?.run !== m.run) throw Error("Session ended");
  }

  async function get(m, url, timeout) {
    check(m);
    const response = await fetch(url, {
      cache: "no-store", mode: "same-origin", redirect: "error",
      headers: {"X-J285-Instance": m.instance, "X-MMI-Frame": "J285"},
      signal: AbortSignal.any([m.cancel.signal, AbortSignal.timeout(timeout)])
    });
    if (response.status !== 200) throw Error("Read failed");
    return response;
  }

  async function sample(m) {
    const response = await get(m, "/lab/playback", 2200);
    const row = await response.json();
    check(m);
    if (row.available !== true || row.instance !== m.instance || row.run !== m.run ||
        !/^TRACK(?:0[2-9]|10)?\.WAV$/.test(row.file) || !/^[a-f0-9]{64}$/.test(row.sha256) ||
        !["PLAYING", "PAUSED"].includes(row.state) || !Number.isInteger(row.position) ||
        !Number.isInteger(row.duration) || row.position < 0 || row.position > row.duration) {
      throw Error("No confirmed USB");
    }
    return row;
  }

  async function verifiedAudio(m, row) {
    const response = await get(m, "/usb/" + row.file, 5500);
    const length = Number(response.headers.get("Content-Length"));
    if (!length || length > 4194304 || response.headers.get("Content-Type") !== "audio/wav") {
      throw Error("Unexpected audio");
    }
    const bytes = await response.arrayBuffer();
    const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
    if (bytes.byteLength !== length || Array.from(digest, b => b.toString(16).padStart(2, "0")).join("") !== row.sha256) {
      throw Error("Invalid recording");
    }
    const audio = await m.context.decodeAudioData(bytes);
    if (audio.numberOfChannels !== 2 || audio.sampleRate !== 48000 || Math.floor(audio.duration) !== row.duration) {
      throw Error("Unexpected WAV layout");
    }
    return audio;
  }

  async function follow(m) {
    try {
      let row = await sample(m);
      if (row.sha256 !== m.hash || row.state !== "PLAYING") silence(m);
      if (row.state === "PLAYING" && m.hash !== row.sha256) {
        const audio = await verifiedAudio(m, row);
        const current = await sample(m);
        if (row.sha256 !== current.sha256) {
          m.timer = setTimeout(() => follow(m), 100);
          return;
        }
        row = current;
        m.audio = audio;
        m.hash = row.sha256;
        m.ended = false;
      }
      check(m);
      const paused = row.state === "PAUSED";
      if (paused || row.position < m.position) m.ended = false;
      m.position = row.position;
      const skew = Math.abs(m.context.currentTime - m.origin - row.position);
      if (!paused && !m.ended && (!m.source || skew > 1.2) && row.position < m.audio.duration) {
        silence(m);
        const player = m.context.createBufferSource();
        m.source = player;
        player.buffer = m.audio;
        player.connect(m.gain);
        player.onended = () => {
          if (m.source === player) {
            player.disconnect();
            m.source = null;
            m.ended = true;
          }
        };
        m.origin = m.context.currentTime - row.position;
        player.start(0, row.position);
      }
      const state = paused ? "In pausa" : m.ended ? "Fine traccia" : "In ascolto";
      output.textContent = state + " · " + row.title + " (" + row.position + " / " + row.duration + " s)";
      m.timer = setTimeout(() => follow(m), 650);
    } catch (error) {
      if (monitor === m) close(error.message === "No confirmed USB" ?
        "Seleziona un brano USB nel MMI" : "Ascolto interrotto · verifica USB non riuscita");
    }
  }

  button.addEventListener("click", async () => {
    if (monitor || !session) return close();
    if (!window.AudioContext || !window.crypto?.subtle) return close("Audio o verifica WAV non disponibile");
    let m;
    try {
      const context = new AudioContext({sampleRate: 48000});
      monitor = m = {context, cancel: new AbortController(), instance: session.instance, run: session.run};
      button.textContent = "Disattiva ascolto";
      button.setAttribute("aria-pressed", "true");
      output.textContent = "Verifica sorgente USB…";
      m.gain = context.createGain();
      m.gain.gain.value = 0.2;
      m.gain.connect(context.destination);
      await context.resume();
      check(m);
      await follow(m);
    } catch {
      if (!m || monitor === m) close("Uscita audio non disponibile");
    }
  });
  window.labAudio = state => {
    session = state?.mmi && state.instance && state.run ? state : null;
    panel.hidden = !session;
    if (monitor && (monitor.run !== session?.run || monitor.instance !== session?.instance)) close();
  };
  new MutationObserver(() => {
    if (live.getAttribute("aria-pressed") !== "true") window.labAudio(null);
  }).observe(live, {attributes: true, attributeFilter: ["aria-pressed"]});
  document.addEventListener("visibilitychange", () => { if (document.hidden) close(); });
  window.addEventListener("pagehide", () => close());
})();
