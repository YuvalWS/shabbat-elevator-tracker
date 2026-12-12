// Phone mode, audio thread: the microphone as mono 16-bit PCM in 0.5 s chunks, each stamped
// with the wall-clock time of its first sample. Stamping here, not in the worker, keeps the
// times right even while the worker is busy (learning takes a few seconds).

const CHUNK_SECONDS = 0.5;
// The audio clock and the wall clock drift apart slowly; past this the stamps restart from
// the wall clock (a new session, like the server's ingest does).
const RESYNC_SECONDS = 0.5;

class TrackerCapture extends AudioWorkletProcessor {
  constructor() {
    super();
    this.n = Math.round(sampleRate * CHUNK_SECONDS);
    this.buf = new Int16Array(this.n);
    this.i = 0;
    this.t0 = null; // epoch seconds of sample 0 of the session
    this.count = 0; // samples sent in this session
  }

  process(inputs) {
    const ch = inputs[0] && inputs[0][0];
    if (!ch) return true;
    for (let k = 0; k < ch.length; k++) {
      const v = Math.max(-1, Math.min(1, ch[k]));
      this.buf[this.i++] = v < 0 ? v * 32768 : v * 32767;
      if (this.i === this.n) this.flush();
    }
    return true;
  }

  flush() {
    const now = Date.now() / 1000;
    let newSession = false;
    if (this.t0 === null || Math.abs(now - (this.t0 + (this.count + this.n) / sampleRate)) > RESYNC_SECONDS) {
      this.t0 = now - this.n / sampleRate;
      this.count = 0;
      newSession = true;
    }
    const tFirst = this.t0 + this.count / sampleRate;
    this.count += this.n;
    this.port.postMessage({ pcm: this.buf, tFirst, newSession }, [this.buf.buffer]);
    this.buf = new Int16Array(this.n);
    this.i = 0;
  }
}

registerProcessor("tracker-capture", TrackerCapture);
