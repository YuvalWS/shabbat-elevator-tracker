import test from "node:test";
import assert from "node:assert/strict";
import { quietTime } from "../../shabbat_elevator_tracker/web/update.js";

const at = (s) => Date.parse(s); // local time
const cal = (inside, next) => ({ enabled: true, now: { in_elevator_window: inside }, next_span: next && { window_start: new Date(at(next)).toISOString() } });

test("no reload on Shabbat, a holiday, or just before", () => {
  assert.equal(quietTime(cal(true, "2026-01-09T15:00"), at("2026-01-06T11:00")), false); // a holiday on a Tuesday
  assert.equal(quietTime(cal(false, "2026-01-09T15:00"), at("2026-01-09T13:30")), false);
  assert.equal(quietTime(cal(false, "2026-01-09T15:00"), at("2026-01-09T12:30")), true);
  assert.equal(quietTime(cal(false, "2026-01-09T15:00"), at("2026-01-06T11:00")), true);
});

test("without a calendar, Friday noon to Saturday night is left alone", () => {
  for (const c of [undefined, null, { enabled: false }]) {
    assert.equal(quietTime(c, at("2026-01-09T11:59")), true);
    assert.equal(quietTime(c, at("2026-01-09T12:00")), false);
    assert.equal(quietTime(c, at("2026-01-10T23:59")), false);
    assert.equal(quietTime(c, at("2026-01-11T00:00")), true);
  }
});
