#!/usr/bin/env python3
"""Run the verified Linux J285 configuration against the private P3853 UART."""

import json
import os
import selectors
import signal
import socket
import subprocess
from threading import Thread
import time

import mmi_j285_board as board
from mmi_j285_lab import build_probe, csi_packet, mono_us


def forward(listener, upstream, work):
    with listener.accept()[0] as j285, socket.socket(socket.AF_UNIX) as mmi:
        mmi.connect(str(upstream))
        with selectors.DefaultSelector() as selector:
            selector.register(j285, selectors.EVENT_READ, (mmi, 0))
            selector.register(mmi, selectors.EVENT_READ, (j285, 1))
            streams = [board.KombiStream(2), board.KombiStream(3)]
            counts = [0, 0]
            last_report = 0.0
            while True:
                for key, _ in selector.select(timeout=1):
                    target, direction = key.data
                    payload = key.fileobj.recv(65536)
                    if not payload:
                        return
                    target.sendall(payload)
                    counts[direction] += len(payload)
                    streams[direction].feed(payload, time.monotonic())
                now = time.monotonic()
                if now - last_report >= 1:
                    state = {
                        name: dict(bytes=count, heartbeats=stream.beats,
                                   display_status=stream.displays, ack=stream.ack, sync=stream.sync)
                        for name, count, stream in zip(("J285", "P3853"), counts, streams)
                    }
                    snapshot = work / "fpk.json.tmp"
                    snapshot.write_text(json.dumps(state) + "\n")
                    snapshot.replace(work / "fpk.json")
                    last_report = now


def keep_log_window(work, released):
    chunk = 8 << 20
    for name in ("qemu.log", "console", "trace", "lifecycle.trace", "matches"):
        path = work / name
        if not path.exists():
            continue
        end = (path.stat().st_size // chunk - 1) * chunk
        start = released.get(name, chunk)
        if end > start:
            subprocess.run(
                ["fallocate", "--punch-hole", "--keep-size", "--offset", str(start),
                 "--length", str(end - start), path],
                check=True,
            )
            released[name] = end


def main():
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    os.umask(0o077)
    work = board.LOCAL / "j285/live-linux"
    upstream = board.LOCAL / "media-live/fpk.sock"
    if not upstream.is_socket():
        raise RuntimeError("Start the private P3853 media guest first")
    reports = board.LOCAL / "j285/research-0088/runs"
    black_csi = os.environ.get("J285_LIVE_CSI") == "black"
    profile = "LinuxK28BlackCSIEU" if black_csi else "LinuxK28P100Devices"
    args = json.loads((reports / profile / "run.json").read_text())["command"]
    p100 = json.loads((reports / "P100/run.json").read_text())["command"]
    gpu_index, = (i for i, arg in enumerate(args) if arg.startswith("apollo-500,"))
    args[gpu_index], = (arg for arg in p100 if arg.startswith("apollo-500,"))
    work.mkdir(mode=0o700)
    preparation = board.board(work, paired=True)
    board.wire_companion(work, preparation, graphics=True, audio=True, spi_test=True, video_test=True)
    build_probe(work)
    args[args.index("file,id=apl0,path=from-j285")] = "socket,id=apl0,path=fpk.sock"
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(work / "fpk.sock"))
        listener.listen(1)
        relay = Thread(target=forward, args=(listener, upstream, work), daemon=True)
        relay.start()
        with board.running(args, work, work / "qemu.log", capture_stderr=True) as j285:
            print(f"J285 PID {j285.pid}", flush=True)
            if not board.load_stage(work, j285):
                raise RuntimeError("J285 failed to load STAGE2")
            print("J285 STAGE2 reached", flush=True)
            board.set_chaining(work, False)
            with board.ethernet_guest(work, j285) as sam:
                print(f"SAMV71 PID {sam.pid}", flush=True)
                if not board.display_starting(work, j285):
                    raise RuntimeError("J285 failed to initialize its display")
                board.set_chaining(work, True)
                released = {}
                pixels = bytes(15360)
                frame = 0
                next_trim = 0
                while j285.poll() is None and sam.poll() is None and relay.is_alive():
                    now = time.monotonic()
                    if now >= next_trim:
                        keep_log_window(work, released)
                        next_trim = now + 1
                    if black_csi:
                        frame += 1
                        packet = work / "csi.tmp"
                        packet.write_bytes(csi_packet(frame, mono_us(), pixels))
                        packet.replace(work / "csi.bin")
                    time.sleep(0.08 if black_csi else 1)
                raise RuntimeError("A J285 guest or the FPK relay exited")


if __name__ == "__main__":
    main()
