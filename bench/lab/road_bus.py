"""Read A1 latches for the road page directly from the runner's shared ring."""
import asyncio
import hashlib
import zlib

import numpy as np

import bus
from road_link import Plane, SHAPE, now_us, viewer


def sample(source, previous, attachment):
    """Wait for a new sequence and copy it while the slot still belongs to that sequence."""
    seen = source.bell()
    if source.newest() == previous:
        source.wait(seen, .1)
    newest = source.newest()
    if not newest or newest == previous:
        return None
    if newest < previous:
        raise ValueError("A1 bus sequence moved backwards")
    frame = source.frame(newest)
    if frame is None:
        return newest, "overwritten", None, None
    meta, raw = frame
    state = meta["state"]
    if (not state or state["blockedMask"] or state["mode"] != "pixels" or state["planeEnables"] != ["A1"]
            or not state["different"] or not meta["latch"]):
        return newest, "inactive", None, None
    stamp = meta["committed_us"]
    if not 0 < meta["latch_us"] <= meta["scanned_us"] <= stamp <= now_us():
        return newest, "invalid", None, None
    if now_us() - stamp > viewer.MAX_AGE_US:
        return newest, "stale", None, None
    checksum = zlib.crc32(raw)
    if meta["proven"] and (meta["dma_pages"] != bus.PIXELS // bus.PAGE
                           or meta["target_crc"] != checksum or meta["scan_crc"] != checksum):
        return newest, "invalid", None, None
    proof = {field: meta[field] for field in ("sequence", "latch", "latch_us", "scanned_us", "committed_us",
                                             "scan_crc", "target_crc", "dma_pages", "proven", "pending", "resets")}
    proof.update(attachment=attachment, crc32=checksum,
                 dma_verified=bool(meta["proven"] and not meta["pending"] and not meta["resets"]))
    # Keep an immutable copy. The producer may reuse the mapped slot before the page acknowledges it.
    key = "HYBRID", state["frame"], stamp, hashlib.sha256(raw).hexdigest(), "A1", proof
    return newest, "accepted", key, np.frombuffer(raw, "<u4").reshape(SHAPE)


class BusPlane(Plane):
    """Use only the most recent bus image. Never substitute the slower file preview."""

    def __init__(self, directory):
        super().__init__(directory)
        self.stats = dict(attachments=0, preexisting=0, overwritten=0, superseded=0, inactive=0,
                          invalid=0, stale=0, accepted=0, dma_verified=0)

    def counters(self):
        return {"bus": self.stats.copy()}

    async def follow(self, source):
        self.stats["attachments"] += 1
        previous = 0
        while True:
            # A cancelled to_thread call does not interrupt the futex. Finish reading before unmapping.
            pending = asyncio.create_task(asyncio.to_thread(sample, source, previous, self.stats["attachments"]))
            try:
                result = await asyncio.shield(pending)
            except asyncio.CancelledError:
                await pending
                raise
            info = bus.published(self.directory).stat()
            if (info.st_dev, info.st_ino) != source.key:
                return
            if result is None:
                if self.key and now_us() - self.key[2] > viewer.MAX_AGE_US:
                    await self.update("stale")
                continue
            sequence, status, key, pixels = result
            if previous:
                missed = sequence - previous - 1
                overwritten = max(0, missed + 1 - source.slots)
                self.stats["overwritten"] += overwritten
                self.stats["superseded"] += missed - overwritten
            else:
                self.stats["preexisting"] += sequence - 1
            previous = sequence
            self.stats[status] += 1
            if status == "accepted":
                self.stats["dma_verified"] += key[5]["dma_verified"]
                await self.update("live", key, pixels)
            elif status != "overwritten":
                await self.update({"inactive": "waiting", "invalid": "error", "stale": "stale"}[status])

    async def watch(self):
        viewer.private_directory(self.directory)
        while True:
            try:
                source = bus.Bus(bus.published(self.directory))
                try:
                    await self.follow(source)
                finally:
                    source.close()
                await self.update("waiting")
            except FileNotFoundError:
                await self.update("waiting")
            except (OSError, ValueError):
                await self.update("error")
            await asyncio.sleep(.05)
