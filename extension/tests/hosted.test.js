import assert from "node:assert/strict";
import { test } from "node:test";

import {
  answerHeld, BATCH, hostedPoster, hostedSyncOnce, planSync, readState, runTick, sendOutline, toJob, TICK_MS,
} from "../src/hosted.js";

const SETTINGS = { server_url: "http://127.0.0.1:8767", token: "t", enabled: true, excluded_folders: [], excluded_sites: [], protocol: "hosted" };
const url = (n) => `https://site${String(n).padStart(4, "0")}.example/page`;
const urls = (count, from = 0) => Array.from({ length: count }, (_, n) => url(from + n));
const treeOf = (addresses) => [{ id: "0", title: "", children: [{ id: "1", title: "Bookmarks bar", children: addresses.map((address) => ({ title: `title of ${address}`, url: address })) }] }];

/** The hosted API as the tests need it: records each request, refuses any batch holding an address that contains "bad". */
function api({ failAt = null, status = 401 } = {}) {
  const calls = [];
  const post = async (path, body) => {
    calls.push([path, body]);
    if (failAt === calls.length) throw Object.assign(new Error(`server answered ${status}`), { status });
    const items = body.bookmarks?.map((b) => b.url) ?? body.urls;
    if (items.some((address) => address.includes("bad"))) throw Object.assign(new Error("server answered 400"), { status: 400 });
    return { queued: items.length, ids: [] };
  };
  return { calls, post };
}

/** Chrome's storage, in memory: only the last state saved. */
function memory(initial = null) {
  const box = { state: initial, saves: 0, answer: null };
  return {
    box,
    load: async () => box.state,
    save: async (state) => { box.state = state; box.saves += 1; },
    takeAnswer: async () => { const answer = box.answer; box.answer = null; return answer; },
  };
}

const check = async (addresses, store, server, settings = SETTINGS) =>
  hostedSyncOnce({ getTree: async () => treeOf(addresses), settings, post: server.post, ...store });

test("a first run sends everything as additions, 100 a request and 3 requests a check, and removes nothing", async () => {
  const server = api();
  const store = memory();

  const first = await check(urls(350), store, server);

  assert.deepEqual(server.calls.map(([path, body]) => [path, body.bookmarks.length]), [["/bookmarks", 100], ["/bookmarks", 100], ["/bookmarks", 100]]);
  assert.deepEqual([first.added, first.removed, first.waiting, first.status], [300, 0, 50, "sent"]);
  const second = await check(urls(350), store, server);
  assert.deepEqual([second.added, second.waiting], [50, 0]);
  assert.equal(readState(store.box.state).sent.length, 350);
  assert.ok(server.calls.every(([path]) => path === "/bookmarks"));
});

test("only the five fields leave the browser: no category, titles and folders cut to the API's limits", async () => {
  const long = { title: "t".repeat(900), folder: "f".repeat(1500), url: "https://a.example/", category: "AI", date_added: "2026-01-01T00:00:00.000Z", extra: "no" };
  const job = toJob(long);
  assert.deepEqual(Object.keys(job).sort(), ["date_added", "date_last_used", "folder", "title", "url"]);
  assert.deepEqual([job.title.length, job.folder.length, job.date_last_used], [500, 1000, null]);
  assert.equal(Array.from(toJob({ url: "https://a.example/", title: "😀".repeat(600) }).title).length, 500);

  const server = api();
  await check(["https://a.example/"], memory(), server);
  assert.deepEqual(Object.keys(server.calls[0][1].bookmarks[0]).sort(), ["date_added", "date_last_used", "folder", "title", "url"]);
});

test("an address the API would refuse is never sent", async () => {
  const addresses = ["https://fine.example/", "https://has space.example/", "https://user:pw@a.example/", `https://a.example/${"x".repeat(2100)}`];
  const server = api();
  const store = memory();

  const result = await check(addresses, store, server);

  assert.deepEqual(server.calls[0][1].bookmarks.map((b) => b.url), ["https://fine.example/"]);
  assert.equal(result.refused, 3, "counted for the popup");
  assert.equal(toJob({ url: "https://has space.example/" }), null);
  assert.equal(toJob({ url: "https://user:pw@a.example/" }), null);
  assert.equal(toJob({ url: `https://a.example/${"x".repeat(2100)}` }), null);
  assert.equal(toJob({ url: "ftp://a.example/" }), null);
  assert.equal(toJob({ url: "https://a.example/\u0000" }), null);
  assert.equal(toJob({ url: "https://a.example:99999/" }), null, "a bad port");
});

test("a bookmark that disappears is removed after the additions, and a changed title or folder sends nothing", async () => {
  const server = api();
  const store = memory();
  await check(urls(4), store, server);
  server.calls.length = 0;

  const renamed = [{ id: "0", children: [{ id: "1", title: "Other folder", children: urls(4).map((address) => ({ title: "new title", url: address })) }] }];
  const quiet = await hostedSyncOnce({ getTree: async () => renamed, settings: SETTINGS, post: server.post, ...store });
  assert.deepEqual([server.calls.length, quiet.status], [0, "unchanged"]);

  const result = await check([...urls(3), url(99)], store, server); // url(3) removed, url(99) added
  assert.deepEqual(server.calls.map(([path]) => path), ["/bookmarks", "/bookmarks/remove"]);
  assert.deepEqual(server.calls[1][1], { urls: [url(3)] });
  assert.deepEqual([result.added, result.removed], [1, 1]);
});

test("removals go 100 at a time, 3 requests a check", async () => {
  const server = api();
  const store = memory();
  for (let n = 0; n < 4; n += 1) await check(urls(1000), store, server); // 1000 additions at 300 a check
  assert.equal(readState(store.box.state).sent.length, 1000);
  server.calls.length = 0;

  const first = await check(urls(1000).slice(0, 700), store, server); // 300 of 1000 removed: not more than half
  assert.deepEqual(server.calls.map(([path, body]) => [path, body.urls.length]), [["/bookmarks/remove", 100], ["/bookmarks/remove", 100], ["/bookmarks/remove", 100]]);
  assert.deepEqual([first.removed, first.waiting], [300, 0]);
});

test("more than half of what is stored is held, not removed; additions still go; exactly half is not held", async () => {
  const server = api();
  const store = memory();
  await check(urls(4), store, server);
  server.calls.length = 0;

  const held = await check([url(0), url(50)], store, server); // 3 of 4 missing, one new
  assert.deepEqual(server.calls.map(([path]) => path), ["/bookmarks"]);
  assert.deepEqual([held.held, held.removed, held.added], [3, 0, 1]);
  assert.deepEqual(readState(store.box.state).held, [url(1), url(2), url(3)]);

  const half = memory();
  const fresh = api();
  await check(urls(4), half, fresh);
  fresh.calls.length = 0;
  const result = await check([url(0), url(1)], half, fresh); // 2 of 4: exactly half
  assert.deepEqual([result.held, result.removed], [0, 2]);
});

test("held addresses stay held while any is still missing", async () => {
  const server = api();
  const store = memory();
  await check(urls(4), store, server);
  await check([url(0)], store, server);
  assert.equal(readState(store.box.state).held.length, 3);

  const back = await check([url(0), url(1), url(2)], store, server); // two came back, one still missing: 1 of 4 would not be held on its own
  assert.deepEqual([back.held, back.removed], [1, 0]);
  const gone = await check([url(0), url(1), url(2), url(3)], store, server);
  assert.deepEqual([gone.held, gone.removed], [0, 0]);
});

test("Delete them removes the held addresses at the next check even though they are over half", async () => {
  const server = api();
  const store = memory();
  await check(urls(4), store, server);
  await check([url(0)], store, server);
  server.calls.length = 0;
  store.box.answer = "confirm";

  const result = await check([url(0)], store, server);

  assert.deepEqual(server.calls, [["/bookmarks/remove", { urls: [url(1), url(2), url(3)] }]]);
  assert.deepEqual([result.removed, result.held, result.waiting], [3, 0, 0]);
  assert.deepEqual(readState(store.box.state).sent, [url(0)]);
});

test("Keep them stops tracking the held addresses for good; bookmarked again they are tracked normally and not sent again", async () => {
  const server = api();
  const store = memory();
  await check(urls(4), store, server);
  await check([url(0)], store, server);
  server.calls.length = 0;
  store.box.answer = "cancel";

  const result = await check([url(0)], store, server);
  assert.deepEqual([server.calls.length, result.held, result.removed], [0, 0, 0]);
  const state = readState(store.box.state);
  assert.deepEqual([state.sent, state.kept], [[url(0)], [url(1), url(2), url(3)]]);

  await check([url(0), url(1)], store, server); // one comes back: already on the server, not sent again
  assert.equal(server.calls.length, 0);
  assert.deepEqual(readState(store.box.state).sent, [url(0), url(1)]);
  await check([url(0)], store, server); // removed later: deleted normally
  assert.deepEqual(server.calls, [["/bookmarks/remove", { urls: [url(1)] }]]);
});

test("a folder excluded in the popup goes through the same rule", async () => {
  const tree = [{ id: "0", children: [
    { id: "1", title: "Bookmarks bar", children: [{ title: "x", url: url(0) }] },
    { id: "7", title: "Big", children: urls(9, 10).map((address) => ({ title: "t", url: address })) },
  ] }];
  const server = api();
  const store = memory();
  await hostedSyncOnce({ getTree: async () => tree, settings: SETTINGS, post: server.post, ...store });
  assert.equal(readState(store.box.state).sent.length, 10);
  server.calls.length = 0;

  const result = await hostedSyncOnce({ getTree: async () => tree, settings: { ...SETTINGS, excluded_folders: ["7"] }, post: server.post, ...store });
  assert.deepEqual([result.held, result.removed, server.calls.length], [9, 0, 0]);
});

test("a refused request is split in halves; the bad address is skipped, counted and not tried again", async () => {
  const server = api();
  const store = memory();
  const addresses = [...urls(7), "https://bad.example/"];

  const result = await check(addresses, store, server);

  assert.deepEqual([result.added, result.refused, result.waiting], [7, 1, 0]);
  assert.equal(readState(store.box.state).refused[0], "https://bad.example/");
  server.calls.length = 0;
  const again = await check(addresses, store, server);
  assert.deepEqual([server.calls.length, again.refused], [0, 1]);
  const dropped = await check(urls(7), store, server);
  assert.equal(dropped.refused, 0, "an address that leaves the list leaves the refused list");
});

test("a failure stops the check, keeps what was accepted and marks nothing else as sent", async () => {
  const server = api({ failAt: 2, status: 503 });
  const store = memory();

  const result = await check(urls(250), store, server);

  assert.match(result.error, /503/);
  assert.deepEqual([result.added, result.status], [100, "sent"]);
  assert.equal(readState(store.box.state).sent.length, 100);
  assert.match(readState(store.box.state).last.error, /503/);
  const next = await check(urls(250), store, api());
  assert.deepEqual([next.added, next.error], [150, undefined]);
  assert.equal(readState(store.box.state).sent.length, 250);
});

test("a login that fails (401) sends nothing and says so", async () => {
  const server = api({ failAt: 1, status: 401 });
  const store = memory();
  const result = await check(urls(3), store, server);
  assert.match(result.error, /401/);
  assert.deepEqual([result.added, readState(store.box.state).sent.length], [0, 0]);
});

test("the held list is saved before the first request, so the popup shows it even when the server is down", async () => {
  const server = api();
  const store = memory();
  await check(urls(4), store, server);
  const down = api({ failAt: 1, status: 503 });
  await check([url(0), url(50)], store, down);
  assert.equal(readState(store.box.state).held.length, 3);
});

test("no new request after the time limit", async () => {
  let now = 0;
  const server = api();
  const post = async (path, body) => { now += TICK_MS / 2 + 1; return server.post(path, body); };

  const result = await runTick({ bookmarks: urls(500).map((address) => ({ url: address })), state: readState(null), post, save: async () => {}, clock: () => now });

  assert.deepEqual([server.calls.length, result.added, result.waiting], [2, 200, 300]);
});

test("planSync is a pure function of the list and the memory", () => {
  const state = readState({ sent: ["https://a.example/", "https://b.example/"], refused: ["https://gone.example/"] });
  const plan = planSync([toJob({ url: "https://a.example/" }), toJob({ url: "https://c.example/" })], state);
  assert.deepEqual(plan.additions.map((job) => job.url), ["https://c.example/"]);
  assert.deepEqual([plan.removals, plan.held, [...plan.refused]], [["https://b.example/"], [], []]);
  assert.deepEqual(state.sent, ["https://a.example/", "https://b.example/"], "the memory passed in is not changed");
});

test("the popup's answers change only the held addresses", () => {
  const state = readState({ sent: ["a", "b", "c"], held: ["b", "c"] });
  assert.deepEqual(answerHeld(state, "confirm").confirmed, ["b", "c"]);
  assert.deepEqual([answerHeld(state, "cancel").kept, answerHeld(state, "cancel").sent], [["b", "c"], ["a"]]);
  assert.equal(answerHeld(state, "other"), state);
});

test("when turned off nothing is read or sent", async () => {
  const server = api();
  const result = await hostedSyncOnce({ getTree: async () => { throw new Error("must not be read"); }, settings: { ...SETTINGS, enabled: false }, post: server.post, ...memory() });
  assert.deepEqual([result.status, server.calls.length], ["off", 0]);
});

test("the hosted request carries the token, a failure carries its status, and plain http is refused off this computer", async () => {
  const seen = [];
  const stub = (status) => async (address, options) => { seen.push([address, options.headers.Authorization, options.method]); return { ok: status < 300, status, json: async () => ({}) }; };

  await hostedPoster(SETTINGS, stub(202))("/bookmarks", { bookmarks: [] });
  assert.deepEqual(seen, [["http://127.0.0.1:8767/bookmarks", "Bearer t", "POST"]]);
  await assert.rejects(hostedPoster(SETTINGS, stub(400))("/bookmarks", {}), (error) => error.status === 400 && /400/.test(error.message));
  await assert.rejects(hostedPoster({ server_url: "http://api.example.com", token: "t" }, stub(200))("/bookmarks", {}), /https/);
  assert.equal(BATCH, 100);
});

test("a 429 carries the server's own words (when the budget ends), and a 429 without a readable body says what the server answered", async () => {
  const answer = (json) => async () => ({ ok: false, status: 429, json });
  await assert.rejects(hostedPoster(SETTINGS, answer(async () => ({ error: "You have reached your hourly limit. Try again in 12 minutes." })))("/bookmarks", {}),
    (error) => error.status === 429 && error.message === "You have reached your hourly limit. Try again in 12 minutes.");
  await assert.rejects(hostedPoster(SETTINGS, answer(async () => { throw new SyntaxError("not json"); }))("/bookmarks", {}), (error) => error.status === 429 && error.message === "server answered 429");
  await assert.rejects(hostedPoster(SETTINGS, answer(async () => ({ error: { not: "text" } })))("/bookmarks", {}), (error) => error.message === "server answered 429");
});

test("a 429 in the middle of a check stops it, keeps what was not sent as waiting, and tells the person why", async () => {
  const server = api({ failAt: 2, status: 429 });
  const result = await hostedSyncOnce({ getTree: async () => treeOf(urls(BATCH * 3)), settings: SETTINGS, post: server.post, ...memory() });
  assert.deepEqual([result.added, result.waiting, result.error], [BATCH, BATCH * 2, "server answered 429"]);
});

test("the popup's last-check note: the addresses sent on the first line, the last check's numbers on the second", async () => {
  const { lastCheckText } = await import("../src/hosted.js");
  assert.equal(lastCheckText(12, { added: 0, waiting: 0, removed: 0, refused: 0, held: 0 }, "1 min ago"),
    "12 addresses sent so far.\nLast check 1 min ago: 0 new added, 0 new waiting, 0 removed, 0 not accepted, 0 held.");
  assert.equal(lastCheckText(350, { added: 300, waiting: 50, removed: 2, refused: 1, held: 3 }, "just now"),
    "350 addresses sent so far.\nLast check just now: 300 new added, 50 new waiting, 2 removed, 1 not accepted, 3 held.");
});

/** The WAF in front of the API (11.229): a batch holding text it dislikes ("bad") is a 403 from the door, like the rate limit's 403. */
function door({ open = true } = {}) {
  const calls = [];
  const post = async (path, body) => {
    calls.push([path, body]);
    const items = body.bookmarks?.map((b) => b.url) ?? body.urls;
    if (!open || items.some((address) => address.includes("bad"))) throw Object.assign(new Error("server answered 403"), { status: 403 });
    return { queued: items.length, ids: [] };
  };
  const probes = { count: 0 };
  const probe = async () => { probes.count += 1; if (!open) throw Object.assign(new Error("server answered 403"), { status: 403 }); return { urls: [], truncated: false }; };
  return { calls, post, probe, probes };
}
const bookmarksOf = (addresses) => addresses.map((address) => ({ title: `title of ${address}`, url: address }));
const tick = (addresses, server, store, withProbe = true) =>
  runTick({ bookmarks: bookmarksOf(addresses), state: readState(store.box.state), post: server.post, save: store.save, probe: withProbe ? server.probe : null });

test("a 403 from the door on one page: a harmless request shows the door is open, the batch is halved, the page is refused and the rest goes in", async () => {
  const server = door();
  const store = memory();
  const addresses = [...urls(7), "https://bad.example/"];

  const result = await tick(addresses, server, store);

  assert.deepEqual([result.added, result.refused, result.waiting, result.error], [7, 1, 0, undefined]);
  assert.equal(server.probes.count, 1, "one harmless request a check, not one per split");
  assert.equal(readState(store.box.state).refused[0], "https://bad.example/");
  server.calls.length = 0;
  await tick(addresses, server, store);
  assert.equal(server.calls.length, 0, "the refused page is not tried again");
});

test("a 403 that the harmless request gets too (an address or rate block) marks no page and fails the check as before", async () => {
  const server = door({ open: false });
  const store = memory();

  const result = await tick(urls(5), server, store);

  assert.match(result.error, /403/);
  assert.deepEqual([result.added, result.refused, result.waiting], [0, 0, 5]);
  assert.equal(readState(store.box.state).refused.length, 0);
  assert.equal(server.calls.length, 1, "no halving while the door itself is shut");
});

test("without the harmless request (not given), a 403 is a failure as before", async () => {
  const server = door();
  const store = memory();
  const result = await tick([...urls(3), "https://bad.example/"], server, store, false);
  assert.match(result.error, /403/);
  assert.equal(readState(store.box.state).refused.length, 0);
});

test("a refused page is left out of the outline, the others are in", async () => {
  const addresses = [...urls(3), "https://bad.example/"];
  const sent = [];
  const saved = { state: { ...readState(null), refused: ["https://bad.example/"] } };
  await sendOutline({
    tree: treeOf(addresses), settings: SETTINGS, putOutline: async (body) => { sent.push(body); return {}; },
    load: async () => saved.state, save: async (state) => { saved.state = state; },
  });
  const listed = JSON.stringify(sent[0]);
  assert.equal(listed.includes("bad.example"), false);
  for (const address of urls(3)) assert.equal(listed.includes(address), true, address);
});
