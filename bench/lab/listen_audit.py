"""Measure the unmodified listen.js player on a private Chromium ALSA sink.

    .local-mmi/linux/venv/bin/python -B lab/listen_audit.py
    python -B lab/listen_audit.py --image /path/to/media.img --tap --archive /tmp/new-audit
    python -B lab/listen_audit.py --live L123 --expected TRACK07.WAV --seconds 4
    python -B lab/listen_audit.py --trace-pcm .local-mmi/linux/p/A123

--trace-pcm only reads a closed ARM boot. No Chromium, device or service is
opened. Exit 0 in this mode refers solely to paired ALSA pointer progression
in the selected receipt window. It cannot verify PCM content or audible sound.

Otherwise offline by default. The panel and playback replies are local fixtures. The WAV
comes from the verified paired image. Only --live RUN allows read-only requests
to the existing viewer on 127.0.0.1:3857. The track must already be playing.
Neither mode loads the full viewer, sends controls or establishes USB provenance.

sink.wav contains the actual stereo S16 stream delivered to the ALSA file PCM,
including pre-roll and tail. This is a virtual output, never a speaker test.
--tap also branches the player's GainNode to a zero-output AudioWorklet. The
optional graph.f32le and graph.wav describe that earlier point. Repeat without
--tap for the untouched graph. Lag differences include different capture origins.
Compare observed_pcm_sha256 only for identical observed reference intervals.
It hashes the measured S16 frames without variable lead-in or trailing frames.

Nothing is kept unless --archive names a new directory outside Git. Verify a
saved WAV again with lab/pcm.py. Exit 0 requires a match, 1 means unverified,
2 indicates invalid input or unavailable measurement infrastructure.
"""
import argparse
import base64
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import ctypes
from datetime import UTC, datetime
import errno
import fcntl
from hashlib import sha256
from http.client import HTTPConnection, HTTPException
import io
import json
import os
from pathlib import Path
import re
import select
import signal
import socket
import stat
import tempfile
import threading
import time
import wave

import numpy as np
from playwright.sync_api import Error as BrowserError, sync_playwright

if __package__:
    from . import pcm, registration
else:
    import pcm
    import registration


UI = Path(__file__).with_name("ui")
VIEWER = "http://127.0.0.1:3857"
FIXTURE = "https://listen.invalid"
RATE = pcm.RATE


def check(condition, message):
    if not condition:
        raise ValueError(message)


def now_us():
    return time.monotonic_ns() // 1000


def unix_only():
    """Constrain this thread and its future children, including the Playwright driver."""
    class Comparison(ctypes.Structure):
        _fields_ = [("arg", ctypes.c_uint), ("op", ctypes.c_int),
                    ("value", ctypes.c_uint64), ("unused", ctypes.c_uint64)]

    lib = ctypes.CDLL("libseccomp.so.2")
    lib.seccomp_init.restype = ctypes.c_void_p
    policy = ctypes.c_void_p(lib.seccomp_init(0x7fff0000))  # SCMP_ACT_ALLOW
    check(policy, "Cannot initialize network isolation")
    try:
        number = lib.seccomp_syscall_resolve_name(b"socket")
        # SCMP_CMP_NE on socket(domain, ...). Playwright uses pipes and local IPC.
        other = Comparison(0, 1, socket.AF_UNIX, 0)
        deny = 0x50000 | errno.EPERM
        check(number >= 0 and lib.seccomp_rule_add_array(policy, deny, number, 1,
                                                         ctypes.byref(other)) == 0
              and lib.seccomp_load(policy) == 0, "Cannot isolate browser sockets")
    finally:
        lib.seccomp_release(policy)


def wav(samples):
    stream = io.BytesIO()
    with wave.open(stream, "wb") as writer:
        writer.setparams((2, 2, RATE, 0, "NONE", "not compressed"))
        writer.writeframes(samples)
    return stream.getvalue()


def record(fd, stop):
    """Pace a single ALSA writer. A null device alone runs much faster than real time."""
    stream = bytearray()
    start = None
    late_us = 0
    while not stop.is_set():
        if not select.select([fd], [], [], .1)[0]:
            continue
        chunk = os.read(fd, 4096)
        if not chunk:
            break
        stream.extend(chunk)
        if len(stream) <= 44:
            continue
        stamp = now_us()
        if start is None:
            start = stamp
        prior = max(0, len(stream) - 44 - len(chunk))
        late_us = max(late_us, stamp - start - prior * 1_000_000 // (4 * RATE))
        due = start + (len(stream) - 44) * 1_000_000 // (4 * RATE)
        stop.wait((due - stamp) / 1_000_000)
    # A FIFO cannot seek back to update RIFF sizes. Check the actual ALSA
    # format before writing sizes from the delivered bytes, without padding.
    header = wav(b"")
    check(start and stream.startswith(header) and len(stream) % 4 == 0
          and stream.find(header, 44) == -1, "Missing, restarted or invalid ALSA WAV stream")
    return wav(memoryview(stream)[44:]), dict(first_pcm_us=start, max_reader_lateness_us=late_us)


def viewer_get(path, headers):
    """One bounded GET. No proxy, redirects, cookies or viewer controls."""
    kind = {"/lab/state": "application/json", "/lab/playback": "application/json",
            "/listen.js": "text/javascript"}.get(path)
    if kind is None:
        check(path in {"/usb/" + name for name in pcm.WAV_SHA256}, "Unexpected viewer path")
        kind = "audio/wav"
    limit = 4 * 1024**2 if kind == "audio/wav" else 65536
    with closing(HTTPConnection("127.0.0.1", 3857, timeout=5 if kind == "audio/wav" else 2)) as conn:
        conn.request("GET", path, headers=headers)
        response = conn.getresponse()
        size = int(response.getheader("Content-Length", "0"))
        check(response.status == 200 and response.getheader("Content-Type") == kind
              and not response.getheader("Content-Range") and 0 < size <= limit,
              f"Unexpected viewer response for {path}")
        body = response.read(limit + 1)
        check(len(body) == size, f"Incomplete viewer response for {path}")
        return body


class Session:
    """Bind the harness to one track and one run before launching the browser."""

    def __init__(self, args, reader):
        self.run = args.live
        self.name = args.expected
        self.reader = reader
        self.script = (UI / "listen.js").read_bytes()
        self.reference = pcm.load_wavs(args.image)[self.name]
        with wave.open(io.BytesIO(self.reference)) as source:
            self.frames = source.getnframes()
        self.duration = self.frames // RATE
        self.origin = VIEWER if self.run else FIXTURE
        self.rows = []
        self.delivery = None
        self.start = None
        self.instance = self.state() if self.run else "fixture"

    def get(self, path, headers=None):
        check(self.run and re.fullmatch(r"L[0-9]{3,5}", self.run), "Expected an explicit Linux run")
        return self.reader.submit(viewer_get, path, headers or {}).result()

    def state(self):
        data = json.loads(self.get("/lab/state"))
        check(isinstance(data, dict) and data.get("run") == self.run and data.get("mmi") is True
              and isinstance(data.get("instance"), str) and re.fullmatch(r"[0-9]+-[0-9]+", data["instance"]),
              "Requested run has no active MMI")
        return data["instance"]

    def confirm(self):
        if self.run:
            check(self.state() == self.instance, "Viewer instance changed")

    def playback(self, headers):
        if self.run:
            row = json.loads(self.get("/lab/playback", headers))
        else:
            if self.delivery and self.start is None:
                self.start = now_us()
            position = min(self.duration, (now_us() - self.start) // 1_000_000) if self.start else 0
            row = dict(available=True, run="offline", instance=self.instance, file=self.name,
                       sha256=pcm.WAV_SHA256[self.name], title=self.name, state="PLAYING",
                       position=position, duration=self.duration)
        check(isinstance(row, dict) and row.get("available") is True
              and row.get("run") == (self.run or "offline") and row.get("instance") == self.instance
              and row.get("file") == self.name and row.get("sha256") == pcm.WAV_SHA256[self.name]
              and row.get("state") == "PLAYING" and row.get("duration") == self.duration
              and type(row.get("position")) is int and 0 <= row["position"] <= self.duration,
              "Expected playing USB track, run or instance not confirmed")
        self.rows.append(dict(host_us=now_us(), state=row["state"], position=row["position"]))
        return json.dumps(row).encode()

    def respond(self, request):
        url = request.url
        check(request.method == "GET" and url.startswith(self.origin + "/"), "Blocked browser request")
        path = url[len(self.origin):]
        if path == "/":
            # Keep the real panel and button, without loading the rest of the viewer.
            page = b'<!doctype html><meta charset="utf-8"><button id="live" aria-pressed="true"></button>'
            return "text/html", page + (UI / "panel.html").read_bytes()
        if path == "/listen.js":
            if self.run:
                check(self.get(path) == self.script, "Viewer and local listen.js differ")
            return "text/javascript", self.script
        headers = {"X-J285-Instance": self.instance, "X-MMI-Frame": "J285"}
        check(all(request.headers.get(k.lower()) == v for k, v in headers.items()),
              "Missing player request binding")
        if path == "/lab/playback":
            return "application/json", self.playback(headers)
        check(path == "/usb/" + self.name and len(self.rows) == 1 and not self.delivery
              and "range" not in request.headers, "Expected one complete player WAV request")
        self.confirm()
        body = self.get(path, headers) if self.run else self.reference
        self.confirm()
        check(body == self.reference, "Player WAV differs from paired image")
        self.delivery = dict(host_us=now_us(), path=path, bytes=len(body), sha256=sha256(body).hexdigest())
        return "audio/wav", body


# Attach while the first playback request is pending, before listen.js can
# start a source. The direct gain -> destination connection stays in place.
TAP = """async function() {
  if (this.length !== 1) throw Error("Expected one player gain");
  const gain = this[0], context = gain.context;
  const url = URL.createObjectURL(new Blob([`
    class Tap extends AudioWorkletProcessor {
      process([input]) {
        // Synchronize the worklet clock before the first playback reply.
        // No buffer source can exist during this first render quantum.
        if (!this.ready) {
          this.ready = true;
          this.port.postMessage({at: currentFrame});
          return true;
        }
        // After onended the player disconnects. Never turn absent input into
        // zeros. A later block would fail the currentFrame continuity check.
        if (!input.length) return true;
        if (input.length !== 2) throw Error("Missing stereo input");
        const data = new Float32Array(input[0].length * 2);
        for (let i = 0; i < input[0].length; i++) {
          data[2*i] = input[0][i];
          data[2*i+1] = input[1][i];
        }
        this.port.postMessage({at: currentFrame, data}, [data.buffer]);
        return true;
      }
    }
    registerProcessor("tap", Tap);
  `], {type: "text/javascript"}));
  await context.audioWorklet.addModule(url);
  URL.revokeObjectURL(url);
  const tap = new AudioWorkletNode(context, "tap", {numberOfOutputs: 0, channelCount: 2,
      channelCountMode: "explicit", channelInterpretation: "discrete"});
  const chunks = [], ready = Promise.withResolvers();
  let start, frames = 0, error;
  tap.onprocessorerror = () => { error = "Processor error"; };
  tap.port.onmessage = ({data: block}) => {
    if (!block.data) return ready.resolve(block.at);
    start ??= block.at;
    if (start + frames !== block.at) {
      error ??= "Discontinuous tap at frame " + (start + frames) + ", received " + block.at;
    }
    frames += block.data.length / 2;
    chunks.push(block.data);
  };
  gain.connect(tap);
  const timer = setTimeout(() => ready.reject(Error("Tap did not start")), 800);
  const warmup_frame = await ready.promise;
  clearTimeout(timer);
  window.readTap = async () => {
    const info = {warmup_frame, first_context_frame: start, frames, error, blocks: chunks.length,
                  gain: gain.gain.value, rate_hz: context.sampleRate};
    const bytes = new Uint8Array(await new Blob(chunks).arrayBuffer());
    return {...info, data: bytes.toBase64()};
  };
}"""


def attach_tap(cdp):
    proto = cdp.send("Runtime.evaluate", {"expression": "GainNode.prototype"})["result"]
    gains = cdp.send("Runtime.queryObjects", {"prototypeObjectId": proto["objectId"]})["objects"]
    result = cdp.send("Runtime.callFunctionOn", dict(objectId=gains["objectId"], functionDeclaration=TAP,
                                                     awaitPromise=True, returnByValue=True))
    check("exceptionDetails" not in result, "Cannot attach worklet to the player's GainNode")


def listen(browser, session, args, sink, report, files):
    context = browser.new_context(service_workers="block", timezone_id="Europe/Rome")
    page = context.new_page()
    cdp = context.new_cdp_session(page)
    contexts, states, sources, requests, errors = [], [], [], [], []

    def node(event):
        if event["node"]["nodeType"] == "AudioBufferSource":
            sources.append(now_us())

    def requested(event):
        if event["request"]["url"] != session.origin + "/usb/" + session.name:
            return
        frames = event["initiator"].get("stack", {}).get("callFrames", [])
        if event["type"] != "Fetch" or not frames or frames[0]["url"] != session.origin + "/listen.js":
            errors.append("WAV request did not originate in listen.js")
            return
        requests.append(dict(request_id=event["requestId"], initiator="/listen.js",
                             stack=[frame["functionName"] for frame in frames]))

    def route(request_route):
        try:
            request = request_route.request
            if args.tap and not session.rows and request.url == session.origin + "/lab/playback":
                attach_tap(cdp)
            kind, body = session.respond(request)
            request_route.fulfill(status=200, content_type=kind, body=body, headers={"Cache-Control": "no-store"})
        except (ValueError, BrowserError, OSError, HTTPException) as exc:
            errors.append(str(exc))
            request_route.abort()

    context.route("**/*", route)
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    cdp.on("Network.requestWillBeSent", requested)
    cdp.send("Network.enable")
    cdp.on("WebAudio.audioNodeCreated", node)
    cdp.on("WebAudio.contextCreated", lambda e: contexts.append(e["context"]))
    cdp.on("WebAudio.contextChanged", lambda e: states.append(e["context"]["contextState"]))
    cdp.send("WebAudio.enable")
    page.goto(session.origin + "/", timeout=8000)
    if errors:
        raise ValueError(errors[0])
    state = dict(mmi=True, instance=session.instance, run=session.run or "offline")
    page.evaluate("s => window.labAudio(s)", state)
    page.locator("#listen").click(timeout=3000)
    seconds = args.seconds or (4 if session.run else session.frames / RATE + .5)
    deadline = now_us() + 12_000_000
    while not sources or now_us() < sources[0] + seconds * 1_000_000:
        page.wait_for_timeout(40)
        if errors:
            raise ValueError(errors[0])
        check(not sink.done() and "closed" not in states, "Player or sink stopped early")
        check(sources or now_us() < deadline, "No Web Audio source observed")
        check(len(sources) <= 1, "Discontinuous playback: the player restarted")
    page.evaluate("window.labAudio(null)")
    page.wait_for_timeout(100)
    if errors:
        raise ValueError(errors[0])
    check(session.delivery and len(requests) == 1 and len(session.rows) >= 2 and states == ["running", "closed"],
          "Incomplete player readback or interrupted audio context")
    check(len(contexts) == 1 and contexts[0]["contextType"] == "realtime"
          and contexts[0]["sampleRate"] == RATE, "Expected a single real-time 48 kHz AudioContext")
    session.confirm()
    report.update(chromium=browser.version, context=contexts[0], context_states=states, source_us=sources[0],
                  delivery={**session.delivery, **requests[0]}, playback=session.rows, requested_seconds=seconds)
    if args.tap:
        tap = page.evaluate("window.readTap()")
        raw = base64.b64decode(tap.pop("data"), validate=True)
        samples = np.frombuffer(raw, dtype="<f4")
        report["graph"] = dict(point="GainNode output before destination", **tap)
        if tap["error"]:
            return  # Keep the independent sink evidence. Never join disjoint graph blocks.
        check(tap["rate_hz"] == RATE and len(raw) == tap["frames"] * 8 > 0
              and np.isfinite(samples).all(), "Incomplete graph recording")
        report["graph"]["float_sha256"] = sha256(raw).hexdigest()
        files["graph.f32le"] = raw
        files["graph.wav"] = wav(np.rint(samples * 32768).clip(-32768, 32767).astype("<i2").tobytes())


def capture(session, args, report, files):
    unix_only()
    with tempfile.TemporaryDirectory(dir="/dev/shm", prefix="listen-") as directory:
        root = Path(directory)
        fifo = root / "monitor"
        os.mkfifo(fifo, 0o600)
        config = root / "alsa.conf"
        config.write_text(f'pcm.!default {{ type file slave.pcm {{ type null }} file "{fifo}" format "wav" }}\n')
        # Isolate both the Chromium profile and the audio service. No fallback
        # device is defined and no system or per-user ALSA config is included.
        missing = "unix:path=" + directory + "/absent"
        env = dict(PATH="/usr/bin:/bin", HOME=directory, XDG_RUNTIME_DIR=directory, TMPDIR=directory,
                   DBUS_SESSION_BUS_ADDRESS=missing, DBUS_SYSTEM_BUS_ADDRESS=missing,
                   ALSA_CONFIG_PATH=str(config), PULSE_SERVER="unix:" + directory + "/absent")
        stop = threading.Event()
        with (os.fdopen(os.open(fifo, os.O_RDONLY | os.O_NONBLOCK), "rb") as pipe,
              ThreadPoolExecutor(max_workers=1) as recorder):
            fcntl.fcntl(pipe, fcntl.F_SETPIPE_SZ, 4096)
            sink = recorder.submit(record, pipe.fileno(), stop)
            previous = os.environ.get("TMPDIR")
            os.environ["TMPDIR"] = directory  # The Playwright driver creates the temporary profile.
            try:
                with sync_playwright() as runtime, closing(runtime.chromium.launch(
                        headless=True, env=env, ignore_default_args=["--mute-audio"],
                        args=["--alsa-output-device=default", "--no-proxy-server",
                              "--host-resolver-rules=MAP * ~NOTFOUND"])) as browser:
                    listen(browser, session, args, sink, report, files)
                try:
                    files["sink.wav"], timing = sink.result(timeout=2)
                except TimeoutError as exc:
                    raise ValueError("No complete stream from the private ALSA sink") from exc
            finally:
                stop.set()
                if previous is None:
                    os.environ.pop("TMPDIR", None)
                else:
                    os.environ["TMPDIR"] = previous
        report["sink"] = dict(point="Chromium ALSA file PCM, private FIFO with null slave",
                              format="S16LE stereo", rate_hz=RATE, **timing)


def align(report, files):
    """Compare only the common span, at the two independent single-lag PCM fits."""
    sink, graph = (report[key]["pcm"] for key in ("sink", "graph"))
    first, last = zip(sink["observed"]["reference"], graph["observed"]["reference"])
    start, stop = max(first), min(last)
    check(stop > start, "No common recorded frames")

    def samples(name, lag):
        return np.frombuffer(files[name], dtype="<i2", count=2 * (stop - start),
                             offset=44 + 4 * (start + lag)).reshape(-1, 2)

    output = samples("sink.wav", sink["lag_frames"])
    tapped = samples("graph.wav", graph["lag_frames"])
    delta = np.abs(output.astype(np.int32) - tapped)
    return dict(reference=[start, stop], sink_minus_graph_lag_frames=sink["lag_frames"] - graph["lag_frames"],
                max_abs_delta_s16=delta.max(axis=0).tolist())


def digital_match(reference, recording, result):
    """Compare every aligned stereo sample with Chromium's float32/S16 path at 48 kHz."""
    first, last = result["observed"]["reference"]
    start, stop = result["observed"]["capture"]
    original = pcm._pcm(reference)[first:last].astype(np.float32)
    observed = pcm._pcm(recording)[start:stop]
    check(len(observed) == len(original) > 0, "Inconsistent PCM windows")
    # Signed PCM has asymmetric full scales. The order of float32 operations matters.
    scale = np.where(original > 0, np.float32(32767), np.float32(32768))
    graph = (original * (np.float32(1) / scale)) * np.float32(result["calibrated_gain"])
    expected = np.trunc(graph * scale).clip(-32768, 32767).astype("<i2")
    delta = np.abs(observed.astype(np.int32) - expected)
    return dict(model="Chromium stereo float32 to S16LE", frames=len(observed),
                expected_sha256=sha256(expected).hexdigest(),
                differences=(delta != 0).sum(axis=0).tolist(),
                max_abs_delta=delta.max(axis=0).tolist(), exact=not delta.any())


def audit(args):
    report = dict(passed=False, mode="live" if args.live else "offline", run=args.live,
                  started_utc=datetime.now(UTC).isoformat(), clock="CLOCK_MONOTONIC microseconds",
                  expected=args.expected, graph=None, scope="browser digital output only")
    files = {}
    # Only an explicit LIVE run starts a loopback reader before unix_only().
    with ThreadPoolExecutor(max_workers=1) as reader:
        session = Session(args, reader)
        report.update(instance=session.instance, listen_sha256=sha256(session.script).hexdigest())
        capture(session, args, report, files)
    passed = True
    for point in ("sink", "graph") if args.tap else ("sink",):
        if report[point].get("error"):
            passed = False
            continue
        recording = files[point + ".wav"]
        result = pcm.verify(recording, args.image, expected=args.expected)
        report[point]["pcm"] = result
        if result["passed"]:
            start, stop = result["observed"]["capture"]
            frames = memoryview(recording)[44 + 4 * start:44 + 4 * stop]
            report[point]["observed_pcm_sha256"] = sha256(frames).hexdigest()
            if point == "sink":
                report[point]["digital_match"] = digital_match(session.reference, recording, result)
        passed &= result["passed"]
        if not args.live and args.seconds is None:
            passed &= result.get("coverage") == "track_duration"
    if args.tap and passed:
        report["alignment"] = align(report, files)
    report["passed"] = passed
    if args.archive:
        args.archive.mkdir(mode=0o700)
        report["archive"] = str(args.archive)
        files["report.json"] = (json.dumps(report, indent=2, allow_nan=False) + "\n").encode()
        for name, body in files.items():
            with (args.archive / name).open("xb") as stream:
                stream.write(body)
    return report


INVENTORY = ("ok", "no_asound", "unreadable_inventory", "inconsistent_inventory",
             "too_many_streams", "observer_error")
STATES = dict(enumerate(("unreadable", "unknown", "closed", "open", "setup", "prepared",
                         "running", "xrun", "draining", "paused", "suspended", "disconnected"), -2))
D49_IMAGE = "95974e44d556ca05e6a25d4d1b4f037b46b9eb7e2b8d697ad3e3aaff1f9c4ffb"


def d49_inventory(payload):
    """Decode only the bounded numeric playback schema emitted by d5-pcm.awk."""
    header, *items = payload.split(b" ")
    check(len(items) <= 4 and all(re.fullmatch(rb"-[12]|0|[1-9][0-9]{0,19}", x)
                                for x in payload.replace(b" ", b",").split(b",")), "Invalid numeric field")
    values = list(map(int, header.split(b",")))
    check(len(values) == 4, "Invalid inventory")
    rc, cards, devices, streams = values
    check(0 <= rc <= 5 and -1 <= cards <= 32, "Invalid inventory code or card count")
    result = dict(inventory=INVENTORY[rc], counts=values[1:], streams={})
    if rc:
        if rc == 4:
            check(cards > 0 and 1 <= devices <= 256 and max(5, devices) <= streams <= devices * 256,
                  "Invalid stream overflow")
        else:
            check(devices == streams == -1 and (cards == -1 or rc in (2, 3)), "Invalid failure counts")
        check(not items, "Unexpected stream data")
        return result
    check(cards >= 0 and len(items) == streams, "Missing stream data")
    indices = Counter()
    for item in items:
        fields = list(map(int, item.split(b",")))
        check(len(fields) == 9, "Invalid stream fields")
        card, dev, sub, state, fmt, channels, rate, appl, hw = fields
        check(0 <= card < 32 and 0 <= dev <= 255 and sub == indices[card, dev], "Invalid stream index")
        indices[card, dev] += 1
        check(-2 <= state <= 9 and (state > 0 or fields[4:] == [-1] * 5)
              and fmt in (-1, 1, 2, 3, 4, 5, 6) and -1 <= channels <= 999 and -1 <= rate <= 9999999
              and all(-1 <= v < 2**64 for v in (appl, hw)), "Invalid playback parameters")
        result["streams"][f"{card}.{dev}.{sub}"] = dict(
            state=STATES[state], params=[fmt, channels, rate],
            # Decimal strings keep the full width in JSON consumers, too.
            pointers=[str(v) if v >= 0 else None for v in (appl, hw)])
    check(devices == len(indices) and len({c for c, _ in indices}) <= cards, "Invalid playback counts")
    if not devices:
        result["inventory"] = "no_playback" if cards else "no_cards"
    return result


def d49_json(raw):
    def unique(pairs):
        check(len(dict(pairs)) == len(pairs), "Duplicate metadata key")
        return dict(pairs)
    try:
        obj = json.loads(raw, object_pairs_hook=unique)
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        raise ValueError("Malformed observation metadata") from None
    check(isinstance(obj, dict), "Expected observation metadata")
    return obj


def d49_receipts(data, records, state):
    """Join by slot, physical byte offset and full line length, including CRLF."""
    result = {}
    check(not data or data.endswith(b"\n"), "Truncated receipt")
    boundary = state["started_us"]
    prior = None
    offset = -1
    for raw in data.splitlines():
        row = d49_json(raw)
        check(set(row) == {"i", "offset", "bytes", "previous_us", "host_us"}
              and all(type(v) is int or (k == "previous_us" and v is None)
                      for k, v in row.items()), "Invalid receipt fields")
        i, lo, hi = row["i"], row["previous_us"], row["host_us"]
        check(i in records and row["offset"] > offset and records[i] == (row["offset"], row["bytes"]),
              "Receipt does not match the serial record")
        # Multiple lines can be delivered in one poll, sharing its lower bound.
        check(boundary <= hi <= state["host_us"] and (lo == prior or type(lo) is int and boundary <= lo <= hi),
              "Receipt outside boot or nonmonotone clock")
        prior, boundary, offset = lo, hi, row["offset"]
        result[i] = [lo, hi]
    return result


def d49_windows(samples, receipt_window, begin_us):
    """Never interpolate over an uncertain poll, a missing slot or a stream switch."""
    issues = Counter()
    for n, s in enumerate(samples):
        lo, hi = s["arrival_us"]
        faults = s["faults"] = []
        if lo is None:
            faults.append("unbounded_receipt")
        elif hi - lo >= 500000:
            faults.append("slow_poll")
        if not n and begin_us is not None and lo is not None and lo <= begin_us:
            faults.append("batched_receipt")
        if s["late_cs"] >= 100:
            faults.append("read_crosses_slot")
        if n and lo is not None:
            prev = samples[n - 1]
            last = prev["arrival_us"][1]
            if last is not None:
                # Relative differences only. Neither clock dates a RUDI command on the other.
                skew = (hi - last) - 10000 * (s["hi_cs"] - prev["hi_cs"])
                s["spacing_difference_us"] = skew
                # Even separate polls can drain a delayed serial backlog.
                if lo <= last or abs(skew) >= 500000:
                    reason = "batched_receipt" if lo <= last else "clock_spacing"
                    prev["faults"].append(reason)
                    faults.append(reason)
        s["selected"] = receipt_window is None or (
            lo is not None and receipt_window[0] < lo and hi < receipt_window[1])
    selected = [s for s in samples if s["selected"]]
    drift = None
    if selected and all(s["arrival_us"][1] is not None for s in selected):
        first = selected[0]
        differences = [(s["arrival_us"][1] - first["arrival_us"][1])
                       - (s["hi_cs"] - first["hi_cs"]) * 10000 for s in selected]
        drift = max(differences) - min(differences)
        if drift >= 1000000:
            issues["cumulative_spacing"] += 1
    changes = Counter()
    spans = {}
    for n, s in enumerate(selected):
        issues.update(set(s["faults"]))
        if not n:
            continue
        prev = selected[n - 1]
        a, b = prev["streams"], s["streams"]
        if prev["i"] + 1 != s["i"] or prev["faults"] or s["faults"]:
            changes["discontinuity"] += 1
            continue
        if a.keys() != b.keys() or prev["counts"] != s["counts"]:
            changes["inventory_change"] += 1
            continue
        for key in b:
            left, right = a[key], b[key]
            if left["params"] != right["params"] or left["state"] != right["state"]:
                kind = "state_or_format_change"
            elif None in left["pointers"] + right["pointers"]:
                kind = "missing_pointers"
            else:
                app, hw = (int(y) - int(x) for x, y in zip(left["pointers"], right["pointers"]))
                if min(app, hw) < 0:
                    kind = "reset_or_wrap"
                elif not app or not hw:
                    kind = "application_only" if app else "driver_only" if hw else "stationary"
                elif right["state"] != "running" or min(right["params"]) <= 0:
                    kind = "both_unconfirmed"
                else:
                    kind = "both_running"
            changes[kind] += 1
            runs = spans.setdefault(key, [])
            if runs and runs[-1]["last"] == prev["i"] and runs[-1]["kind"] == kind:
                runs[-1]["last"] = s["i"]
            else:
                runs.append(dict(first=prev["i"], last=s["i"], kind=kind))
    # Confirm one uninterrupted stream over the entire chosen window. A
    # progression elsewhere must not turn a mixed, paused or reset window green.
    active = [k for k, runs in spans.items() if not issues and len(selected) >= 3 and len(runs) == 1
              and runs[0] == dict(first=selected[0]["i"], last=selected[-1]["i"], kind="both_running")]
    return dict(count=len(selected), spacing_range_us=drift, issues=dict(issues), changes=dict(changes), spans=spans,
                advancing=active, inventory=dict(Counter(s["inventory"] for s in selected)),
                states=dict(Counter(v["state"] for s in selected for v in s["streams"].values())))


def d49_audit(root, receipt_window=None):
    """Use only the four saved ARM metadata/log files and the receipt index."""
    def read(name, limit=65536):
        path = root / name
        check(stat.S_ISREG(path.lstat().st_mode), "Expected a regular observation file")
        with path.open("rb") as f:
            raw = f.read(limit + 1)
        check(len(raw) <= limit, "Observation file too large")
        return raw

    check(re.fullmatch(r"A[0-9]{3,5}", root.name) and not root.is_symlink(), "Expected an ARM boot directory")
    state = d49_json(read("status.json"))
    check(state.get("phase") == "closed" and state.get("ready") is False, "Closed ARM boot required")
    provenance = read("boot.json")
    boot = d49_json(provenance)
    check(boot["boot"] == state["boot"] == root.name and boot["supervisor"] == state["supervisor"]
          and type(boot["supervisor"]) is type(state["supervisor"]) is int and boot["supervisor"] > 0
          and boot.get("runtime", "original") == state.get("runtime", "original") in ("original", "rebuilt", "linux")
          and all(type(t) is int for t in (boot["started_us"], state["started_us"], state["host_us"]))
          and 0 < boot["started_us"] <= state["started_us"] <= state["host_us"], "ARM boot mismatch")
    if receipt_window is not None:
        check(state["started_us"] <= receipt_window[0] < receipt_window[1] <= state["host_us"],
              "Expected an increasing receipt window within the closed boot")
    report = dict(mode="guest_playback", boot=root.name, provenance=sha256(provenance).hexdigest(),
                  passed=False, scope="ALSA pointer progression only",
                  pcm_verified=False, track_verified=False, audible_verified=False, receipt_window_us=receipt_window,
                  clock="host CLOCK_MONOTONIC us; guest uptime cs")
    cmd = boot["command"]
    check(isinstance(cmd, list) and all(type(v) is str for v in cmd) and cmd.count("-append") == 1,
          "Missing ARM command line")
    args = cmd[cmd.index("-append") + 1].split()
    overlay = d49_json(read("overlay.json")) if (root / "overlay.json").exists() else {}
    if not any(a.startswith("d5_pcm=") for a in args) and not overlay.get("trace_pcm"):
        check(not (root / "pcm-arrivals.jsonl").exists() and b"D49P" not in read("mmi.log", 16 << 20),
              "Unexpected playback records")
        return dict(report, status="not_requested")
    required = ("rdinit=/d5-boot", "mmi_profile=usb", "mmi_mode=MMI-Paired", "d5_pcm=1")
    check(all([a for a in args if a.partition("=")[0] == v.partition("=")[0]] == [v] for v in required)
          and not any(a.startswith("d5_startup=") for a in args) and not overlay.get("trace_startup")
          and [a for a in args if a.startswith("d5_trace=")] in ([], ["d5_trace=1"])
          and cmd.count("-initrd") == 1 and Path(cmd[cmd.index("-initrd") + 1]).name == "radio-d5.cpio"
          and overlay.get("trace_pcm") is True and overlay.get("size") == 1527073280
          and overlay.get("source_sha256") == "b73253e2ae054a04cfda8c927f17d082524d73564e4c1d1ed0279fd0b9c18370"
          and overlay.get("files") == {"d5-boot": 7735, "d5-filter.awk": 3327, "d5-pcm.awk": 2602}
          and overlay.get("segments") == 8
          and boot["sha256"]["radio-d5.cpio"] == overlay["sha256"] == D49_IMAGE, "D49 profile mismatch")
    raw = read("mmi.log", 16 << 20)
    data = read("pcm-arrivals.jsonl") if (root / "pcm-arrivals.jsonl").exists() else b""
    report.update(log_sha256=sha256(raw).hexdigest(), arrivals_sha256=sha256(data).hexdigest())
    d5 = registration.d5_report(raw.decode("ascii", "replace"), "1" if "d5_trace=1" in args else None)
    report["d5"] = d5["status"]
    if d5["status"] != "observed":
        return dict(report, status="missing_or_incomplete_d5")
    start = d5["t0_cs"] + 66000
    stop = start + 9000
    report.update(start_cs=start, stop_cs=stop)
    records, samples = {}, []
    end = None
    last = d5["end_cs"]
    for match in re.finditer(rb"^.*D49P.*(?:\n|\Z)", raw, re.MULTILINE):
        line = match[0]
        check(len(line) <= 512 and line.endswith(b"\n") and end is None, "Truncated or unexpected D49P record")
        fields = line.removesuffix(b"\n").removesuffix(b"\r")
        if not records:
            check(fields == f"D49P B start={start} stop={stop} period=100".encode()
                  and match.start() > raw.rfind(b"D5v1 E "), "Wrong D49P origin or window")
            i = -1
        elif row := re.fullmatch(rb"D49P S i=([1-8]?\d) lo=(\d+) hi=(\d+) v=(.+)", fields):
            i, lo, hi = map(int, row.groups()[:3])
            target = start + i * 100
            check((not samples or samples[-1]["i"] < i) and target <= lo < target + 100
                  and last <= lo <= hi < stop, "Out-of-order slot or invalid guest clock")
            samples.append(dict(i=i, lo_cs=lo, hi_cs=hi, late_cs=hi - target, **d49_inventory(row[4])))
            last = hi
        else:
            row = re.fullmatch(rb"D49P E t=(\d+) sent=(\d+) missed=(\d+) rc=([012])", fields)
            check(row, "Malformed D49P record")
            t, sent, missed, rc = map(int, row.groups())
            terminal_slot = samples and samples[-1]["i"] == 89
            check(sent == len(samples) and sent + missed == 90 and (rc == 2 or t >= last)
                  and ((not rc and t == last) if terminal_slot else (rc or t >= stop)),
                  "Inconsistent D49P totals or end clock")
            end = dict(t_cs=t, sent=sent, missed=missed, rc=rc)
            i = -2
        records[i] = (match.start(), len(line))
    receipts = d49_receipts(data, records, state)
    for s in samples:
        s["arrival_us"] = receipts.get(s["i"], [None, None])
    window = d49_windows(samples, receipt_window, receipts.get(-1, [None, None])[1])
    report.update(end=end, samples=samples, window=window, missing_slots=sorted(set(range(90)) - records.keys()),
                  missing_receipts=sorted(records.keys() - receipts.keys()))
    if not records:
        status = "absent"
    elif not end:
        status = "incomplete"
    elif end["rc"]:
        status = "sleep_failure" if end["rc"] == 1 else "clock_failure"
    elif end["missed"] or report["missing_receipts"]:
        status = "missing_slots_or_receipts"
    elif window["count"] < 3 or window["issues"]:
        status = "uncertain_window"
    elif window["advancing"]:
        status = "paired_pointers_advanced"
        report["passed"] = True
    else:
        status = "no_confirmed_progression"
    return dict(report, status=status)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                     allow_abbrev=False)
    parser.add_argument("--trace-pcm", type=Path, metavar="ARM_DIR", help="Read closed D49P records only")
    parser.add_argument("--arrival-us", nargs=2, type=int, metavar=("BEGIN", "END"),
                        help="Require complete D49P receipt brackets strictly inside this host interval")
    parser.add_argument("--image", type=Path,
                        help="Paired media.img for fixture and verification")
    parser.add_argument("--live", metavar="RUN", help="Observe an active Linux run via the local viewer")
    parser.add_argument("--expected", choices=pcm.WAV_SHA256, help="Track to require (default TRACK07.WAV)")
    parser.add_argument("--seconds", type=float,
                        help="Observe 3 to 20 s after source creation (full file offline, 4 s live)")
    parser.add_argument("--tap", action="store_true", help="Also measure the graph before the destination")
    parser.add_argument("--archive", type=Path, metavar="NEW_DIR", help="Keep private WAVs and report outside Git")
    args = parser.parse_args()
    if args.trace_pcm is not None:
        if args.tap or any(v is not None for v in (args.image, args.expected, args.live, args.seconds, args.archive)):
            parser.error("--trace-pcm excludes all Chromium measurement options")
        try:
            report = d49_audit(args.trace_pcm, args.arrival_us)
        except (ValueError, OSError, TypeError, KeyError, IndexError) as exc:
            message = str(exc) if type(exc) is ValueError else "Missing or malformed ARM files"
            print(json.dumps(dict(mode="guest_playback", passed=False, status="invalid", error=message)))
            return 2
        print(json.dumps(report, indent=2, allow_nan=False))
        return 0 if report["passed"] else 1
    if args.arrival_us:
        parser.error("--arrival-us requires --trace-pcm")
    args.image = args.image or pcm.IMAGE
    args.expected = args.expected or "TRACK07.WAV"
    if args.live is not None and not re.fullmatch(r"L[0-9]{3,5}", args.live):
        parser.error("--live requires a Linux run such as L123")
    if args.seconds is not None and not 3 <= args.seconds <= 20:
        parser.error("--seconds must be between 3 and 20")
    os.umask(0o077)
    try:
        if args.archive:
            check(not os.path.lexists(args.archive), "Archive must be a new directory")
            args.archive = args.archive.resolve()
            check(args.archive.parent.is_dir() and not any((p / ".git").exists() for p in args.archive.parents),
                  "Archive parent must exist outside Git")
        report = audit(args)
    except (ValueError, OSError, HTTPException, BrowserError) as exc:
        print(json.dumps(dict(passed=False, error=str(exc)), allow_nan=False))
        return 2
    print(json.dumps(report, indent=2, allow_nan=False))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
