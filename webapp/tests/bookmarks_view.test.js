import assert from "node:assert/strict";
import { test } from "node:test";

import { getOutline } from "../api.js";
import {
  buildTree, confirmText, counts, displayTitle, filterChoices, filterOutline, filterState, isSettling, pruneSelection, readOutline, reasonFilter, reasonGroups, reasonText, removeLabel, welcomeLine,
  selectableUrls, summarize, summaryLine,
} from "../bookmarks_view.js";
import { elements, fakeDocument, textOf } from "./fake_dom.js";

// the server's reply, as it comes over the wire (11.197): `state` and, for a retry or a failure, `reason` and `tries`
const wire = (title, url, state = "indexed", reason = null, tries = null) => ({ title, url, ready: state === "indexed" ? true : state === null ? null : false, state, reason, tries });
// the same bookmark after readOutline
const item = (title, url, state = "indexed", reason = "", tries = null) => ({ title, url, state, reason, tries });
const folder = (name, folders = [], bookmarks = []) => ({ name, folders, bookmarks });
const THIN = "the page has too little text to index";
const OFFLINE = "could not connect to the site";
const tree = (make) => [
  folder("Bookmarks bar", [folder("Reading", [folder("Deep", [], [make("Paper", "https://b.example/p.pdf", "failed", THIN, 1)])], [make("Bloom filter", "https://en.wikipedia.org/wiki/Bloom_filter")])],
    [make("Home", "https://a.example/", null)]),
  folder("Other bookmarks", [], [make("Café ☕ München", "https://c.example/"), make("Fresh", "https://d.example/", "pending"), make("Flaky", "https://e.example/", "retrying", OFFLINE, 2)]),
];
const WIRE = { updated: "2026-12-24T10:00:00Z", truncated: false, max_tries: 5, folders: tree(wire) };
const REPLY = { updated: "2026-12-24T10:00:00Z", truncated: false, maxTries: 5, folders: tree(item) };

test("a reply is read into the folders, names, states and reasons it holds; anything else is kept out", () => {
  assert.deepEqual(readOutline(WIRE), REPLY);
  const odd = readOutline({
    updated: 5, truncated: "yes", max_tries: "many",
    folders: [{ name: 7, folders: [null, 3, { name: "ok", bookmarks: [{ title: 1, url: "https://a.example/", state: "true", extra: "x" }, { title: "no address" }, null] }],
      bookmarks: [{ title: "t", url: "https://a.example/", state: "failed", reason: 7, tries: -1 }, { title: "u", url: "https://a.example/u", state: "pending", reason: "kept out", tries: 2.5 }], hidden: "x" }, "text", null],
  });
  assert.deepEqual(odd, { updated: null, truncated: false, maxTries: 5, folders: [folder("", [folder("ok", [], [item("", "https://a.example/", null)])],
    [item("t", "https://a.example/", "failed"), item("u", "https://a.example/u", "pending")])] });
  assert.deepEqual(readOutline({ updated: null, truncated: false, folders: null }), { updated: null, truncated: false, maxTries: 5, folders: null });
  for (const bad of [null, "text", 5, [], {}, { folders: "x" }, { folders: {} }]) assert.equal(readOutline(bad), null);
});

test("a server that sends no state (an older one) leaves every state unknown rather than guessing", () => {
  const old = readOutline({ folders: [folder("A", [], [{ title: "x", url: "https://a.example/", ready: true }, { title: "y", url: "https://a.example/y", ready: false }])] });
  assert.deepEqual(old.folders[0].bookmarks.map((b) => b.state), [null, null]);
});

test("a reason is cut to a sensible length and kept only for a retry or a failure", () => {
  const read = readOutline({ folders: [folder("A", [], [wire("a", "https://a.example/", "failed", `  ${"x".repeat(500)}  `, 1), wire("b", "https://a.example/b", "indexed", "leftover", 3)])] });
  assert.equal(read.folders[0].bookmarks[0].reason.length, 200);
  assert.equal(read.folders[0].bookmarks[1].reason, "");
});

test("a reply nested far deeper than the browser's own limits is cut, not followed", () => {
  let node = { name: "bottom", folders: [], bookmarks: [] };
  for (let level = 0; level < 5000; level += 1) node = { name: `l${level}`, folders: [node], bookmarks: [] };
  let depth = 0;
  for (let found = readOutline({ folders: [node] }).folders[0]; found; found = found.folders[0]) depth += 1;
  assert.ok(depth <= 25);
});

test("counts are per folder with everything below it, and failed does not include retrying", () => {
  assert.deepEqual(counts(REPLY.folders[0]), { total: 3, ready: 1, pending: 0, failed: 1, retrying: 0, removed: 0, removing: 0, unknown: 1 });
  assert.deepEqual(summarize(REPLY.folders), { total: 6, ready: 2, pending: 1, failed: 1, retrying: 1, removed: 0, removing: 0, unknown: 1 });
  assert.deepEqual(summarize([]), { total: 0, ready: 0, pending: 0, failed: 0, retrying: 0, removed: 0, removing: 0, unknown: 0 });
});

test("a bookmark with no name shows its site, never the whole address", () => {
  assert.equal(displayTitle(item("  ", "https://www.news.example/a/long/path?x=1")), "www.news.example");
  assert.equal(displayTitle(item("", "not an address")), "(untitled)");
  assert.equal(displayTitle(item(" Name ", "https://a.example/")), "Name");
});

test("search matches names, titles and addresses in any case, and keeps the folders around a match", () => {
  const names = (folders) => folders.map((f) => [f.name, names(f.folders), f.bookmarks.map((b) => b.title)]);
  assert.deepEqual(names(filterOutline(REPLY.folders, "BLOOM")), [["Bookmarks bar", [["Reading", [], ["Bloom filter"]]], []]]);
  assert.deepEqual(names(filterOutline(REPLY.folders, "c.example")), [["Other bookmarks", [], ["Café ☕ München"]]]);
  assert.deepEqual(names(filterOutline(REPLY.folders, "münchen")), [["Other bookmarks", [], ["Café ☕ München"]]]);
  assert.deepEqual(names(filterOutline(REPLY.folders, "deep")), [["Bookmarks bar", [["Reading", [["Deep", [], ["Paper"]]], []]], []]]); // a folder's own name keeps all of it
  assert.deepEqual(filterOutline(REPLY.folders, "nothing like this"), []);
  assert.equal(filterOutline(REPLY.folders, "   "), REPLY.folders);
  assert.equal(REPLY.folders[0].folders[0].bookmarks.length, 1); // the original is not changed
});

test("the state filter keeps one state (a retry counts as failed), or one reason, and the folders around them; the original is not changed", () => {
  const titles = (folders) => folders.flatMap((f) => [...f.bookmarks.map((b) => b.title), ...titles(f.folders)]);
  assert.equal(filterState(REPLY.folders, "all"), REPLY.folders);
  assert.deepEqual(titles(filterState(REPLY.folders, "indexed")).sort(), ["Bloom filter", "Café ☕ München"]);
  assert.deepEqual(titles(filterState(REPLY.folders, "pending")), ["Fresh"]);
  assert.deepEqual(titles(filterState(REPLY.folders, "failed")).sort(), ["Flaky", "Paper"]);
  assert.deepEqual(titles(filterState(REPLY.folders, reasonFilter(THIN))), ["Paper"]);
  assert.deepEqual(titles(filterState(REPLY.folders, reasonFilter(`will be tried again: ${OFFLINE}`))), ["Flaky"]);
  assert.deepEqual(filterState(REPLY.folders, reasonFilter("no such reason")), []);
  assert.equal(REPLY.folders[0].folders[0].folders[0].bookmarks.length, 1);
  const names = (folders) => folders.map((f) => [f.name, names(f.folders)]);
  assert.deepEqual(names(filterState(REPLY.folders, "pending")), [["Other bookmarks", []]]);
});

test("the reasons are grouped and counted, most common first, and the filter lists the states with their counts before them", () => {
  const many = [folder("A", [], [
    ...Array.from({ length: 3 }, (_, n) => item(`a${n}`, `https://a.example/${n}`, "failed", "the site turned the worker away")),
    item("b", "https://b.example/", "failed", THIN), item("c", "https://c.example/", "failed", THIN), item("d", "https://d.example/", "retrying", OFFLINE, 1), item("e", "https://e.example/", "failed", ""),
    item("f", "https://f.example/", "pending"), item("g", "https://g.example/"),
  ])];
  assert.deepEqual(reasonGroups(many), [
    { reason: "the site turned the worker away", count: 3 }, { reason: THIN, count: 2 }, { reason: "no reason was recorded", count: 1 },
    { reason: `will be tried again: ${OFFLINE}`, count: 1 },
  ]);
  assert.deepEqual(filterChoices(many).map((c) => [c.label, c.group]), [
    ["All (9)", ""], ["In your knowledge base (1)", ""], ["Not processed yet (1)", ""], ["Failed to index (7)", ""],
    ["the site turned the worker away (3)", "Why it failed"], [`${THIN} (2)`, "Why it failed"], ["no reason was recorded (1)", "Why it failed"],
    [`will be tried again: ${OFFLINE} (1)`, "Why it failed"],
  ]);
  assert.deepEqual(reasonGroups([folder("A", [], [item("a", "https://a.example/")])]), []);
});

test("something is still settling while a page is not processed yet or waits for a retry, and not otherwise", () => {
  assert.equal(isSettling(REPLY.folders), true);
  assert.equal(isSettling([folder("A", [], [item("a", "https://a.example/"), item("b", "https://b.example/", "failed", THIN), item("c", "https://c.example/", null)])]), false);
  assert.equal(isSettling([folder("A", [], [item("a", "https://a.example/", "retrying", OFFLINE, 1)])]), true);
  assert.equal(isSettling([folder("A", [], [item("a", "https://a.example/", "pending")])]), true);
  assert.equal(isSettling([]), false);
});

test("the words beside a bookmark: nothing for one that is fine or not tried yet, the reason for a failure, and the attempt for a retry", () => {
  assert.equal(reasonText(item("a", "https://a.example/")), "");
  assert.equal(reasonText(item("a", "https://a.example/", "pending")), "");
  assert.equal(reasonText(item("a", "https://a.example/", null)), "");
  assert.equal(reasonText(item("a", "https://a.example/", "failed", THIN, 1)), THIN);
  assert.equal(reasonText(item("a", "https://a.example/", "failed", "")), "no reason was recorded");
  assert.equal(reasonText(item("a", "https://a.example/", "retrying", OFFLINE, 3), 5), `${OFFLINE} (attempt 3 of 5)`);
  assert.equal(reasonText(item("a", "https://a.example/", "retrying", OFFLINE, null), 5), OFFLINE);
});

test("the tree has a collapsible folder for each folder, the top ones open, names as text, a badge and a reason for each bookmark", () => {
  const built = buildTree(REPLY.folders, { doc: fakeDocument });
  const found = elements(built);
  const details = found.filter((e) => e.tag === "details");
  assert.deepEqual(details.map((d) => "open" in d.attributes), [true, false, false, true]);
  assert.equal(found.filter((e) => e.tag === "summary").length, 4);
  const text = textOf(built);
  for (const expected of ["Bookmarks bar", "1 of 3 in your knowledge base", "Reading", "Deep", "Bloom filter", "Café ☕ München", "Other bookmarks", THIN, `${OFFLINE} (attempt 2 of 5)`]) assert.ok(text.includes(expected), expected);
  assert.equal(found.filter((e) => e.tag === "li" && e.attributes.class === "bookmark").length, 6);
  const badges = (state) => found.filter((e) => e.tag === "span" && e.attributes.class === `badge ${state}`);
  assert.deepEqual(["indexed", "pending", "retrying", "failed"].map((state) => badges(state).length), [2, 1, 1, 1]);
  assert.deepEqual(badges("pending").map(textOf), ["not processed yet"]);
  assert.deepEqual(badges("failed").map(textOf), ["failed to index"]);
  assert.deepEqual(badges("retrying").map(textOf), ["will be tried again"]);
  assert.equal(found.filter((e) => e.tag === "span" && e.attributes.class === "reason").length, 2);
  assert.ok(textOf(buildTree(REPLY.folders, { doc: fakeDocument, maxTries: 3 })).includes(`${OFFLINE} (attempt 2 of 3)`));
});

test("while searching or filtering every folder is open; after a refresh the folders that were open stay open and the others stay closed", () => {
  const found = elements(buildTree(REPLY.folders, { doc: fakeDocument, open: true })).filter((e) => e.tag === "details");
  assert.ok(found.every((d) => "open" in d.attributes));
  const paths = elements(buildTree(REPLY.folders, { doc: fakeDocument })).filter((e) => e.tag === "details").map((d) => d.attributes["data-path"]);
  assert.deepEqual(paths, ["Bookmarks bar", "Bookmarks bar\u0001Reading", "Bookmarks bar\u0001Reading\u0001Deep", "Other bookmarks"]);
  const kept = elements(buildTree(REPLY.folders, { doc: fakeDocument, openPaths: new Set(["Bookmarks bar\u0001Reading", "Bookmarks bar\u0001Reading\u0001Deep"]) })).filter((e) => e.tag === "details");
  assert.deepEqual(kept.map((d) => "open" in d.attributes), [false, true, true, false]);
});

test("the bookmark is a link with its address as the tooltip and as the target; it opens in a new tab without the page's rights", () => {
  const links = elements(buildTree(REPLY.folders, { doc: fakeDocument })).filter((e) => e.tag === "a");
  assert.equal(links.length, 6);
  const bloom = links.find((a) => a.attributes.href === "https://en.wikipedia.org/wiki/Bloom_filter");
  assert.deepEqual(bloom.attributes, { href: "https://en.wikipedia.org/wiki/Bloom_filter", target: "_blank", rel: "noopener noreferrer nofollow", title: "https://en.wikipedia.org/wiki/Bloom_filter", dir: "auto" });
});

test("hostile names, addresses and reasons stay text: no element, no script address, no extra attribute", () => {
  const hostile = readOutline({ folders: [{
    name: "<img src=x onerror=alert(1)>", folders: [], bookmarks: [
      wire("<script>alert(1)</script>", "javascript:alert(1)"),
      wire('"><svg onload=alert(1)>', "data:text/html,<b>x</b>", "failed", "<img src=x onerror=alert(2)>", 1),
      wire("**bold** [x](javascript:alert(1))", "https://a.example/?q=<b>", "retrying", "<b>bold</b> [x](javascript:alert(3))", 2),
      wire("\u202eevil", "https://user:pw@a.example/"),
    ] }] }).folders;
  const built = buildTree(hostile, { doc: fakeDocument });
  const found = elements(built);
  assert.deepEqual([...new Set(found.map((e) => e.tag))].sort(), ["a", "details", "input", "li", "span", "summary", "ul"]);  // the input is the checkbox of a bookmark that is in the knowledge base
  const links = found.filter((e) => e.tag === "a").map((e) => e.attributes.href);
  assert.equal(links.length, 1); // only the safe http(s) address became a link
  assert.match(links[0], /^https:\/\/a\.example\//);
  assert.ok(found.every((e) => Object.keys(e.attributes).every((name) => ["class", "open", "href", "target", "rel", "title", "dir", "data-path", "type", "data-url", "aria-label", "checked"].includes(name))));
  const text = textOf(built);
  assert.ok(text.includes("<script>alert(1)</script>") && text.includes("<img src=x onerror=alert(1)>") && text.includes("**bold** [x](javascript:alert(1))"));
  assert.ok(text.includes("<img src=x onerror=alert(2)>") && text.includes("<b>bold</b> [x](javascript:alert(3)) (attempt 2 of 5)"));
});

test("the line above the list has the three counters, then what could not be checked, and when the list was sent", () => {
  const now = Date.parse("2026-12-24T10:05:00Z");
  assert.equal(summaryLine(REPLY, now), "6 bookmarks · 2 in your knowledge base · 1 not processed yet · 2 failed to index (1 will be tried again) · 1 could not be checked · list sent by the extension 5 min ago");
  const settled = { updated: "2026-12-24T09:00:00Z", folders: [folder("A", [], [item("a", "https://a.example/"), item("b", "https://b.example/")])] };
  assert.equal(summaryLine(settled, now), "2 bookmarks · 2 in your knowledge base · 0 not processed yet · 0 failed to index · list sent by the extension 1 h ago"); // the counters are always there
  const unknown = { updated: null, truncated: false, folders: [folder("A", [], [item("x", "https://a.example/", null)])] };
  assert.equal(summaryLine(unknown, now), "1 bookmark · could not check which are indexed");
  assert.equal(summaryLine({ updated: "2026-12-22T10:00:00Z", folders: [] }, now), "0 bookmarks · list sent by the extension 2 d ago");
});

test("an empty folder name and a large outline still render", () => {
  const big = [folder("", [], Array.from({ length: 5000 }, (_, n) => item(`t${n}`, `https://a.example/${n}`)))];
  const built = buildTree(big, { doc: fakeDocument });
  assert.equal(elements(built).filter((e) => e.tag === "li" && e.attributes.class === "bookmark").length, 5000);
  assert.ok(textOf(built).includes("(unnamed folder)"));
});

test("the request is a GET of /outline with the token and fails with the server's words", async () => {
  let seen;
  const fetchFn = async (url, init) => { seen = { url, init }; return { ok: true, json: async () => WIRE }; };
  assert.deepEqual(await getOutline("tok", { fetchFn, base: "https://api.example" }), WIRE);
  assert.equal(seen.url, "https://api.example/outline");
  assert.equal(seen.init.method, "GET");
  assert.equal(seen.init.headers.Authorization, "Bearer tok");
  const refused = async () => ({ ok: false, status: 401, json: async () => ({ error: "unknown token" }) });
  await assert.rejects(getOutline("bad", { fetchFn: refused, base: "https://api.example" }), (error) => error.status === 401 && error.message === "unknown token");
});

// ---- removing bookmarks from the knowledge base (11.202) ----

const REMOVAL = [folder("Bar", [folder("Inner", [], [item("Deep", "https://deep.example/")])], [
  item("In", "https://in.example/"), item("Again", "https://in.example/"), item("Pending", "https://p.example/", "pending"), item("Going", "https://going.example/", "removing"),
  item("Gone", "https://gone.example/", "removed"), item("Bad", "https://bad.example/", "failed", THIN, 1), item("Unknown", "https://u.example/", null)])];

test("the server's new states removed and removing are read, and nothing else is let in", () => {
  const read = readOutline({ folders: [{ name: "x", folders: [], bookmarks: [wire("a", "https://a.example/", "removed"), wire("b", "https://b.example/", "removing"), wire("c", "https://c.example/", "deleted")] }] });
  assert.deepEqual(read.folders[0].bookmarks.map((b) => b.state), ["removed", "removing", null]);
});

test("removed and removing are counted, shown in the line above the list, and named in the filter only when there are some", () => {
  const found = summarize(REMOVAL);
  assert.deepEqual([found.total, found.ready, found.removed, found.removing, found.pending, found.failed, found.unknown], [8, 3, 1, 1, 1, 1, 1]);
  assert.match(summaryLine({ folders: REMOVAL, updated: null }), /2 removed by you \(1 being removed\)/);
  assert.ok(!summaryLine({ folders: REPLY.folders, updated: null }).includes("removed by you"));
  assert.ok(filterChoices(REMOVAL).some((c) => c.value === "removed" && c.label === "Removed by you (2)"));
  assert.ok(!filterChoices(REPLY.folders).some((c) => c.value === "removed"));
  assert.deepEqual(filterState(REMOVAL, "removed")[0].bookmarks.map((b) => b.title), ["Going", "Gone"]);
});

test("a page being removed keeps the list refreshing by itself, a removed one does not", () => {
  assert.equal(isSettling([folder("a", [], [item("x", "https://x.example/", "removing")])]), true);
  assert.equal(isSettling([folder("a", [], [item("x", "https://x.example/", "removed")])]), false);
});

test("only bookmarks that are in the knowledge base can be selected, each address once, and a selection loses what left the knowledge base", () => {
  assert.deepEqual(selectableUrls(REMOVAL).sort(), ["https://deep.example/", "https://in.example/"]);
  const picked = new Set(["https://in.example/", "https://going.example/", "https://gone.example/", "https://nowhere.example/"]);
  assert.deepEqual([...pruneSelection(picked, REMOVAL)], ["https://in.example/"]);
  assert.equal(picked.size, 4);  // the old selection is not changed
});

test("a bookmark in the knowledge base gets a checkbox with its address, the others none; a chosen one is checked", () => {
  const built = buildTree(REMOVAL, { doc: fakeDocument, open: true, selected: new Set(["https://in.example/"]) });
  const rows = elements(built).filter((e) => e.tag === "li" && e.attributes.class === "bookmark");
  const boxes = elements(built).filter((e) => e.tag === "input");
  assert.deepEqual(boxes.map((b) => b.attributes["data-url"]), ["https://deep.example/", "https://in.example/", "https://in.example/"]);
  assert.deepEqual(boxes.map((b) => "checked" in b.attributes), [false, true, true]);  // the same address in two places is checked in both
  assert.equal(rows.length, 8);
  assert.match(textOf(rows.find((r) => textOf(r).includes("Gone"))), /removed by you · stays in your browser/);
  assert.match(textOf(rows.find((r) => textOf(r).includes("Going"))), /being removed/);
  assert.equal(boxes.length, 3);
});

test("a hostile title is the label of its checkbox as text only", () => {
  const built = buildTree([folder("f", [], [item("<img src=x onerror=alert(1)>", "https://h.example/")])], { doc: fakeDocument, open: true });
  const box = elements(built).find((e) => e.tag === "input");
  assert.equal(box.attributes["aria-label"], "Select <img src=x onerror=alert(1)>");
  assert.ok(!elements(built).some((e) => e.tag === "img"));
});

test("the button and the question say how many, in the singular and the plural", () => {
  assert.equal(removeLabel(0), "Remove selected (0)");
  assert.equal(removeLabel(12), "Remove selected (12)");
  assert.equal(confirmText(1), "Remove 1 bookmark from your knowledge base? It stays in your browser; the extension will not send it again.");
  assert.equal(confirmText(3), "Remove 3 bookmarks from your knowledge base? They stay in your browser; the extension will not send them again.");
});

test("the welcome line says how many bookmarks are in the knowledge base, or why none, or nothing when the list could not be read", () => {
  const item = (state) => ({ title: "t", url: "https://e.example/" + state, state, reason: "", tries: null });
  const outline = (...states) => ({ updated: null, truncated: false, maxTries: 3, folders: [{ name: "F", folders: [], bookmarks: states.map(item) }] });
  assert.equal(welcomeLine(outline("indexed", "indexed", "pending")), "2 bookmarks are in your knowledge base.");
  assert.equal(welcomeLine(outline("indexed")), "1 bookmark is in your knowledge base.");
  assert.equal(welcomeLine(outline("pending", "failed")), "None of your bookmarks are in your knowledge base yet.");
  assert.equal(welcomeLine(outline()), "Your bookmark list is empty.");
  assert.equal(welcomeLine({ updated: null, truncated: false, maxTries: 3, folders: null }), "Open the extension once to send your bookmark list.");
  assert.equal(welcomeLine(null), "");
});

test("the site name of an untitled bookmark does not need URL.parse (Safari before 18 has none)", () => {
  const saved = URL.parse;
  URL.parse = undefined;
  try {
    assert.equal(displayTitle({ title: " ", url: "https://www.news.example/a/long/path?x=1" }), "www.news.example");
    assert.equal(displayTitle({ title: "", url: "not an address" }), "(untitled)");
  } finally {
    URL.parse = saved;
  }
});
