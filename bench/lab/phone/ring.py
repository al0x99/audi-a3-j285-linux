"""Shared memory between the video source and the emulated CSI receiver (x-csi-ring).

The layout is the one of IpuRing in mmi_ipu.c. A guard is odd while its record changes.
The source never waits. The receiver takes the newest frame when the guest has a free buffer.
"""
import mmap
import os
import struct
import zlib

import numpy as np

WIDTH, HEIGHT = 1920, 720
FRAMES, FRAME, RASTERS, PIXELS = 8, 16384, 4, WIDTH * HEIGHT * 4
RASTER = 4096 + PIXELS
BYTES = 4096 + FRAMES * FRAME + RASTERS * RASTER


def create(path):
    """Prepare the file before QEMU starts. Both sides map it afterwards."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "r+b") as stream:
        stream.truncate(BYTES)
        stream.write(struct.pack("<8sIIQ", b"J285RNG1", FRAMES, RASTERS, 0))


class Ring:
    def __init__(self, path):
        with open(path, "r+b") as stream:
            self.map = mmap.mmap(stream.fileno(), BYTES)
        if self.map[:8] != b"J285RNG1":
            raise ValueError("Unknown CSI ring")
        self.words = np.frombuffer(self.map, np.uint32)
        self.head = np.frombuffer(self.map, np.uint64, 1, 16)
        self.raster_id, self.crc = 0, 0

    def raster(self, paint):
        """Let paint(pixels) fill the next raster in place. It must write all 720 rows."""
        number = self.raster_id + 1
        at = 4096 + FRAMES * FRAME + number % RASTERS * RASTER
        guard = at // 4
        self.words[guard] += 1
        pixels = np.frombuffer(self.map, np.uint8, PIXELS, at + 4096)
        paint(pixels.reshape(HEIGHT, WIDTH, 4))
        crc = zlib.crc32(pixels)
        self.words[guard + 1] = number
        self.words[guard] += 1
        self.raster_id, self.crc = number, crc
        return number

    def frame(self, sequence, issued_us, band, video):
        """Publish one frame: two annotation rows and the current raster, or black."""
        at = 4096 + sequence % FRAMES * FRAME
        guard = at // 4
        self.words[guard] += 1
        self.map[at + 4:at + 32 + len(band)] = struct.pack(
            "<IQIIII", sequence, issued_us, zlib.crc32(band), *((self.raster_id, self.crc) if video else (0, 0)), 0) + band
        self.words[guard] += 1
        self.head[0] = sequence
