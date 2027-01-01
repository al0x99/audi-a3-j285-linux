#!/usr/bin/env bash
# Run from the Linux lab root, using VC1's local ring format.
set -euo pipefail
export PYTHONPATH="lab${PYTHONPATH:+:$PYTHONPATH}"
export OPENBLAS_NUM_THREADS=1
export PYTHONDONTWRITEBYTECODE=1
py=.local-mmi/linux/venv/bin/python
if [[ ${1:-} == --verify ]]; then
    out=${2:?Missing proof directory}
else
    movie=${1:?Usage: proof.sh MOVIE}
    out=$(mktemp -d /dev/shm/vc4-proof.XXXXXXXX)
    echo "$out"
    "$py" -m live.present auto --start 13 --frames 780 --out "$out/auto"
    "$py" -m live.present rear --start 24 --frames 90 --dump --out "$out/rear"
    "$py" -m live.present file --input "$movie" --audio --frames 120 --fps 60 --dump --out "$out/file"
fi
for source in rear file; do
    cmp "$out/$source/cluster.bgrx" "$out/$source/central.bgrx"
done
"$py" - "$out" <<'PY'
import json
from pathlib import Path
import sys
import tempfile
import zlib

import numpy as np

from live.feed import MAX_AGE_US, PairReader
from video.ring import SourceRing, now_us

root = Path(sys.argv[1])
for name, frames, fps in (("auto", 780, 30), ("rear", 90, 30), ("file", 120, 60)):
    path = root / name
    report = json.loads((path / "present.json").read_text())
    events = [json.loads(line) for line in (path / "frames.jsonl").read_text().splitlines()]
    shown = [json.loads(line) for line in (path / "present.jsonl").read_text().splitlines()]
    assert len(events) == len(shown) == report["verified"] == frames
    for event, output in zip(events, shown):
        assert all(event[field] == output[field] for field in ("n", "due_us", "sample_us", "crc32"))
    assert (path / "audio.s16le").stat().st_size == frames * 48000 // fps * 4
    assert report["peak"] > 0 and report["changed"] > 1
    if name == "auto":
        edges = [i for i, row in enumerate(events) if not i or
                 (row["gear"], row["camera"]) != (events[i-1]["gear"], events[i-1]["camera"])]
        assert [(events[i]["gear"], events[i]["camera"]) for i in edges] == [
            ("D", False), ("R", True), ("D", True), ("D", False)]
        _, reverse, drive, off = edges
        hold = events[off]["world_ms"] - events[drive]["world_ms"]
        assert 660 <= hold <= 735
        print("SIMULATO", [i + 1 for i in edges], "hold_ms", hold,
              "R_to_buffers_us", max(shown[reverse]["done_us"].values()) - events[reverse]["sample_us"])
    else:
        with (path / "cluster.bgrx").open("rb") as stream:
            for event in events:
                frame = stream.read(1280 * 720 * 4)
                assert len(frame) == 1280 * 720 * 4 and zlib.crc32(frame) == event["crc32"]
            assert not stream.read(1)

# Feed real VC1 rings with a flat colour to verify both the gate and the exact BGR24 bounds.
with tempfile.TemporaryDirectory(dir="/dev/shm") as tmp:
    path = Path(tmp)
    reader = PairReader(path)
    left, right = [SourceRing(path / name, (4, 1280, 720, 30)) for name in ("cluster", "central")]
    (path / "frames.jsonl").touch()
    image = np.full((720, 1280, 4), (24, 48, 96, 0), np.uint8)
    for age, parked, same in [(0, None, True), (MAX_AGE_US + 1, True, True), (0, True, False), (0, True, True)]:
        stamp = now_us() - age
        left.write(image, stamp)
        right.write(image if same else np.zeros_like(image), stamp)
        pair = reader.read(parked=parked)
        if parked is None or age or not same:
            assert pair is None and reader.read(parked=True, repeat=True) is None
    assert pair.number == 4 and reader.read(parked=True) is None
    assert reader.read(parked=True, repeat=True).number == 4
    tile = np.frombuffer(pair.cluster_tile(), np.uint8).reshape(384, 539, 3)
    assert np.all(tile[52:331, 21:517] == (24, 48, 96)) and np.count_nonzero(tile) == 496 * 279 * 3
    print("Paired feed, parking, freshness and BGR24 bounds verified")
PY
