// Phone mode: this browser is the tracker. The microphone feeds an AudioWorklet, Python in a
// worker (phone-worker.js) detects and predicts, and the normal page renders its state through
// LocalApiClient, which has the same surface as ApiClient. Nothing is sent anywhere: the
// building config, the learned sound and the event log stay in this browser's storage, and
// leave it only as files the user exports.
// Opened with ?phone=1 (or from the first-visit dialog or Settings); ?phone=0 turns it off.
// It starts listening at once, with no settings: the phone learns the elevator by itself, and a
// welcome step (phone-setup.js) offers the city, the building's floors and the home screen next.
// ?phone=1&import=1 starts from a file instead. The panel (#phone in index.html) and the header
// chip (#btn-phone) are driven from here.

import { AUDIO_SILENCE_MS, isListening, micHelp, micProblem, micRefusal } from "./phone-mic.js";
import { forgetRawRecording, RawRecorder } from "./phone-raw.js";
import { InstallDialog, learning, MainCards, PlaceDialog, Welcome, Wizard } from "./phone-setup.js";

const CONFIG_KEY = "phone.config";
const BACKUP_ASKED_KEY = "phone.backupAsked"; // the learned sound (its time) a backup was offered for
const TEST_ASKED_KEY = "phone.testDataAsked"; // the Shabbat (window start) its test data was offered for
// The "test data" switch (feature_log: shabbat): band features of the last Shabbat, never audio.
const TEST_FILE = { kind: "test_data", name: () => `elevator-test-data-${today()}.zip`, mime: "application/zip" };
const BACKUP_SKIP_KEY = "phone.backupSkip"; // an imported file: it is a backup already
const WORKER_SILENCE_MS = 30000; // the worker posts its state at least every 10 s
const UNPLUGGED_WARN_MS = 3 * 60 * 1000; // warn when a listening phone has been off the charger this long
const DEFAULT_RATE = 16000;
// "Listen on this phone": nothing is known yet, and nothing needs to be.
const START_CONFIG = `# This phone listens: it learns the elevator's sound and cycle by itself.
# The city and the building's floors are added from the setup steps on the screen.
`;
const TEMPLATE = `# The building this phone listens in. Everything is optional: the phone learns the
# elevator's sound and cycle by itself during the first hour it hears the elevator run.
anchor:
  floor: "2"                                  # the floor this phone is on
# Without floors and route the screen shows only when the elevator leaves this floor.
building:
  floors: ["0", "1", "2", "3", "4", "5"]      # bottom -> top
elevator:
  route: ["0", "2", "4", "5", "3", "1"]       # one full round, in the order it stops
  dwell_seconds: 10
# Without a place no candle-lighting or havdalah times are shown.
calendar:
  latitude: 31.778
  longitude: 35.235
  elevation_m: 754
  israel: true
  candle_lighting_minutes: 40
# Phone only. feature_log: spectra also keeps the band levels (100 Hz bands, 10 per second,
# no audio) of the last feature_log_hours, so \`calibrate --features\` can re-run on a PC.
phone:
  feature_log: "off"
  feature_log_hours: 36
  min_cycle_seconds: 90
  learn_min_minutes: 60
# To skip learning, give the sound yourself (from \`calibrate\` on a recording):
# detector:
#   band_hz: [600, 2200]
#   threshold_db: 25
`;

// The files a user can take out of the phone (to Downloads) and put back. Import of a building config also
// takes learned-config.yaml (it names the sound, so the phone does not learn again).
const FILES = [
  { kind: "config", exp: true, imp: true, name: () => "elevator-config.yaml", mime: "text/yaml" },
  { kind: "learned", exp: true, imp: true, name: () => "learned-sound.json", mime: "application/json", needs: "learned" },
  { kind: "learned_config", exp: true, imp: false, name: () => "learned-config.yaml", mime: "text/yaml", needs: "learned" },
  { kind: "events", exp: true, imp: false, name: () => `elevator-events-${today()}.jsonl`, mime: "text/plain" },
  { kind: "backup", exp: true, imp: true, name: () => `elevator-backup-${today()}.zip`, mime: "application/zip" },
];

const lsGet = (k) => { try { return localStorage.getItem(k); } catch { return null; } };
const lsSet = (k, v) => { try { if (v == null) localStorage.removeItem(k); else localStorage.setItem(k, v); } catch { /* ignore */ } };
const today = () => new Date().toLocaleDateString("sv"); // YYYY-MM-DD, local
const $ = (id) => document.getElementById(id);
export const isStandalone = () => window.matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;

export class LocalApiClient {
  constructor(onState, onTransport, t) {
    this.onState = onState;
    this.onTransport = onTransport;
    this.t = t;
    this.transport = "connecting";
    this.lastState = null;
    this.lastContact = 0;
    this.clock = { offsetMs: 0, rtt: null, rate: 1 }; // the tracker runs on this device's clock
    this.worker = null;
    this.pending = new Map();
    this.nextId = 1;
    this.engine = { phase: "off", detail: "" };
    this.mic = { state: "off", detail: "" };
    this.lastChunkAt = 0;
    this.ctx = null;
    this.stream = null;
    this.source = null;
    this.node = null;
    this.config = lsGet(CONFIG_KEY);
    this.raw = new RawRecorder(this, t);
    this.panel = new PhonePanel(this);
  }

  now() { return Date.now(); }

  /** Is the microphone open and heard? The page says "listening" only then. */
  listening() {
    return isListening({ mic: this.mic, ctxState: this.ctx && this.ctx.state, lastChunkAt: this.lastChunkAt, now: Date.now() });
  }

  micProblem() { return this.config ? micProblem(this.mic, Date.now()) : null; }

  /** "Tap to start" is only for sound that waits for a tap: over a microphone problem it would
   * cover the warning, and tapping it would not help. */
  _needTap() {
    this.panel.needTap(!!this.ctx && this.ctx.state !== "running" && !["blocked", "lost", "asking"].includes(this.mic.state));
  }

  _setTransport(t) {
    if (t !== this.transport) {
      this.transport = t;
      this.onTransport && this.onTransport(t);
    }
  }

  /** A request to the worker that is answered by a message carrying the same id. */
  _call(msg, transfer, timeoutMs = 60000) {
    if (!this.worker) return Promise.reject(new Error("not running"));
    const id = this.nextId++;
    const p = new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      setTimeout(() => { if (this.pending.delete(id)) reject(new Error("timeout")); }, timeoutMs);
    });
    this.worker.postMessage({ ...msg, id }, transfer || []);
    return p;
  }

  async fetchJson(path) {
    const r = await this._call({ type: "get", path }, null, 10000);
    if (r.status !== 200) throw new Error("HTTP " + r.status);
    return r.body;
  }

  async start() {
    registerServiceWorker();
    if (navigator.storage && navigator.storage.persist) {
      navigator.storage.persist().then((ok) => { this.persisted = ok; this.panel.update(); });
    }
    if (!this.config) {
      if (new URLSearchParams(location.search).get("import")) {
        // starting from a file: Python loads (to check it), nothing listens yet
        this._startWorker(null, DEFAULT_RATE);
        this._setTransport("setup");
        this.panel.openImport();
        return;
      }
      this.config = START_CONFIG;
      lsSet(CONFIG_KEY, START_CONFIG);
    }
    await this.run(this.config);
    this.watchdog = setInterval(() => this._watch(), 5000);
    this._watchBattery();
    // In the background (another app in front, the screen off) Android gives Chrome silence and
    // freezes the page, so nothing is tracked there anyway: close the microphone and the audio
    // engine so a phone left like this after Shabbat does not spend its battery, and open them
    // again when the app is in front. Also save what the tracker knows: it may be closed next.
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "hidden") {
        this.send("save");
        this.raw.closeFile();
        this._pause();
      } else this._resume();
    });
    window.addEventListener("pagehide", () => { this.send("save"); this.raw.closeFile(); });
  }

  stop() {
    clearInterval(this.watchdog);
    this._stopWorker();
    this._stopAudio();
  }

  async run(config) {
    if (!micSupported()) { // nothing can be heard here: say so instead of failing silently
      this.mic = { state: "blocked", detail: "", reason: "unsupported" };
      this.panel.update();
      return;
    }
    // the audio context comes first: its sample rate is the one the tracker must use
    if (!this.ctx) {
      this.ctx = new AudioContext({ sampleRate: DEFAULT_RATE, latencyHint: "playback" });
      await this.ctx.audioWorklet.addModule(new URL("./phone-worklet.js", import.meta.url));
    }
    this._startWorker(config, this.ctx.sampleRate);
    await this._startAudio();
  }

  _startWorker(config, sampleRate) {
    this._stopWorker();
    this.engine = { phase: "loading", detail: "" };
    const w = new Worker(new URL("./phone-worker.js", import.meta.url), { type: "module" });
    this.worker = w;
    this.workerStarted = Date.now();
    w.onmessage = (ev) => this._onWorker(ev.data);
    w.onerror = (e) => { this.engine = { phase: "error", detail: e.message || "worker failed" }; this.panel.update(); };
    // relative to the page, so the site also works from a sub-path (GitHub Pages)
    w.postMessage({ type: "boot", config, sampleRate, bundleUrl: new URL("phone/tracker.zip", location.href).href });
    this.panel.update();
  }

  _stopWorker() {
    if (this.worker) this.worker.terminate();
    this.worker = null;
    for (const p of this.pending.values()) p.reject(new Error("restarted"));
    this.pending.clear();
  }

  _onWorker(m) {
    if (m.type === "state") {
      this.everReady = true;
      const s = JSON.parse(m.json);
      this.lastState = s;
      this.lastContact = Date.now();
      this._setTransport("sse");
      this.onState(s);
      this.panel.update();
    } else if (m.type === "status") {
      this.engine = { phase: m.phase, detail: m.detail || "" };
      if (m.phase === "error") {
        this._setTransport("down");
        if (!this.everReady && this.config) this.panel.open("error"); // most likely the config: show it with the error
      }
      this.panel.update();
    } else if (m.id !== undefined) { // reply, file, imported, checked
      const p = this.pending.get(m.id);
      if (p) { this.pending.delete(m.id); p.resolve(m); }
    }
  }

  async _startAudio() {
    this._stopAudio();
    // Several things may open the microphone (Try again, the permission turning to granted, the
    // app coming back to the front, the watchdog): only the newest start may finish, or two
    // streams would feed the tracker the same sound twice.
    const seq = this.audioSeq;
    const stale = () => seq !== this.audioSeq;
    const test = new URLSearchParams(location.search).get("testaudio");
    this._watchMicPermission();
    this.mic = { state: "asking", detail: "", askedAt: Date.now() }; // until Chrome answers, nothing is heard
    this._needTap();
    this.panel.update();
    try {
      if (test) {
        // testing on a PC: a recording played into the tracker (not to the speakers)
        const el = new Audio(new URL(test, location.href).href);
        el.loop = false;
        this.testEl = el;
        this.source = this.ctx.createMediaElementSource(el);
        await el.play();
        if (stale()) { el.pause(); return; }
        this.mic = { state: "test", detail: test };
      } else {
        const stream = await navigator.mediaDevices.getUserMedia({
          audio: { echoCancellation: false, noiseSuppression: false, autoGainControl: false, channelCount: 1 },
        });
        if (stale()) { for (const t of stream.getTracks()) t.stop(); return; }
        this.stream = stream;
        this.source = this.ctx.createMediaStreamSource(this.stream);
        const tr = this.stream.getAudioTracks()[0];
        const s = tr.getSettings ? tr.getSettings() : {};
        const { deviceId, groupId, ...settings } = s; // (for a raw recording's notes, without the ids)
        this.micSettings = settings;
        // the phone's own processing squashes a buzz: say if it stayed on
        const on = ["autoGainControl", "noiseSuppression", "echoCancellation"].filter((k) => s[k] === true);
        const mic = this.mic = { state: "on", detail: on.join(", "), openedAt: Date.now(), mutedAt: tr.muted ? Date.now() : 0 };
        tr.addEventListener("ended", () => { if (stale()) return; this.mic = { state: "lost", detail: "" }; this.panel.update(); });
        // open, but Android gives it silence (its microphone switch, or a call)
        tr.addEventListener("mute", () => { mic.mutedAt = Date.now(); this.panel.update(); });
        tr.addEventListener("unmute", () => { mic.mutedAt = 0; this.panel.update(); });
      }
    } catch (e) {
      if (stale()) return; // a newer start decides
      const reason = micRefusal(e, await micPermissionState(), micSupported());
      if (stale()) return;
      this.mic = { state: "blocked", detail: String(e && e.message || e), reason };
      this._needTap();
      this.panel.update();
      return;
    }
    this.node = new AudioWorkletNode(this.ctx, "tracker-capture", { numberOfInputs: 1, numberOfOutputs: 0 });
    this.node.port.onmessage = (ev) => {
      this.lastChunkAt = Date.now();
      const d = ev.data;
      this.raw.push(d, this.ctx.sampleRate); // first: the tracker takes the buffer
      if (this.worker) this.worker.postMessage({ type: "audio", ...d }, [d.pcm.buffer]);
    };
    this.source.connect(this.node);
    if (this.ctx.state !== "running") {
      try { await this.ctx.resume(); } catch { /* needs a tap */ }
    }
    this._needTap();
    this.panel.update();
  }

  _stopAudio() {
    this.audioSeq = (this.audioSeq || 0) + 1; // a start still waiting for the microphone gives up
    if (this.source) try { this.source.disconnect(); } catch { /* ignore */ }
    if (this.node) this.node.port.onmessage = null;
    if (this.stream) for (const t of this.stream.getTracks()) t.stop();
    if (this.testEl) this.testEl.pause();
    this.source = this.node = this.stream = this.testEl = null;
  }

  /** Chrome tells a page whether the phone is plugged in, without a permission: a listening phone
   * left on its battery would go flat during Shabbat, so say so after a few minutes. */
  async _watchBattery() {
    if (!navigator.getBattery) return; // other browsers: nothing to show
    try { this.battery = await navigator.getBattery(); } catch { return; }
    this.unpluggedWarnMs = UNPLUGGED_WARN_MS;
    const changed = () => {
      // a new time off the charger warns again, even after the last warning was dismissed
      this.unpluggedSince = this.battery.charging ? null : Date.now();
      this.batteryDismissed = false;
      this.panel.update();
    };
    this.battery.addEventListener("chargingchange", changed);
    this.battery.addEventListener("levelchange", () => this.panel.update());
    changed();
  }

  /** Off the charger long enough to warn about (the chip says so until it is plugged in). */
  unplugged() {
    return !!(this.battery && this.unpluggedSince && Date.now() - this.unpluggedSince >= this.unpluggedWarnMs);
  }

  /** ... and the banner, until it is closed. */
  unpluggedWarning() { return this.unplugged() && !this.batteryDismissed; }

  _pause() {
    if (this.paused || !this.ctx || this.testEl) return; // a test recording plays on (PC testing)
    this.paused = true;
    this._stopAudio();
    this.mic = { state: "paused", detail: "" };
    this.ctx.suspend().catch(() => {});
  }

  /** "Try again" on the warning: a tap, so Chrome may ask again after a closed question. */
  async retryMic() {
    const before = this.mic.reason;
    try { await this.ctx.resume(); } catch { /* the tap screen follows */ }
    await this._startAudio();
    // refused again, at once and without a question: show that the tap did something
    if (this.mic.state === "blocked" && this.mic.reason === before) { this.mic.again = true; this.panel.update(); }
  }

  /** The permission changed while the page is open: allowed, start listening without a tap; taken
   * away, say so at once. */
  async _watchMicPermission() {
    if (this.micPermission || !navigator.permissions) return;
    try { this.micPermission = await navigator.permissions.query({ name: "microphone" }); } catch { return; }
    this.micPermission.addEventListener("change", () => {
      if (this.paused || this.testEl) return;
      const st = this.micPermission.state;
      if (st === "granted" && this.mic.state === "blocked") this._startAudio();
      else if (st === "denied" && this.mic.state !== "blocked") {
        this._stopAudio();
        this.mic = { state: "blocked", detail: "", reason: "denied" };
        this._needTap();
        this.panel.update();
      }
    });
  }

  async _resume() {
    if (!this.paused) return;
    this.paused = false;
    // the frozen worker answers again in a moment: do not take its silence for a crash
    this.lastContact = this.lastChunkAt = Date.now();
    // not waited for: without a tap it may never answer, and the microphone must be tried anyway
    this.ctx.resume().catch(() => { /* needs a tap: the page asks for one */ });
    await this._startAudio();
  }

  async tapToStart() {
    try { await this.ctx.resume(); } catch { /* ignore */ }
    this._needTap();
    this.panel.update();
  }

  _watch() {
    const now = Date.now();
    // a worker that stopped answering (crashed, out of memory): start it again; the state
    // comes back from storage
    // (not one that never started: a config error would only repeat)
    if (this.worker && this.everReady && this.engine.phase !== "loading"
        && now - Math.max(this.lastContact, this.workerStarted) > WORKER_SILENCE_MS) {
      this._setTransport("down");
      this._startWorker(this.config, this.ctx.sampleRate);
    }
    // no audio for a while: open the microphone again (allowed without a tap once granted)
    if (this.paused) return;
    if (this.ctx && this.ctx.state === "running" && this.mic.state !== "test"
        && !(this.mic.state === "blocked" && this.mic.reason !== "busy") // never ask again by itself
        && !(this.mic.state === "asking" && this.micPermission?.state !== "granted") // the question is still open
        && now - this.lastChunkAt > AUDIO_SILENCE_MS && now - (this.audioRestartAt || 0) > AUDIO_SILENCE_MS) {
      this.audioRestartAt = now;
      this._startAudio();
    }
    this._needTap();
    this.panel.update();
  }

  /** Check a config in Python first; save and restart only if the phone can run it. */
  async saveConfig(text) {
    let r = null;
    try {
      r = await this._call({ type: "check_config", text }, null, 20000);
    } catch { /* no worker to ask: the config is checked when the tracker starts */ }
    if (r && !r.ok) throw new Error(r.error);
    await this._applyConfig(text);
  }

  /** Save the config and start the tracker on it. While listening, only the tracker restarts (the
   *  microphone stays open, and the setup steps go on without a page reload); otherwise the page
   *  starts again. */
  async _applyConfig(text) {
    lsSet(CONFIG_KEY, text);
    if (!this.config || !this.ctx || !this.worker) { reloadClean(); return; }
    this.config = text;
    this.send("save"); // what the tracker knows, before it stops
    await new Promise((r) => setTimeout(r, 400));
    this.everReady = false; // a config that does not start shows its error
    this._startWorker(text, this.ctx.sampleRate);
  }

  /** The bytes of one file (see FILES), or null when there is none of that kind yet. */
  async exportFile(kind) {
    if (kind === "config") return this.config ? new TextEncoder().encode(this.config) : null;
    const r = await this._call({ type: "export_file", kind });
    return r.data;
  }

  /** Put a picked file in place (checked in Python; nothing changes if it is wrong), then restart. */
  async importFile(kind, file) {
    const buf = await file.arrayBuffer();
    const r = await this._call({ type: "import_file", kind, data: new Uint8Array(buf) }, [buf], 120000);
    if (!r.ok) throw new Error(r.error);
    if (kind !== "config") lsSet(BACKUP_SKIP_KEY, "1");
    if (r.config) this._applyConfig(r.config);
    else {
      // a learned sound or a backup without a config: listen with no settings
      if (!this.config) lsSet(CONFIG_KEY, START_CONFIG);
      reloadClean();
    }
    return r.message;
  }

  send(type) { if (this.worker) this.worker.postMessage({ type }); }
}

/** Can this browser give a page a microphone at all? (Not without HTTPS, nor in some apps' browsers.) */
const micSupported = () => !!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia && window.AudioWorkletNode);

async function micPermissionState() {
  try { return (await navigator.permissions.query({ name: "microphone" })).state; } catch { return null; }
}

/** A download to the phone's Downloads folder. (Not the share sheet: Chrome on Android shares
 * only some file types, .txt and media but not .zip, .json or .yaml, though canShare() says yes.) */
function saveFile(name, data, mime, keepMs = 1000) {
  const file = new File([data], name, { type: mime });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(file);
  a.download = name;
  document.body.append(a);
  a.click();
  setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, keepMs);
}

/** Start again (the tracker reads its files anew), without the one-time ?import=1. */
function reloadClean() {
  const u = new URL(location.href);
  if (!u.searchParams.has("import")) { location.reload(); return; }
  u.searchParams.delete("import");
  location.replace(u.toString());
}

function registerServiceWorker() {
  if (!("serviceWorker" in navigator)) return;
  navigator.serviceWorker.register(new URL("./phone-sw.js", import.meta.url)).catch((e) => console.warn("service worker", e));
}

export async function leavePhoneMode() {
  lsSet("set.phone", null);
  forgetRawRecording();
  if ("serviceWorker" in navigator) {
    for (const r of await navigator.serviceWorker.getRegistrations()) {
      if (r.active && r.active.scriptURL.endsWith("/phone-sw.js")) await r.unregister();
    }
  }
  const u = new URL(location.href);
  u.searchParams.delete("phone");
  u.searchParams.delete("testaudio");
  u.searchParams.delete("import");
  location.href = u.toString();
}

// ---------------------------------------------------------------- install ("add to home screen")
// app.js keeps Chrome's beforeinstallprompt event in window.__install (it fires early, before
// this module loads).
async function promptInstall() {
  const ev = window.__install && window.__install.evt;
  if (!ev) return false;
  window.__install.evt = null; // one use only
  await ev.prompt();
  try { await ev.userChoice; } catch { /* ignore */ }
  return true;
}

// ---------------------------------------------------------------- panel and header chip
class PhonePanel {
  constructor(api) {
    this.api = api;
    this.t = api.t;
    this.dlg = $("phone");
    this.chip = $("btn-phone");
    this.chip.hidden = false;
    this.chip.addEventListener("click", () => this.open("status"));
    this.tap = $("phone-tap");
    this.tap.addEventListener("click", () => api.tapToStart());
    $("phone-mic-retry").addEventListener("click", () => api.retryMic());
    $("phone-battery-close").addEventListener("click", () => { api.batteryDismissed = true; this.update(); });
    this.picker = $("phone-file");
    this._buildFiles();

    $("phone-save").addEventListener("click", () => this._run($("phone-save"), async () => {
      await api.saveConfig($("phone-cfg").value);
    }));
    this.wizard = new Wizard(api, this.t);
    this.place = new PlaceDialog(api, this.t);
    this.install = new InstallDialog(this.t, promptInstall);
    this.welcome = new Welcome(api, this.t, { place: this.place, wizard: this.wizard, install: this.install, standalone: isStandalone });
    this.cards = new MainCards(api, this.t, { wizard: this.wizard });
    $("phone-wizard").addEventListener("click", () => { this.dlg.close(); this.wizard.open(); });
    $("phone-place").addEventListener("click", () => { this.dlg.close(); this.place.open(); });
    $("phone-template").addEventListener("click", () => {
      if (!$("phone-cfg").value.trim() || confirm(this.t("phone.template_confirm"))) $("phone-cfg").value = TEMPLATE;
    });
    $("phone-learn").addEventListener("click", () => api.send("learn_now"));
    $("phone-relearn").addEventListener("click", () => {
      if (confirm(this.t("phone.relearn_confirm"))) api.send("relearn");
    });
    $("phone-install-btn").addEventListener("click", () => this._install());
    $("phone-leave").addEventListener("click", () => { if (confirm(this.t("phone.leave_confirm"))) leavePhoneMode(); });
    window.addEventListener("appinstalled", () => this.update());
    this.dlg.addEventListener("close", () => this.setMessage(""));

    // starting from a file (?import=1): pick it, or listen without one; closing goes back to the start
    const imp = $("phone-import");
    $("phone-import-pick").addEventListener("click", async () => {
      const kind = (name) => /\.zip$/i.test(name) ? "backup" : /\.json$/i.test(name) ? "learned" : "config";
      const btn = $("phone-import-pick");
      btn.disabled = true;
      try {
        await this._pick(async (file) => {
          this.importing = true;
          showIn($("phone-import-msg"), this.t("phone.form.loading"));
          await api.importFile(kind(file.name), file);
        });
      } catch (e) {
        this.importing = false;
        showIn($("phone-import-msg"), String(e && e.message || e), "bad");
      } finally {
        btn.disabled = false;
      }
    });
    $("phone-import-skip").addEventListener("click", () => { this.importing = true; lsSet(CONFIG_KEY, START_CONFIG); reloadClean(); });
    imp.addEventListener("close", () => { if (!this.importing) leavePhoneMode(); });

    // test data: the switch, its file, and ?testdata=1 in a link (turns the switch on once)
    this.wantTestData = new URLSearchParams(location.search).get("testdata") === "1";
    $("phone-test-data").addEventListener("change", (e) => this._setTestData(e.target.checked));
    $("phone-test-save").addEventListener("click", (e) => this._run(e.target, () => this._export(TEST_FILE)));
    $("phone-test-ready-yes").addEventListener("click", async () => {
      $("phone-test-ready").close();
      try {
        await this._export(TEST_FILE);
      } catch (e) {
        this.open("status");
        this.setMessage(String(e && e.message || e), "bad");
      }
    });

    // the raw recording (hidden, see phone-raw.js); big files: the download needs its address longer
    api.raw.wire((btn, fn) => this._run(btn, fn), (name, blob, mime) => saveFile(name, blob, mime, 10 * 60000),
      (text, cls) => this.setMessage(text, cls));

    $("phone-backup-yes").addEventListener("click", async () => {
      $("phone-backup").close();
      try {
        await this._export(FILES.find((f) => f.kind === "backup"));
      } catch (e) {
        this.open("status");
        this.setMessage(String(e && e.message || e), "bad");
      }
    });
  }

  /** The test data switch: written to the config (phone.feature_log), then the tracker restarts. */
  async _setTestData(on) {
    this.testBusy = true;
    this.update();
    try {
      const a = this.api;
      const r = await a._call({ type: "form_config", text: a.config || "", form: { test_data: on } }, null, 90000);
      if (!r.ok) throw new Error(r.error && r.error.message || r.error);
      await a.saveConfig(r.text);
    } catch (e) {
      this.setMessage(String(e && e.message || e), "bad");
    } finally {
      this.testBusy = false;
      this.update();
    }
  }

  /** ?testdata=1 in the link: once the tracker runs, turn the switch on (once), and take it out
   *  of the address. */
  _maybeTestDataFromLink() {
    const a = this.api, ph = a.lastState && a.lastState.phone;
    if (!this.wantTestData || a.engine.phase !== "ready" || !ph || this.testBusy) return;
    this.wantTestData = false;
    const u = new URL(location.href);
    u.searchParams.delete("testdata");
    history.replaceState(null, "", u.toString());
    if (ph.feature_log !== "shabbat") this._setTestData(true);
  }

  /** How much test data is kept: hours (from the 10-minute segments) and MB. */
  _testFacts(td) {
    const h = td && td.first != null ? (td.last - td.first + 600) / 3600 : 0;
    return { hours: (Math.round(h * 10) / 10).toLocaleString(document.documentElement.lang || undefined), mb: Math.max(1, Math.round((td ? td.bytes : 0) / 1e6)) };
  }

  /** Once per Shabbat, when it is over (after havdalah and the elevator window): offer to save
   *  that Shabbat's test data. Nothing is ever sent by itself. */
  _maybeAskTestData() {
    const s = this.api.lastState, td = s && s.phone && s.phone.test_data;
    if (!td || !td.segments || !td.span) return;
    const sp = td.span;
    if (Date.now() / 1000 < Math.max(sp.window_end, sp.end)) return;
    const cal = s.calendar;
    if (cal && cal.enabled && cal.now && (cal.now.in_elevator_window || cal.now.issur_melacha)) return;
    const stamp = String(sp.window_start);
    if (lsGet(TEST_ASKED_KEY) === stamp || document.querySelector("dialog[open]")) return;
    lsSet(TEST_ASKED_KEY, stamp);
    $("phone-test-ready-text").textContent = this.t("test.ready_text", this._testFacts(td));
    $("phone-test-ready").showModal();
  }

  /** Once per learned sound, after the Shabbat it was learned (or re-checked) in: offer a backup,
   *  so a cleared browser or a new phone need not learn again. Never inside the elevator window. */
  _maybeAskBackup() {
    const s = this.api.lastState, lv = s && s.phone && s.phone.learned;
    if (!lv || !lv.at) return;
    const stamp = String(lv.rechecked_at || lv.at);
    if (lsGet(BACKUP_SKIP_KEY)) { lsSet(BACKUP_ASKED_KEY, stamp); lsSet(BACKUP_SKIP_KEY, null); return; }
    if (lsGet(BACKUP_ASKED_KEY) === stamp) return;
    const cal = s.calendar;
    if (cal && cal.enabled && cal.now && (cal.now.in_elevator_window || cal.now.issur_melacha)) return;
    if (document.querySelector("dialog[open]")) return;
    lsSet(BACKUP_ASKED_KEY, stamp);
    $("phone-backup").showModal();
  }

  _buildFiles() {
    const box = $("phone-files");
    box.textContent = "";
    this.fileRows = {};
    for (const f of FILES) {
      const row = document.createElement("div");
      row.className = "file-row";
      const name = document.createElement("div");
      name.className = "file-name";
      const title = document.createElement("span");
      title.dataset.i18n = `phone.file.${f.kind}`;
      title.textContent = this.t(title.dataset.i18n);
      const hint = document.createElement("small");
      hint.dataset.i18n = `phone.file.${f.kind}_hint`;
      hint.textContent = this.t(hint.dataset.i18n);
      name.append(title, hint);
      const btns = document.createElement("div");
      btns.className = "file-btns";
      const mk = (key, fn) => {
        const b = document.createElement("button");
        b.type = "button";
        b.dataset.i18n = key;
        b.textContent = this.t(key);
        b.addEventListener("click", () => this._run(b, fn));
        btns.append(b);
        return b;
      };
      const exp = f.exp ? mk("phone.export", () => this._export(f)) : null;
      const imp = f.imp ? mk("phone.import", () => this._import(f)) : null;
      row.append(name, btns);
      box.append(row);
      this.fileRows[f.kind] = { exp, imp, f };
    }
  }

  async _export(f) {
    const data = await this.api.exportFile(f.kind);
    if (!data) { this.setMessage(this.t("phone.nothing_yet"), "warn"); return; }
    saveFile(f.name(), data, f.mime);
    this.setMessage(this.t("phone.saved", { name: f.name() }), "ok");
  }

  _import(f) {
    return this._pick(async (file) => this.setMessage(await this.api.importFile(f.kind, file), "ok"));
  }

  /** Android's file picker; then fn(file). Resolves when that is done or the picker was closed. */
  _pick(fn) {
    return new Promise((resolve, reject) => {
      const p = this.picker;
      p.value = "";
      p.onchange = async () => {
        const file = p.files && p.files[0];
        if (!file) { resolve(); return; }
        try {
          await fn(file);
          resolve();
        } catch (e) { reject(e); }
      };
      p.click();
      // a closed picker sends no event: the button is released when the page gets focus back
      window.addEventListener("focus", () => setTimeout(() => { if (!p.files || !p.files.length) resolve(); }, 1000), { once: true });
    });
  }

  /** Run a button's action: busy while it runs, its error shown in the panel. */
  async _run(btn, fn) {
    if (btn.disabled) return;
    btn.disabled = true;
    btn.classList.add("busy");
    this.setMessage("");
    try {
      await fn();
    } catch (e) {
      this.setMessage(String(e && e.message || e), "bad");
    } finally {
      btn.disabled = false;
      btn.classList.remove("busy");
      this.update();
    }
  }

  setMessage(text, cls) {
    const m = $("phone-msg");
    m.hidden = !text;
    m.textContent = text || "";
    m.className = "message" + (cls ? " " + cls : "");
  }

  async _install() {
    if (!(await promptInstall())) $("phone-install-manual").hidden = false;
    this.update();
  }

  /** ?import=1 with nothing set up yet: the first setup from a file. */
  openImport() {
    $("phone-import").showModal();
    this.update();
  }

  /** where: error (a config that does not start), status, install */
  open(where) {
    const cfg = this.api.config;
    $("phone-cfg").value = cfg || TEMPLATE;
    $("phone-cfg-box").open = where === "error";
    $("phone-install-manual").hidden = true;
    if (where === "error") this.setMessage(this.t("phone.engine_error", { detail: this.api.engine.detail }), "bad");
    if (!this.dlg.open) this.dlg.showModal();
    this.update(); // (fills the panel only while it is open)
    const target = { error: "phone-sec-building", install: "phone-sec-install" }[where];
    if (target) $(target).scrollIntoView({ block: "start" });
    else this.dlg.scrollTop = 0;
  }

  needTap(on) { this.tap.hidden = !on; }

  /** One line for the header chip and the panel: what the phone is doing, and whether it needs help. */
  _summary() {
    const a = this.api, t = this.t;
    const s = a.lastState, ph = s && s.phone;
    if (!a.config) return { text: t("phone.chip.setup"), cls: "warn" };
    if (a.engine.phase === "error") return { text: t("phone.chip.error"), cls: "bad" };
    if (a.micProblem()) return { text: t("phone.chip.mic_off"), cls: "bad" };
    if (a.ctx && a.ctx.state !== "running" && a.mic.state !== "asking") return { text: t("phone.chip.tap"), cls: "warn" };
    if (a.unplugged()) return { text: t("phone.chip.unplugged"), cls: "warn" };
    if (a.raw.on && !a.raw.elsewhere) return a.raw.failing ? { text: t("raw.chip_failing"), cls: "warn" } : { text: t("raw.chip"), cls: "rec" };
    if (!ph || !a.listening()) return { text: t("phone.chip.starting"), cls: "" };
    const l = learning(s);
    if (l && l.inWindow) return { text: t("phone.chip.learning", { n: l.n, m: l.m }), cls: "" };
    return { text: t("phone.chip.listening"), cls: "ok" };
  }

  /** The warning that this phone does not listen: why, and the steps that allow the microphone.
   * Written only when it changes, so a screen reader does not read it again and again. */
  _micWarning(why) {
    const t = this.t, again = !!this.api.mic.again;
    const key = why && [why, again, document.documentElement.lang].join();
    if (key === this.micKey) return;
    this.micKey = key;
    const help = $("phone-mic-help");
    help.textContent = "";
    if (why) {
      $("phone-mic-text").textContent = t("phone.micwarn." + why);
      $("phone-mic-again").hidden = !again;
      $("phone-mic-retry").hidden = why === "none" || why === "unsupported";
      for (const [i, part] of micHelp(why).entries()) {
        const h = document.createElement("h3");
        h.textContent = (i ? t("phone.michelp.still") + " " : "") + t(`phone.michelp.${part}`);
        const ol = document.createElement("ol");
        for (const line of t(`phone.michelp.${part}_steps`).split("\n")) {
          const li = document.createElement("li");
          li.textContent = line;
          ol.append(li);
        }
        help.append(h, ol);
      }
    }
    $("phone-mic").hidden = !why;
  }

  update() {
    const a = this.api, t = this.t;
    const sum = this._summary();
    this.chip.className = "icon-btn phone-chip " + sum.cls;
    $("phone-chip-text").textContent = sum.text;
    this.chip.title = t("phone.title") + ": " + sum.text;
    this.chip.setAttribute("aria-label", this.chip.title);
    const warn = a.unpluggedWarning();
    if (warn) $("phone-battery-text").textContent = t("phone.battery_warning", { level: Math.round(a.battery.level * 100) });
    $("phone-battery").hidden = !warn;
    this._maybeAskTestData();
    this._maybeAskBackup();
    this.cards.update();
    this.welcome.maybe();
    if ($("phone-import").open) $("phone-import-loading").hidden = a.engine.phase === "ready" || a.engine.phase === "error";
    $("phone-import-pick").disabled = !$("phone-import").open || (a.engine.phase !== "ready" && a.engine.phase !== "error");
    // not listening: a warning that stays until it is fixed, with the way to fix it
    this._micWarning(a.micProblem());
    this._maybeTestDataFromLink();
    if (!this.dlg.open) return;

    const s = a.lastState, ph = s && s.phone;
    const ready = a.engine.phase === "ready";
    // status
    const rows = [];
    const engine = a.engine.phase === "error" ? t("phone.engine.error")
      : a.engine.phase === "ready" ? t("phone.engine.ready") : t("phone.engine.loading");
    rows.push([t("phone.status.engine"), engine, a.engine.phase === "error" ? "bad" : ""]);
    if (a.config) {
      const ago = a.lastChunkAt ? Math.round((Date.now() - a.lastChunkAt) / 1000) : null;
      const micText = t("phone.mic." + (a.mic.state || "off"))
        + (a.mic.state === "on" && ago !== null ? " · " + t("phone.mic.last_audio", { s: ago }) : "");
      rows.push([t("phone.status.mic"), micText, a.micProblem() ? "bad" : ""]);
      if (a.mic.state === "on" && a.mic.detail) rows.push(["", t("phone.mic.processing", { what: a.mic.detail }), "warn"]);
      if (a.mic.state === "blocked") rows.push(["", t("phone.mic.blocked_help"), "warn"]);
      if (s && s.sync) rows.push([t("phone.status.tracker"), ph && ph.learning ? t("phone.tracker.learning") : t("state." + s.sync.state), ""]);
    }
    if (a.battery) {
      const level = Math.round(a.battery.level * 100);
      rows.push([t("phone.status.power"), t(a.battery.charging ? "phone.power.charging" : "phone.power.battery", { level }),
        a.battery.charging ? "" : "warn"]);
    }
    rows.push([t("phone.status.storage"), a.persisted === undefined ? "…" : a.persisted ? t("phone.storage.kept") : t("phone.storage.may_clear"),
      a.persisted === false ? "warn" : ""]);
    const dl = $("phone-status");
    dl.textContent = "";
    for (const [k, v, cls] of rows) {
      const dt = document.createElement("dt"); dt.textContent = k;
      const dd = document.createElement("dd"); dd.textContent = v; if (cls) dd.className = cls;
      dl.append(dt, dd);
    }
    const lvl = s && s.stream && s.stream.level_dbfs;
    $("phone-level").hidden = lvl == null;
    if (lvl != null) {
      $("phone-level-bar").value = Math.max(0, Math.min(90, lvl + 90));
      $("phone-level-text").textContent = `${lvl} dBFS`;
    }

    // sound
    const prog = $("phone-learn-progress");
    let soundText;
    prog.hidden = true;
    if (!a.config) soundText = t("phone.sound.not_yet");
    else if (!ph) soundText = "…";
    else if (ph.sound_in_config) soundText = t("phone.sound.from_config");
    else if (ph.learning) {
      const l = learning(s);
      prog.hidden = !l.inWindow;
      prog.max = l.m;
      prog.value = l.n;
      soundText = l.inWindow ? t("phone.sound.learning", { n: l.n, m: l.m }) : t("learn.waiting_hint");
      if (ph.last_try) soundText += " " + t("phone.sound.last_try", { time: fmtTime(ph.last_try.at), why: ph.last_try.why });
    } else if (ph.learned) {
      const l = ph.learned;
      const v = { time: fmtTime(l.at), cycle: l.cycle_seconds, band: ltr(l.band_hz ? l.band_hz.join("–") : "?"), n: l.sounds };
      soundText = t(l.sounds ? "phone.sound.learned" : "phone.sound.learned_short", v);
    } else soundText = "…";
    $("phone-sound-text").textContent = soundText;
    $("phone-learn").hidden = !(ph && ph.learning);
    $("phone-relearn").hidden = !(ph && ph.learned && !ph.sound_in_config);

    // building
    let bText = t("phone.building.none");
    if (a.config && s && s.building) {
      const fl = s.building.floors || [];
      const known = !(s.layout && s.layout.floors_known === false);
      bText = known
        ? t("phone.building.summary", { n: fl.length, from: fl[0] ?? "", to: fl[fl.length - 1] ?? "", floor: ph ? ph.anchor_floor : "?" })
        : t("phone.building.floor_only");
      bText += " " + (s.calendar && s.calendar.location_set === false ? t("phone.building.no_place") : t("phone.building.place_set"));
    } else if (a.config) bText = "…";
    $("phone-building-text").textContent = bText;

    // files: export needs the running tracker (or a config); import needs Python
    for (const { exp, imp, f } of Object.values(this.fileRows)) {
      const have = f.kind === "config" ? !!a.config : !!a.config && ready && !!ph && (!f.needs || !!ph.learned);
      if (exp && !exp.classList.contains("busy")) exp.disabled = !have;
      if (imp && !imp.classList.contains("busy")) imp.disabled = !ready && a.engine.phase !== "error";
    }
    $("phone-files-loading").hidden = ready || a.engine.phase === "error";

    // install
    $("phone-sec-install").hidden = isStandalone();

    // test data: the switch, what is kept, and ?testdata=1 (once the tracker runs)
    const tdOn = !!ph && ph.feature_log === "shabbat";
    const sw = $("phone-test-data");
    if (!this.testBusy) sw.checked = tdOn;
    sw.disabled = !ready || !!this.testBusy;
    const td = ph && ph.test_data;
    let tdText = "";
    if (tdOn && td && td.segments) tdText = t(td.full ? "test.status_full" : "test.status", this._testFacts(td));
    else if (tdOn) tdText = t("test.status_none");
    $("phone-test-status").textContent = tdText;
    $("phone-test-status").hidden = !tdText;
    $("phone-test-save").disabled = !(td && td.segments);
    a.raw.update();
  }
}

function showIn(el, text, cls) {
  el.hidden = !text;
  el.textContent = text || "";
  el.className = "message" + (cls ? " " + cls : "");
}

function fmtTime(s) {
  return s ? new Date(s * 1000).toLocaleString(document.documentElement.lang || [], { weekday: "short", hour: "2-digit", minute: "2-digit" }) : "-";
}

// numbers and ranges kept left-to-right inside Hebrew text ("2600–3400" must not turn around)
const ltr = (x) => `\u2066${x}\u2069`;

export function createPhoneApi(onState, onTransport, t) {
  return new LocalApiClient(onState, onTransport, t);
}
