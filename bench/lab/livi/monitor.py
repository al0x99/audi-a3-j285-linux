"""Forward the private lab null sink to local listeners. No input device is opened."""
import json
import os
import signal
import socket
import subprocess as sp
import sys
import time
import wave
from contextlib import ExitStack

from .cluster import private_container, require
from .drive_tail import MAX_ROAD_SECONDS
from .windows import LIVE, EVIDENCE, atomic, encode

RATE = 48000
CHUNK = RATE // 50 * 4
TAP = LIVE / "monitor.sock"


def relay():
    private_container()
    require(os.environ["PULSE_SERVER"] == "unix:/tmp/audio/pulse/native", "Unexpected server")
    sources = json.loads(sp.check_output(["pactl", "--format=json", "list", "sources"], timeout=4))
    require([s["name"] for s in sources] == ["audi.monitor"], "Expected the private monitor only")
    with ExitStack() as stack:
        listener = stack.enter_context(socket.socket(socket.AF_UNIX))
        listener.bind(str(TAP))
        stack.callback(TAP.unlink, missing_ok=True)
        listener.listen(4)
        listener.setblocking(False)
        proc = stack.enter_context(sp.Popen([
            "parec", "--device=audi.monitor", "--format=s16le", "--channels=2", "--rate=48000",
            "--latency-msec=20", "--raw"], stdout=sp.PIPE))
        stack.callback(proc.terminate)
        record = os.environ.get("A3_RECORD") == "1"
        seconds = int(os.environ.get("A3_AUDIO_SECONDS", "120"))
        require(0 < seconds <= MAX_ROAD_SECONDS, "Invalid monitor budget")
        if record:
            sink = stack.enter_context(wave.open(str(EVIDENCE / "audi.wav"), "wb"))
            sink.setparams((2, 2, RATE, 0, "NONE", "not compressed"))
        log = stack.enter_context((EVIDENCE / "audio.jsonl").open("xb", buffering=0))
        clients = set()
        stack.callback(lambda: [client.close() for client in clients])
        count = nonzero = disconnected = 0
        previous = peak_gap = peak_read = peak_packet = last_join = 0
        while True:
            before = time.monotonic_ns()
            data = proc.stdout.read(CHUNK)
            stamp = time.monotonic_ns()
            require(len(data) == CHUNK, "Short monitor read")
            if previous and stamp - previous > peak_gap:
                peak_gap, peak_read, peak_packet = stamp - previous, stamp - before, count + 1
            previous = stamp
            try:
                client, _ = listener.accept()
                if len(clients) < 4:
                    client.setblocking(False)
                    clients.add(client)
                    last_join = count + 1
                else:
                    client.close()
            except BlockingIOError:
                pass
            for client in clients.copy():
                try:
                    client.sendall(data)
                except OSError:
                    disconnected += 1
                    clients.remove(client)
                    client.close()
            count += 1
            if data.count(0) != len(data):
                nonzero += 1
            if record and count <= seconds * 50:
                sink.writeframesraw(data)
            if count == 1 or count % 25 == 0:
                info = encode(dict(ns=stamp, packets=count, rate=RATE, frames=count*CHUNK//4,
                                   peak_gap_us=peak_gap//1000, read_at_peak_us=peak_read//1000,
                                   peak_gap_packet=peak_packet, last_join_packet=last_join,
                                   nonzero=nonzero, connections=len(clients), closed=disconnected))
                atomic(LIVE / "audio.json", info)
                log.write(info)
                peak_gap = peak_read = peak_packet = 0


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    relay()
