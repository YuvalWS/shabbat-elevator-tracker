import test from "node:test";
import assert from "node:assert/strict";
import { isListening, micHelp, micProblem, micRefusal } from "../../shabbat_elevator_tracker/web/phone-mic.js";

const err = (name, message = "") => Object.assign(new Error(message), { name });

test("why the microphone was refused", () => {
  assert.equal(micRefusal(err("NotAllowedError", "Permission denied"), "denied"), "denied");
  assert.equal(micRefusal(err("NotAllowedError", "Permission dismissed"), "prompt"), "dismissed");
  assert.equal(micRefusal(err("NotAllowedError"), null), "dismissed"); // no Permissions API
  assert.equal(micRefusal(err("NotAllowedError", "Permission denied"), "granted"), "system"); // the site may, Chrome may not
  assert.equal(micRefusal(err("NotAllowedError", "Permission denied by system"), "prompt"), "system");
  assert.equal(micRefusal(err("NotFoundError"), "granted"), "none");
  assert.equal(micRefusal(err("NotReadableError"), "granted"), "busy");
  assert.equal(micRefusal(err("TypeError"), null, false), "unsupported");
});

test("listening only with an open microphone that delivers sound", () => {
  const now = 1e6, on = { state: "on", openedAt: now - 60000, mutedAt: 0 };
  const is = (o) => isListening({ mic: on, ctxState: "running", lastChunkAt: now - 500, now, ...o });
  assert.equal(is({}), true);
  assert.equal(is({ ctxState: "suspended" }), false);
  assert.equal(is({ lastChunkAt: now - 30000 }), false);
  assert.equal(is({ mic: { ...on, openedAt: now }, lastChunkAt: 0 }), true); // just opened
  assert.equal(is({ mic: { ...on, mutedAt: now } }), false);
  for (const state of ["off", "asking", "blocked", "lost", "paused"]) assert.equal(is({ mic: { state } }), false, state);
});

test("the warning, and its steps", () => {
  const now = 1e6;
  assert.equal(micProblem({ state: "blocked", reason: "denied" }, now), "denied");
  assert.equal(micProblem({ state: "lost" }, now), "lost");
  assert.equal(micProblem({ state: "asking", askedAt: now - 1000 }, now), null);
  assert.equal(micProblem({ state: "asking", askedAt: now - 9000 }, now), "asking");
  assert.equal(micProblem({ state: "on", mutedAt: now - 9000 }, now), "muted");
  assert.equal(micProblem({ state: "on", mutedAt: 0 }, now), null);
  assert.deepEqual(micHelp("denied"), ["site", "app"]);
  assert.equal(micHelp("system")[0], "app");
  assert.deepEqual(micHelp("busy"), []);
});
