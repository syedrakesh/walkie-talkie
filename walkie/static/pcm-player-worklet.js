class PcmPlayerProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.capacity = Math.max(48000, Math.floor(sampleRate * 2));
    this.ring = new Float32Array(this.capacity);
    this.readIdx = 0;
    this.writeIdx = 0;
    this.buffered = 0;
    this.buffering = true;
    this.prebufferSamples = Math.floor(sampleRate * 0.20); // 200 ms cushion for 5G/Funnel jitter
    this.maxBufferSamples = Math.floor(sampleRate * 1.1);  // snap back if >1.1s behind
    this.targetCatchupSamples = Math.floor(sampleRate * 0.26);
    this.lastSample = 0;
    this.fadeSamples = Math.max(32, Math.floor(sampleRate * 0.005));
    this.fadeRemaining = this.fadeSamples;

    this.port.onmessage = (ev) => {
      const msg = ev.data;
      if (msg && msg.type === "reset") {
        this.readIdx = 0;
        this.writeIdx = 0;
        this.buffered = 0;
        this.buffering = true;
        this.lastSample = 0;
        this.fadeRemaining = this.fadeSamples;
        return;
      }
      if (msg instanceof Float32Array && msg.length > 0) {
        this.enqueue(msg);
      }
    };
  }

  enqueue(samples) {
    for (let i = 0; i < samples.length; i++) {
      this.ring[this.writeIdx] = samples[i];
      this.writeIdx = (this.writeIdx + 1) % this.capacity;
      if (this.buffered < this.capacity) {
        this.buffered++;
      } else {
        this.readIdx = (this.readIdx + 1) % this.capacity;
      }
    }
    if (this.buffered > this.maxBufferSamples) {
      const drop = this.buffered - this.targetCatchupSamples;
      this.readIdx = (this.readIdx + drop) % this.capacity;
      this.buffered -= drop;
      this.fadeRemaining = this.fadeSamples;
    }
    if (this.buffering && this.buffered >= this.prebufferSamples) {
      this.buffering = false;
      this.fadeRemaining = this.fadeSamples;
    }
  }

  process(_inputs, outputs) {
    const out = outputs[0] && outputs[0][0];
    if (!out) return true;

    if (this.buffering) {
      for (let i = 0; i < out.length; i++) {
        this.lastSample *= 0.92;
        out[i] = this.lastSample;
      }
      return true;
    }

    for (let i = 0; i < out.length; i++) {
      if (this.buffered > 0) {
        let s = this.ring[this.readIdx];
        this.readIdx = (this.readIdx + 1) % this.capacity;
        this.buffered--;
        if (this.fadeRemaining > 0) {
          const t = 1 - this.fadeRemaining / this.fadeSamples;
          s = this.lastSample * (1 - t) + s * t;
          this.fadeRemaining--;
        }
        this.lastSample = s;
        out[i] = s;
      } else {
        // Clean underrun: decay gently to zero and wait for prebuffer
        this.lastSample *= 0.92;
        out[i] = this.lastSample;
        this.buffering = true;
        this.fadeRemaining = this.fadeSamples;
      }
    }
    return true;
  }
}

registerProcessor("pcm-player-processor", PcmPlayerProcessor);
