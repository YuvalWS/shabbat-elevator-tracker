// Phone mode, the raw recording: for testing the tracker on other buildings. Everything the
// microphone hears, exactly as the tracker gets it, speech included, so it is hidden until a
// link with ?rawaudio=1 shows it (?rawaudio=0 hides it again), it never starts by itself, and it
// asks first. It goes on after a reload or a crash, and stops after MAX_HOURS at the latest.
// phone-raw-worker.js writes the files. With the app open in two pages (installed, and in a browser
// tab) one of them records and the other waits to take over; Start and Stop count for both.

import { CHANNEL } from "./config.js";

const SHOW_KEY = "phone.rawShow";
const STATE_KEY = "phone.raw"; // while recording: the time (epoch ms) it stops at
const MAX_HOURS = 30; // a whole Shabbat, from before candle lighting
const BYTES_PER_HOUR = 16000 * 2 * 3600;
const RESTART_MS = 5000;

const lsGet = (k) => { try { return localStorage.getItem(k); } catch { return null; } };
const lsSet = (k, v) => { try { if (v == null) localStorage.removeItem(k); else localStorage.setItem(k, v); } catch { /* ignore */ } };
const $ = (id) => document.getElementById(id);
const hmm = (s) => `${Math.floor(s / 3600)}:${String(Math.floor(s / 60) % 60).padStart(2, "0")}`;

/** Leaving phone mode: nothing goes on recording when it is opened again. */
export const forgetRawRecording = () => lsSet(STATE_KEY, null);

export class RawRecorder {
  constructor(api, t) {
    this.api = api;
    this.t = t;
    this.until = Number(lsGet(STATE_KEY)) || 0;
    this.st = null; // the worker's last status
    this.pending = new Map();
    this.nextId = 1;
    const u = new URL(location.href);
    const link = u.searchParams.get("rawaudio");
    if (link !== null) {
      lsSet(SHOW_KEY, link === "1" ? "1" : null);
      u.searchParams.delete("rawaudio");
      history.replaceState(null, "", u.toString());
    }
    this.supported = !!(navigator.storage && navigator.storage.getDirectory && window.FileSystemFileHandle);
    this.shown = lsGet(SHOW_KEY) === "1" || this.on;
    if (this.shown && this.supported) this._open();
    // (the event only comes from other pages; its key may have the dev build's prefix, so just look)
    window.addEventListener("storage", () => this._sync());
  }

  /** Another page started or stopped the recording. */
  _sync() {
    const until = Number(lsGet(STATE_KEY)) || 0;
    if (until === this.until) return;
    const was = this.on;
    this.until = until;
    if (this.on && !this.shown) {
      this.shown = true;
      if (this.supported) this._open();
    } else if (this.on !== was && this.worker) this.worker.postMessage({ type: this.on ? "start" : "stop" });
    this.api.panel.update();
  }

  get on() { return this.until > 0; }
  /** Another page of the app records; this one takes over when that one closes. */
  get elsewhere() { return this.on && !!(this.st && this.st.elsewhere); }
  /** Recording was asked for and is not happening. */
  get failing() { return this.on && !!(this.st && this.st.error); }

  _open() {
    const w = new Worker(new URL("./phone-raw-worker.js", import.meta.url), { type: "module" });
    this.worker = w;
    w.onmessage = (ev) => this._onWorker(ev.data);
    w.onerror = (e) => {
      this.st = { ...(this.st || { files: 0, bytes: 0, seconds: 0 }), error: e.message || "worker failed" };
      this._drop();
      setTimeout(() => { if (!this.worker) this._open(); }, RESTART_MS);
      this.api.panel.update();
    };
    w.postMessage({ type: "open", dir: CHANNEL ? `raw-${CHANNEL}` : "raw", on: this.on });
  }

  _drop() {
    this.worker.terminate();
    this.worker = null;
    for (const p of this.pending.values()) p.reject(new Error("restarted"));
    this.pending.clear();
  }

  _onWorker(m) {
    if (m.type === "reply") {
      const p = this.pending.get(m.id);
      this.pending.delete(m.id);
      if (p) { if (m.error) p.reject(new Error(m.error)); else p.resolve(m); }
      return;
    }
    this.st = m;
    if (m.full && this.on) this._setUntil(0); // no room left: it stopped by itself
    this.api.panel.update();
  }

  _call(msg) {
    if (!this.worker) return Promise.reject(new Error("not running"));
    const id = this.nextId++;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.worker.postMessage({ ...msg, id });
    });
  }

  _setUntil(ms) {
    this.until = ms;
    lsSet(STATE_KEY, ms || null);
  }

  start() {
    this._setUntil(Date.now() + MAX_HOURS * 3600e3);
    this.worker.postMessage({ type: "start" });
  }

  stop() {
    this._setUntil(0);
    if (this.worker) this.worker.postMessage({ type: "stop" });
  }

  /** One chunk of the microphone, before it goes to the tracker (which takes the buffer). */
  push(d, rate) {
    if (!this.on) return;
    if (Date.now() >= this.until) { this.stop(); return; }
    if (!this.worker) return;
    const pcm = d.pcm.slice();
    this.worker.postMessage({ type: "audio", pcm, tFirst: d.tFirst, newSession: d.newSession, rate }, [pcm.buffer]);
  }

  /** The page goes to the background or closes: leave a finished file behind, and let another page
   *  of the app record. */
  closeFile() { if (this.on && this.worker) this.worker.postMessage({ type: "close_file" }); }

  async zips() {
    const info = { kind: "raw_recording", exported_at: new Date().toISOString(), microphone: this.api.micSettings || null, browser: navigator.userAgent };
    try { info.phone = (await navigator.userAgentData.getHighEntropyValues(["model", "platformVersion"])); } catch { /* not in this browser */ }
    return (await this._call({ type: "zips", info })).zips;
  }

  remove() { this._setUntil(0); return this._call({ type: "delete" }); }

  /** The buttons in the panel (#phone-raw). run: the panel's button runner; save: its download. */
  wire(run, save, message) {
    const t = this.t;
    $("phone-raw-toggle").addEventListener("click", () => {
      if (this.on) this.stop();
      else if (confirm(t("raw.confirm", { hours: MAX_HOURS, gb: this._num(MAX_HOURS * BYTES_PER_HOUR / 1e9) }))) this.start();
      this.api.panel.update();
    });
    $("phone-raw-save").addEventListener("click", (e) => run(e.target, async () => {
      const zips = await this.zips();
      const names = [];
      for (const z of zips) {
        const name = `elevator-raw-${new Date(z.ms).toLocaleString("sv").replace(/[-:]/g, "").replace(" ", "-").slice(0, 13)}.zip`;
        if (names.length) await new Promise((r) => setTimeout(r, 1500)); // Chrome drops downloads that start together
        save(name, z.blob, "application/zip");
        names.push(name);
      }
      if (names.length) message(t("raw.saved", { name: names.join(", ") }), "ok");
    }));
    $("phone-raw-delete").addEventListener("click", (e) => {
      if (confirm(t("raw.delete_confirm"))) run(e.target, () => this.remove());
    });
  }

  _num(x) { return (Math.round(x * 10) / 10).toLocaleString(document.documentElement.lang || undefined); }

  update() {
    $("phone-raw").hidden = !this.shown;
    if (!this.shown) return;
    const t = this.t, st = this.st;
    const lines = [];
    if (!this.supported) lines.push(t("raw.unsupported"));
    else if (st) {
      if (st.error) lines.push(t("raw.error", { detail: st.error }));
      if (st.full) lines.push(t("raw.full"));
      if (this.elsewhere) lines.push(t("raw.elsewhere"));
      lines.push(st.files ? t("raw.status", { time: hmm(st.seconds), mb: Math.max(1, Math.round(st.bytes / 1e6)), n: st.files }) : t("raw.status_none"));
      if (st.free !== null && !st.full && st.free < 2 * MAX_HOURS * BYTES_PER_HOUR) lines.push(t("raw.space", { hours: Math.floor(st.free / BYTES_PER_HOUR) }));
    }
    const s = $("phone-raw-status");
    s.textContent = lines.join(" ");
    s.className = st && (st.error || st.full) ? "warn" : "";
    const b = $("phone-raw-toggle");
    b.textContent = t(this.on ? "raw.stop" : "raw.start");
    b.classList.toggle("danger", this.on);
    b.disabled = !this.supported || !this.worker || (!this.on && this.api.mic.state !== "on" && this.api.mic.state !== "test");
    const some = !!(st && st.files && this.worker);
    if (!$("phone-raw-save").classList.contains("busy")) $("phone-raw-save").disabled = !some;
    if (!$("phone-raw-delete").classList.contains("busy")) $("phone-raw-delete").disabled = !some || this.on;
  }
}
