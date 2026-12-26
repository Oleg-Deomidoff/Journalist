// SPDX-License-Identifier: AGPL-3.0-only
// node --test http/static/render/test_time-split.js
import { test } from "node:test";
import assert from "node:assert/strict";
import { corner, cut_units, remainder, shared_units, time_parts } from "./time-split.js";

const us = (iso) => Date.parse(iso) * 1000;
const parts = (...isos) => isos.map((iso) => time_parts(us(iso)));

test("rows in one minute: the minute goes to the corner, seconds stay", () => {
  const rows = parts("2026-10-08T20:03:13.324", "2026-10-08T20:03:57.421");
  const n = shared_units(rows);
  assert.equal(n, 3);
  assert.equal(corner(rows[0], n), "Oct 08 20:03");
  assert.deepEqual(rows.map((p) => remainder(p, n)), ["13.324", "57.421"]);
});

test("20:13 and 20:14 share the hour, never a partial minute", () => {
  const rows = parts("2026-10-08T20:13:59.000", "2026-10-08T20:14:01.000");
  const n = shared_units(rows);
  assert.equal(corner(rows[0], n), "Oct 08 20h");
  assert.deepEqual(rows.map((p) => remainder(p, n)), ["13:59.000", "14:01.000"]);
});

test("two days share nothing: corner empty, rows in full", () => {
  const rows = parts("2026-10-07T23:59:59.999", "2026-10-08T00:00:00.000");
  const n = shared_units(rows);
  assert.equal(corner(rows[0], n), "");
  assert.equal(remainder(rows[1], n), "Oct 08 00:00:00.000");
});

test("one second shared leaves only the millis", () => {
  const rows = parts("2026-10-08T20:03:57.001", "2026-10-08T20:03:57.900");
  const n = shared_units(rows);
  assert.equal(corner(rows[0], n), "Oct 08 20:03:57");
  assert.equal(remainder(rows[1], n), ".900");
});

test("the area sets the cut: visible rows in one second still cut at the area's hour", () => {
  const visible = parts("2026-10-08T20:03:57.001", "2026-10-08T20:03:57.900");
  assert.equal(cut_units(us("2026-10-08T20:01:00"), us("2026-10-08T20:40:00"), visible), 2);
});

test("a visible row outside the area's agreement caps the cut", () => {
  const visible = parts("2026-10-08T20:03:57.001", "2026-10-08T21:00:00.000");
  assert.equal(cut_units(us("2026-10-08T20:03:00"), us("2026-10-08T20:03:59"), visible), 1);
});

test("no area yet: no cut", () => {
  assert.equal(cut_units(null, null, parts("2026-10-08T20:03:57.001")), 0);
});
