// Phone mode, worker thread: the tracker itself, in Python (Pyodide = CPython in WebAssembly).
// It runs the same code as the server (shabbat_elevator_tracker.embedded.Phone), loaded from
// the server's /phone/tracker.zip; its state and event log live in IndexedDB (IDBFS at /data).

// A module worker: importScripts() of a cross-origin script is blocked in some browsers,
// a module import (a CORS request) is not.
import { CHANNEL } from "./config.js";

const PYODIDE = "https://cdn.jsdelivr.net/pyodide/v314.0.8/full/";
// (started at once, awaited in boot(): the message handler must exist before any await)
const pyodideModule = import(PYODIDE + "pyodide.mjs");

let py = null;
let phone = null;
let embedded = null;
let sampleRateNow = 16000;
let imported = false;
// Python's tracker module is importable (the setup form waits for it, also before any config)
let pythonReady;
const pythonLoaded = new Promise((resolve, reject) => { pythonReady = { resolve, reject }; });
pythonLoaded.catch(() => { /* reported by the status message */ });

// a Python exception without its traceback: the message from the last "SomeError: " line on
// (a config error lists every problem on the lines after it)
const pyError = (e) => {
  const lines = String(e && e.message || e).trim().split("\n");
  let i = lines.length - 1;
  while (i > 0 && !/^[\w.]*(Error|Exception): /.test(lines[i])) i--;
  return lines.slice(i).join("\n").replace(/^[\w.]*(Error|Exception): /, "");
};
let lastVersion = -1;
let lastPost = 0;

const post = (m, transfer) => self.postMessage(m, transfer || []);
const status = (phase, detail) => post({ type: "status", phase, detail });

function syncfs(populate) {
  return new Promise((resolve) => py.FS.syncfs(populate, (err) => {
    if (err) console.warn("syncfs", err);
    resolve();
  }));
}

function postState() {
  lastPost = Date.now();
  post({ type: "state", json: phone.state_json() });
}

async function boot({ config, sampleRate, bundleUrl }) {
  const t0 = performance.now();
  status("loading", "Python");
  const { loadPyodide } = await pyodideModule;
  py = await loadPyodide({ indexURL: PYODIDE });
  status("loading", "numpy");
  await py.loadPackage(["numpy", "pyyaml", "tzdata"]);
  status("loading", "tracker");
  const r = await fetch(bundleUrl, { cache: "no-cache" });
  if (!r.ok) throw new Error(`${bundleUrl}: HTTP ${r.status}`);
  py.unpackArchive(await r.arrayBuffer(), "zip", { extractDir: "/lib/tracker" });
  // IndexedDB is named after the mount point: a test build keeps its own (/data-dev), seen as /data
  const store = CHANNEL ? `/data-${CHANNEL}` : "/data";
  py.FS.mkdirTree(store);
  py.FS.mount(py.FS.filesystems.IDBFS, {}, store);
  if (store !== "/data") py.FS.symlink(store, "/data");
  await syncfs(true);
  py.runPython(`
import logging, sys
sys.path.insert(0, "/lib/tracker")
logging.basicConfig(level=logging.INFO, format="%(name)s: %(message)s")
`);
  embedded = py.pyimport("shabbat_elevator_tracker.embedded");
  pythonReady.resolve();
  sampleRateNow = sampleRate;
  if (config == null) { // no building yet: Python is ready for an import, nothing listens
    status("ready", "no config");
    return;
  }
  phone = embedded.Phone.callKwargs(config, { data_dir: "/data", sample_rate: sampleRate });
  await syncfs(false);
  status("ready", `${Math.round(performance.now() - t0)} ms`);
  postState();
  setInterval(() => {
    try {
      const v = phone.tick();
      const changed = v !== lastVersion;
      if (changed || Date.now() - lastPost > 10000) {
        lastVersion = v;
        postState();
      }
      // persist soon after a change (a lock, a sync, a pause), and every minute anyway: a reload
      // must find the phase it had
      const since = Date.now() - lastSave;
      if ((changed && since > 5000) || since > 60000) persist();
    } catch (e) {
      status("error", String(e));
    }
  }, 1000);
}

let lastSave = Date.now();
let saving = false;
async function persist() {
  if (saving || imported || !phone) return;
  saving = true;
  lastSave = Date.now();
  try {
    phone.save();
    await syncfs(false);
  } finally {
    saving = false;
  }
}

self.onmessage = async (ev) => {
  const m = ev.data;
  try {
    switch (m.type) {
      case "boot":
        try {
          await boot(m);
        } catch (e) {
          pythonReady.reject(e);
          throw e;
        }
        break;
      case "config_form": {
        // the setup form's fields from a config
        try {
          await pythonLoaded;
          const r = embedded.config_form(m.text);
          post({ type: "form", id: m.id, ok: true, form: r.toJs({ dict_converter: Object.fromEntries }) });
          r.destroy();
        } catch (e) {
          post({ type: "form", id: m.id, ok: false, error: pyError(e) });
        }
        break;
      }
      case "form_config": {
        // the config with the form's fields written in, checked
        try {
          await pythonLoaded;
          post({ type: "form", id: m.id, ok: true, text: embedded.form_config(m.text || "", JSON.stringify(m.form)) });
        } catch (e) {
          post({ type: "form", id: m.id, ok: false, error: pyError(e) });
        }
        break;
      }
      case "audio":
        if (phone) phone.push(m.pcm, m.tFirst, m.newSession);
        break;
      case "get": {
        const out = phone ? JSON.parse(phone.get_json(m.path)) : { status: 503, body: { error: "starting" } };
        post({ type: "reply", id: m.id, ...out });
        break;
      }
      case "learn_now":
        if (!phone) break;
        phone.learn_now();
        await syncfs(false);
        postState();
        break;
      case "relearn":
        if (!phone) break;
        phone.relearn();
        await syncfs(false);
        postState();
        break;
      case "export_file": {
        // learned | learned_config | events | backup; the page names the file
        if (!phone) throw new Error("the tracker is not running");
        await persist();
        const b = phone.export_file(m.kind);
        if (b === undefined || b === null) {
          post({ type: "file", id: m.id, kind: m.kind, data: null });
          break;
        }
        const bytes = b.toJs();
        b.destroy();
        post({ type: "file", id: m.id, kind: m.kind, data: bytes }, [bytes.buffer]);
        break;
      }
      case "import_file": {
        // works before a config exists too (boot with config: null loads Python only)
        if (!embedded) throw new Error("Python is still loading");
        try {
          const r = embedded.import_file.callKwargs("/data", m.kind, m.data, { sample_rate: sampleRateNow });
          const out = r.toJs({ dict_converter: Object.fromEntries });
          r.destroy();
          imported = true; // the page reloads: do not write the old phase over what was put in place
          await syncfs(false);
          post({ type: "imported", id: m.id, ok: true, config: out.config ?? null, message: out.message });
        } catch (e) {
          post({ type: "imported", id: m.id, ok: false, error: pyError(e) });
        }
        break;
      }
      case "check_config": {
        if (!embedded) { post({ type: "checked", id: m.id, ok: true }); break; } // checked when it starts
        try {
          embedded.check_config.callKwargs(m.text, { sample_rate: sampleRateNow });
          post({ type: "checked", id: m.id, ok: true });
        } catch (e) {
          post({ type: "checked", id: m.id, ok: false, error: pyError(e) });
        }
        break;
      }
      case "save":
        if (phone) await persist();
        break;
    }
  } catch (e) {
    status("error", String(e && e.message || e));
  }
};
