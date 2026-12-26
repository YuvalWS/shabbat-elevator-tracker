// A page that stays open (a tab, or the installed app) moves to a new version by itself.
//
// The generic site has a version.json beside it (tools/build_site.py): the build, and its files.
// When the build is no longer the one running here, the new files are fetched past the browser's
// cache, all or nothing, and the page reloads. A building's own server says its version in every
// state. Never on Shabbat or a holiday, nor just before: a phone that is the tracker must not
// restart when nobody may touch it.

import { BUILD } from "./config.js";

const CHECK_MS = 30 * 60e3;
const IDLE_MS = 60e3; // since the last touch, so nothing changes under a finger
const RETRY_MS = 60 * 60e3; // the same build again: the first try did not bring it
const BEFORE_WINDOW_MS = 2 * 3600e3;
const TRIED = "update.tried";

/** Is this a time when the page may restart? With no calendar, Friday noon to Saturday night is not. */
export function quietTime(calendar, now) {
  const c = calendar && calendar.enabled !== false && calendar.now ? calendar : null;
  if (c) {
    if (c.now.in_elevator_window) return false;
    const next = c.next_span ? Date.parse(c.next_span.window_start) : NaN;
    if (now > next - BEFORE_WINDOW_MS) return false;
    if (Number.isFinite(next)) return true;
  }
  const d = new Date(now);
  return !(d.getDay() === 6 || (d.getDay() === 5 && d.getHours() >= 12));
}

export class Updater {
  /** ctx: calendar() the state's calendar; busy() true while a reload would disturb. */
  constructor(ctx) {
    this.ctx = ctx;
    this.touched = 0;
    this.found = null; // the newer build
    this.first = null; // the server's version when the page opened
  }

  start() {
    for (const e of ["pointerdown", "keydown"]) addEventListener(e, () => { this.touched = Date.now(); }, { passive: true });
    document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible") this.check(); });
    setInterval(() => this.check(), CHECK_MS);
    setInterval(() => this.apply(), 15e3);
    this.check();
  }

  /** The version in the state of the server this page came from. */
  serverVersion(v) {
    if (BUILD || !v) return;
    this.first ??= v;
    if (v !== this.first) this.found = { build: v, files: [] };
  }

  async check() {
    if (!BUILD) return;
    try {
      const r = await fetch(new URL("./version.json", import.meta.url), { cache: "no-store" });
      const v = await r.json();
      this.found = r.ok && v.build && v.build !== BUILD ? v : null;
    } catch { /* offline: next time */ }
    await this.apply();
  }

  async apply() {
    const v = this.found;
    if (!v || this.working || this.ctx.busy() || Date.now() - this.touched < IDLE_MS) return;
    if (!quietTime(this.ctx.calendar(), Date.now())) return;
    let tried = null;
    try { tried = JSON.parse(sessionStorage.getItem(TRIED)); } catch { /* none */ }
    if (tried && tried.build === v.build && Date.now() - tried.at < RETRY_MS) return;
    this.working = true;
    try {
      const rs = await Promise.all((v.files || []).map((f) => fetch(new URL(f, import.meta.url), { cache: "reload" })));
      if (rs.every((r) => r.ok)) {
        await Promise.all(rs.map((r) => r.arrayBuffer())); // read to the end, so all of it is in the cache
        sessionStorage.setItem(TRIED, JSON.stringify({ build: v.build, at: Date.now() }));
        location.reload();
        return;
      }
    } catch { /* the network went away: keep running what works */ }
    this.working = false;
  }
}
