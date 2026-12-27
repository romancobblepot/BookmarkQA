// The background script as Chrome runs it, with Chrome and the network stubbed: sign-in from a message, a hosted check that carries the token,
// the refusal of messages from elsewhere, and sign-out. One import of the script, so the tests share its state and run in this order.
import assert from "node:assert/strict";
import { test } from "node:test";

const EXTENSION_ID = "ieniooaljcfgcnmfadgnfpfohcjpcmco";
const REDIRECT = `https://${EXTENSION_ID}.chromiumapp.org/`;
const API = "http://127.0.0.1:8767";

const stores = { local: new Map(), session: new Map() };
const handlers = { alarm: null, message: null };
const requests = [];
let loginWindows = 0;

function area(map) {
  return {
    async get(arg) {
      if (typeof arg === "string") return map.has(arg) ? { [arg]: map.get(arg) } : {};
      const wanted = Array.isArray(arg) ? Object.fromEntries(arg.map((key) => [key, undefined])) : { ...arg };
      return Object.fromEntries(Object.entries(wanted).map(([key, fallback]) => [key, map.has(key) ? map.get(key) : fallback]).filter(([, value]) => value !== undefined));
    },
    async set(values) { for (const [key, value] of Object.entries(values)) map.set(key, value); },
    async remove(key) { map.delete(key); },
  };
}

globalThis.chrome = {
  storage: { local: area(stores.local), session: area(stores.session), onChanged: { addListener() {} } },
  alarms: { get: async () => ({}), create: async () => {}, onAlarm: { addListener: (handler) => { handlers.alarm = handler; } } },
  runtime: { id: EXTENSION_ID, onInstalled: { addListener() {} }, onStartup: { addListener() {} }, onMessage: { addListener: (handler) => { handlers.message = handler; } } },
  identity: {
    getRedirectURL: () => REDIRECT,
    launchWebAuthFlow: async ({ url, interactive }) => {
      assert.equal(interactive, true);
      loginWindows += 1;
      return `${REDIRECT}?code=code-1&state=${new URL(url).searchParams.get("state")}`;
    },
  },
  bookmarks: { getTree: async () => [{ id: "0", children: [{ id: "1", title: "Bar", children: [{ title: "a", url: "https://a.example/" }] }] }] },
};

globalThis.fetch = async (address, options) => {
  const url = new URL(address);
  requests.push({ host: url.host, path: url.pathname, authorization: options.headers?.Authorization, body: options.body });
  if (url.pathname === "/oauth2/token") {
    return { ok: true, status: 200, json: async () => ({ access_token: "access-1", refresh_token: "refresh-1", expires_in: 720 }) };
  }
  return { ok: true, status: 200, json: async () => ({ queued: 1, ids: [] }) };
};

await import("../src/background.js");

const ask = (message, sender = { id: EXTENSION_ID }) => new Promise((resolve) => {
  const keptOpen = handlers.message(message, sender, resolve);
  if (!keptOpen) resolve("not handled");
});
const tick = async () => { await handlers.alarm({ name: "sync" }); };
const apiCalls = () => requests.filter((request) => request.host === "api.bookmarkqa.com"); // always the hosted API, whatever was saved earlier

test("before signing in nothing is sent and the popup is told why", async () => {
  stores.local.set("protocol", "receiver"); // an old saved choice of the local test receiver ...
  stores.local.set("server_url", API); // ... and its address must be ignored: the hosted API is always used
  stores.local.set("token", "dev");

  await tick();

  assert.equal(requests.length, 0);
  assert.match(stores.local.get("last_error"), /not signed in/);
});

test("a message from another extension or page is ignored", async () => {
  assert.equal(await ask({ auth: "sign-in" }, { id: "someoneelse" }), "not handled");
  assert.equal(await ask({ auth: "delete-everything" }), "not handled");
  assert.equal(loginWindows, 0);
});

test("signing in opens the login window once, keeps the tokens, and the next check carries the token", async () => {
  const answer = await ask({ auth: "sign-in" });

  assert.deepEqual(answer, { ok: true });
  assert.equal(loginWindows, 1);
  assert.equal(stores.local.get("auth_refresh"), "refresh-1");
  assert.equal(stores.session.get("auth_access").token, "access-1");
  assert.equal(stores.local.has("auth_access"), false);
  const sent = apiCalls();
  assert.deepEqual(sent.map((request) => [request.path, request.authorization]), [["/bookmarks", "Bearer access-1"], ["/bookmarks/outline", "Bearer access-1"]]);
  assert.deepEqual(JSON.parse(sent[0].body).bookmarks.map((b) => b.url), ["https://a.example/"]);
  const outline = JSON.parse(sent[1].body); // the folders and bookmark names for the web app (11.194): names and addresses only
  assert.deepEqual(Object.keys(outline), ["folders"]);
  assert.deepEqual(outline.folders.flatMap(function names(folder) { return [...folder.bookmarks.map((b) => Object.keys(b).join()), ...folder.folders.flatMap(names)]; }), ["title,url"]);
  assert.equal(stores.local.get("last_error"), null);
});

test("a later check with nothing new asks for no token and sends nothing", async () => {
  const before = requests.length;
  await tick();
  assert.equal(requests.length, before);
});

test("signing out revokes the token, forgets both and the next change is not sent", async () => {
  const answer = await ask({ auth: "sign-out" });

  assert.deepEqual(answer, { ok: true });
  assert.ok(requests.some((request) => request.path === "/oauth2/revoke"));
  assert.equal(stores.local.has("auth_refresh") || stores.session.has("auth_access"), false);
  const hosted = stores.local.get("hosted");
  stores.local.set("hosted", { ...hosted, sent: [] }); // as if the list changed: something is waiting to be sent
  const before = apiCalls().length;

  await tick();

  assert.equal(apiCalls().length, before);
  assert.match(stores.local.get("last_error"), /not signed in/);
});
