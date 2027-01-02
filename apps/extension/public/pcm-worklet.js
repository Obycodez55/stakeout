/* global AudioWorkletProcessor, registerProcessor */
const BATCH = 1600; // 100 ms at 16 kHz

class Pcm extends AudioWorkletProcessor {
  constructor() {
    super();
    this.batch = new Int16Array(BATCH);
    this.filled = 0;
  }

  process(inputs) {
    const channels = inputs[0];
    const length = channels[0]?.length ?? 128;
    for (let i = 0; i < length; i++) {
      let sum = 0;
      for (const channel of channels) sum += channel[i];
      const value = channels.length ? sum / channels.length : 0;
      this.batch[this.filled++] = Math.max(-1, Math.min(1, value)) * 0x7fff;
      if (this.filled === BATCH) {
        this.port.postMessage(this.batch.slice());
        this.filled = 0;
      }
    }
    return true;
  }
}

registerProcessor("pcm", Pcm);
