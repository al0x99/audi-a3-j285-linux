"""Shared memory of the video group: pictures of a live source and PCM sound.

Same style as lab/bus.py and lab/phone/ring.py. One writer, any number of readers, nobody waits.
Times are CLOCK_MONOTONIC in microseconds. The number of a record is written last.
"""
import mmap
import os
import struct
import time
import zlib

import numpy as np

PAGE = 4096
RATE, CHANNELS = 48000, 2


def now_us():
    return time.monotonic_ns() // 1000


def _open(path, size=None):
    """Create the file with size, or map an existing one."""
    flags = os.O_RDWR | os.O_NOFOLLOW | (os.O_CREAT | os.O_EXCL if size else 0)
    fd = os.open(path, flags, 0o600)
    try:
        if size:
            os.posix_fallocate(fd, 0, size)
        return mmap.mmap(fd, os.fstat(fd).st_size)
    finally:
        os.close(fd)


class SourceRing:
    """BGRX pictures of fixed size from another process, magic LABVID01."""

    HEAD = struct.Struct("<8sIIII")

    def __init__(self, path, create=None):
        """create = slots, width, height, frames per second."""
        if create:
            slots, width, height, fps = create
            self.map = _open(path, PAGE + slots * (PAGE + width * height * 4))
            self.HEAD.pack_into(self.map, 0, b"LABVID01", slots, width, height, round(fps * 1000))
        else:
            self.map = _open(path)
        magic, self.slots, self.width, self.height, rate = self.HEAD.unpack_from(self.map)
        if magic != b"LABVID01":
            raise ValueError("Not a LABVID01 ring")
        self.fps, self.size = rate / 1000, self.width * self.height * 4
        self.head = np.frombuffer(self.map, np.uint64, 1, 24)

    def _slot(self, number):
        return PAGE + number % self.slots * (PAGE + self.size)

    def write(self, pixels, sample_us=None):
        number, at = int(self.head[0]) + 1, self._slot(int(self.head[0]) + 1)
        struct.pack_into("<Q", self.map, at, 0)
        target = np.frombuffer(self.map, np.uint8, self.size, at + PAGE)
        target[:] = np.frombuffer(pixels, np.uint8)
        struct.pack_into("<QI", self.map, at + 8, sample_us or now_us(), zlib.crc32(target))
        struct.pack_into("<Q", self.map, at, number)
        self.head[0] = number
        return number

    def read(self, number):
        """Return sample time, checksum and a copy of the picture, or None when it was overwritten."""
        at = self._slot(number)
        if struct.unpack_from("<Q", self.map, at)[0] != number:
            return None
        sample_us, crc = struct.unpack_from("<QI", self.map, at + 8)
        pixels = np.frombuffer(self.map, np.uint8, self.size, at + PAGE).copy()
        if struct.unpack_from("<Q", self.map, at)[0] != number:
            return None
        return sample_us, crc, pixels.reshape(self.height, self.width, 4)


class PcmRing:
    """Stereo sound at 48 kHz, magic LABPCM01. Silence is written too, so sound time never jumps."""

    def __init__(self, path, create=False, capacity=1 << 18):
        self.map = _open(path, PAGE + capacity * CHANNELS * 2 if create else None)
        if create:
            struct.pack_into("<8sIIII", self.map, 0, b"LABPCM01", RATE, CHANNELS, capacity, 0)
        magic, rate, channels, self.capacity, _ = struct.unpack_from("<8sIIII", self.map)
        if (magic, rate, channels) != (b"LABPCM01", RATE, CHANNELS):
            raise ValueError("Not a LABPCM01 ring")
        self.head = np.frombuffer(self.map, np.uint64, 1, 24)
        self.data = np.frombuffer(self.map, np.int16, self.capacity * CHANNELS, PAGE).reshape(-1, CHANNELS)

    @property
    def anchor(self):
        """Sample number and the moment at which it is heard."""
        return struct.unpack_from("<QQ", self.map, 32)

    @anchor.setter
    def anchor(self, value):
        struct.pack_into("<QQ", self.map, 32, *value)

    def time_of(self, sample):
        number, us = self.anchor
        return us + (sample - number) * 1_000_000 // RATE

    def write(self, samples):
        """Append an int16 array of shape (n, 2)."""
        head, at = int(self.head[0]), int(self.head[0]) % self.capacity
        first = min(len(samples), self.capacity - at)
        self.data[at:at + first] = samples[:first]
        self.data[:len(samples) - first] = samples[first:]
        self.head[0] = head + len(samples)

    def read(self, begin, limit=1 << 16):
        """Return the first sample number still present and a copy of what follows."""
        head = int(self.head[0])
        begin = max(begin, head - self.capacity + (1 << 14))
        count = max(0, min(head - begin, limit))
        at = begin % self.capacity
        first = min(count, self.capacity - at)
        return begin, np.concatenate((self.data[at:at + first], self.data[:count - first]))
