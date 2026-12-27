// usage_view.js: reading the usage reply, the percentage and colour, and the renewal text (11.281).
import assert from "node:assert/strict";
import test from "node:test";

import { level, nextReset, percent, readUsage, renewText, usageGroups } from "../usage_view.js";

const NOW = Date.UTC(2026, 11, 27, 14, 24, 0) / 1000;  // 14:24 UTC
const OPTIONS = { locale: "en-GB", timeZone: "UTC" };
const reply = (extra = {}) => ({ now: NOW, meters: { tokens: { hour: { used: 42_000, limit: 100_000, resets_at: NOW + 41 * 60 }, day: { used: 180_000, limit: 600_000, resets_at: NOW + 19 * 3600 } }, ...extra } });

test("a usage reply is read into numbers, and what is not a usage reply is null", () => {
  const usage = readUsage(reply());
  assert.deepEqual(usage.meters.tokens.hour, { used: 42_000, limit: 100_000, resetsAt: NOW + 41 * 60 });
  assert.equal(readUsage(null), null);
  assert.equal(readUsage({ now: "x", meters: {} }), null);
  assert.equal(readUsage({ now: NOW }), null);
  const odd = readUsage({ now: NOW, meters: { tokens: { hour: { used: -1, limit: 5, resets_at: null }, day: { used: 3, limit: 0, resets_at: null }, week: { used: 1, limit: 1, resets_at: null } }, bogus: { hour: { used: 1, limit: 1, resets_at: null } }, jobs: { hour: { used: 1, limit: 10, resets_at: "soon" } } } });
  assert.deepEqual(odd.meters, { jobs: { hour: { used: 1, limit: 10, resetsAt: null } } });  // bad windows, unknown windows and unknown meters are dropped
});

test("the percentage rounds down and is 100 only when used up, and the colour turns amber from 80 and red at 100", () => {
  assert.equal(percent(42_000, 100_000), 42);
  assert.equal(percent(99_999, 100_000), 99);
  assert.equal(percent(100_000, 100_000), 100);
  assert.equal(percent(150_000, 100_000), 100);
  assert.equal(percent(0, 0), 0);
  assert.deepEqual([level(79_999, 100_000), level(80_000, 100_000), level(99_999, 100_000), level(100_000, 100_000)], ["ok", "warn", "warn", "full"]);
});

test("the renewal text gives minutes, hours and the local clock time, and says when no window runs", () => {
  assert.equal(renewText(NOW + 41 * 60, NOW, OPTIONS), "Renews in 41 min (15:05)");
  assert.equal(renewText(NOW + 19 * 3600, NOW, OPTIONS), "Renews in 19 h (tomorrow 09:24)");
  assert.equal(renewText(NOW + 5 * 3600, NOW, OPTIONS), "Renews in 5 h (19:24)");
  assert.equal(renewText(NOW + 30, NOW, OPTIONS), "Renews in under a minute (14:24)");
  assert.equal(renewText(NOW + 61, NOW, OPTIONS), "Renews in 2 min (14:25)");  // rounded up, never too short
  assert.equal(renewText(NOW + 90 * 60, NOW, OPTIONS), "Renews in 90 min (15:54)");
  assert.equal(renewText(NOW + 91 * 60, NOW, OPTIONS), "Renews in 2 h (15:55)");
  assert.equal(renewText(NOW - 5, NOW, OPTIONS), "Renews now");
  assert.equal(renewText(null, NOW, OPTIONS), "Not used yet");
  assert.equal(renewText(NOW + 3 * 86_400, NOW, OPTIONS), "Renews in 72 h (Wed 14:24)");  // 27 Dec 2026 is a Sunday
});

test("the clock time follows the time zone given", () => {
  assert.equal(renewText(NOW + 41 * 60, NOW, { locale: "en-GB", timeZone: "Asia/Kolkata" }), "Renews in 41 min (20:35)");  // UTC+5:30
});

test("the popup shows chat always and bookmarks and uploads only once used, with a tooltip of the exact numbers", () => {
  const quiet = usageGroups(readUsage(reply({ jobs: { hour: { used: 0, limit: 1000, resets_at: null } }, uploads: { hour: { used: 0, limit: 100, resets_at: null } } })), NOW, OPTIONS);
  assert.deepEqual(quiet.map((g) => g.meter), ["tokens"]);
  assert.deepEqual(quiet[0].rows.map((r) => [r.label, r.percent, r.level, r.tip, r.renew]), [
    ["This hour", 42, "ok", "42,000 of 100,000 tokens", "Renews in 41 min (15:05)"],
    ["Today", 30, "ok", "180,000 of 600,000 tokens", "Renews in 19 h (tomorrow 09:24)"],
  ]);
  const busy = usageGroups(readUsage(reply({ jobs: { hour: { used: 12, limit: 1000, resets_at: NOW + 600 } }, uploads: { hour: { used: 100, limit: 100, resets_at: NOW + 700 } } })), NOW, OPTIONS);
  assert.deepEqual(busy.map((g) => g.meter), ["tokens", "jobs", "uploads"]);
  assert.deepEqual(busy[2].rows.map((r) => [r.label, r.level]), [["This hour", "full"]]);  // a meter shows only the windows it has
  assert.deepEqual(usageGroups(null, NOW), []);
});

test("the next renewal is the earliest running window, or null when none runs", () => {
  assert.equal(nextReset(readUsage(reply())), NOW + 41 * 60);
  assert.equal(nextReset(readUsage({ now: NOW, meters: { tokens: { hour: { used: 0, limit: 5, resets_at: null } } } })), null);
  assert.equal(nextReset(null), null);
});
