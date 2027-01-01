"""Read a fresh, matching pair from live.hub for the offline viewer."""
from dataclasses import dataclass
from pathlib import Path
import zlib

import numpy as np

if __package__ == "live":
    from video.ring import SourceRing, now_us
else:
    from ..video.ring import SourceRing, now_us
from . import render

MAX_AGE_US = 250_000


@dataclass(frozen=True, slots=True)
class Pair:
    number: int
    sample_us: int
    crc32: int
    cluster: np.ndarray
    central: np.ndarray

    def cluster_tile(self) -> bytes:
        """Fit 16:9 inside the unshaded central 496 columns of the 539x384 BGR24 tile."""
        tile = np.zeros((384, 539, 4), dtype=np.uint8)
        render.place(self.cluster, (0, 0, 1280, 720), tile, (21, 52, 496, 279))
        return tile[:, :, :3].tobytes()


class PairReader:
    """Consume the latest common sequence, leaving both producer rings untouched."""

    def __init__(self, path):
        self.path = Path(path)
        self.rings = None
        self.blocked = self.last = 0
        render.library()  # Compile before sampling the first tile.

    def read(self, *, parked=False, repeat=False) -> Pair | None:
        # The producer creates this file after both ring headers are complete.
        if not (self.path / "frames.jsonl").is_file():
            return None
        if self.rings is None:
            rings = tuple(SourceRing(self.path / name) for name in ("cluster", "central"))
            if any((r.width, r.height, r.slots) != (1280, 720, 4) or r.fps not in (30, 60)
                   for r in rings) or rings[0].fps != rings[1].fps:
                raise ValueError("Expected a matching pair of live.hub rings")
            self.rings = rings
        heads = [int(r.head[0]) for r in self.rings]
        if parked is not True:
            self.blocked = max(self.blocked, *heads)
            return None
        number = min(heads)
        if (number <= self.blocked or number < self.last
                or (number == self.last and not repeat) or max(heads) - number > 1):
            return None
        left, right = (r.read(number) for r in self.rings)
        if left is None or right is None or left[:2] != right[:2]:
            return None
        stamp, crc, cluster = left
        central = right[2]
        if (zlib.crc32(cluster) != crc or not np.array_equal(cluster, central)
                or not 0 <= now_us() - stamp <= MAX_AGE_US):
            return None
        cluster.flags.writeable = central.flags.writeable = False
        self.last = number
        return Pair(number, stamp, crc, cluster, central)
