// Phone mode's setup screens (loaded by phone.js): the welcome step once the phone listens
// (finish the setup now, or skip it), the city dialog, the building wizard (floors, this phone's
// floor, where the elevator stops, longer stops), and on the main screen the learning progress
// (display only: it fills during Shabbat, when nobody taps the phone) and, after Shabbat, a
// suggestion to set up the building. Each screen writes only its own part of the config
// (embedded.form_config); the tracker restarts in place.

import { asRange, floorRange, parseFloors, routeKind, routeLine, routeProblem, ROUTES } from "./setup-model.js";

// Places for the city dialog: [id, latitude, longitude, elevation (m), candle lighting (minutes
// before sunset, the usual local custom)]. Names come from the strings files (city.<id>).
export const CITIES = [
  ["jerusalem", 31.778, 35.2354, 754, 40], ["tel_aviv", 32.0853, 34.7818, 10, 18], ["haifa", 32.794, 34.9896, 250, 30],
  ["beer_sheva", 31.2518, 34.7913, 280, 18], ["bnei_brak", 32.0807, 34.8338, 30, 18], ["petah_tikva", 32.0871, 34.8875, 40, 18],
  ["ramat_gan", 32.0823, 34.8106, 50, 18], ["holon", 32.0158, 34.7874, 30, 18], ["rishon_lezion", 31.973, 34.7925, 40, 18],
  ["rehovot", 31.8928, 34.8113, 60, 18], ["ashdod", 31.8014, 34.6435, 30, 18], ["netanya", 32.3215, 34.8532, 30, 18],
  ["herzliya", 32.1624, 34.8447, 30, 18], ["raanana", 32.1848, 34.8713, 50, 18], ["kfar_saba", 32.1782, 34.9076, 50, 18],
  ["modiin", 31.8969, 35.0104, 250, 18], ["beit_shemesh", 31.747, 34.9881, 300, 18], ["elad", 32.0523, 34.951, 150, 18],
  ["tiberias", 32.7922, 35.5312, -200, 18], ["eilat", 29.5577, 34.9519, 10, 18],
];

const DEFAULT_DWELL = 10;
const DEFAULT_LONG_STOP = 30;
const MAX_FLOORS = 120;
const WELCOMED_KEY = "phone.welcomed"; // the welcome step was answered (finish or skip)
const SUGGEST_HIDDEN_KEY = "phone.suggestHidden"; // the building suggestion was closed

const $ = (id) => document.getElementById(id);
const lsGet = (k) => { try { return localStorage.getItem(k); } catch { return null; } };
const lsSet = (k, v) => { try { if (v == null) localStorage.removeItem(k); else localStorage.setItem(k, v); } catch { /* ignore */ } };

/** "form:<code>:<params>:<English>" from Python, in the page's language when there is a string for it. */
export function formError(t, err) {
  const m = /^form:(\w+):(\{.*?\}):([\s\S]*)$/.exec(String(err || ""));
  if (!m) return String(err || "");
  const key = "phone.form.err." + m[1];
  let p = {};
  try { p = JSON.parse(m[2]); } catch { /* keep {} */ }
  if (p.what) p.what = t("phone.form." + p.what);
  const text = t(key, p);
  return text === key ? m[3] : text;
}

function showMsg(el, text, cls) {
  el.hidden = !text;
  el.textContent = text || "";
  el.className = "message" + (cls ? " " + cls : "");
}

/** The config's fields as the setup screens show them (Python reads the YAML). */
async function readForm(api) {
  if (!api.config) return {};
  const r = await api._call({ type: "config_form", text: api.config }, null, 90000);
  if (!r.ok) throw new Error(r.error);
  return r.form;
}

/** Write some fields into the config, check it, save it and restart the tracker. */
async function writeForm(api, t, form) {
  const r = await api._call({ type: "form_config", text: api.config || "", form }, null, 90000);
  if (!r.ok) throw new Error(formError(t, r.error));
  await api.saveConfig(r.text);
}

/** A number with − and + buttons (and typing). */
function stepper(box, { min, max, step = 1, value, onChange, label, start = min }) {
  const ctl = document.createElement("div");
  ctl.className = "stepper-ctl";
  ctl.dir = "ltr";
  const mk = (txt, d) => {
    const b = document.createElement("button");
    b.type = "button";
    b.textContent = txt;
    b.setAttribute("aria-label", (d < 0 ? "−" : "+") + " " + (label || ""));
    b.addEventListener("click", () => { set(Number.isFinite(get()) ? get() + d * step : start); onChange(get()); });
    return b;
  };
  const input = document.createElement("input");
  input.type = "number";
  input.inputMode = "numeric";
  input.min = min; input.max = max; input.step = step;
  if (label) input.setAttribute("aria-label", label);
  input.addEventListener("input", () => onChange(get()));
  const get = () => (input.value === "" ? NaN : Number(input.value));
  const set = (v) => { input.value = Number.isFinite(v) ? String(Math.min(max, Math.max(min, v))) : ""; };
  set(value);
  ctl.append(mk("−", -1), input, mk("+", 1));
  box.append(ctl);
  return { get value() { return get(); }, set value(v) { set(v); }, input };
}

function chip(text, { cls = "", pressed, onClick } = {}) {
  const b = document.createElement("button");
  b.type = "button";
  b.className = "chip " + cls;
  b.textContent = text;
  if (pressed !== undefined) b.setAttribute("aria-pressed", String(!!pressed));
  if (onClick) b.addEventListener("click", onClick);
  return b;
}

/** Enter in a text field (Go on Android's keyboard) means the dialog's main button. Without this
 *  the form's first button, the ✕, takes it, and the dialog closes. */
function enterIsNext(dlg, btn) {
  dlg.addEventListener("keydown", (e) => {
    if (e.key !== "Enter" || !(e.target instanceof HTMLInputElement)) return;
    e.preventDefault();
    if (!btn.disabled && !btn.hidden) btn.click();
  });
}

function strip(box, route, mine) {
  box.textContent = "";
  route.forEach((f, i) => {
    if (i) {
      const a = document.createElement("span");
      a.className = "arrow";
      a.textContent = "→";
      box.append(a);
    }
    const d = document.createElement("span");
    d.className = "stop" + (f === mine ? " mine" : "");
    d.textContent = f;
    box.append(d);
  });
}

// ---------------------------------------------------------------- the building wizard
const STEPS = ["floors", "mine", "route", "stops"];

export class Wizard {
  constructor(api, t) {
    this.api = api;
    this.t = t;
    this.dlg = $("wizard");
    this.lo = stepper($("wiz-lo"), { min: -20, max: 150, value: 0, onChange: () => this._floorsChanged(), label: t("wiz.lowest") });
    this.hi = stepper($("wiz-hi"), { min: -19, max: 150, value: NaN, start: 1, onChange: () => this._floorsChanged(), label: t("wiz.highest") });
    this.dwell = stepper($("wiz-dwell"), { min: 2, max: 300, value: DEFAULT_DWELL, onChange: () => {}, label: t("wiz.dwell") });
    $("wiz-floors-text").addEventListener("input", () => this._floorsChanged());
    $("wiz-mode-range").addEventListener("click", () => this._setNames(false));
    $("wiz-mode-names").addEventListener("click", () => this._setNames(true));
    enterIsNext(this.dlg, $("wiz-next"));
    $("wiz-back").addEventListener("click", () => (this.step === 0 ? this.dlg.close() : this._go(this.step - 1)));
    this.dlg.addEventListener("close", () => { if (this.done) this.done(this.saved); this.done = null; });
    $("wiz-next").addEventListener("click", () => this._next());
    $("wiz-undo").addEventListener("click", () => { this.custom.pop(); this._renderRoute(); });
    $("wiz-clear").addEventListener("click", () => { this.custom = []; this._renderRoute(); });
  }

  /** Resolves when the dialog closes: true if the building was saved. flow: part of the first
   *  setup (the first step offers Skip instead of nothing). */
  open({ flow = false } = {}) {
    this.flow = flow;
    this.saved = false;
    const closed = new Promise((res) => { this.done = res; });
    this._load();
    return closed;
  }

  async _load() {
    const t = this.t;
    this.step = 0;
    this.busy = true;
    showMsg($("wiz-msg"), t("phone.form.loading"));
    this._go(0);
    if (!this.dlg.open) this.dlg.showModal();
    let f = {};
    try {
      f = await readForm(this.api);
      showMsg($("wiz-msg"), "");
    } catch (e) {
      showMsg($("wiz-msg"), t("phone.form.unreadable", { error: String(e && e.message || e) }), "bad");
    }
    this.busy = false;
    const floors = f.layout ? f.floor_list || [] : [];
    const range = asRange(floors);
    $("wiz-floors-text").value = floors.length && !range ? floors.join(", ") : "";
    this._setNames(floors.length > 0 && !range, false);
    this.lo.value = range ? range[0] : 0;
    this.hi.value = range ? range[1] : NaN;
    this.mine = f.floor || null;
    const route = f.layout ? f.route_list || [] : [];
    this.kind = route.length ? routeKind(floors, route) : null;
    this.custom = this.kind === "custom" ? route.slice() : [];
    this.dwell.value = f.dwell ?? DEFAULT_DWELL;
    this.stops = { ...(f.stops || {}) };
    this._floorsChanged();
    this._go(0);
  }

  /** Numbered floors (a range) or floors with names (a list): one or the other, never both. */
  _setNames(on, focus = true) {
    this.names = on;
    $("wiz-range-box").hidden = on;
    $("wiz-names-box").hidden = !on;
    $("wiz-mode-range").setAttribute("aria-checked", String(!on));
    $("wiz-mode-names").setAttribute("aria-checked", String(on));
    if (on && focus) $("wiz-floors-text").focus();
    this._floorsChanged();
  }

  /** The floors as entered: the list of names in names mode, else the range. */
  floors() {
    if (this.names) return parseFloors($("wiz-floors-text").value) || [];
    const lo = this.lo.value, hi = this.hi.value;
    return Number.isFinite(lo) && Number.isFinite(hi) && hi > lo && hi - lo < MAX_FLOORS ? floorRange(lo, hi) : [];
  }

  _floorsProblem(fl) {
    if (fl.length < 2) return "wiz.err.floors";
    if (fl.length > MAX_FLOORS) return "wiz.err.too_many";
    if (new Set(fl).size !== fl.length) return "phone.form.err.floors_twice";
    return "";
  }

  _floorsChanged() {
    const fl = this.floors();
    const box = $("wiz-floors-preview");
    box.textContent = "";
    for (const f of fl.slice(0, 60)) box.append(chip(f, { cls: "static" }));
    if (fl.length > 60) box.append(document.createTextNode("…"));
    this._nav();
  }

  route() {
    const fl = this.floors();
    if (this.kind === "custom") return this.custom.slice();
    const fn = this.kind && ROUTES[this.kind];
    return (fn && fn(fl)) || [];
  }

  _go(i) {
    this.step = Math.max(0, Math.min(STEPS.length - 1, i));
    for (const s of this.dlg.querySelectorAll(".wiz-step")) s.hidden = s.dataset.step !== STEPS[this.step];
    [...$("wiz-dots").children].forEach((d, k) => { d.className = k < this.step ? "done" : k === this.step ? "now" : ""; });
    if (STEPS[this.step] === "mine") this._renderMine();
    if (STEPS[this.step] === "route") this._renderRoute();
    if (STEPS[this.step] === "stops") this._renderStops();
    if (!this.busy) showMsg($("wiz-msg"), "");
    this._nav();
    this.dlg.scrollTop = 0;
  }

  /** Whether this step is answered (Next is enabled only then). */
  _ready() {
    if (this.busy) return false;
    const name = STEPS[this.step];
    if (name === "floors") return !this._floorsProblem(this.floors());
    if (name === "mine") return !!this.mine && this.floors().includes(this.mine);
    if (name === "route") return !!this.kind && !routeProblem(this.floors(), this.route(), this.mine);
    return true;
  }

  _nav() {
    const last = this.step === STEPS.length - 1;
    $("wiz-back").hidden = this.step === 0 && !this.flow;
    $("wiz-back").textContent = this.t(this.step === 0 ? "wiz.skip" : "wiz.back");
    const next = $("wiz-next");
    next.textContent = this.t(last ? "wiz.save" : "wiz.next");
    next.disabled = !this._ready();
  }

  async _next() {
    const t = this.t;
    if (STEPS[this.step] === "floors") {
      const p = this._floorsProblem(this.floors());
      if (p) { showMsg($("wiz-msg"), t(p), "bad"); return; }
      const fl = this.floors();
      if (this.mine && !fl.includes(this.mine)) this.mine = null;
      this.custom = this.custom.filter((f) => fl.includes(f));
    }
    if (this.step < STEPS.length - 1) { this._go(this.step + 1); return; }
    const btn = $("wiz-next");
    btn.disabled = true;
    btn.classList.add("busy");
    try {
      const route = this.route();
      const stops = {};
      for (const [k, v] of Object.entries(this.stops)) if (route.includes(k)) stops[k] = v;
      await writeForm(this.api, t, {
        layout: true, floor: this.mine, floors: this.floors(), route_kind: "custom", route,
        dwell: Number.isFinite(this.dwell.value) ? this.dwell.value : DEFAULT_DWELL, stops,
      });
      this.saved = true;
      this.dlg.close();
    } catch (e) {
      showMsg($("wiz-msg"), String(e && e.message || e), "bad");
      btn.disabled = false;
    } finally {
      btn.classList.remove("busy");
    }
  }

  _renderMine() {
    const box = $("wiz-mine");
    box.textContent = "";
    for (const f of this.floors()) {
      const b = chip(f, { onClick: () => { this.mine = f; this._renderMine(); this._nav(); } });
      b.setAttribute("role", "radio");
      b.setAttribute("aria-checked", String(f === this.mine));
      b.setAttribute("aria-label", this.t("floor.name", { floor: f }));
      box.append(b);
    }
  }

  _renderRoute() {
    const t = this.t, fl = this.floors();
    const box = $("wiz-routes");
    box.textContent = "";
    const seen = new Set();
    const opts = [];
    for (const [k, fn] of Object.entries(ROUTES)) {
      const r = fn(fl);
      if (!r || new Set(r).size < 2 || seen.has(r.join("|"))) continue;
      seen.add(r.join("|"));
      opts.push([k, r]);
    }
    opts.push(["custom", null]);
    for (const [k, r] of opts) {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "route-option";
      b.setAttribute("role", "radio");
      b.setAttribute("aria-checked", String(k === this.kind));
      const name = document.createElement("strong");
      name.textContent = t("wiz.route." + k);
      const line = document.createElement("small");
      line.dir = "ltr";
      line.textContent = r ? routeLine(r) : t("wiz.route.custom_hint");
      b.append(name, line);
      b.addEventListener("click", () => {
        if (k === "custom" && this.kind !== "custom" && !this.custom.length) this.custom = [];
        this.kind = k;
        this._renderRoute();
      });
      box.append(b);
    }
    const custom = this.kind === "custom";
    $("wiz-custom").hidden = !custom;
    if (custom) {
      const cb = $("wiz-custom-floors");
      cb.textContent = "";
      for (const f of fl) {
        cb.append(chip(f, {
          cls: f === this.mine ? "mine" : "",
          onClick: () => { if (this.custom[this.custom.length - 1] !== f) this.custom.push(f); this._renderRoute(); },
        }));
      }
      $("wiz-undo").disabled = !this.custom.length;
      $("wiz-clear").disabled = !this.custom.length;
    }
    const route = this.route();
    strip($("wiz-route-strip"), route, this.mine);
    $("wiz-route-strip").closest(".wiz-preview").hidden = !route.length;
    const p = route.length ? routeProblem(fl, route, this.mine) : "";
    // a tapped route may end where it began: the round closes by itself
    const why = p === "floor_not_on_route" ? t("wiz.err.not_on_route", { floor: this.mine })
      : p === "route_repeat" ? t("phone.form.err.route_repeat") : p === "route_few" && custom ? t("wiz.err.route_few") : "";
    showMsg($("wiz-route-msg"), why, "warn");
    this._nav();
  }

  _renderStops() {
    const route = this.route();
    const floors = this.floors().filter((f) => route.includes(f));
    const box = $("wiz-long-floors");
    box.textContent = "";
    for (const f of floors) {
      box.append(chip(f, {
        pressed: f in this.stops,
        onClick: () => {
          if (f in this.stops) delete this.stops[f];
          else this.stops[f] = DEFAULT_LONG_STOP;
          this._renderStops();
        },
      }));
    }
    const list = $("wiz-long-list");
    list.textContent = "";
    for (const f of floors.filter((x) => x in this.stops)) {
      const row = document.createElement("div");
      row.className = "stepper";
      const label = document.createElement("span");
      label.textContent = this.t("wiz.long_floor", { floor: f });
      row.append(label);
      stepper(row, { min: 2, max: 600, step: 5, value: this.stops[f], label: label.textContent,
        onChange: (v) => { if (Number.isFinite(v)) this.stops[f] = v; } });
      list.append(row);
    }
  }
}

// ---------------------------------------------------------------- city and name
export class PlaceDialog {
  constructor(api, t) {
    this.api = api;
    this.t = t;
    this.dlg = $("place");
    $("pf-place").addEventListener("change", () => {
      const c = CITIES.find((x) => x[0] === $("pf-place").value);
      if (c) $("pf-candle").value = c[4];
      this._visibility();
    });
    $("pf-save").addEventListener("click", () => this._save());
    enterIsNext(this.dlg, $("pf-save"));
    this.dlg.addEventListener("close", () => { if (this.done) this.done(this.saved); this.done = null; });
  }

  _fillPlaces(selected) {
    const sel = $("pf-place");
    sel.textContent = "";
    sel.add(new Option(this.t("phone.form.place_none"), ""));
    const names = CITIES.map((c) => [c[0], this.t("city." + c[0])]).sort((a, b) => a[1].localeCompare(b[1], document.documentElement.lang || undefined));
    for (const [id, name] of names) sel.add(new Option(name, id));
    sel.add(new Option(this.t("phone.form.place_other"), "other"));
    sel.value = selected || "";
  }

  _visibility() {
    const place = $("pf-place").value;
    $("pf-other-box").hidden = place !== "other";
    $("pf-candle-field").hidden = !place;
  }

  /** Resolves when the dialog closes: true if saved. flow: part of the first setup (Skip, Next). */
  open({ flow = false } = {}) {
    this.saved = false;
    const closed = new Promise((res) => { this.done = res; });
    $("place-cancel").textContent = this.t(flow ? "wiz.skip" : "wiz.cancel");
    $("pf-save").textContent = this.t(flow ? "wiz.next" : "wiz.save");
    $("place-title").textContent = this.t(flow ? "place.title_flow" : "place.title");
    this._load();
    return closed;
  }

  async _load() {
    const t = this.t;
    showMsg($("place-msg"), "");
    $("pf-name").placeholder = t("app.title");
    this._fillPlaces("");
    this._visibility();
    if (!this.dlg.open) this.dlg.showModal();
    $("pf-loading").hidden = false;
    $("pf-save").disabled = true;
    let f = {};
    try {
      f = await readForm(this.api);
    } catch (e) {
      showMsg($("place-msg"), t("phone.form.unreadable", { error: String(e && e.message || e) }), "bad");
    }
    $("pf-loading").hidden = true;
    $("pf-save").disabled = false;
    const v = (x) => (x === null || x === undefined ? "" : String(x));
    const known = f.place && CITIES.some((c) => c[0] === f.place);
    this._fillPlaces(known ? f.place : f.place ? "other" : "");
    $("pf-name").value = f.name || "";
    $("pf-lat").value = v(f.latitude);
    $("pf-lon").value = v(f.longitude);
    $("pf-israel").checked = f.israel !== false;
    $("pf-candle").value = v(f.candle ?? (known ? CITIES.find((c) => c[0] === f.place)[4] : ""));
    this._visibility();
  }

  async _save() {
    const btn = $("pf-save");
    const place = $("pf-place").value;
    const form = { name: $("pf-name").value.trim(), place, candle: $("pf-candle").value };
    const c = CITIES.find((x) => x[0] === place);
    if (c) Object.assign(form, { latitude: c[1], longitude: c[2], elevation_m: c[3], israel: true, timezone: "Asia/Jerusalem" });
    else if (place === "other") {
      Object.assign(form, { latitude: $("pf-lat").value, longitude: $("pf-lon").value, israel: $("pf-israel").checked,
        timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || "Asia/Jerusalem" });
    }
    btn.disabled = true;
    btn.classList.add("busy");
    try {
      await writeForm(this.api, this.t, form);
      this.saved = true;
      this.dlg.close();
    } catch (e) {
      showMsg($("place-msg"), String(e && e.message || e), "bad");
      btn.disabled = false;
    } finally {
      btn.classList.remove("busy");
    }
  }
}

// ---------------------------------------------------------------- the first setup
/** Where learning stands: inside the elevator window (or with no calendar) it counts the minutes
 *  heard since the window opened; outside it, nothing is learned that could count. */
export function learning(s) {
  const ph = s && s.phone;
  if (!ph || !ph.learning) return null;
  const cal = s.calendar;
  const m = ph.needed_minutes;
  const inWindow = !cal || !cal.enabled || !!(cal.now && cal.now.in_elevator_window);
  let n = ph.buffered_minutes;
  const start = cal && cal.current_span && Date.parse(cal.current_span.window_start);
  if (inWindow && start) n = Math.min(n, (Date.now() - start) / 60000);
  return { inWindow, n: Math.max(0, Math.min(Math.floor(n), m)), m, lastTry: ph.last_try };
}

/** Shabbat or the elevator window: the screen only shows, it asks nothing. */
const quiet = (s) => !!(s && s.calendar && s.calendar.enabled && s.calendar.now
  && (s.calendar.now.in_elevator_window || s.calendar.now.issur_melacha));

/** Once the phone listens: say so, and offer the rest (city, building, home screen) now or never. */
export class Welcome {
  constructor(api, t, { place, wizard, install, standalone }) {
    this.api = api;
    this.t = t;
    this.place = place;
    this.wizard = wizard;
    this.install = install;
    this.standalone = standalone;
    this.dlg = $("phone-welcome");
    $("welcome-skip").addEventListener("click", () => { lsSet(WELCOMED_KEY, "1"); this.dlg.close(); });
    $("welcome-go").addEventListener("click", () => { lsSet(WELCOMED_KEY, "1"); this.dlg.close(); this.run(); });
  }

  /** Called on every state: shows the welcome once, when it is safe to ask. */
  maybe() {
    const a = this.api, s = a.lastState;
    // "This phone is listening" no more: it would also cover the warning (it is offered again later)
    if (this.dlg.open && a.micProblem()) this.dlg.close();
    if (lsGet(WELCOMED_KEY) || !a.config || !s || this.running) return;
    // a phone set up from a file, or before this step existed: nothing to welcome
    const placed = s.calendar && s.calendar.location_set !== false;
    const layout = !(s.layout && s.layout.floors_known === false);
    if (placed || layout) { lsSet(WELCOMED_KEY, "1"); return; }
    const listening = a.mic.state === "on" && a.listening();
    if (!listening || quiet(s) || document.querySelector("dialog[open]")) return;
    this.dlg.showModal();
  }

  /** City, then the building, then the home screen: each one may be skipped. */
  async run() {
    this.running = true;
    try {
      await this.place.open({ flow: true });
      await this.wizard.open({ flow: true });
      if (!this.standalone()) await this.install.open();
    } finally {
      this.running = false;
    }
  }
}

/** "Add to the home screen?" (Chrome's own dialog when it offers one, else the menu steps). */
export class InstallDialog {
  constructor(t, prompt) {
    this.t = t;
    this.prompt = prompt;
    this.dlg = $("phone-install");
    $("phone-install-yes").addEventListener("click", async () => {
      if (await this.prompt()) this.dlg.close();
      else { $("phone-install-manual2").hidden = false; $("phone-install-yes").hidden = true; }
    });
    this.dlg.addEventListener("close", () => { if (this.done) this.done(); this.done = null; });
  }

  open() {
    const can = !!(window.__install && window.__install.evt);
    $("phone-install-manual2").hidden = can;
    $("phone-install-yes").hidden = !can;
    const closed = new Promise((res) => { this.done = res; });
    this.dlg.showModal();
    return closed;
  }
}

/** On the main screen: the learning progress (display only, the Shabbat view), and after Shabbat
 *  a suggestion to set up the building once the sound is known. */
export class MainCards {
  constructor(api, t, { wizard }) {
    this.api = api;
    this.t = t;
    this.wizard = wizard;
    $("suggest-btn").addEventListener("click", () => wizard.open());
    $("suggest-x").addEventListener("click", () => { lsSet(SUGGEST_HIDDEN_KEY, "1"); this.update(); });
  }

  update() {
    const a = this.api, t = this.t, s = a.config ? a.lastState : null;
    const l = a.micProblem() ? null : learning(s); // nothing is learned without a microphone
    const card = $("learn-card");
    card.hidden = !l;
    if (l) {
      card.classList.toggle("waiting", !l.inWindow);
      $("learn-title").textContent = t(l.inWindow ? "learn.title" : "learn.waiting_title");
      $("learn-bar").hidden = $("learn-progress").hidden = !l.inWindow;
      $("learn-bar").max = l.m;
      $("learn-bar").value = l.n;
      $("learn-progress").textContent = t("learn.progress", { n: l.n, m: l.m });
      $("learn-hint").textContent = t(l.inWindow ? "learn.hint" : "learn.waiting_hint");
    }
    const ph = s && s.phone;
    const known = !!(ph && (ph.learned || ph.sound_in_config));
    const layout = !!(s && !(s.layout && s.layout.floors_known === false));
    $("suggest").hidden = !s || !known || layout || quiet(s) || !!lsGet(SUGGEST_HIDDEN_KEY);
  }
}
