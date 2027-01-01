"""Read VC1 rings in a separate process and present to clocked, headless output buffers."""
from contextlib import ExitStack
import json
import subprocess
import sys
import time
import zlib

import numpy as np
if __package__ == "live":
    from video.ring import PcmRing, RATE, SourceRing, now_us
else:
    from ..video.ring import PcmRing, RATE, SourceRing, now_us
from .hub import H, W, parse_args


def wait_for(predicate, producer):
    deadline = now_us() + 60_000_000
    while not (value := predicate()):
        if producer.poll() is not None:
            value = predicate()
            if value:
                return value
            raise RuntimeError("Producer ended early")
        if now_us() > deadline:
            raise TimeoutError("No frame within 60 seconds")
        time.sleep(.0005)
    return value


def present(args, producer, stack):
    path = args.out
    wait_for((path / "frames.jsonl").exists, producer)
    events = stack.enter_context((path / "present.jsonl").open("x"))
    targets = ("cluster", "central") if args.target == "both" else (args.target,)
    rings = {name: SourceRing(path / name) for name in targets}
    buffers = {name: np.empty((H, W, 4), np.uint8) for name in targets}
    outputs = {name: stack.enter_context((path / (name + ".bgrx")).open("xb"))
               for name in targets if args.dump}
    audio = PcmRing(path / "pcm-ring")
    pcm = stack.enter_context((path / "audio.s16le").open("xb"))
    delay, lateness, skew = [], [], []
    previous = None
    changes = peak = 0
    count = RATE // args.fps
    for i in range(args.frames):
        wait_for(lambda: int(audio.head[0]) >= (i + 1) * count, producer)
        due = audio.time_of(i * count)
        reference = None
        frames = {}
        for name, ring in rings.items():
            entry = ring.read(i + 1)
            if entry is None:
                raise RuntimeError(f"{name} lost frame {i + 1}")
            sample, crc, image = entry
            if reference is None:
                reference = sample, crc
            if reference != (sample, crc) or zlib.crc32(image) != crc:
                raise ValueError(f"{name} corrupt frame {i + 1}")
            frames[name] = image
        start, sound = audio.read(i * count, count)
        if start != i * count or len(sound) != count:
            raise RuntimeError(f"PCM gap at {i + 1}")
        peak = max(peak, int(np.max(np.abs(sound.astype(np.int32)))))
        changes += crc != previous
        previous = crc
        time.sleep(max(0, due - now_us()) / 1e6)
        done = {}
        for name, buffer in buffers.items():
            np.copyto(buffer, frames[name])
            done[name] = now_us()
        for name, stream in outputs.items():
            stream.write(buffers[name])
        pcm.write(sound)
        delay.append(max(done.values()) - sample)
        skew.append(max(done.values()) - min(done.values()))
        lateness.append(max(done.values()) - due)
        print(json.dumps(dict(n=i+1, due_us=due, sample_us=sample, done_us=done, crc32=crc)), file=events)
    if producer.wait(timeout=15):
        raise RuntimeError("Producer failed")
    summary = dict(verified=args.frames, changed=changes, peak=peak, pcm_samples=args.frames * count,
                   p95_delay_us=int(np.percentile(delay, 95)), p95_late_us=int(np.percentile(lateness, 95)),
                   max_skew_us=max(skew), late_periods=sum(t > 1e6 / args.fps for t in lateness))
    (path / "present.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary), file=sys.stderr)


if __name__ == "__main__":
    options = parse_args(presenter=True)
    if options.out.exists() or options.stdout:
        raise SystemExit("Usare una cartella nuova e omettere --stdout")
    flags = [flag for flag in sys.argv[1:] if flag != "--dump"]
    with ExitStack() as resources:
        child = resources.enter_context(subprocess.Popen([sys.executable, "-m", f"{__package__}.hub", *flags]))
        try:
            present(options, child, resources)
        finally:
            if child.poll() is None:
                child.terminate()
