// The building wizard's arithmetic (pure functions, tested in tests/web/setup-model.test.mjs):
// floors from a range or a list, and the usual Shabbat-elevator stop orders.

/** "0-8", "-1, 0, 1, 2" or "G, 1-5": floor names, bottom to top (as embedded.parse_floors). */
export function parseFloors(text) {
  const out = [];
  for (const tok of String(text || "").trim().split(/[,\s]+/)) {
    if (!tok) continue;
    const m = /^(-?\d+)\s*[-–]\s*(-?\d+)$/.exec(tok);
    if (m) {
      const a = Number(m[1]), b = Number(m[2]);
      if (Math.abs(b - a) > 300) return null;
      const step = b >= a ? 1 : -1;
      for (let i = a; i !== b + step; i += step) out.push(String(i));
    } else out.push(tok);
  }
  return out;
}

export function floorRange(lo, hi) {
  const out = [];
  for (let i = lo; i <= hi; i++) out.push(String(i));
  return out;
}

/** The lowest and highest floor, when the floors are a plain run of numbers (else null). */
export function asRange(floors) {
  if (!floors || floors.length < 2 || !floors.every((f) => /^-?\d+$/.test(f))) return null;
  const n = floors.map(Number);
  return n.every((x, i) => i === 0 || x === n[i - 1] + 1) ? [n[0], n[n.length - 1]] : null;
}

const numeric = (floors) => floors.every((f) => /^-?\d+$/.test(f));
const even = (f) => Math.abs(Number(f)) % 2 === 0;

/** The usual stop orders for one full round, lowest stop first. Odd/even only for numbered floors. */
export const ROUTES = {
  updown: (fl) => fl.concat(fl.slice(1, -1).reverse()),
  up: (fl) => fl.slice(),
  down: (fl) => fl.slice().reverse(),
  evenup: (fl) => numeric(fl) ? fl.filter(even).concat(fl.filter((f) => !even(f)).reverse()) : null,
  oddup: (fl) => numeric(fl) ? fl.filter((f) => !even(f)).concat(fl.filter(even).reverse()) : null,
  // two rounds from the lowest floor: the even floors, back down, then the odd floors
  evenodd_up: (fl) => twoRounds(fl, (r) => r),
  evenodd_down: (fl) => twoRounds(fl, (r) => r.slice().reverse()),
};

/** Lowest, even floors, lowest again, odd floors (each round's order from `order`); numbered
 *  floors only, and both rounds must have a floor. */
function twoRounds(fl, order) {
  if (!numeric(fl) || fl.length < 3) return null;
  const base = fl[0];
  const ev = order(fl.filter((f) => f !== base && even(f)));
  const od = order(fl.filter((f) => f !== base && !even(f)));
  return ev.length && od.length ? [base, ...ev, base, ...od] : null;
}

/** The preset a route is, or "custom". */
export function routeKind(floors, route) {
  const key = (route || []).join("|");
  for (const [k, fn] of Object.entries(ROUTES)) {
    const r = fn(floors);
    if (r && r.length > 1 && r.join("|") === key) return k;
  }
  return "custom";
}

/** What is wrong with a route, or "" (the same checks as the config). */
export function routeProblem(floors, route, mine) {
  if (new Set(route).size < 2) return "route_few";
  for (let i = 0; i < route.length; i++) if (route[i] === route[(i + 1) % route.length]) return "route_repeat";
  if (mine && !route.includes(mine)) return "floor_not_on_route";
  return "";
}

/** "0 → 2 → 4": a route as one line (for a preview). */
export const routeLine = (route, max = 14) =>
  (route.length > max ? route.slice(0, max - 1).concat("…") : route).join(" → ");
