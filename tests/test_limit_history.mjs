import { test } from "node:test";
import assert from "node:assert/strict";
import { limitOutcome, mergeLimits, recentOutcomes } from "../dist/mini-trading.js";

const queued = { id: "s", confirmed_at: 20, status: "ACTIVE", limit_state: "QUEUED", expires_at: 25 };
const resting = { ...queued, limit_state: "RESTING", expires_at: 90 };
const expired = { ...resting, status: "EXPIRED" };

test("a local timeout or a missing live frame cannot remove a confirmed limit", () => {
  let rows = mergeLimits([], [queued]);
  rows = mergeLimits(rows, [resting]);
  rows = mergeLimits(rows, [queued, { id: "other", status: "ACTIVE" }]);
  assert.deepEqual(rows, [resting]);
  assert.deepEqual(mergeLimits(rows, []), [resting]);
  assert.equal(limitOutcome(rows[0]), "");
});

test("an older journal response cannot resurrect an expired or cancelled order", () => {
  const cancelled = { ...queued, id: "other", status: "CANCELLED", cancellation_reason: "Разрыв ленты" };
  const rows = mergeLimits([expired, cancelled], [resting, { ...queued, id: "other" }]);
  assert.deepEqual(rows, [expired, cancelled]);
  assert.match(limitOutcome(rows[0]), /без входа/);
  assert.equal(limitOutcome(rows[1]), "Разрыв ленты");
  assert.match(limitOutcome({ ...queued, status: "EXPIRED" }), /до выставления/);
});

test("a final fill takes precedence and is represented only by its actual trade", () => {
  const filled = { ...resting, status: "CONFIRMED" };
  const rows = mergeLimits(mergeLimits([expired], [filled]), [expired]);
  assert.deepEqual(rows, [filled]);
  const trade = { id: "actual", status: "OPEN", opened_at: 35 };
  assert.deepEqual(recentOutcomes(rows, [trade]), []);
  const closed = { ...trade, status: "CLOSED", closed_at: 55, close_reason: "NET_PROFIT_30M" };
  const missed = { ...expired, id: "previous" };
  assert.deepEqual(recentOutcomes([...rows, missed], [closed]), [closed, missed]);
});

test("positions restore the three most recent outcomes across sessions", () => {
  const older = [10, 20, 30, 40].map((confirmed_at) => ({ ...expired, id: String(confirmed_at), confirmed_at }));
  const history = mergeLimits([], older);
  const closed = { id: "closed", status: "CLOSED", closed_at: 35 };
  assert.deepEqual(recentOutcomes(history, [closed]).map((row) => row.id), ["40", "closed", "30"]);
});
