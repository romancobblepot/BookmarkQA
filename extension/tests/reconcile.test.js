// Comparing the browser with the server's list of pages (crawler_architecture.md 11.174, 11.175).
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

import {
  answerHeld, cleanUrl, hostedPager, hostedSyncOnce, planSync, QUIET_MS, readState, reconcile, reconcileDue, RECONCILE_EVERY_MS, retryMissing, toJob,
} from "../src/hosted.js";

const SETTINGS = { server_url: "http://127.0.0.1:8767", token: "t", enabled: true, excluded_folders: [], excluded_sites: [], protocol: "hosted" };
const url = (n) => `https://site${String(n).padStart(4, "0")}.example/page`;
const urls = (count, from = 0) => Array.from({ length: count }, (_, n) => url(from + n));
const treeOf = (addresses) => [{ id: "0", title: "", children: [{ id: "1", title: "Bookmarks bar", children: addresses.map((address) => ({ title: `t ${address}`, url: address, id: address })) }] }];
const jobsOf = (addresses) => addresses.map((address) => toJob({ url: address, title: "t", folder: "f" }));
const empty = readState(null);

test("the address cleaning gives the same answers as the Python one, from one table", () => {
  const { cases } = JSON.parse(readFileSync(new URL("./clean_url_cases.json", import.meta.url)));
  assert.ok(cases.length >= 20);
  for (const [address, expected] of cases) assert.equal(cleanUrl(address), expected, address);
});

test("a lost memory: pages on both sides are marked as sent, so nothing is sent again", () => {
  const { state, info } = reconcile(jobsOf(urls(5)), empty, { urls: urls(5), truncated: false }, 1000);
  assert.deepEqual(state.sent, urls(5));
  assert.deepEqual(state.held, []);
  assert.equal(state.reconciled_at, 1000);
  assert.deepEqual(info, { status: "done", matched: 5, held: 0, truncated: false, removed: 0 });
  const plan = planSync(jobsOf(urls(5)), state);
  assert.deepEqual(plan.additions, []);
  assert.deepEqual(plan.removals, []);
});

test("a page only in the browser is still an addition, and one with tracking parameters matches its cleaned form", () => {
  const tracked = "https://news.example/a?utm_source=mail&id=7";
  const jobs = jobsOf([tracked, url(1)]);
  const { state } = reconcile(jobs, empty, { urls: ["https://news.example/a?id=7"], truncated: false }, 5);
  assert.deepEqual(state.sent, [tracked]);
  assert.deepEqual(planSync(jobs, state).additions.map((job) => job.url), [url(1)]);
});

test("pages only on the server are held for the user, however few, and never removed by themselves", () => {
  const { state, info } = reconcile(jobsOf(urls(3)), empty, { urls: [...urls(3), url(50)], truncated: false }, 5);
  assert.deepEqual(state.held, [url(50)]);
  assert.equal(info.held, 1);
  const plan = planSync(jobsOf(urls(3)), state);
  assert.deepEqual(plan.held, [url(50)]);
  assert.deepEqual(plan.removals, []); // asked first: one page among four is far below the old "more than half" rule
  const confirmed = planSync(jobsOf(urls(3)), answerHeld(state, "confirm"));
  assert.deepEqual(confirmed.removals, [url(50)]);
  const kept = answerHeld(state, "cancel");
  assert.deepEqual(kept.kept, [url(50)]);
  assert.equal(reconcile(jobsOf(urls(3)), kept, { urls: [...urls(3), url(50)], truncated: false }, 9).info.held, 0); // kept stays kept at the next comparison
});

test("upload:// pages, kept, confirmed and already remembered pages are not proposed again", () => {
  const state = { ...empty, sent: [url(7)], kept: [url(8)], confirmed: [url(9)] };
  const listing = { urls: ["upload://doc-1", url(7), url(8), url(9)], truncated: false };
  const { state: after, info } = reconcile(jobsOf([]), state, listing, 5);
  assert.equal(info.held, 0);
  assert.deepEqual(after.held, []);
});

test("a cut-off list never proposes deletions, but still avoids the re-send", () => {
  const { state, info } = reconcile(jobsOf(urls(2)), empty, { urls: [...urls(2), url(60)], truncated: true }, 5);
  assert.deepEqual(state.held, []);
  assert.deepEqual(state.sent, urls(2));
  assert.equal(info.truncated, true);
});

test("when to compare: a new memory at once, then once a day, and not while work is waiting or was just done", () => {
  const now = 10 * RECONCILE_EVERY_MS;
  assert.equal(reconcileDue(empty, now, false).due, true);
  assert.equal(reconcileDue({ ...empty, reconciled_at: now - 1000 }, now, false).due, false);
  assert.equal(reconcileDue({ ...empty, reconciled_at: now - RECONCILE_EVERY_MS }, now, false).due, true);
  assert.equal(reconcileDue({ ...empty, reconciled_at: now - 1000 }, now, true).due, true); // the button
  assert.deepEqual(reconcileDue({ ...empty, activity_at: now - QUIET_MS + 1 }, now, true), { due: false, reason: "something was sent less than 10 minutes ago" });
  assert.equal(reconcileDue({ ...empty, activity_at: now - QUIET_MS }, now, true).due, true);
  assert.equal(reconcileDue({ ...empty, last: { waiting: 4 } }, now, false).due, false);
});

function harness(initial, listing) {
  const box = { state: initial, flag: false, asked: 0, calls: [] };
  return {
    box,
    run: (addresses, extra = {}, now = 0) => hostedSyncOnce({
      getTree: async () => treeOf(addresses), settings: SETTINGS, clock: () => now,
      post: async (path, body) => { box.calls.push([path, body]); return { queued: 1 }; },
      load: async () => box.state, save: async (state) => { box.state = state; },
      getPages: async () => { box.asked += 1; if (listing instanceof Error) throw listing; return listing; },
      takeReconcile: async () => { const flag = box.flag; box.flag = false; return flag; },
      ...extra,
    }),
  };
}

test("the check: after a lost memory it asks first, sends nothing it already has, and holds the extra page", async () => {
  const h = harness(null, { urls: [...urls(4), url(80)], truncated: false });
  const result = await h.run(urls(4), {}, 1_000_000);
  assert.deepEqual(h.box.calls, []);
  assert.equal(result.status, "unchanged");
  assert.deepEqual(result.reconcile, { status: "done", matched: 4, held: 1, truncated: false, removed: 0 });
  assert.deepEqual(h.box.state.held, [url(80)]);
  assert.equal(h.box.state.reconciled_at, 1_000_000);
  assert.equal(h.box.state.last.reconcile.matched, 4);
  await h.run(urls(4), {}, 1_000_000 + 60_000); // the next minute does not ask again
  assert.equal(h.box.asked, 1);
});

test("the check: a failed request is reported, the normal sending goes on, and the next check asks again", async () => {
  const h = harness(null, Object.assign(new Error("server answered 404"), { status: 404 }));
  const result = await h.run(urls(2), {}, 1000);
  assert.deepEqual(result.reconcile, { status: "failed", error: "server answered 404" });
  assert.equal(result.added, 2);
  assert.equal(h.box.state.reconciled_at, null);
  await h.run(urls(2), {}, 1000 + QUIET_MS + 1); // the sending just done keeps the next question waiting for 10 minutes
  assert.equal(h.box.asked, 2);
});

test("the button asks again at once, or says why not", async () => {
  const h = harness(null, { urls: urls(2), truncated: false });
  await h.run(urls(2), {}, 1000);
  h.box.flag = true;
  const soon = await h.run(urls(2), {}, 2000); // nothing was sent yet (they matched), so the quiet rule does not apply
  assert.equal(soon.reconcile.status, "done");
  assert.equal(h.box.asked, 2);

  const busy = harness(null, { urls: [], truncated: false });
  await busy.run(urls(2), {}, 1000); // sends 2 pages
  busy.box.flag = true;
  const refused = await busy.run(urls(2), {}, 2000);
  assert.deepEqual(refused.reconcile, { status: "skipped", reason: "something was sent less than 10 minutes ago" });
  assert.equal(busy.box.asked, 1);
});

test("without a page lister (the receiver or an old setup) nothing changes", async () => {
  const h = harness(null, { urls: [], truncated: false });
  const result = await h.run(urls(2), { getPages: null });
  assert.equal(result.added, 2);
  assert.equal(result.reconcile, undefined);
});

test("the page request: a GET with the token, a checked reply, and a status on failure", async () => {
  const seen = [];
  const reply = (status, body) => async (address, options) => { seen.push([address, options.method, options.headers.Authorization]); return { ok: status === 200, status, json: async () => body }; };
  const ok = await hostedPager({ server_url: "https://api.example/", token: "tok" }, reply(200, { urls: ["https://a.example/"], truncated: false }))();
  assert.deepEqual(ok, { urls: ["https://a.example/"], truncated: false });
  assert.deepEqual(seen, [["https://api.example/pages", "GET", "Bearer tok"]]);
  await assert.rejects(hostedPager({ server_url: "https://api.example", token: "tok" }, reply(404, {}))(), (error) => error.status === 404);
  await assert.rejects(hostedPager({ server_url: "https://api.example", token: "tok" }, reply(200, { urls: [1], truncated: false }))(), /expected form/);
  await assert.rejects(hostedPager({ server_url: "https://api.example", token: "tok" }, reply(200, { urls: [] }))(), /expected form/);
});

test("retry: the bookmarks that are not on the server are forgotten as sent, so the plan sends them again; the others and everything else stay", () => {
  const tracked = "https://news.example/a?utm_source=mail&id=7";
  const jobs = jobsOf([...urls(5), tracked]);
  const state = { ...empty, sent: [...urls(5), tracked, url(90)], kept: [url(91)], refused: [url(92)] };
  const { state: after, info } = retryMissing(jobs, state, { urls: [url(0), url(1), "https://news.example/a?id=7"], truncated: false });
  assert.deepEqual(info, { status: "retry", missing: 3, resent: 3 });
  assert.deepEqual(after.sent, [url(0), url(1), tracked, url(90)]);
  assert.deepEqual([after.kept, after.refused, after.held], [[url(91)], [url(92)], []]);
  assert.deepEqual(planSync(jobs, after).additions.map((job) => job.url), [url(2), url(3), url(4)]);
  assert.deepEqual(planSync(jobs, after).removals, [url(90)]); // what the plan already did about a page that left the browser; the retry adds no deletion
});

test("retry: nothing missing, a bookmark that was never sent, and a list that was cut off", () => {
  const jobs = jobsOf(urls(3));
  assert.deepEqual(retryMissing(jobs, { ...empty, sent: urls(3) }, { urls: urls(3), truncated: false }).info, { status: "retry", missing: 0, resent: 0 });
  assert.deepEqual(retryMissing(jobs, { ...empty, sent: [url(0)] }, { urls: [], truncated: false }).info, { status: "retry", missing: 3, resent: 1 }); // 2 were never sent: they go anyway
  const cut = retryMissing(jobs, { ...empty, sent: urls(3) }, { urls: [], truncated: true });
  assert.equal(cut.info.status, "failed");
  assert.deepEqual(cut.state.sent, urls(3)); // the state is not touched
});

test("the check: a retry asked from the popup sends the missing bookmarks again, once, and the next check goes back to normal", async () => {
  const h = harness(null, { urls: [url(0), url(1)], truncated: false });
  let retry = false;
  const options = { takeRetry: async () => { const flag = retry; retry = false; return flag; } };
  await h.run(urls(4), options, 1000);
  assert.deepEqual(h.box.calls.map(([path, body]) => [path, body.bookmarks.map((job) => job.url)]), [["/bookmarks", [url(2), url(3)]]]);
  h.box.calls.length = 0;
  retry = true;
  const result = await h.run(urls(4), options, 1000 + QUIET_MS + 1);
  assert.deepEqual(result.retry, { status: "retry", missing: 2, resent: 2 });
  assert.equal(result.added, 2);
  assert.deepEqual(h.box.calls.map(([path, body]) => [path, body.bookmarks.map((job) => job.url)]), [["/bookmarks", [url(2), url(3)]]]);
  assert.equal(h.box.state.last.retry.resent, 2); // kept for the popup
  h.box.calls.length = 0;
  const later = await h.run(urls(4), options, 1000 + QUIET_MS + 60_000);
  assert.equal(later.retry, undefined);
  assert.deepEqual(h.box.calls, []);
});

test("the check: a retry with a list that was cut off or a server that fails says so and sends nothing extra, and the normal check still runs", async () => {
  const cut = harness(readState({ sent: urls(2), reconciled_at: 1 }), { urls: [], truncated: true });
  const refused = await cut.run(urls(3), { takeRetry: async () => true }, 5_000_000);
  assert.equal(refused.retry.status, "failed");
  assert.deepEqual(cut.box.calls.map(([, body]) => body.bookmarks.map((job) => job.url)), [[url(2)]]); // only the new bookmark, as always
  const down = harness(readState({ sent: urls(2), reconciled_at: 1 }), Object.assign(new Error("server answered 401"), { status: 401 }));
  const failed = await down.run(urls(2), { takeRetry: async () => true }, 5_000_000);
  assert.deepEqual(failed.retry, { status: "failed", error: "server answered 401" });
  assert.deepEqual(down.box.calls, []);
});

test("the check: without a retry asked nothing changes, and a retry needs the server's list", async () => {
  const h = harness(readState({ sent: urls(2), reconciled_at: 1 }), { urls: [], truncated: false });
  const normal = await h.run(urls(2), {}, 10 * RECONCILE_EVERY_MS);
  assert.equal(normal.retry, undefined);
  assert.equal(h.box.asked, 1); // the daily comparison
  const noList = await hostedSyncOnce({ getTree: async () => treeOf(urls(2)), settings: SETTINGS, clock: () => 9_000_000, post: async () => ({}), load: async () => h.box.state,
    save: async () => {}, takeRetry: async () => true });
  assert.equal(noList.retry, undefined); // no way to ask the server: no retry, no change
});

// ---- bookmarks removed in the web app (crawler_architecture.md 11.202) ----

const GONE = url(7); // removed in the web app; the bookmark is still in the browser

test("a page the person removed in the web app is read from the server's list and is never added or counted as missing", () => {
  const jobs = jobsOf([...urls(3), GONE]);
  const { state, info } = reconcile(jobs, empty, { urls: urls(3), truncated: false, removed: [GONE] }, 1);
  assert.deepEqual(state.removed, [GONE]);
  assert.equal(info.removed, 1);
  assert.deepEqual(state.sent, urls(3));  // not marked as sent either: the server does not hold it
  assert.deepEqual(planSync(jobs, state).additions, []);  // a lost memory or a new install does not send it again
  assert.deepEqual(planSync(jobs, state).removals, []);
});

test("the retry button does not send a removed page again, and the others are still retried", () => {
  const jobs = jobsOf([...urls(3), GONE]);
  const state = { ...empty, sent: [...urls(3), GONE] };
  const { state: after, info } = retryMissing(jobs, state, { urls: [url(0)], truncated: false, removed: [GONE] });
  assert.deepEqual(info, { status: "retry", missing: 2, resent: 2 });  // url(1) and url(2) are retried; GONE is not
  assert.deepEqual(after.sent.sort(), [url(0), GONE].sort());
  assert.deepEqual(after.removed, [GONE]);
  assert.deepEqual(planSync(jobs, after).additions.map((job) => job.url).sort(), [url(1), url(2)]);
});

test("an older server that does not say which pages were removed changes nothing in what was known", () => {
  const known = { ...empty, removed: [GONE] };
  assert.deepEqual(reconcile(jobsOf(urls(2)), known, { urls: urls(2), truncated: false }, 1).state.removed, [GONE]);
  assert.deepEqual(retryMissing(jobsOf(urls(2)), known, { urls: urls(2), truncated: false }).state.removed, [GONE]);
  assert.deepEqual(reconcile(jobsOf(urls(2)), known, { urls: urls(2), truncated: false, removed: [] }, 1).state.removed, []);  // the server says there are none now
});

test("addresses are compared cleaned: a removed page with tracking parameters in the browser is still skipped", () => {
  const tracked = "https://news.example/a?utm_source=mail&id=7";
  const jobs = jobsOf([tracked]);
  const { state } = reconcile(jobs, empty, { urls: [], truncated: false, removed: ["https://news.example/a?id=7"] }, 1);
  assert.deepEqual(planSync(jobs, state).additions, []);
});

test("when the bookmark is deleted in the browser too, a removal is sent, the server forgets it, and bookmarking it again indexes it", async () => {
  const h = harness({ ...empty, sent: urls(2), removed: [GONE], reconciled_at: 1, activity_at: 0 }, { urls: urls(2), truncated: false });
  const first = await h.run(urls(2), {}, 10 * RECONCILE_EVERY_MS);  // GONE is not in the browser any more
  assert.equal(first.removed, 1);
  assert.deepEqual(h.box.calls, [["/bookmarks/remove", { urls: [GONE] }]]);  // no flag: it is the extension's removal
  assert.deepEqual(h.box.state.removed, []);
  h.box.calls.length = 0;
  await h.run([...urls(2), GONE], {}, 10 * RECONCILE_EVERY_MS + 1);  // bookmarked again later
  assert.deepEqual(h.box.calls.map(([path, body]) => [path, body.bookmarks.map((b) => b.url)]), [["/bookmarks", [GONE]]]);
});

test("while the bookmark stays in the browser nothing is sent for a removed page, check after check", async () => {
  const h = harness({ ...empty, sent: [...urls(2), GONE], removed: [GONE], reconciled_at: 1, activity_at: 0 }, { urls: urls(2), truncated: false, removed: [GONE] });
  for (let round = 0; round < 3; round += 1) await h.run([...urls(2), GONE], {}, 10 * RECONCILE_EVERY_MS + round);
  assert.deepEqual(h.box.calls, []);
});

test("a retry through the whole check does not send the removed page", async () => {
  const h = harness({ ...empty, sent: [...urls(2), GONE], reconciled_at: 1, activity_at: 0 }, { urls: [url(0)], truncated: false, removed: [GONE] });
  const result = await h.run([...urls(2), GONE], { takeRetry: async () => true }, 5);
  assert.deepEqual(result.retry, { status: "retry", missing: 1, resent: 1 });
  assert.deepEqual(h.box.calls.map(([path, body]) => [path, body.bookmarks.map((b) => b.url)]), [["/bookmarks", [url(1)]]]);
});

test("the page list from the server must keep its form, the removed list included", async () => {
  const pager = (body) => hostedPager({ server_url: "http://127.0.0.1:8766", token: "t" }, async () => ({ ok: true, json: async () => body }));
  assert.deepEqual(await pager({ urls: [], truncated: false, removed: [GONE] })(), { urls: [], truncated: false, removed: [GONE] });
  assert.deepEqual(await pager({ urls: [], truncated: false })(), { urls: [], truncated: false });
  for (const bad of [{ urls: [], truncated: false, removed: "x" }, { urls: [], truncated: false, removed: [3] }]) await assert.rejects(pager(bad)(), /expected form/);
});

test("the saved state keeps the removed list and drops anything that is not text", () => {
  assert.deepEqual(readState({ removed: [GONE, 5, null] }).removed, [GONE]);
  assert.deepEqual(readState(null).removed, []);
});
