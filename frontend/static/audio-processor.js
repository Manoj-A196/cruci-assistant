// AudioWorkletProcessor capturing microphone audio and resampling to 16kHz signed 16-bit PCM mono.
class CRUCIMProcessor extends AudioWorkletProcessor {
  constructor(options) {
    super();
    this.targetRate = (options && options.processorOptions && options.processorOptions.targetRate) || 16000;
    this.buffer = [];
    this.phase = 0;
    this.sum = 0;
    this.count = 0;
    this.chunkSamples = 1024; // ~64ms at 16kHz for ultra-low latency streaming
  }

  process(inputs) {
    const input = inputs[0];
    if (!input || !input[0] || input[0].length === 0) {
      return true;
    }
    const channel = input[0];
    // Carry fractional timing over Safari's 128-frame render blocks.
    for (const sample of channel) {
      this.sum += sample;
      this.count++;
      this.phase += this.targetRate;
      if (this.phase >= sampleRate) {
        this.buffer.push(this.sum / this.count);
        this.phase -= sampleRate;
        this.sum = this.count = 0;
      }
    }

    while (this.buffer.length >= this.chunkSamples) {
      const slice = this.buffer.splice(0, this.chunkSamples);
      const pcm16 = new Int16Array(slice.length);
      for (let i = 0; i < slice.length; i++) {
        const clamped = Math.max(-1, Math.min(1, slice[i]));
        pcm16[i] = clamped < 0 ? clamped * 0x8000 : clamped * 0x7fff;
      }
      this.port.postMessage(pcm16.buffer, [pcm16.buffer]);
    }

    return true;
  }
}

registerProcessor("cruci-pcm-processor", CRUCIMProcessor);
