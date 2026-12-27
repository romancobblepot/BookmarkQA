import assert from "node:assert/strict";
import { test } from "node:test";

import {
  DEFAULTS, DEVELOPER_SETTINGS, effectiveSettings, hashList, listBookmarks, listFolders, originPattern, parseSites, poster, safeLink, syncOnce, timeAgo,
} from "../src/lib.js";

const TREE = [{ id: "0", title: "", children: [
  { id: "1", title: "Bookmarks bar", children: [
    { title: "loose copy", url: "https://a.example/", dateAdded: 0 },
    { title: "AI", children: [
      { title: "filed copy", url: "https://a.example/", dateAdded: 86400000, dateLastUsed: 86400000 },
      { title: "b", url: "http://b.example/x" },
    ] },
    { title: "bookmarklet", url: "javascript:alert(1)" },
  ] },
  { id: "2", title: "Other bookmarks", children: [
    { title: "settings", url: "chrome://settings" },
    { title: "c", url: "https://docs.c.example/" },
  ] },
] }];

const SETTINGS = { server_url: "http://127.0.0.1:8765", token: "t", enabled: true,
  excluded_folders: [], excluded_sites: [] };

test("lists each web URL once, preferring the filed copy", () => {
  const list = listBookmarks(TREE);

  assert.deepEqual(list.map((b) => b.url),
    ["http://b.example/x", "https://a.example/", "https://docs.c.example/"]);
  assert.deepEqual(list[1], {
    url: "https://a.example/", title: "filed copy", folder: "Bookmarks bar/AI", category: "AI",
    date_added: "1970-01-02T00:00:00.000Z", date_last_used: "1970-01-02T00:00:00.000Z",
  });
  assert.equal(list[2].category, null);
  assert.equal(list[2].date_added, null);
});

test("never lists excluded folders or sites", () => {
  const tree = structuredClone(TREE);
  tree[0].children[0].children[1].id = "7"; // the AI folder
  const folders = listBookmarks(tree, { excluded_folders: ["7"] });
  const renamed = structuredClone(tree);
  renamed[0].children[0].children[1].title = "Renamed";
  assert.deepEqual(listBookmarks(renamed, { excluded_folders: ["7"] }), folders);
  const sites = listBookmarks(TREE, { excluded_sites: ["c.example"] });

  assert.deepEqual(folders.map((b) => [b.url, b.title]),
    [["https://a.example/", "loose copy"], ["https://docs.c.example/", "c"]]);
  assert.deepEqual(sites.map((b) => b.url), ["http://b.example/x", "https://a.example/"]);
});

test("the hash ignores order and dates but not address, title or folder", async () => {
  const list = listBookmarks(TREE);
  const hash = await hashList(list);

  assert.match(hash, /^[0-9a-f]{64}$/);
  assert.equal(await hashList(list.map((b) => ({ ...b, date_last_used: "later" }))), hash);
  for (const field of ["url", "title", "folder"]) {
    const edited = [{ ...list[0], [field]: "changed" }, ...list.slice(1)];
    assert.notEqual(await hashList(edited), hash, field);
  }
  const reversed = [{ id: "0", children: [...TREE[0].children].reverse() }];
  assert.equal(await hashList(listBookmarks(reversed)), hash);
});

function server(needList) {
  const calls = [];
  const post = async (path, body) => {
    calls.push([path, body]);
    return path === "/sync/check" ? { need_list: needList } : { added: 3 };
  };
  return { calls, post };
}

test("sends only the hash when the server already has it", async () => {
  const { calls, post } = server(false);

  const result = await syncOnce({ getTree: async () => TREE, settings: SETTINGS, post });

  assert.equal(result.status, "unchanged");
  assert.deepEqual(calls.map(([path]) => path), ["/sync/check"]);
});

test("sends the whole list, with its hash, when the server asks", async () => {
  const { calls, post } = server(true);

  const result = await syncOnce({ getTree: async () => TREE, settings: SETTINGS, post });

  assert.deepEqual([result.status, result.added], ["sent", 3]);
  assert.deepEqual(calls.map(([path]) => path), ["/sync/check", "/sync/list"]);
  assert.equal(calls[1][1].hash, calls[0][1].hash);
  assert.equal(calls[1][1].bookmarks.length, 3);
});

test("does nothing when turned off", async () => {
  const { calls, post } = server(true);

  const result = await syncOnce({ getTree: async () => TREE, settings: { ...SETTINGS, enabled: false }, post });

  assert.deepEqual([result.status, calls.length], ["off", 0]);
});

test("a reply that does not answer the question is an error", async () => {
  const post = async () => ({});

  await assert.rejects(syncOnce({ getTree: async () => TREE, settings: SETTINGS, post }), /unexpected reply/);
});

test("requests carry the token and a failed one is an error", async () => {
  const seen = [];
  const fetchStub = async (url, options) => {
    seen.push([url, options.headers.Authorization]);
    return { ok: false, status: 401 };
  };

  await assert.rejects(poster(SETTINGS, fetchStub)("/sync/check", {}), /401/);
  assert.deepEqual(seen, [["http://127.0.0.1:8765/sync/check", "Bearer t"]]);
});

test("plain http is refused except on this computer", async () => {
  const post = poster({ ...SETTINGS, server_url: "http://server.example" }, async () => assert.fail("sent"));

  await assert.rejects(post("/sync/check", {}), /https/);
});

test("lists every folder with the web bookmarks inside it", () => {
  const tree = [{ id: "0", children: [
    { id: "1", title: "Bar", children: [
      { id: "5", title: "AI", children: [{ title: "a", url: "https://a.example/" }] },
      { title: "x", url: "javascript:1" },
    ] },
  ] }];

  assert.deepEqual(listFolders(tree), [
    { id: "1", name: "Bar", depth: 0, count: 1 },
    { id: "5", name: "AI", depth: 1, count: 1 },
  ]);
});

test("reads excluded sites however they are typed", () => {
  assert.deepEqual(parseSites(" https://Drive.Example.com/folder?x=1 \n\nexample.org, example.org *.example.net https://*.example.edu/x"),
    ["drive.example.com", "example.org", "example.net", "example.edu"]);
});

test("asks permission for the server's host only", () => {
  assert.equal(originPattern("https://api.example.com:8443/base"), "https://api.example.com/*");
  assert.throws(() => originPattern("http://api.example.com"), /https/);
  assert.throws(() => originPattern("not an address"), /valid address/);
});

test("only web addresses become links", () => {
  assert.equal(safeLink("https://a.example/"), "https://a.example/");
  assert.equal(safeLink("javascript:alert(1)"), null);
  assert.equal(safeLink(undefined), null);
});

test("shows times as how long ago", () => {
  const now = Date.parse("2026-12-10T12:00:00Z");

  assert.deepEqual(
    ["2026-12-10T11:59:40Z", "2026-12-10T11:55:00Z", "2026-12-10T09:00:00Z", "2026-12-07T12:00:00Z", null]
      .map((iso) => timeAgo(iso, now)),
    ["just now", "5 min ago", "3 h ago", "3 d ago", "never"]);
});

test("the server type, address and token are fixed to the hosted API for everyone", () => {
  assert.equal(DEVELOPER_SETTINGS, false); // the shipped value: the popup does not show them
  assert.deepEqual([DEFAULTS.protocol, DEFAULTS.server_url, DEFAULTS.token], ["hosted", "https://api.bookmarkqa.com", ""]);
  const saved = { ...DEFAULTS, protocol: "receiver", server_url: "http://127.0.0.1:8765", token: "dev", excluded_sites: ["a.example"], enabled: false };
  const used = effectiveSettings(saved);
  assert.deepEqual([used.protocol, used.server_url, used.token], ["hosted", "https://api.bookmarkqa.com", ""]);
  assert.deepEqual([used.excluded_sites, used.enabled], [["a.example"], false]); // the person's own settings stay
});

test("with the developer switch on, the saved server settings are used", () => {
  const saved = { ...DEFAULTS, protocol: "receiver", server_url: "http://127.0.0.1:8765", token: "dev" };
  assert.deepEqual(effectiveSettings(saved, true), saved);
});
