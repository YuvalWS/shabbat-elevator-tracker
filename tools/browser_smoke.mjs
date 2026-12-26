// Checks the phone page in desktop Chrome, with nothing to install (no npm, no phone):
//
//   1. the page: a first visit with no server asks where the times come from (two big choices,
//      the note that the sound stays on the phone), asks again after a reload; "Listen on this
//      phone" listens at once on Chrome's fake microphone with nothing set up; the welcome step
//      then sets the city, the building (wizard) and the home screen, or is skipped; on Shabbat
//      the screen shows only the learning progress;
//      a page left open moves to a new version, not on Shabbat;
//      "I have a settings file" starts from a file; the raw recording survives a crash of the
//      page and its zip is read by the tracker's replay code, and with two pages open only one
//      writes it;
//      a refused microphone (its own Chrome): the warning, its steps and
//      Try again, and nothing on the page says "listening";
//   2. the engine: tools/phone_smoke.py in a module worker with the same Pyodide the phone
//      loads, compared with a CPython run of it (see tools/smoke_check.mjs).
//
//   node tools/browser_smoke.mjs        CHROME=<path> picks the browser, PYTHON=<python> the Python
//   ... --mic | --two | --page | --engine  only that part; they can run at the same time
//
// Chrome runs headless and muted. Its fake microphone makes up a beep: nothing real is heard.
// Pyodide comes from its CDN, as on a phone; a profile kept in the temp folder caches it.

import { spawn, spawnSync } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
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
async function launchChrome({ allowMic = true, profile = join(tmpdir(), "shabbat-elevator-smoke-profile") } = {}) {
  mkdirSync(profile, { recursive: true });
  const proc = spawn(findChrome(), [
    "--headless=new", "--remote-debugging-port=0", `--user-data-dir=${profile}`,
    ...(allowMic ? ["--use-fake-ui-for-media-stream"] : []), "--use-fake-device-for-media-stream", "--mute-audio",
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
      const gone = new Promise((r) => proc.once("exit", r));
      try { await Promise.race([send("Browser.close"), new Promise((r) => setTimeout(r, 5000))]); } catch { /* closing */ }
      ws.close();
      proc.kill();
      await Promise.race([gone, new Promise((r) => setTimeout(r, 5000))]); // it holds its profile until then
    },
  };
}

/** newWindow: a window of its own, so that the other pages stay visible beside it. */
async function openTab(chrome, url, newWindow = false) {
  const { targetId } = await chrome.send("Target.createTarget", { url: "about:blank", newWindow });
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

const LISTENING = `(() => { const a = window.__api;
  return !!(a && a.engine && a.engine.phase === "ready" && a.lastState && a.mic && a.mic.state === "on"
    && Date.now() - a.lastChunkAt < 3000); })()`;
const STATE = "JSON.stringify({ c: window.__api.config, s: window.__api.lastState })";

async function step(name, fn) {
  try {
    const r = await fn();
    check(name, r === undefined ? true : !!r.ok, r && r.detail);
  } catch (e) {
    check(name, false, e.message);
  }
}

/** A new phone: leave the page first (a running page would write its storage back), then clear it. */
async function reset(tab, origin) {
  await tab.go("about:blank");
  await tab.s("Storage.clearDataForOrigin", { origin, storageTypes: "all" }).catch(() => {});
}

async function pageChecks(chrome, origin, work) {
  const tab = await openTab(chrome, origin + "/");
  const dialogOpen = "document.getElementById('connect').open";
  await step("no server: asks where the times come from", () => tab.waitFor(dialogOpen, 10000, "the connect dialog"));
  check("two big choices: this phone or a server", await tab.evaluate(
    "[...document.querySelectorAll('#connect button.choice')].filter((e) => e.offsetParent).length === 2"));
  check("the start dialog says the sound stays on the phone", await tab.evaluate(
    "[...document.querySelectorAll('#connect .private-note')].some((e) => e.offsetParent && e.textContent.length > 20)"));
  check("a settings file is one tap away", await tab.evaluate("!!document.getElementById('connect-import').offsetParent"));
  await tab.evaluate("document.getElementById('connect-server-btn').click()");
  check("the server choice asks for its address", await tab.evaluate("!!document.getElementById('connect-url').offsetParent"));
  await tab.evaluate("document.querySelector('#connect .actions button[value=close]').click()");
  await step("Not now leaves a button to ask again", () => tab.waitFor("!document.getElementById('connect-again').hidden", 3000));
  await tab.go(origin + "/");
  await step("a reload asks again", () => tab.waitFor(dialogOpen, 10000));

  // "Listen on this phone": nothing to fill in
  await tab.evaluate("document.getElementById('connect-phone').click()");
  await step("Listen on this phone listens at once, with nothing set up", async () => {
    await tab.waitFor(LISTENING, 240000, "the engine to start and hear the fake microphone");
    const st = await tab.evaluate(STATE).then(JSON.parse);
    return { ok: st.s.layout.floors_known === false && st.s.calendar.location_set === false && st.s.phone.learning === true
      && !/^\s*\w+:/m.test(st.c), detail: st.c }; // no settings at all, only a comment
  });
  await tab.evaluate("window.__sameLoad = true"); // the setup steps must not reload the page
  await step("once listening, a welcome offers to finish the setup or skip it", async () => {
    await tab.waitFor("document.getElementById('phone-welcome').open", 15000, "the welcome step");
    const g = await tab.evaluate(`({ title: document.getElementById('next-title').textContent,
      card: !document.getElementById('learn-card').hidden, buttons: document.querySelectorAll('#learn-card button').length })`);
    return { ok: /listening/i.test(g.title) && g.card && g.buttons === 0, detail: JSON.stringify(g) };
  });

  // Finish setup: the city, then the building, then the home screen, with no reload in between
  await tab.evaluate("document.getElementById('welcome-go').click()");
  await tab.waitFor("document.getElementById('place').open && !document.getElementById('pf-save').disabled", 30000, "the city step");
  check("the city step can be skipped", await tab.evaluate("/skip/i.test(document.getElementById('place-cancel').textContent)"));
  await tab.evaluate(`(() => { const s = document.getElementById("pf-place"); s.value = "jerusalem"; s.dispatchEvent(new Event("change"));
    document.getElementById("pf-save").click(); })()`);
  await tab.waitFor("document.getElementById('wizard').open && document.getElementById('wiz-msg').hidden", 60000, "the building step");
  const wiz = (js) => tab.evaluate(`(() => { const $ = (id) => document.getElementById(id); ${js} })()`);
  check("the building step can be skipped too", await wiz("return !$('wiz-back').hidden && /skip/i.test($('wiz-back').textContent)"));
  check("the wizard waits for the highest floor", await wiz("return $('wiz-next').disabled"));
  // floors with names: instead of the range, and Enter (Android's Go) is Next, not the dialog's ✕
  await wiz("$('wiz-mode-names').click();");
  check("names replace the range", await wiz("return $('wiz-range-box').hidden && !$('wiz-names-box').hidden && document.activeElement === $('wiz-floors-text')"));
  await tab.s("Input.insertText", { text: "P1, G, 1-3" });
  await tab.s("Input.dispatchKeyEvent", { type: "keyDown", key: "Enter", code: "Enter", windowsVirtualKeyCode: 13, text: "\r" });
  await tab.s("Input.dispatchKeyEvent", { type: "keyUp", key: "Enter", code: "Enter", windowsVirtualKeyCode: 13 });
  await new Promise((r) => setTimeout(r, 300));
  check("Enter in the names goes on to this phone's floor", await wiz(
    "return $('wizard').open && $('wiz-mine').textContent === 'P1G123'"), await wiz("return $('wizard').open + ' ' + $('wiz-mine').textContent"));
  await wiz("$('wiz-back').click(); $('wiz-mode-range').click();");
  await wiz("const i = $('wiz-hi').querySelector('input'); i.value = '6'; i.dispatchEvent(new Event('input')); $('wiz-next').click();");
  check("floors 0 to 6, then: which floor is this phone on", await wiz(
    "return $('wiz-mine').children.length === 7 && !$('wiz-mine').closest('.wiz-step').hidden && $('wiz-next').disabled"));
  await wiz("[...$('wiz-mine').children].find((b) => b.textContent === '3').click(); $('wiz-next').click();");
  await wiz("[...$('wiz-routes').children].find((b) => b.textContent.includes('6 → 4')).click()"); // odd up, even down
  check("the usual stop orders, with the round shown", await wiz(
    "return $('wiz-routes').children.length === 8 && $('wiz-route-strip').textContent.replace(/→/g, ' ').split(/\\s+/).filter(Boolean).join(',') === '1,3,5,6,4,2,0'"));
  await wiz("[...$('wiz-routes').children].pop().click(); for (const f of ['0', '2']) [...$('wiz-custom-floors').children].find((b) => b.textContent === f).click();");
  check("a route that skips this phone's floor is refused", await wiz("return $('wiz-next').disabled && !$('wiz-route-msg').hidden"));
  await wiz("for (const f of ['4', '6', '5', '3', '1']) [...$('wiz-custom-floors').children].find((b) => b.textContent === f).click(); $('wiz-next').click();");
  await wiz("[...$('wiz-long-floors').children].find((b) => b.textContent === '0').click(); $('wiz-next').click();");
  await step("then the home screen, last", () => tab.waitFor("document.getElementById('phone-install').open", 30000, "the home screen step"));
  await tab.evaluate("document.querySelector('#phone-install button[value=close]').click()");
  await step("the setup saved the city, the floors, the order and a longer stop, without a reload", async () => {
    await tab.waitFor(`${LISTENING} && window.__api.lastState.layout.floors_known === true && window.__api.lastState.calendar.location_set === true`,
      120000, "the tracker on the new config");
    const st = await tab.evaluate(STATE).then(JSON.parse);
    const ok = /route: \['0', '2', '4', '6', '5', '3', '1'\]/.test(st.c) && /dwell_overrides: \{'0': 30\}/.test(st.c)
      && /floor: '3'/.test(st.c) && /place: jerusalem/.test(st.c) && await tab.evaluate("window.__sameLoad === true");
    return { ok, detail: st.c };
  });
  check("the main screen opens on the phone's floor", await tab.evaluate("/3/.test(document.getElementById('next-title').textContent)"));

  // during Shabbat the screen only shows: progress, no questions, no buttons
  const fake = (patch) => tab.evaluate(`(() => { const a = window.__api; const s = structuredClone(a.lastState); (${patch})(s);
    a.lastState = s; a.onState(s); a.panel.update(); })()`);
  await tab.evaluate("localStorage.removeItem('phone.welcomed')");
  await fake(`(s) => { s.layout.floors_known = false; s.calendar.location_set = false; s.phone.learning = true; s.phone.learned = null;
    s.phone.buffered_minutes = 200; s.calendar.now = { ...s.calendar.now, in_elevator_window: true, issur_melacha: true };
    s.calendar.current_span = { window_start: new Date(Date.now() - 23.5 * 60000).toISOString() }; }`);
  await step("on Shabbat: the learning progress (minutes since the elevator started), and no welcome", async () => {
    const g = await tab.evaluate(`({ bar: !document.getElementById('learn-bar').hidden, text: document.getElementById('learn-progress').textContent,
      welcome: document.getElementById('phone-welcome').open, chip: document.getElementById('phone-chip-text').textContent,
      buttons: document.querySelectorAll('#learn-card button').length, suggest: !document.getElementById('suggest').hidden })`);
    return { ok: g.bar && /23/.test(g.text) && /23/.test(g.chip) && !g.welcome && !g.buttons && !g.suggest, detail: JSON.stringify(g) };
  });
  await fake(`(s) => { s.calendar.now = { ...s.calendar.now, in_elevator_window: false, issur_melacha: false }; }`);
  check("on a weekday: it says it learns during Shabbat, with no progress bar", await tab.evaluate(
    "document.getElementById('learn-bar').hidden && document.getElementById('learn-card').classList.contains('waiting')"));
  await fake(`(s) => { s.phone.learning = false; s.phone.learned = { at: 1, cycle_seconds: 404 }; s.layout.floors_known = false; }`);
  check("after Shabbat, once it knows the sound: a suggestion to set up the building", await tab.evaluate(
    "!document.getElementById('suggest').hidden && document.getElementById('learn-card').hidden"));
  await tab.evaluate("document.getElementById('phone-welcome').open && document.getElementById('phone-welcome').close()");
  check("no errors in the page", tab.errors.length === 0, tab.errors.join(" | "));
  await reset(tab, origin);

  // Skip for now: straight to the main screen
  await tab.go(origin + "/?phone=1");
  await step("Skip for now goes straight to the main screen", async () => {
    await tab.waitFor("document.getElementById('phone-welcome').open", 240000, "the welcome step");
    await tab.evaluate("document.getElementById('welcome-skip').click()");
    await new Promise((r) => setTimeout(r, 1500));
    return { ok: await tab.evaluate("!document.querySelector('dialog[open]') && localStorage.getItem('phone.welcomed') === '1'") };
  });
  await reset(tab, origin);

  // test data from a link: ?testdata=1 turns the switch on once, then leaves the address
  await tab.go(origin + "/?phone=1&testdata=1");
  await step("a link with testdata=1 turns on keeping Shabbat's sound data", async () => {
    await tab.waitFor("window.__api && window.__api.lastState && window.__api.lastState.phone.feature_log === 'shabbat'", 240000, "the switch");
    await tab.evaluate("document.querySelectorAll('dialog[open]').forEach((d) => d.close()); window.__api.panel.open('status')");
    const g = await tab.evaluate(`({ cfg: window.__api.config, url: location.search, on: document.getElementById('phone-test-data').checked,
      status: document.getElementById('phone-test-status').textContent })`);
    return { ok: /feature_log: shabbat/.test(g.cfg) && !/testdata/.test(g.url) && g.on && g.status.length > 0, detail: JSON.stringify(g) };
  });
  await tab.evaluate("document.querySelector('dialog[open]') && document.querySelector('dialog[open]').close()");
  await tab.evaluate(`(() => { const a = window.__api; const s = structuredClone(a.lastState);
    const ago = (h) => Date.now() / 1000 - h * 3600;
    s.phone.test_data = { bytes: 31e6, segments: 150, full: false, first: ago(26), last: ago(1.2),
      span: { window_start: ago(26.5), window_end: ago(1), start: ago(26), end: ago(1.5) } };
    s.calendar.now = { ...s.calendar.now, in_elevator_window: false, issur_melacha: false };
    a.lastState = s; a.panel.update(); })()`);
  await step("after Shabbat it offers, once, to save that Shabbat's file", async () => {
    const g = await tab.evaluate(`({ open: document.getElementById('phone-test-ready').open,
      text: document.getElementById('phone-test-ready-text').textContent })`);
    await tab.evaluate("document.getElementById('phone-test-ready').close(); window.__api.panel.update()");
    const again = await tab.evaluate("document.getElementById('phone-test-ready').open");
    return { ok: g.open && /25/.test(g.text) && /31/.test(g.text) && !again, detail: JSON.stringify(g) };
  });
  await tab.evaluate("window.__api.panel.open('status'); document.getElementById('phone-test-data').click()");
  await step("the switch turns it off again", () => tab.waitFor(
    "window.__api.lastState.phone.feature_log === 'off' && !/feature_log/.test(window.__api.config)", 120000, "the switch off"));
  await tab.evaluate("location.reload()");
  await step("after turning it off, a reload does not turn it on again", async () => {
    await tab.waitFor("window.__api && window.__api.engine.phase === 'ready' && window.__api.lastState && window.__api.lastState.phone", 240000, "the reload");
    await new Promise((r) => setTimeout(r, 5000));
    const g = await tab.evaluate("({ url: location.search, fl: window.__api.lastState.phone.feature_log })");
    return { ok: g.fl === "off" && !/testdata/.test(g.url), detail: JSON.stringify(g) };
  });
  await reset(tab, origin);

  // the raw recording: hidden without its link, started by hand, and a crash loses only seconds
  await tab.go(origin + "/?phone=1");
  await tab.waitFor("document.getElementById('phone-welcome').open", 240000, "the welcome step");
  await tab.evaluate("document.getElementById('welcome-skip').click(); window.__api.panel.open('status')");
  check("no raw recording without its link", await tab.evaluate(
    "document.getElementById('phone-raw').hidden && !window.__api.raw.worker"));
  await tab.go(origin + "/?phone=1&rawaudio=1");
  const raw = "window.__api.raw";
  const opened = async () => {
    await tab.waitFor(`${LISTENING} && ${raw}.worker && ${raw}.st`, 240000, "the tracker and the recorder");
    await tab.evaluate("window.confirm = () => true; document.querySelectorAll('dialog[open]').forEach((d) => d.close()); window.__api.panel.open('status')");
  };
  await step("a link with rawaudio=1 shows it, and records nothing by itself", async () => {
    await opened();
    const g = await tab.evaluate(`({ shown: !document.getElementById('phone-raw').hidden, on: ${raw}.on, files: ${raw}.st.files, url: location.search })`);
    return { ok: g.shown && !g.on && g.files === 0 && !/rawaudio/.test(g.url), detail: JSON.stringify(g) };
  });
  await tab.evaluate("document.getElementById('phone-raw-toggle').click()");
  await step("Start records, and the header says so", async () => {
    await tab.waitFor(`${raw}.on && ${raw}.st.seconds > 10`, 60000, "10 seconds recorded");
    return { ok: await tab.evaluate("document.getElementById('btn-phone').classList.contains('rec')") };
  });
  tab.s("Page.crash").catch(() => {}); // never answers: the page is gone
  await new Promise((r) => setTimeout(r, 2000));
  await step("after a crash the recording is kept, and goes on by itself", async () => {
    await tab.go(origin + "/?phone=1");
    await opened();
    const kept = await tab.evaluate(`${raw}.st.seconds`);
    await tab.waitFor(`${raw}.on && ${raw}.st.files >= 2 && ${raw}.st.seconds > ${kept + 5}`, 60000, "a second file");
    return { ok: kept >= 10, detail: `${kept} s kept` };
  });
  const downloads = join(work, "downloads");
  mkdirSync(downloads);
  await chrome.send("Browser.setDownloadBehavior", { behavior: "allow", downloadPath: downloads });
  await tab.evaluate("document.getElementById('phone-raw-save').click()");
  await step("Save downloads a zip of WAVs that replay can read", async () => {
    let name;
    for (let i = 0; i < 120 && !name; i++) {
      await new Promise((r) => setTimeout(r, 250));
      name = readdirSync(downloads).find((n) => /^elevator-raw-\d{8}-\d{4}\.zip$/.test(n));
    }
    if (!name) throw new Error("no download: " + readdirSync(downloads));
    const py = spawnSync(PY, ["-c", `
import sys, zipfile
from shabbat_elevator_tracker.replay import read_wav, recording_files
z = zipfile.ZipFile(sys.argv[1]); assert z.testzip() is None; z.extractall(sys.argv[2])
files = recording_files(sys.argv[2]); assert len(files) >= 2, z.namelist()
assert any(n.endswith("-info.json") for n in z.namelist())
end = 0
for p, t0 in files:
    sr, data = read_wav(p); assert sr == 16000 and len(data) and abs(data).max() > 0, p
    assert t0 > end - 0.6, "files overlap"
    end = t0 + len(data) / sr
print(len(files), "files")
`, join(downloads, name), join(work, "raw")], { cwd: root, encoding: "utf8" });
    return { ok: py.status === 0, detail: (py.stdout + py.stderr).trim() };
  });
  await step("recording goes on after Save; Stop and Delete leave nothing", async () => {
    const n = await tab.evaluate(`${raw}.st.seconds`);
    await tab.waitFor(`${raw}.on && ${raw}.st.seconds > ${n}`, 30000, "more sound");
    await tab.evaluate("document.getElementById('phone-raw-toggle').click()");
    await tab.waitFor(`!${raw}.st.on && !document.getElementById('phone-raw-delete').disabled`, 10000, "the stop");
    await tab.evaluate("document.getElementById('phone-raw-delete').click()");
    await tab.waitFor(`${raw}.st.files === 0`, 10000, "the delete");
    const left = await tab.evaluate(`(async () => { const d = await (await navigator.storage.getDirectory()).getDirectoryHandle("raw");
      const n = []; for await (const k of d.keys()) n.push(k); return n; })()`);
    return { ok: left.length === 0 && await tab.evaluate("localStorage.getItem('phone.raw') === null"), detail: left.join() };
  });
  await reset(tab, origin);

  // the dev build beside it (/dev/): the same origin, its own storage
  await tab.go(origin + "/?phone=1");
  await tab.waitFor("document.getElementById('phone-welcome').open", 240000, "the main site's welcome step");
  await tab.evaluate("document.getElementById('welcome-skip').click()");
  await tab.go(origin + "/dev/?phone=1");
  await step("the dev build keeps its own storage and says it is the dev build", async () => {
    await tab.waitFor("document.getElementById('phone-welcome').open", 240000, "the dev build's welcome step");
    const g = await tab.evaluate(`(async () => ({ keys: Object.keys(localStorage), footer: document.getElementById('version').textContent,
      dbs: (await indexedDB.databases()).map((d) => d.name) }))()`);
    const own = g.keys.filter((k) => k.startsWith("dev:"));
    const ok = own.length > 0 && g.keys.includes("phone.welcomed") && !g.keys.includes("dev:phone.welcomed")
      && /dev build/.test(g.footer) && g.dbs.includes("/data") && g.dbs.includes("/data-dev");
    return { ok, detail: JSON.stringify(g) };
  });
  await reset(tab, origin);

  // a page left open moves to a new version by itself, but never on Shabbat
  {
    const files = ["config.js", "version.json"].map((f) => join(site, f));
    const old = files.map((f) => readFileSync(f, "utf8"));
    const build = JSON.parse(old[1]).build;
    await tab.go(origin + "/");
    await tab.waitFor("document.getElementById('version').textContent !== ''", 10000, "the version");
    await tab.evaluate("localStorage.setItem('set.version', 'old'); window.__sameage = 1; document.querySelectorAll('dialog[open]').forEach((d) => d.close())");
    files.forEach((f, i) => writeFileSync(f, old[i].replaceAll(build, "newbuild0000").replace(/("?VERSION"? = |"version": )"[^"]+"/, '$1"9.9.9"')));
    const at = (iso) => `{ const t = Date.parse("${iso}"); Date.now = () => t; document.dispatchEvent(new Event("visibilitychange")); }`;
    await step("a new version does not load on Shabbat", async () => {
      await tab.evaluate(at("2026-01-03T11:00:00"));
      await new Promise((r) => setTimeout(r, 3000));
      return { ok: await tab.evaluate("window.__sameage === 1") };
    });
    await step("on a weekday the open page moves to it and says so", async () => {
      await tab.evaluate(at("2026-01-06T11:00:00"));
      await tab.waitFor("!window.__sameage && document.getElementById('version')?.textContent.includes('9.9.9')", 15000, "the new version");
      return { ok: await tab.evaluate("!document.getElementById('updated').hidden"), detail: await tab.evaluate("document.getElementById('updated').textContent") };
    });
    files.forEach((f, i) => writeFileSync(f, old[i]));
    await reset(tab, origin);
  }

  // "I have a settings file": a new phone from an exported config
  const file = join(work, "elevator-config.yaml");
  writeFileSync(file, "anchor: {floor: '2'}\ncalendar: {latitude: 32.0853, longitude: 34.7818}\n");
  await tab.go(origin + "/");
  await tab.waitFor(dialogOpen, 10000, "the connect dialog");
  await tab.evaluate("document.getElementById('connect-import').click()");
  await step("I have a settings file: asks for it, ready once Python has loaded", () =>
    tab.waitFor("document.getElementById('phone-import').open && !document.getElementById('phone-import-pick').disabled", 120000, "the file dialog"));
  await tab.evaluate("document.getElementById('phone-import-pick').click()");
  const { root: doc } = await tab.s("DOM.getDocument");
  const { nodeId } = await tab.s("DOM.querySelector", { nodeId: doc.nodeId, selector: "#phone-file" });
  await tab.s("DOM.setFileInputFiles", { nodeId, files: [file] });
  await step("the file is checked, saved and listened with", async () => {
    await tab.waitFor(`${LISTENING} && window.__api.lastState.calendar.location_set === true`, 120000, "the restart from the file");
    const st = await tab.evaluate(STATE + " + location.search").then((x) => x);
    return { ok: /floor: '2'/.test(st) && !/import=/.test(st), detail: st.slice(-200) };
  });
  check("no errors in the page", tab.errors.length === 0, tab.errors.join(" | "));
  await reset(tab, origin);
  await tab.close();
}

/** The microphone refused: Chrome without its "always allow" switch, the permission set by hand. */
async function micChecks(origin, work) {
  const chrome = await launchChrome({ allowMic: false, profile: join(work, "mic-profile") });
  const permit = (setting) => chrome.send("Browser.setPermission", { permission: { name: "microphone" }, setting, origin });
  const LOOK = `(() => { const $ = (id) => document.getElementById(id), vis = (e) => !!e && !e.hidden && e.getClientRects().length > 0;
    const b = $("phone-mic-retry").getBoundingClientRect(), top = document.elementFromPoint(b.x + b.width / 2, b.y + b.height / 2);
    return { warning: vis($("phone-mic")), text: $("phone-mic").innerText, retry: vis($("phone-mic-retry")), reachable: top === $("phone-mic-retry"),
      tap: vis($("phone-tap")), chip: $("phone-chip-text").textContent, title: $("next-title").textContent, main: document.querySelector("main")?.innerText || "",
      mic: window.__api?.mic, ctx: window.__api?.ctx?.state }; })()`;
  const HEBREW = new RegExp("[" + String.fromCharCode(0x590) + "-" + String.fromCharCode(0x5ff) + "]");
  const he = JSON.parse(readFileSync(join(root, "shabbat_elevator_tracker/web/i18n/he.json"), "utf8"));
  const wait = (s) => new Promise((r) => setTimeout(r, s * 1000));
  let tab;
  const look = () => tab.evaluate(LOOK);
  const quietPage = (g) => ![g.chip, g.title, g.main].some((x) => x.includes(he["next.listening"])) && g.chip !== he["phone.chip.listening"];
  try {
    await permit("denied");
    tab = await openTab(chrome, origin + "/");
    await tab.evaluate("localStorage.setItem('set.lang', 'he')");
    await tab.go(origin + "/?phone=1");
    await step("microphone denied: a Hebrew warning with the steps, Try again in reach, and no \"listening\"", async () => {
      await tab.waitFor("window.__api && window.__api.lastState && window.__api.mic.state === 'blocked'", 240000, "the refusal");
      await wait(6); // the watchdog has run: it must not cover the warning with "tap to start"
      const g = await look();
      const steps = await tab.evaluate("document.querySelectorAll('#phone-mic-help li').length");
      return { ok: g.warning && g.retry && g.reachable && !g.tap && quietPage(g) && g.title === he["next.not_listening"]
        && g.chip === he["phone.chip.mic_off"] && HEBREW.test(g.text) && g.text.includes(he["phone.michelp.site"])
        && g.text.includes(he["phone.michelp.app"]) && steps === 10, detail: JSON.stringify(g) };
    });
    if (process.env.SHOT) {
      await tab.s("Emulation.setDeviceMetricsOverride", { width: 390, height: 844, deviceScaleFactor: 2, mobile: true });
      await wait(1);
      writeFileSync(process.env.SHOT, Buffer.from((await tab.s("Page.captureScreenshot", { format: "png" })).data, "base64"));
      await tab.s("Emulation.clearDeviceMetricsOverride");
    }
    const tapRetry = async () => {
      const p = await tab.evaluate("(() => { const b = document.getElementById('phone-mic-retry').getBoundingClientRect(); return { x: b.x + b.width / 2, y: b.y + b.height / 2 }; })()");
      for (const type of ["mousePressed", "mouseReleased"]) await tab.s("Input.dispatchMouseEvent", { type, ...p, button: "left", clickCount: 1 });
    };
    await step("Try again while still denied says so", async () => {
      await tapRetry();
      await tab.waitFor("!document.getElementById('phone-mic-again').hidden", 5000, "the note");
      return { ok: (await look()).warning };
    });
    await step("allowed in the settings: it starts listening by itself and the warning goes", async () => {
      await permit("granted");
      await tab.waitFor(LISTENING, 20000, "the microphone");
      await tab.waitFor("document.getElementById('phone-chip-text').textContent === " + JSON.stringify(he["phone.chip.listening"]), 20000, "the chip");
      const g = await look();
      return { ok: !g.warning && !g.tap && g.title === he["next.listening"], detail: JSON.stringify(g) };
    });
    await step("the permission taken away while it listens: the warning is back", async () => {
      await permit("denied");
      await tab.waitFor("!document.getElementById('phone-mic').hidden && window.__api.mic.state !== 'on'", 30000, "the warning");
      await tab.waitFor("document.getElementById('next-title').textContent === " + JSON.stringify(he["next.not_listening"]), 5000, "the title");
      const g = await look();
      return { ok: quietPage(g), detail: JSON.stringify(g) };
    });
    // the site is allowed but Android refuses Chrome: only the error can be imitated here
    const fakeMic = (body) => tab.evaluate(`(() => { navigator.mediaDevices.getUserMedia = ${body}; })()`);
    await fakeMic("() => Promise.reject(new DOMException('Permission denied', 'NotAllowedError'))");
    await step("the site allowed but Chrome itself not: the phone's settings come first", async () => {
      await permit("granted");
      await tab.waitFor("window.__api.mic.reason === 'system'", 20000, "the refusal");
      const g = await look();
      return { ok: g.warning && g.text.indexOf(he["phone.michelp.app"]) > 0
        && g.text.indexOf(he["phone.michelp.app"]) < g.text.indexOf(he["phone.michelp.site"]), detail: JSON.stringify(g) };
    });
    await fakeMic("() => { window.__asked = (window.__asked || 0) + 1; return new Promise(() => {}); }");
    await permit("prompt");
    await step("Chrome's question left open: not listening, and not asked again by itself", async () => {
      await tapRetry();
      await wait(26);
      const g = await look();
      return { ok: g.warning && quietPage(g) && !g.tap && g.text.includes(he["phone.micwarn.asking"]) && await tab.evaluate("window.__asked === 1"), detail: JSON.stringify(g) };
    });
    check("no errors in the page (microphone)", tab.errors.length === 0, tab.errors.join(" | "));
  } finally {
    await chrome.close();
  }
}

/** The raw recording with the app open twice (the installed app and a browser tab): one of them writes. */
async function rawTwoPages(origin) {
  const chrome = await launchChrome({ profile: join(tmpdir(), "shabbat-elevator-smoke-two") });
  try {
    await twoPagesChecks(chrome, origin);
  } finally {
    await chrome.close();
  }
}

async function twoPagesChecks(chrome, origin) {
  const raw = "window.__api.raw";
  const open = async (query, newWindow) => {
    const tab = await openTab(chrome, `${origin}/?phone=1${query}`, newWindow);
    await tab.waitFor(`${LISTENING} && ${raw}.worker && ${raw}.st`, 240000, "the tracker and the recorder");
    await tab.evaluate("window.confirm = () => true; document.querySelectorAll('dialog[open]').forEach((d) => d.close()); window.__api.panel.open('status')");
    return tab;
  };
  // the files as they are on the disk: [start, end] in seconds
  const files = (tab) => tab.evaluate(`(async () => {
    const d = await (await navigator.storage.getDirectory()).getDirectoryHandle("raw");
    const out = [];
    for await (const [n, h] of d.entries()) {
      const t = parseInt(n) / 1000;
      out.push([t, t + Math.max(0, (await h.getFile()).size - 44) / 32000]);
    }
    return out.sort((a, b) => a[0] - b[0]);
  })()`);
  const overlap = (list) => list.reduce((n, f, i) => n + (i ? Math.max(0, list[i - 1][1] - f[0]) : 0), 0);
  const waits = (tab) => tab.waitFor(`${raw}.on && ${raw}.st.elsewhere`, 20000, "the page to say it records elsewhere");
  const records = (tab) => tab.waitFor(`${raw}.on && ${raw}.st.recording`, 20000, "the page to record");
  const pause = (ms) => new Promise((ok) => setTimeout(ok, ms));

  const first = await open("&rawaudio=1");
  await first.evaluate("document.getElementById('phone-raw-toggle').click()");
  const second = await open("", true);
  await step("two pages open: only one set of files is written", async () => {
    await pause(12000);
    const list = await files(second);
    const vis = await Promise.all([first, second].map((t) => t.evaluate("document.visibilityState")));
    const end = Math.max(...list.map((f) => f[1]));
    return { ok: list.length > 0 && overlap(list) < 0.6 && Date.now() / 1000 - end < 8 && vis.every((v) => v === "visible"),
      detail: `${list.length} files, ${overlap(list).toFixed(1)} s twice, pages ${vis}, ${JSON.stringify(list)}` };
  });
  await step("the other page says that recording runs elsewhere", async () => {
    await waits(second);
    const g = await second.evaluate(`({ status: document.getElementById('phone-raw-status').textContent,
      rec: document.getElementById('btn-phone').classList.contains('rec') })`);
    return { ok: /another window/i.test(g.status) && !g.rec, detail: JSON.stringify(g) };
  });
  await first.close();
  await step("the first page closes: the other one takes over, and knows its files", async () => {
    await records(second);
    await second.waitFor(`${raw}.st.files >= 2`, 10000, "both files");
    const list = await files(second);
    const gap = Math.max(...list.slice(1).map((f, i) => f[0] - list[i][1]));
    return { ok: overlap(list) < 0.6 && gap < 10, detail: `${gap.toFixed(1)} s lost at most` };
  });
  const third = await open("", true);
  await step("the recording page goes to the background: the visible one takes over", async () => {
    await waits(third);
    // (as visibilitychange does it: headless windows are always visible)
    await second.evaluate(`${raw}.closeFile(); window.__api._pause()`);
    await records(third);
    await second.evaluate("window.__api._resume()");
    await waits(second);
  });
  await step("Stop in the waiting page stops the recording everywhere", async () => {
    await second.evaluate("document.getElementById('phone-raw-toggle').click()");
    await third.waitFor(`!${raw}.on && !${raw}.st.on && !${raw}.st.recording`, 10000, "the recording page to stop");
    const before = await files(third);
    await pause(6000);
    const list = await files(third);
    return { ok: JSON.stringify(list) === JSON.stringify(before) && overlap(list) < 0.6, detail: JSON.stringify([before, list]) };
  });
  await step("Delete in one page deletes the files of both", async () => {
    await second.waitFor("!document.getElementById('phone-raw-delete').disabled", 10000, "the button");
    await second.evaluate("document.getElementById('phone-raw-delete').click()");
    await Promise.all([second, third].map((t) => t.waitFor(`${raw}.st.files === 0`, 10000, "no files")));
    const list = await files(third);
    return { ok: list.length === 0, detail: JSON.stringify(list) };
  });
  const errors = [...first.errors, ...second.errors, ...third.errors];
  check("no errors in the pages", errors.length === 0, errors.join(" | "));
  await third.close();
  await reset(second, origin);
  await second.close();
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
for (const args of [[site], ["--channel", "dev", join(site, "dev")]]) {
  const built = spawnSync(PY, ["tools/build_site.py", ...args], { cwd: root, encoding: "utf8" });
  if (built.status !== 0) { console.error(built.stderr || built.stdout); process.exit(2); }
}
const cpython = new Promise((ok, fail) => {
  const p = spawn(PY, ["tools/phone_smoke.py"], { cwd: root });
  let out = "";
  p.stdout.on("data", (d) => { out += d; });
  p.on("exit", (code) => (code === 0 ? ok(JSON.parse(out)) : fail(new Error("CPython run failed"))));
});
cpython.catch(() => {}); // awaited later
const server = await serve(site);
const origin = `http://127.0.0.1:${server.address().port}`;
const parts = ["mic", "two", "page", "engine"].filter((p) => process.argv.includes("--" + p));
const runs = (p) => !parts.length || parts.includes(p);
let chrome;
try {
  if (runs("mic")) await micChecks(origin, work);
  if (runs("two")) await rawTwoPages(origin);
  if (runs("page") || runs("engine")) {
    // the engine alone has its own profile, so it can run beside the page checks
    chrome = await launchChrome(runs("page") ? {} : { profile: join(tmpdir(), "shabbat-elevator-smoke-engine") });
    if (runs("page")) await pageChecks(chrome, origin, work);
    if (runs("engine")) await engineCheck(chrome, origin, cpython);
  }
} catch (e) {
  check("the run itself", false, String((e && e.stack) || e));
} finally {
  if (chrome) await chrome.close();
  server.close();
  try {
    rmSync(work, { recursive: true, force: true, maxRetries: 10, retryDelay: 300 });
  } catch (e) { console.warn("left behind:", e.message); }
}
const failed = results.filter((ok) => !ok).length;
console.log(failed ? `${failed} of ${results.length} checks failed` : `all ${results.length} checks passed`);
process.exit(failed ? 1 : 0);
