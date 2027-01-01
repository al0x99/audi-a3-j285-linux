"""SIMULATED instrument display peer for an isolated P3853 guest, never a J285.

Reuse the lab phone's serial framing, sequencing and heartbeat. The behaviour of
the display channel follows displayPeer in source/tools/mmi_rstp.go. This side
can ask for the two Audio layouts. It never produces or accepts video pixels.
"""
import asyncio
from contextlib import asynccontextmanager, suppress
import time

from phone import kombi


class DisplayPeer(kombi.HeadUnit):
    def __init__(self, root, output):
        super().__init__(root, output)
        self.status = None
        self.sync_seen = False
        self.transaction = 0

    def write(self, body):
        raw = kombi.frame(body)
        self.capture.write(raw)
        self.writer.write(raw)

    def cycle(self, now):
        if now >= self.due["beat"]:
            self.due["beat"] = now + kombi.BEAT_S
            self.send(bytes((1, 2, 4, self.beat)))
            self.beat = (self.beat + 1) & 255

    def record(self, number, data):
        if number == 3:
            if self.status != data:
                self.note("P3853.status", data=data.hex(" "))
            self.status = data
            self.display(2, (*data[:3], 0, 0, 0, 0, 0))
            synced = bool(data[6] & 2)
            if synced and not self.sync_seen:
                self.note("SIMULATED.last_mode")
                self.display(0, (0, 0, 0x10, 0, 0, 0, 0, 0))
            self.sync_seen = synced
        elif number == 11:
            self.display(10, bytes(8))
        elif number == 1:
            self.note("P3853.message", data=data.hex(" "))
            kind, context, packed, tid = data[0], data[1], data[2], data[7]
            self.transaction = (self.transaction & 0xf0) | (tid & 15)
            if (self.sync_seen and kind in (1, 9) and context in (kombi.AUDIO, kombi.INSTRUMENTS)
                    and packed >> 4 <= 2 and packed & 15 in (0, 1, 8)):
                self.note("SIMULATED.answer", context=context, tid=tid)
                self.display(0, (4, context, packed, 0, 0, 0, 0, tid))

    def audio(self, view):
        if view not in (1, 2) or not self.sync_seen:
            raise ValueError("Audio view needs a synchronized P3853")
        self.transaction = (((self.transaction >> 4) % 15 + 1) << 4) | (self.transaction & 15)
        request = bytes((1, kombi.AUDIO, view << 4 | kombi.HEAD_UNIT, 0, 0, 0, 0, self.transaction))
        self.note("SIMULATED.request", data=request.hex(" "))
        self.display(0, request)
        return self.transaction

    async def pump(self, reader):
        rest = b""
        while True:
            try:
                async with asyncio.timeout(.025):
                    data = await reader.read(65536)
                if not data:
                    raise ConnectionError("Guest UART closed")
                self.rx.write(data)
                *frames, rest = (rest + data).split(b"\x7e")
                for raw in frames:
                    if raw and (body := kombi.unframe(raw)):
                        self.receive(body)
            except TimeoutError:
                pass
            self.tick(time.monotonic())
            await self.writer.drain()

    @asynccontextmanager
    async def attached(self):
        reader, self.writer = await asyncio.open_unix_connection(str(self.root / "fpk.sock"))
        with (self.output / "from-simulator").open("xb") as self.capture, (
                self.output / "from-p3853").open("xb") as self.rx:
            worker = asyncio.create_task(self.pump(reader))
            try:
                yield self
            finally:
                worker.cancel()
                self.writer.close()
                with suppress(asyncio.CancelledError):
                    await worker
                await self.writer.wait_closed()
