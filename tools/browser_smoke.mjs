// Checks the phone page in desktop Chrome, with nothing to install (no npm, no phone):
//
//   1. the page: a first visit with no server asks where the times come from, asks again after a
//      reload, and shows the note that the sound stays on the phone; the phone setup form (floor
//      and city only) starts the listener on Chrome's fake microphone;
//   2. the engine: tools/phone_smoke.py in a module worker with the same Pyodide the phone
//      loads, compared with a CPython run of it (see tools/smoke_check.mjs).
//
//   node tools/browser_smoke.mjs        CHROME=<path> picks the browser, PYTHON=<python> the Python
//
// Chrome runs headless and muted. Its fake microphone makes up a beep: nothing real is heard.
// Pyodide comes from its CDN, as on a phone; a profile kept in the temp folder caches it.

import { spawn, spawnSync } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { dirname, extname, join, resolve, sep } from "node:path";
import { fileURLToPath } from "node:url";
import { smokeProblems } from "./smoke_check.mjs";

const here = dirname(fileURLToPath(import.meta.url));
const root = resolve(here, "..");
const PY = process.env.PYTHON || (process.platform === "win32" ? "python" : "python3");
const workerSrc = readFileSync(join(root, "shabbat_elevator_tracker/web/phone-worker.js"), "utf8");
const PYODIDE = /const PYODIDE = "([^"]+)"/.exec(workerSrc)[1];

function findChrome() {
  if (process.env.CHROME) return process.env.CHROME;
  const env = process.env;
  const candidates = process.platform === "win32"
    ? [env.ProgramFiles, env["ProgramFiles(x86)"], env.LOCALAPPDATA].filter(Boolean)
      .map((d) => join(d, "Google", "Chrome", "Application", "chrome.exe"))
    : process.platform === "darwin" ? ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"]
      : ["/usr/bin/google-chrome", "/usr/bin/google-chrome-stable", "/usr/bin/chromium", "/usr/bin/chromium-browser"];
  const found = candidates.find((p) => existsSync(p));
  if (!found) throw new Error("Chrome not found: set CHROME=<path to chrome>");
  return found;
}

// ------------------------------------------------------------------ the site, served locally
const SMOKE_PAGE = `<!doctype html><meta charset="utf-8"><title>engine smoke</title><script>
window.__done = new Promise((res) => {
  const w = new Worker("/__smoke/worker.js", { type: "module" });
  w.onmessage = (e) => res(e.data);
  w.onerror = (e) => res({ ok: false, error: e.message || "worker failed to start" });
});
</script>`;
const SMOKE_WORKER = `// the phone's Pyodide, packages and bundle, as phone-worker.js boots them
try {
  const t0 = performance.now();
  const { loadPyodide } = await import(${JSON.stringify(PYODIDE + "pyodide.mjs")});
  const py = await loadPyodide({ indexURL: ${JSON.stringify(PYODIDE)} });
  await py.loadPackage(["numpy", "pyyaml", "tzdata"]);
  py.unpackArchive(await (await fetch("/phone/tracker.zip")).arrayBuffer(), "zip", { extractDir: "/lib/tracker" });
  py.FS.writeFile("/lib/tracker/phone_smoke.py", await (await fetch("/__smoke/phone_smoke.py")).text());
  py.runPython("import sys; sys.path.insert(0, '/lib/tracker')");
  const ready = Math.round(performance.now() - t0);
  const out = JSON.parse(py.runPython("import json, phone_smoke; json.dumps(phone_smoke.run())"));
  postMessage({ ok: true, out, ready });
} catch (e) {
  postMessage({ ok: false, error: String((e && e.stack) || e) });
}
`;
const MIME = {
  ".html": "text/html", ".js": "text/javascript", ".mjs": "text/javascript", ".json": "application/json",
  ".css": "text/css", ".svg": "image/svg+xml", ".zip": "application/zip", ".mp4": "video/mp4",
  ".webmanifest": "application/manifest+json", ".png": "image/png", ".py": "text/plain",
};

function serve(site) {
  const server = createServer((req, res) => {
    const path = decodeURIComponent(new URL(req.url, "http://x").pathname);
    const send = (body, type) => { res.writeHead(200, { "Content-Type": type, "Cache-Control": "no-store" }); res.end(body); };
    if (path === "/__smoke/index.html") return send(SMOKE_PAGE, MIME[".html"]);
    if (path === "/__smoke/worker.js") return send(SMOKE_WORKER, MIME[".js"]);
    if (path === "/__smoke/phone_smoke.py") return send(readFileSync(join(here, "phone_smoke.py")), MIME[".py"]);
    const file = resolve(site, "." + (path.endsWith("/") ? path + "index.html" : path));
    if (!file.startsWith(site + sep) || !existsSync(file)) { res.writeHead(404); res.end(); return; }
    send(readFileSync(file), MIME[extname(file)] || "application/octet-stream");
  });
  return new Promise((ok) => server.listen(0, "127.0.0.1", () => ok(server)));
}

// ------------------------------------------------------------------ Chrome over DevTools
async function launchChrome() {
  const profile = join(tmpdir(), "shabbat-elevator-smoke-profile");
  mkdirSync(profile, { recursive: true });
  const proc = spawn(findChrome(), [
    "--headless=new", "--remote-debugging-port=0", `--user-data-dir=${profile}`,
    "--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream", "--mute-audio",
    "--no-first-run", "--no-default-browser-check", "about:blank",
  ], { stdio: ["ignore", "ignore", "pipe"] });
  const wsUrl = await new Promise((ok, fail) => {
    let err = "";
    const timer = setTimeout(() => fail(new Error("Chrome did not start:\n" + err)), 30000);
    proc.stderr.on("data", (d) => {
      err += d;
      const m = /DevTools listening on (ws:\/\/\S+)/.exec(err);
      if (m) { clearTimeout(timer); ok(m[1]); }
    });
    proc.on("exit", (code) => fail(new Error(`Chrome exited (${code}):\n${err}`)));
  });
  const ws = new WebSocket(wsUrl);
  await new Promise((ok, fail) => { ws.onopen = ok; ws.onerror = () => fail(new Error("no DevTools connection")); });
  let next = 1;
  const waiting = new Map();
  const listeners = [];
  ws.onmessage = (ev) => {
    const m = JSON.parse(ev.data);
    if (m.id && waiting.has(m.id)) {
      const { ok, fail } = waiting.get(m.id);
      waiting.delete(m.id);
      if (m.error) fail(new Error(m.error.message)); else ok(m.result);
    } else if (m.method) for (const fn of listeners) fn(m.method, m.params, m.sessionId);
  };
  const send = (method, params = {}, sessionId) => new Promise((ok, fail) => {
    const id = next++;
    waiting.set(id, { ok, fail });
    ws.send(JSON.stringify({ id, method, params, ...(sessionId ? { sessionId } : {}) }));
  });
  return {
    send, on: (fn) => listeners.push(fn),
    async close() {
      try { await Promise.race([send("Browser.close"), new Promise((r) => setTimeout(r, 5000))]); } catch { /* closing */ }
      ws.close();
      proc.kill();
    },
  };
}

async function openTab(chrome, url) {
  const { targetId } = await chrome.send("Target.createTarget", { url: "about:blank" });
  const { sessionId } = await chrome.send("Target.attachToTarget", { targetId, flatten: true });
  const s = (method, params) => chrome.send(method, params, sessionId);
  const errors = [];
  chrome.on((method, p, sid) => {
    if (sid !== sessionId) return;
    if (method === "Runtime.exceptionThrown") errors.push(p.exceptionDetails.exception?.description || p.exceptionDetails.text);
  });
  await s("Runtime.enable");
  await s("Page.enable");
  const evaluate = async (expression) => {
    const r = await s("Runtime.evaluate", { expression, awaitPromise: true, returnByValue: true });
    if (r.exceptionDetails) throw new Error(r.exceptionDetails.exception?.description || r.exceptionDetails.text);
    return r.result.value;
  };
  const waitFor = async (expression, ms, what) => {
    const end = Date.now() + ms;
    for (;;) {
      try { if (await evaluate(expression)) return; } catch { /* the page is (re)loading */ }
      if (Date.now() > end) throw new Error(`timed out waiting for ${what || expression}`);
      await new Promise((r) => setTimeout(r, 250));
    }
  };
  const go = async (u) => { await s("Page.navigate", { url: u }); await waitFor("document.readyState === 'complete'", 30000, "the page to load"); };
  await go(url);
  return { s, evaluate, waitFor, go, errors, close: () => chrome.send("Target.closeTarget", { targetId }) };
}

// ------------------------------------------------------------------ the checks
const results = [];
const check = (name, ok, detail = "") => {
  results.push(ok);
  if (ok && detail.length > 120) detail = ""; // long details are for failures
  console.log(`${ok ? "ok  " : "FAIL"} ${name}${detail ? ": " + detail : ""}`);
};

async function pageChecks(chrome, origin) {
  const tab = await openTab(chrome, origin + "/");
  const dialogOpen = "document.getElementById('connect').open";
  await tab.waitFor(dialogOpen, 10000, "the connect dialog").then(() => check("no server: asks where the times come from", true),
    (e) => check("no server: asks where the times come from", false, e.message));
  check("the connect dialog says the sound stays on the phone", await tab.evaluate(
    "[...document.querySelectorAll('#connect .private-note')].some((e) => e.offsetParent && e.textContent.length > 20)"));
  await tab.evaluate("document.querySelector('#connect .actions button[value=close]').click()");
  await tab.waitFor("!document.getElementById('connect-again').hidden", 3000).then(
    () => check("Not now leaves a button to ask again", true), (e) => check("Not now leaves a button to ask again", false, e.message));
  await tab.go(origin + "/");
  await tab.waitFor(dialogOpen, 10000).then(() => check("a reload asks again", true), (e) => check("a reload asks again", false, e.message));

  await tab.go(origin + "/?phone=1");
  await tab.waitFor("document.getElementById('phone').open && !document.getElementById('pf-floor').closest('.busy')", 20000, "the setup form")
    .then(() => check("phone mode opens the setup form", true), (e) => check("phone mode opens the setup form", false, e.message));
  check("the form says what happens with the microphone", await tab.evaluate("!!document.getElementById('pf-mic-note').offsetParent"));
  await tab.evaluate(`(() => {
    const $ = (id) => document.getElementById(id);
    $("pf-floor").value = "3";
    $("pf-place").value = "jerusalem";
    $("pf-place").dispatchEvent(new Event("change"));
    $("pf-save").click();
  })()`);
  const listening = `(() => { const a = window.__api;
    return !!(a && a.engine && a.engine.phase === "ready" && a.lastState && a.mic && a.mic.state === "on"
      && Date.now() - a.lastChunkAt < 3000); })()`;
  try {
    await tab.waitFor(listening, 240000, "the engine to start and hear the fake microphone");
    const st = await tab.evaluate("JSON.stringify({ c: window.__api.config, s: window.__api.lastState })").then(JSON.parse);
    check("floor and city alone start the listener", true);
    check("the saved config holds the floor and the city", /floor: '?3'?/.test(st.c) && /latitude/.test(st.c), st.c.slice(-200));
    check("no floor plan: the page times the phone's own floor", st.s.layout && st.s.layout.floors_known === false);
    check("a city: the Shabbat times are shown", st.s.calendar.location_set === true);
    check("a new phone learns the sound first", st.s.phone.learning === true);
  } catch (e) {
    check("floor and city alone start the listener", false, e.message);
  }
  check("no errors in the page", tab.errors.length === 0, tab.errors.join(" | "));
  await tab.s("Storage.clearDataForOrigin", { origin, storageTypes: "all" }).catch(() => {});
  await tab.close();
}

async function engineCheck(chrome, origin, cpython) {
  const tab = await openTab(chrome, origin + "/__smoke/index.html");
  const t0 = Date.now();
  const r = await tab.evaluate("window.__done");
  if (!r.ok) { check("phone_smoke.py in Chrome's Pyodide", false, r.error); return; }
  const ref = await cpython;
  const problems = smokeProblems(r.out, ref);
  check("phone_smoke.py in Chrome's Pyodide, same as CPython", problems.length === 0,
    problems.join("; ") || `Pyodide ready in ${(r.ready / 1000).toFixed(1)} s, run ${Math.round((Date.now() - t0) / 1000)} s`);
  await tab.close();
}

// ------------------------------------------------------------------ run
const work = mkdtempSync(join(tmpdir(), "shabbat-elevator-smoke-"));
const site = join(work, "_site");
const built = spawnSync(PY, ["tools/build_site.py", site], { cwd: root, encoding: "utf8" });
if (built.status !== 0) { console.error(built.stderr || built.stdout); process.exit(2); }
const cpython = new Promise((ok, fail) => {
  const p = spawn(PY, ["tools/phone_smoke.py"], { cwd: root });
  let out = "";
  p.stdout.on("data", (d) => { out += d; });
  p.on("exit", (code) => (code === 0 ? ok(JSON.parse(out)) : fail(new Error("CPython run failed"))));
});
cpython.catch(() => {}); // awaited later
const server = await serve(site);
const origin = `http://127.0.0.1:${server.address().port}`;
const chrome = await launchChrome();
try {
  await pageChecks(chrome, origin);
  await engineCheck(chrome, origin, cpython);
} catch (e) {
  check("the run itself", false, String((e && e.stack) || e));
} finally {
  await chrome.close();
  server.close();
  rmSync(work, { recursive: true, force: true });
}
const failed = results.filter((ok) => !ok).length;
console.log(failed ? `${failed} of ${results.length} checks failed` : `all ${results.length} checks passed`);
process.exit(failed ? 1 : 0);
