const CHUNK_SAMPLES = 2048;

class ParroPcmCaptureProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.epoch = 0;
    this.forwarding = false;
    this.awaitingAck = false;
    this.fullWhileAwaitingAck = false;
    this.buffer = new ArrayBuffer(CHUNK_SAMPLES * 2);
    this.view = new DataView(this.buffer);
    this.index = 0;
    this.port.onmessage = ({ data }) => {
      if (!data || typeof data !== "object") {
        return;
      }
      if (data.type === "connection" && Number.isInteger(data.epoch)) {
        this.epoch = data.epoch;
        this.forwarding = data.enabled === true;
        this.awaitingAck = false;
        this.fullWhileAwaitingAck = false;
        this.buffer = new ArrayBuffer(CHUNK_SAMPLES * 2);
        this.view = new DataView(this.buffer);
        this.index = 0;
        return;
      }
      if (data.type === "ack" && data.epoch === this.epoch && this.awaitingAck) {
        this.awaitingAck = false;
        if (this.fullWhileAwaitingAck) {
          this.fullWhileAwaitingAck = false;
          this.sendChunk();
        }
      }
    };
  }

  sendChunk() {
    const pcm = this.buffer;
    this.port.postMessage({
      type: "pcm",
      epoch: this.epoch,
      pcm,
      sample_count: CHUNK_SAMPLES,
    }, [pcm]);
    this.awaitingAck = true;
    this.fullWhileAwaitingAck = false;
    this.buffer = new ArrayBuffer(CHUNK_SAMPLES * 2);
    this.view = new DataView(this.buffer);
    this.index = 0;
  }

  overflow() {
    this.forwarding = false;
    this.port.postMessage({ type: "overflow", epoch: this.epoch });
  }

  process(inputs, outputs) {
    for (const output of outputs) {
      for (const channel of output) {
        channel.fill(0);
      }
    }

    if (!this.forwarding) {
      return true;
    }

    const channels = inputs[0];
    if (!channels || channels.length === 0) {
      return true;
    }
    const sampleCount = channels[0]?.length ?? 0;
    for (let sampleIndex = 0; sampleIndex < sampleCount; sampleIndex += 1) {
      if (this.index === CHUNK_SAMPLES) {
        if (this.awaitingAck) {
          this.overflow();
          return true;
        }
        this.sendChunk();
      }

      let sum = 0;
      let channelCount = 0;
      for (const channel of channels) {
        if (sampleIndex < channel.length) {
          sum += channel[sampleIndex];
          channelCount += 1;
        }
      }
      const sample = channelCount === 0 ? 0 : sum / channelCount;
      const clipped = Math.max(-1, Math.min(1, sample));
      const int16 = clipped < 0 ? Math.round(clipped * 32768) : Math.round(clipped * 32767);
      this.view.setInt16(this.index * 2, int16, true);
      this.index += 1;

      if (this.index === CHUNK_SAMPLES) {
        if (this.awaitingAck) {
          this.fullWhileAwaitingAck = true;
        } else {
          this.sendChunk();
        }
      }
    }
    return true;
  }
}

registerProcessor("parro-pcm-capture", ParroPcmCaptureProcessor);
