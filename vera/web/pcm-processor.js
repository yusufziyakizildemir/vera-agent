/* V.E.R.A. Full-Duplex AudioWorkletProcessor — Float32 Mic Frames -> 16kHz Int16 PCM */

class PcmProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this._buf = [];
    this._targetSamples = 1600; // ~100ms at 16kHz
  }

  process(inputs) {
    const input = inputs[0];
    if (!input || !input[0] || input[0].length === 0) return true;

    const chan = input[0];
    const ratio = sampleRate / 16000;
    if (ratio <= 1.05) {
      for (let i = 0; i < chan.length; i++) {
        this._buf.push(chan[i]);
      }
    } else {
      for (let pos = 0; pos < chan.length; pos += ratio) {
        const idx = Math.floor(pos);
        if (idx < chan.length) this._buf.push(chan[idx]);
      }
    }

    if (this._buf.length >= this._targetSamples) {
      const pcm = new Int16Array(this._targetSamples);
      for (let i = 0; i < this._targetSamples; i++) {
        const s = Math.max(-1, Math.min(1, this._buf[i]));
        pcm[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
      }
      this._buf.splice(0, this._targetSamples);
      this.port.postMessage(pcm.buffer, [pcm.buffer]);
    }
    return true;
  }
}

registerProcessor("pcm-processor", PcmProcessor);
