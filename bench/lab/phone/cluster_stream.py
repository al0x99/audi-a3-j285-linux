"""Send pictures to the CSI input of the emulated J285, with the two annotation rows it expects.

The raster is SIMULATED, it comes from the synthetic phone. The first annotation
row names the context that the picture belongs to and is written here in the layout
recorded from the P3853 cluster page. The second row is produced by the original
display manager routine through mmi_j285_fpk.Compositor, as in the paired bench.
"""
import json
import os
import struct
import time
import zlib

import numpy as np

from bench import LINUX
import display_routine  # noqa: F401  replaces the wall clock limit of fpk.execute
import mmi_j285_fpk as fpk

from .kombi import INSTRUMENTS, now_us
from .ring import Ring

WIDTH, HEIGHT = 1920, 720
RASTER = WIDTH * HEIGHT * 4


def annotation(counter, context, view, focus, stamp_ms, grid=1):
    text = (f"V2-0-{stamp_ms}|{context}-0-{grid}-{context}-{view or 1}-{focus}-0-0-0-0|").encode()
    row = b"A\x00\x02" + bytes((counter & 255,)) + struct.pack("<HBBHB", len(text) + 3, 1, 0, len(text), 1) + text
    return row.ljust(fpk.SURFACE, b"\0")


class ClusterStream:
    def __init__(self, root, output, head_unit):
        fpk.MANAGER = LINUX / "assets/mcp_displaymanager"
        self.compositor = fpk.Compositor()
        self.root, self.output, self.head_unit = root, output, head_unit
        self.ring = Ring(root / "csi-ring") if (root / "csi-ring").exists() else None
        self.sequence = self.video_id = self.crc = self.late = 0
        self.band = None
        self.counter, self.key, self.row = 5, None, None
        self.events = []

    def raster(self, pixels):
        """Publish one BGRX image. QEMU reads the slot that matches the parity of its number."""
        if len(pixels) != RASTER:
            raise ValueError("Expected a 1920x720 BGRX image")
        if self.ring:
            source = np.frombuffer(pixels, np.uint8).reshape(HEIGHT, WIDTH, 4)
            self.video_id = self.ring.raster(lambda target: np.copyto(target, source))
            self.crc = self.ring.crc
            return self.video_id
        self.video_id += 1
        self.crc = zlib.crc32(pixels)
        temp = self.root / "csi-video.tmp"
        with temp.open("wb") as stream:
            stream.write(struct.pack("<II", self.video_id, self.crc))
            stream.write(pixels)
        temp.replace(self.root / f"csi-video-{self.video_id & 1}.bin")
        return self.video_id

    def compose(self):
        try:
            self.band, _ = self.compositor.compose(self.row)
        except ValueError:                   # Instruction limit or guard timer, see display_routine
            self.compositor = fpk.Compositor()
            self.late += 1
            if self.band is None:
                self.band, _ = self.compositor.compose(self.row)
        return self.band

    def send(self, video=True, *, permit=None, **details):
        """One packet: annotation rows plus the reference to the current raster."""
        state = self.head_unit.snapshot()
        key = state["context"], state["view"], 2 if state["focus"] == 8 else state["focus"]
        if key != self.key:
            # A timeout may reuse the previous band only while the HMI row is identical.
            self.band = None
            self.key, self.counter = key, self.counter + 1
            map_view = key[0] & 0xf0 == 0x10 and os.environ.get("A3_MAP_GRID") == "0"
            self.row = annotation(self.counter, *key, stamp_ms=int(time.time() * 1000), grid=int(not map_view))
        band = self.compose()
        shown = video and self.video_id and state["context"] != INSTRUMENTS
        if shown and permit is not None:
            shown = permit()
        self.sequence += 1
        stamp = now_us()
        crc = zlib.crc32(band)
        if self.ring:
            self.ring.frame(self.sequence, stamp, band, shown)
        else:
            reference = struct.pack("<II", self.video_id, self.crc) if shown else bytes(8)
            packet = struct.pack("<8sIIQ", b"J285CSI2", self.sequence, crc, stamp) + band + reference
            temp = self.root / "csi.tmp"
            temp.write_bytes(packet)
            temp.replace(self.root / "csi.bin")
        sent = now_us()
        self.events.append(dict(source="SIMULATED", frame=self.sequence, host_us=stamp, context=key[0],
                                sent_us=sent, crc32=crc, video_crc32=self.crc if shown else 0,
                                video_id=self.video_id if shown else 0, **details))

    def close(self):
        # K28 reserves cluster-source.json for the original P3853 publisher.
        (self.output / "phone-source.json").write_text(json.dumps(self.events) + "\n")
