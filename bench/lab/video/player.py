"""Clock, playlist and controls of the player. It knows nothing about the cluster.

Film time and host time are tied by one anchor. The sound is written ahead of time into the
PCM ring with that anchor, and every picture is due at the moment its sound is heard. The
owner asks for the picture due at a given moment. Older pictures are dropped and counted.
"""
import math
import threading
import time

import numpy as np

from .ring import CHANNELS, RATE, now_us
from .source import Pictures, Sound

SOUND_AHEAD = round(.12 * RATE)               # Also the time that a pause needs to be heard
BLOCK = RATE // 100
FADE = np.linspace(0, 1, BLOCK, dtype=np.float32)[:, None]
RAMP_US = (SOUND_AHEAD + 2 * BLOCK) * 1_000_000 // RATE


class Player:
    def __init__(self, clips, pcm, size, mode="fit", hardware="none", note=None):
        self.clips, self.pcm, self.size, self.mode, self.hardware, self.note = clips, pcm, size, mode, hardware, note
        self.lock = threading.RLock()
        self.index = 0
        self.paused, self.volume, self.muted, self.loop = True, 80, False, True
        self.base_us = now_us()              # Host time of film time zero while playing
        self.position = 0.0                  # Film time while paused
        self.pictures = self.sound = self.spare = None
        self.closing = []
        self.generation = 0
        self.preview = False                 # One picture is wanted although the film is paused
        self.dropped = self.taken = self.starved = 0
        self.gain = 0.0
        self.changed_us = now_us()           # Last control, the overlay stays for some seconds
        self.stop = threading.Event()
        pcm.anchor = 0, now_us() + 50_000
        self.open(0.0)
        self.worker = threading.Thread(target=self.feed_sound, name="pcm", daemon=True)
        self.worker.start()

    @property
    def clip(self):
        return self.clips[self.index]

    # Film time

    def film_time(self, us=None):
        if self.paused or self.waiting:
            return self.position
        return max(self.position, ((us or now_us()) - self.base_us) / 1e6)

    def due_us(self, at):
        return self.base_us + round(at * 1e6)

    def open(self, at):
        """Start decoding at a film time. The film clock starts when the first picture is there."""
        if not math.isfinite(at):
            raise ValueError("Expected a finite playback position")
        at = min(max(0.0, at), max(0.0, self.clip.duration - .1))
        old = self.pictures, self.sound, self.spare
        self.pictures = Pictures(self.clip, at, self.size, self.mode, self.hardware)
        self.sound, self.spare = Sound(self.clip, at), None
        self.position, self.preview = at, True
        self.waiting = not self.paused
        self.generation += 1
        for item in filter(None, old):
            self.retire(item)

    def retire(self, decoder):
        """Do not wait for FFmpeg on the command or presentation thread."""
        self.closing = [thread for thread in self.closing if thread.is_alive()]
        thread = threading.Thread(target=decoder.close, daemon=True)
        thread.start()
        self.closing.append(thread)

    def resize(self, size, mode=None):
        """Another rectangle or picture mode. The old decoder plays on until the new one is ready."""
        with self.lock:
            if (size, mode or self.mode) == (self.size, self.mode):
                return
            self.size, self.mode = size, mode or self.mode
            if self.paused or self.waiting:
                self.open(self.position)
                return
            if self.spare:
                self.retire(self.spare)
            self.spare = Pictures(self.clip, self.film_time() + .4, self.size, self.mode, self.hardware)

    # Controls

    def command(self, name, value=None):
        with self.lock:
            if name == "toggle":
                name = "play" if self.paused else "pause"
            if name == "play" and self.paused:
                self.paused, self.waiting = False, True
                self.generation += 1
            elif name == "pause" and not self.paused:
                self.position = max(0.0, self.film_time())
                self.paused = True
                self.open(self.position)     # Sound that was written ahead belongs to the future
            elif name == "seek":
                self.open(self.film_time() + float(value))
            elif name == "position":
                self.open(float(value))
            elif name in ("next", "previous", "select"):
                if name == "previous" and self.film_time() > 3:
                    self.open(0.0)
                else:
                    step = {"next": self.index + 1, "previous": self.index - 1}.get(name)
                    self.index = (int(value) if step is None else step) % len(self.clips)
                    self.open(0.0)
            elif name == "volume":
                self.volume = min(100, max(0, self.volume + int(value) if str(value)[:1] in "+-" else int(value)))
                self.muted = False
            elif name == "mute":
                self.muted = not self.muted
            elif name == "mode" and value in ("fit", "fill", "crop"):
                self.resize(self.size, value)
            elif name not in ("play", "pause", "show"):
                raise ValueError(f"Unknown command {name}")
            self.changed_us = now_us()
        if self.note:
            self.note("player.command", command=name, value=value, film=round(self.film_time(), 3), clip=self.index)

    # Pictures

    def advance(self):
        """End of the film, first picture after a jump, change of decoder. Call it often."""
        with self.lock:
            pictures = self.pictures
            if pictures.error and pictures.hardware != "none" and not pictures.count:
                if self.note:
                    self.note("decoder.fallback", hardware=self.hardware, error=pictures.error)
                self.hardware = "none"
                self.open(self.film_time())
            elif pictures.ended and (pictures.error or not pictures.count):
                raise RuntimeError(pictures.error or "No picture decoded at the requested position")
            elif self.waiting:
                # The PCM writer is ahead of the clock. Starting before both queues
                # are primed would replace the start of the soundtrack with silence.
                if pictures.queue and (self.sound.size >= 2 * BLOCK or self.sound.ended):
                    self.base_us = now_us() + RAMP_US - round(self.position * 1e6)
                    self.waiting = False
            elif not self.paused and pictures.ended and not pictures.queue and self.film_time() >= self.clip.duration:
                if self.index + 1 < len(self.clips) or self.loop:
                    self.index = (self.index + 1) % len(self.clips)
                    if self.note:
                        self.note("player.next", clip=self.index)
                    self.open(0.0)
                else:
                    self.paused, self.position = True, 0.0
                    self.open(0.0)

    def take(self, until_us):
        """The newest picture due before until_us as (due_us, film time, number, pixels), or None."""
        with self.lock:
            if self.waiting:
                return None
            if self.spare and self.spare.queue and self.due_us(self.spare.queue[0][0]) <= until_us:
                self.retire(self.pictures)
                self.pictures, self.spare = self.spare, None
            pictures, chosen = self.pictures, None
            with pictures.lock:
                if self.paused:
                    if self.preview and pictures.queue:
                        chosen, self.preview = pictures.queue[0], False   # Stays queued for play
                        return now_us(), *chosen
                    return None
                while pictures.queue and self.due_us(pictures.queue[0][0]) <= until_us:
                    self.dropped += chosen is not None
                    chosen = pictures.queue.popleft()
                pictures.lock.notify_all()
            if chosen is None:
                return None
            self.preview = False
            self.taken += 1
            return self.due_us(chosen[0]), *chosen

    # Sound

    def feed_sound(self):
        """Keep the PCM ring a little ahead of the clock, silence included."""
        pcm, written = self.pcm, 0
        while not self.stop.is_set():
            number, us = pcm.anchor
            target = number + (now_us() - us) * RATE // 1_000_000 + SOUND_AHEAD
            if target - written < BLOCK:
                time.sleep(.004)
                continue
            if target - written > pcm.capacity // 2:     # The host slept
                written = target
                pcm.anchor = target, now_us() + SOUND_AHEAD * 1_000_000 // RATE
            block = np.zeros((BLOCK, CHANNELS), np.int16)
            with self.lock:
                wanted = 0.0 if self.muted else (self.volume / 100) ** 2
                if not self.paused and not self.waiting and self.sound:
                    # Samples of the decoder are consecutive. Place the first one at its film time.
                    heard = pcm.time_of(written)
                    ahead = round((self.due_us(self.sound_at) - heard) * RATE / 1e6)
                    if ahead < -RATE // 100:             # Late after a jump, skip the past
                        self.sound_at += len(self.sound.take(-ahead)) / RATE
                        ahead = round((self.due_us(self.sound_at) - heard) * RATE / 1e6)
                    if ahead < BLOCK:
                        offset = max(0, ahead)
                        data = self.sound.take(BLOCK - offset)
                        block[offset:offset + len(data)] = data
                        self.sound_at += len(data) / RATE
                        self.starved += BLOCK - offset - len(data) if not self.sound.ended else 0
            if wanted != self.gain or wanted != 1:
                curve = self.gain + (wanted - self.gain) * FADE
                block = (block * curve).astype(np.int16)
                self.gain = wanted
            pcm.write(block)
            written += BLOCK

    @property
    def sound(self):
        return self._sound

    @sound.setter
    def sound(self, value):
        """A new decoder starts at the film time where the pictures start."""
        self._sound = value
        self.sound_at = self.pictures.at if value else 0.0

    def state(self):
        with self.lock:
            return dict(clip=self.index, title=self.clip.title, artist=self.clip.artist, duration=round(self.clip.duration, 2),
                        position=round(min(max(0.0, self.film_time()), self.clip.duration), 2), paused=self.paused,
                        buffering=self.waiting, generation=self.generation,
                        volume=self.volume, muted=self.muted, mode=self.mode, dropped=self.dropped, taken=self.taken,
                        starved=self.starved, hardware=self.pictures.hardware, playlist=[c.summary for c in self.clips])

    def close(self):
        self.stop.set()
        self.worker.join(2)
        for item in filter(None, (self.pictures, self.sound, self.spare)):
            item.close()
        for thread in self.closing:
            thread.join()
