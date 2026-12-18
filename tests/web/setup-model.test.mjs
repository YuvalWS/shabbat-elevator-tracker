import test from "node:test";
import assert from "node:assert/strict";
import { parseFloors, floorRange, asRange, ROUTES, routeKind, routeProblem } from "../../shabbat_elevator_tracker/web/setup-model.js";

test("floors from text and ranges", () => {
  assert.deepEqual(parseFloors("0-3"), ["0", "1", "2", "3"]);
  assert.deepEqual(parseFloors("P1, G, 1-2"), ["P1", "G", "1", "2"]);
  assert.deepEqual(floorRange(-1, 2), ["-1", "0", "1", "2"]);
  assert.deepEqual(asRange(["-1", "0", "1"]), [-1, 1]);
  assert.equal(asRange(["G", "1"]), null);
  assert.equal(asRange(["0", "2"]), null);
});

test("the usual stop orders", () => {
  const fl = floorRange(0, 6);
  assert.deepEqual(ROUTES.updown(fl), ["0", "1", "2", "3", "4", "5", "6", "5", "4", "3", "2", "1"]);
  assert.deepEqual(ROUTES.up(fl), fl);
  assert.deepEqual(ROUTES.down(fl), ["6", "5", "4", "3", "2", "1", "0"]);
  assert.deepEqual(ROUTES.evenup(fl), ["0", "2", "4", "6", "5", "3", "1"]);
  assert.deepEqual(ROUTES.oddup(fl), ["1", "3", "5", "6", "4", "2", "0"]);
  assert.deepEqual(ROUTES.evenup(floorRange(-1, 2)), ["0", "2", "1", "-1"]);
  assert.equal(ROUTES.evenup(["G", "1", "2"]), null);
  const f8 = floorRange(0, 8);
  assert.deepEqual(ROUTES.evenodd_up(f8).join(" "), "0 2 4 6 8 0 1 3 5 7");
  assert.deepEqual(ROUTES.evenodd_down(f8).join(" "), "0 8 6 4 2 0 7 5 3 1");
  assert.equal(routeProblem(f8, ROUTES.evenodd_up(f8), "3"), "");
  assert.equal(ROUTES.evenodd_up(["0", "1"]), null);
  assert.equal(ROUTES.evenodd_up(["G", "1", "2"]), null);
  for (const k of Object.keys(ROUTES)) assert.equal(routeKind(fl, ROUTES[k](fl)), k);
  assert.equal(routeKind(fl, ["0", "3", "6"]), "custom");
});

test("what a route may not be", () => {
  const fl = floorRange(0, 4);
  assert.equal(routeProblem(fl, ["0", "2", "4"], "2"), "");
  assert.equal(routeProblem(fl, ["0", "2", "4"], "3"), "floor_not_on_route");
  assert.equal(routeProblem(fl, ["0", "2", "2"], "2"), "route_repeat");
  assert.equal(routeProblem(fl, ["0", "2", "0"], "2"), "route_repeat");
  assert.equal(routeProblem(fl, ["2"], "2"), "route_few");
});
