// /sound supplies 20 ms of interleaved S16LE stereo per message.
const RATE = 48000, PACKET = RATE / 50;
const PRIME = 3 * PACKET, CAPACITY = 12 * PACKET;

class LabAudio extends AudioWorkletProcessor {
  constructor(options) {
    super();
    this.holdInitial = options?.processorOptions?.holdInitial === true;
    this.pcm = new Int16Array(2 * CAPACITY);
    this.read = this.write = this.phase = this.tick = 0;
    this.playing = false;
    this.stats = {packets:0, nonzero:0, overruns:0, invalidPackets:0, droppedFrames:0,
      starvations:0, starvedFrames:0, queuedFrames:0, renderedFrames:0, resampledFrames:0,
      dryFrames:0, lastStarvePacket:0, lastReturnGapFrames:0, maxFeedGapFrames:0, maxFeedGapPacket:0,
      minQuantum:0, maxQuantum:0, firstPlayFrames:0, firstPacketToPlayFrames:0,
      initialHoldFrames:0, sourceRate:RATE, sampleRate};
    this.port.onmessage = e => this.enqueue(e.data);
  }

  enqueue(data) {
    const s = this.stats;
    if (!(data instanceof ArrayBuffer) || data.byteLength !== 4 * PACKET) {
      s.invalidPackets++;
      return;
    }
    // Audio render clock, independent of the page's message timestamps.
    if (!s.packets) this.firstFeed = currentFrame;
    if (s.packets) {
      const gap = currentFrame - this.lastFeed;
      if (s.lastStarvePacket === s.packets) s.lastReturnGapFrames = gap;
      if (gap > s.maxFeedGapFrames) {
        s.maxFeedGapFrames = gap;
        s.maxFeedGapPacket = s.packets + 1;
      }
    }
    this.lastFeed = currentFrame;
    if (s.queuedFrames + PACKET > CAPACITY) {
      // Keep the live edge. Each eviction skips exactly one packet's worth of old frames.
      this.read = (this.read + PACKET) % CAPACITY;
      s.queuedFrames -= PACKET;
      s.overruns++;
      s.droppedFrames += PACKET;
    }
    const input = new Int16Array(data);
    this.pcm.set(input, this.write * 2);
    this.write = (this.write + PACKET) % CAPACITY;
    s.queuedFrames += PACKET;
    s.packets++;
    if (input.some(value => value !== 0)) s.nonzero++;
  }

  process(inputs, outputs) {
    const left = outputs[0][0], right = outputs[0][1], s = this.stats;
    this.origin ??= currentFrame;
    if (!s.minQuantum || left.length < s.minQuantum) s.minQuantum = left.length;
    if (left.length > s.maxQuantum) s.maxQuantum = left.length;
    if (s.queuedFrames >= PRIME) {
      // Initial fill only. Stop waiting at the next packet or the first block after 10 ms.
      if (this.holdInitial && !s.renderedFrames && s.queuedFrames === PRIME && s.initialHoldFrames < sampleRate / 100) {
        s.initialHoldFrames += left.length;
      } else {
        this.playing = true;
      }
    }
    if (this.playing && !s.renderedFrames) {
      s.firstPlayFrames = currentFrame - this.origin;
      s.firstPacketToPlayFrames = currentFrame - this.firstFeed;
    }
    let i = 0;
    for (; this.playing && i < left.length; i++) {
      // Keep the phase in integer units of 1/sampleRate of an input frame.
      const next = this.phase + RATE, step = Math.floor(next / sampleRate);
      if (s.queuedFrames < Math.max(step, 1)) {
        this.playing = false;
        s.starvations++;
        s.lastStarvePacket = s.packets;
        s.lastReturnGapFrames = 0;
        break;
      }
      const a = this.read * 2, t = this.phase / sampleRate;
      const b = s.queuedFrames === 1 ? a : (a + 2) % this.pcm.length;
      left[i] = (this.pcm[a] + (this.pcm[b] - this.pcm[a]) * t) / 32768;
      right[i] = (this.pcm[a+1] + (this.pcm[b+1] - this.pcm[a+1]) * t) / 32768;
      this.phase = next - step * sampleRate;
      this.read = (this.read + step) % CAPACITY;
      s.queuedFrames -= step;
    }
    // The engine supplies zero-filled outputs. Exclude initial priming from starvation.
    if (s.starvations && i < left.length) {
      s.starvedFrames += left.length - i;
      if (s.lastStarvePacket === s.packets) s.dryFrames += left.length - i;
    }
    s.renderedFrames += i;
    if (sampleRate !== RATE) s.resampledFrames += i;
    this.tick += left.length;
    if (this.tick >= sampleRate / 10) {
      this.tick -= sampleRate / 10;
      this.port.postMessage(s);
    }
    return true;
  }
}

registerProcessor('lab-audio', LabAudio);
