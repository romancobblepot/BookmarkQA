import assert from "node:assert/strict";
import { test } from "node:test";

import { hostedSyncOnce, readState, sendOutline, toJob } from "../src/hosted.js";
import { buildOutline, hashOutline, isPermanent, LIMITS, OUTLINE_TRIES, outlineDue, outlinePutter, RESEND_EVERY_MS, RETRY_AFTER_MS } from "../src/outline.js";

const SETTINGS = { server_url: "http://127.0.0.1:8767", token: "t", enabled: true, excluded_folders: [], excluded_sites: [], protocol: "hosted" };
const mark = (id, title, ...children) => ({ id, title, children });
const page = (title, url) => ({ title, url });
const TREE = [mark("0", "",
  mark("1", "Bookmarks bar",
    page("Home", "https://a.example/"),
    mark("10", "Reading", page("Bloom filter", "https://en.wikipedia.org/wiki/Bloom_filter"), mark("11", "Deep", page("Paper", "https://b.example/p.pdf"))),
    mark("12", "Empty", mark("13", "Also empty")),
    mark("14", "Only other kinds", page("A file", "file:///tmp/x"), page("A script", "javascript:alert(1)"))),
  mark("2", "Other bookmarks", page("News", "https://news.example/"), page("Home again", "https://a.example/")))];

const shape = (folders) => folders.map((folder) => [folder.name, shape(folder.folders), folder.bookmarks.map((item) => item.title)]);

test("the outline has Chrome's top folders, your folders and only web bookmarks; empty folders and other kinds of address are left out", () => {
  const built = buildOutline(TREE, SETTINGS, toJob);
  assert.deepEqual(shape(built.body.folders), [
    ["Bookmarks bar", [["Reading", [["Deep", [], ["Paper"]]], ["Bloom filter"]]], ["Home"]],
    ["Other bookmarks", [], ["News", "Home again"]],
  ]);
  assert.deepEqual([built.bookmarks, built.folders, built.left_out], [5, 4, 0]);
  assert.deepEqual(Object.keys(built.body), ["folders"]);
  assert.deepEqual(Object.keys(built.body.folders[0].bookmarks[0]), ["title", "url"]); // nothing else leaves: no dates, no ids
});

test("the same address filed in two folders is shown in both", () => {
  const built = buildOutline(TREE, SETTINGS, toJob);
  const homes = JSON.stringify(built.body).split("https://a.example/").length - 1;
  assert.equal(homes, 2);
});

test("an excluded folder (with everything inside it) and an excluded site never appear", () => {
  const built = buildOutline(TREE, { ...SETTINGS, excluded_folders: ["10"], excluded_sites: ["news.example"] }, toJob);
  const text = JSON.stringify(built.body);
  for (const left of ["Reading", "Bloom filter", "Deep", "Paper", "News", "b.example"]) assert.ok(!text.includes(left), left);
  assert.deepEqual(shape(built.body.folders), [["Bookmarks bar", [], ["Home"]], ["Other bookmarks", [], ["Home again"]]]);
});

test("an address the API would refuse is not in the outline", () => {
  const tree = [mark("0", "", mark("1", "Bar", page("ok", "https://a.example/"), page("spaces", "https://a.example/a b"), page("login", "https://user:pw@a.example/"),
    page("long", `https://a.example/${"x".repeat(2100)}`)))];
  assert.deepEqual(buildOutline(tree, SETTINGS, toJob).body.folders[0].bookmarks.map((item) => item.title), ["ok"]);
});

test("names and titles are cut to the API's limits by characters, not bytes", () => {
  const tree = [mark("0", "", mark("1", "é".repeat(400), page("📚".repeat(600), "https://a.example/")))];
  const folder = buildOutline(tree, SETTINGS, toJob).body.folders[0];
  assert.equal(Array.from(folder.name).length, LIMITS.name);
  assert.equal(Array.from(folder.bookmarks[0].title).length, LIMITS.title);
});

test("folders below the depth limit give their bookmarks to the last folder the API accepts", () => {
  let node = page("bottom", "https://deep.example/");
  for (let level = 40; level >= 1; level -= 1) node = mark(String(level), `level ${level}`, node);
  const built = buildOutline([mark("0", "", node)], SETTINGS, toJob);
  let depth = 0;
  for (let folder = built.body.folders[0]; folder; folder = folder.folders[0]) {
    depth += 1;
    if (!folder.folders.length) assert.deepEqual(folder.bookmarks.map((item) => item.title), ["bottom"]);
  }
  assert.equal(depth, LIMITS.depth);
});

test("over the API's counts, the rest is left out and counted", () => {
  const many = Array.from({ length: LIMITS.bookmarks + 5 }, (_, n) => page(`t${n}`, `https://a.example/${n}`));
  const built = buildOutline([mark("0", "", mark("1", "Bar", ...many))], SETTINGS, toJob);
  assert.equal(built.bookmarks, LIMITS.bookmarks);
  assert.equal(built.left_out, 5);
  const folders = Array.from({ length: LIMITS.folders + 3 }, (_, n) => mark(`f${n}`, `f${n}`, page("x", `https://a.example/${n}`)));
  const wide = buildOutline([mark("0", "", ...folders)], SETTINGS, toJob);
  assert.equal(wide.folders, LIMITS.folders);
  assert.equal(wide.left_out, 3);
});

test("the hash follows names, titles and addresses, and nothing else", async () => {
  const base = await hashOutline(buildOutline(TREE, SETTINGS, toJob).body);
  assert.equal(base, await hashOutline(buildOutline(JSON.parse(JSON.stringify(TREE)), SETTINGS, toJob).body));
  const dated = JSON.parse(JSON.stringify(TREE));
  dated[0].children[0].children[0].dateAdded = 5;
  dated[0].children[0].children[0].dateLastUsed = 9;
  assert.equal(base, await hashOutline(buildOutline(dated, SETTINGS, toJob).body));
  const renamed = JSON.parse(JSON.stringify(TREE));
  renamed[0].children[0].children[0].title = "Home!";
  assert.notEqual(base, await hashOutline(buildOutline(renamed, SETTINGS, toJob).body));
  const moved = JSON.parse(JSON.stringify(TREE));
  moved[0].children[0].children[1].title = "Reading list";
  assert.notEqual(base, await hashOutline(buildOutline(moved, SETTINGS, toJob).body));
});

test("it is due when new, changed, or a day old, and not within the retry wait of an attempt", () => {
  const state = (over = {}) => ({ outline_hash: "h", outline_at: 1000, outline_try_at: 1000, ...over });
  assert.equal(outlineDue(state({ outline_hash: null, outline_at: null, outline_try_at: null }), "h", 5), true);
  assert.equal(outlineDue(state(), "h", 1000 + RETRY_AFTER_MS + 1), false);
  assert.equal(outlineDue(state(), "other", 1000 + RETRY_AFTER_MS + 1), true);
  assert.equal(outlineDue(state(), "other", 1000 + RETRY_AFTER_MS - 1), false);
  assert.equal(outlineDue(state(), "h", 1000 + RESEND_EVERY_MS), true);
  assert.equal(outlineDue(state({ outline_at: null }), "h", 1000 + RETRY_AFTER_MS), true);
});

test("the request is a PUT with the token; a failure carries its status; plain http is refused off this computer", async () => {
  let seen;
  const fetchImpl = async (url, init) => { seen = { url, init }; return { ok: true, json: async () => ({ bookmarks: 1, folders: 1 }) }; };
  assert.deepEqual(await outlinePutter({ server_url: "https://api.example/", token: "tok" }, fetchImpl)({ folders: [] }), { bookmarks: 1, folders: 1 });
  assert.equal(seen.url, "https://api.example/bookmarks/outline");
  assert.equal(seen.init.method, "PUT");
  assert.equal(seen.init.headers.Authorization, "Bearer tok");
  assert.equal(seen.init.body, '{"folders":[]}');
  const refused = async () => ({ ok: false, status: 413 });
  await assert.rejects(outlinePutter({ server_url: "https://api.example", token: "t" }, refused)({}), (error) => error.status === 413);
  await assert.rejects(outlinePutter({ server_url: "http://api.example", token: "t" }, fetchImpl)({}), /https/);
});

/** Chrome's storage in memory and a server that can fail. */
function harness({ fail = null } = {}) {
  const box = { state: null, sent: [], saves: [] };
  return {
    box,
    load: async () => box.state,
    save: async (state) => { box.state = state; box.saves.push(state); },
    putOutline: async (body) => {
      box.sent.push(body);
      const said = fail?.();
      if (said) { const status = said === true ? 413 : said; throw Object.assign(new Error(`server answered ${status}`), { status }); }
      return {};
    },
  };
}

test("sendOutline sends once, then nothing until it changes or a day passes", async () => {
  const h = harness();
  let now = 1_000_000;
  const run = (tree = TREE) => sendOutline({ tree, settings: SETTINGS, putOutline: h.putOutline, load: h.load, save: h.save, clock: () => now });
  assert.equal((await run()).status, "sent");
  assert.equal(h.box.sent.length, 1);
  now += RETRY_AFTER_MS + 1;
  assert.equal(await run(), null);
  const changed = JSON.parse(JSON.stringify(TREE));
  changed[0].children[1].children[0].title = "News!";
  assert.equal((await run(changed)).status, "sent");
  assert.equal(h.box.sent.length, 2);
  now += RESEND_EVERY_MS;
  assert.equal((await run(changed)).status, "sent");
  assert.equal(h.box.sent.length, 3);
});

test("a failed send is reported, is not repeated within RETRY_AFTER_MS, and keeps the earlier hash", async () => {
  let failing = false;
  const h = harness({ fail: () => failing });
  let now = 5_000_000;
  const run = (tree) => sendOutline({ tree, settings: SETTINGS, putOutline: h.putOutline, load: h.load, save: h.save, clock: () => now });
  await run(TREE);
  const first = readState(h.box.state).outline_hash;
  const changed = JSON.parse(JSON.stringify(TREE));
  changed[0].children[1].children[0].title = "News!";
  failing = true;
  now += RETRY_AFTER_MS + 1;
  const failed = await run(changed);
  assert.deepEqual([failed.status, failed.error], ["failed", "server answered 413"]);
  assert.equal(readState(h.box.state).outline_hash, first);
  now += RETRY_AFTER_MS / 2;
  assert.equal(await run(changed), null); // too soon after the attempt
  assert.equal(h.box.sent.length, 2);
  failing = false;
  now += RETRY_AFTER_MS;
  assert.equal((await run(changed)).status, "sent");
  assert.notEqual(readState(h.box.state).outline_hash, first);
});

test("the attempt is saved before the request, so a crash is not retried every minute", async () => {
  const h = harness();
  let savedBefore = null;
  const putOutline = async () => { savedBefore = readState(h.box.state).outline_try_at; throw new Error("stopped"); };
  await sendOutline({ tree: TREE, settings: SETTINGS, putOutline, load: h.load, save: h.save, clock: () => 42 });
  assert.equal(savedBefore, 42);
});

test("the bookmark check sends the outline after the bookmarks, keeps the memory of both, and a failing outline does not stop the bookmarks", async () => {
  const h = harness({ fail: () => true });
  const calls = [];
  const post = async (path, body) => { calls.push(path); return { queued: body.bookmarks?.length ?? 0, ids: [] }; };
  const result = await hostedSyncOnce({ getTree: async () => TREE, settings: SETTINGS, post, load: h.load, save: h.save, putOutline: h.putOutline });
  assert.deepEqual(calls, ["/bookmarks"]);
  assert.equal(result.added, 4); // the address filed twice is one page
  assert.equal(result.outline.status, "failed");
  const state = readState(h.box.state);
  assert.equal(state.sent.length, 4);
  assert.notEqual(state.outline_try_at, null);
});

test("the memory of the outline survives the bookmark check's own saves", async () => {
  const h = harness();
  const post = async () => ({ queued: 1, ids: [] });
  await hostedSyncOnce({ getTree: async () => TREE, settings: SETTINGS, post, load: h.load, save: h.save, putOutline: h.putOutline });
  const first = readState(h.box.state);
  assert.notEqual(first.outline_hash, null);
  await hostedSyncOnce({ getTree: async () => TREE, settings: SETTINGS, post, load: h.load, save: h.save, putOutline: h.putOutline, clock: () => Date.now() + RETRY_AFTER_MS + 1 });
  assert.equal(readState(h.box.state).outline_hash, first.outline_hash);
  assert.equal(h.box.sent.length, 1);
});

test("no outline is sent when the bookmarks failed (not signed in), when turned off, or without the function", async () => {
  const h = harness();
  const refuse = async () => { throw Object.assign(new Error("server answered 401"), { status: 401 }); };
  const result = await hostedSyncOnce({ getTree: async () => TREE, settings: SETTINGS, post: refuse, load: h.load, save: h.save, putOutline: h.putOutline });
  assert.ok(result.error);
  assert.equal(h.box.sent.length, 0);
  assert.deepEqual(await hostedSyncOnce({ getTree: async () => TREE, settings: { ...SETTINGS, enabled: false }, post: refuse, load: h.load, save: h.save, putOutline: h.putOutline }), { status: "off" });
  const quiet = harness();
  const ok = async () => ({ queued: 1, ids: [] });
  assert.equal((await hostedSyncOnce({ getTree: async () => TREE, settings: SETTINGS, post: ok, load: quiet.load, save: quiet.save })).outline, undefined);
});

test("state saved by the earlier version reads as 'no outline sent yet'", () => {
  const state = readState({ sent: ["https://a.example/"] });
  assert.deepEqual([state.outline_hash, state.outline_at, state.outline_try_at], [null, null, null]);
});

/** A run of `sendOutline` on a fixed clock, for the retry rule (11.229). */
function retryRun(failWith) {
  const h = harness({ fail: () => failWith.status });
  const clock = { now: 9_000_000 };
  const run = (tree = TREE) => sendOutline({ tree, settings: SETTINGS, putOutline: h.putOutline, load: h.load, save: h.save, clock: () => clock.now });
  return { h, clock, run };
}
const edited = (title) => { const tree = JSON.parse(JSON.stringify(TREE)); tree[0].children[1].children[0].title = title; return tree; };

test("which refusals are permanent: a 4xx except 401, 408 and 429; server errors and no answer are not", () => {
  for (const status of [400, 403, 404, 413, 422]) assert.equal(isPermanent(status), true, String(status));
  for (const status of [401, 408, 429, 500, 502, 503, undefined, 200]) assert.equal(isPermanent(status), false, String(status));
});

test("a refusal that will not fix itself is tried 3 times for the same list, then not again until the list changes", async () => {
  const failWith = { status: 403 };
  const { h, clock, run } = retryRun(failWith);
  const answers = [];
  for (let n = 0; n < OUTLINE_TRIES; n += 1) { answers.push(await run()); clock.now += RETRY_AFTER_MS + 1; }
  assert.equal(h.box.sent.length, OUTLINE_TRIES);
  assert.deepEqual(answers.map((a) => a.status), ["failed", "failed", "failed"]);
  assert.doesNotMatch(answers[1].error, /gave up/);
  assert.match(answers[2].error, /gave up after 3 tries.*when your bookmarks change/);
  const paused = await run(); // the same list, a minute later: nothing is sent, the reason stays visible
  assert.equal(h.box.sent.length, OUTLINE_TRIES);
  assert.deepEqual([paused.status, /gave up/.test(paused.error)], ["failed", true]);
  clock.now += 3_600_000;
  await run();
  assert.equal(h.box.sent.length, OUTLINE_TRIES, "an hour later it still waits");
  failWith.status = 0; // a changed list is sent at once, and the count starts again
  assert.equal((await run(edited("News!"))).status, "sent");
  assert.equal(h.box.sent.length, OUTLINE_TRIES + 1);
  assert.equal(readState(h.box.state).outline_fail_count, 0);
});

test("the same list is sent again by the daily resend after it was given up", async () => {
  const failWith = { status: 403 };
  const { h, clock, run } = retryRun(failWith);
  for (let n = 0; n < OUTLINE_TRIES; n += 1) { await run(); clock.now += RETRY_AFTER_MS + 1; }
  clock.now += RESEND_EVERY_MS;
  await run();
  assert.equal(h.box.sent.length, OUTLINE_TRIES + 1);
});

test("a count of failures does not carry over to a different list", async () => {
  const { h, clock, run } = retryRun({ status: 403 });
  await run(); clock.now += RETRY_AFTER_MS + 1;
  await run(); clock.now += RETRY_AFTER_MS + 1;
  await run(edited("other")); // the list changed after 2 refusals: this is try 1 of the new list
  assert.equal(readState(h.box.state).outline_fail_count, 1);
});

test("temporary failures (503, 401, 429) are tried every minute with no end", async () => {
  for (const status of [503, 401, 429]) {
    const { h, clock, run } = retryRun({ status });
    for (let n = 0; n < 8; n += 1) { assert.equal((await run()).status, "failed"); clock.now += RETRY_AFTER_MS + 1; }
    assert.equal(h.box.sent.length, 8, String(status));
    assert.equal(readState(h.box.state).outline_fail_count, 0);
  }
});
