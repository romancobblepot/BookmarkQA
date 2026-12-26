import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { test } from "node:test";

import {
  authorizeUrl, codeFrom, COGNITO, createAuth, pkcePair, RENEW_BEFORE_MS, SignedOut,
} from "../src/auth.js";

const REDIRECT = "https://ieniooaljcfgcnmfadgnfpfohcjpcmco.chromiumapp.org/";
const NOW = 1_766_000_000_000;

/** Chrome's two storage areas, in memory. */
function memory() {
  const areas = { local: new Map(), session: new Map() };
  return {
    areas,
    get: async (area, key) => areas[area].get(key),
    set: async (area, key, value) => { areas[area].set(key, value); },
    remove: async (area, key) => { areas[area].delete(key); },
  };
}

/** Cognito's token and revoke addresses: each answer is taken from `answers` in turn; every request is recorded. */
function cognito(...answers) {
  const calls = [];
  const fetchImpl = async (address, options) => {
    calls.push({ path: new URL(address).pathname, host: new URL(address).host, body: Object.fromEntries(new URLSearchParams(options.body)), headers: options.headers });
    const answer = answers.shift() ?? { status: 200, json: {} };
    if (answer.throws) throw new Error("network down");
    return { ok: answer.status < 300, status: answer.status, json: async () => answer.json ?? {} };
  };
  return { calls, fetchImpl };
}

/** The login window: takes the address it was sent to and ends on the redirect with a code, echoing the `state` unless told otherwise. */
const loginWindow = (overrides = {}) => {
  const seen = [];
  const launch = async (address) => {
    seen.push(address);
    const state = new URL(address).searchParams.get("state");
    return overrides.redirected ?? `${REDIRECT}?code=code-1&state=${overrides.state ?? state}`;
  };
  return { seen, launch };
};

const make = ({ store = memory(), answers = [], launch = loginWindow().launch, clock = () => NOW } = {}) => {
  const server = cognito(...answers);
  return { store, server, auth: createAuth({ store, fetchImpl: server.fetchImpl, launch, redirectUri: REDIRECT, clock }) };
};

const TOKENS = { status: 200, json: { access_token: "access-1", refresh_token: "refresh-1", expires_in: 720, id_token: "id-1" } };

test("the verifier and challenge are a PKCE S256 pair, new each time", async () => {
  const { verifier, challenge } = await pkcePair();
  assert.match(verifier, /^[A-Za-z0-9_-]{43,128}$/);
  assert.equal(challenge, createHash("sha256").update(verifier).digest("base64url"));
  assert.notEqual((await pkcePair()).verifier, verifier);
});

test("the login address asks for a code with PKCE, the redirect and the pool's scope", () => {
  const address = new URL(authorizeUrl(COGNITO, REDIRECT, "chal", "st"));
  assert.equal(address.host, COGNITO.domain);
  assert.equal(address.pathname, "/oauth2/authorize");
  assert.deepEqual(Object.fromEntries(address.searchParams), {
    client_id: COGNITO.client_id, response_type: "code", scope: "openid email", redirect_uri: REDIRECT, code_challenge: "chal", code_challenge_method: "S256", state: "st",
  });
});

test("the code is read from the redirect; a refused login, a foreign state or no code is an error", () => {
  assert.equal(codeFrom(`${REDIRECT}?code=abc&state=s`, "s"), "abc");
  assert.throws(() => codeFrom(`${REDIRECT}?code=abc&state=other`, "s"), /did not match/);
  assert.throws(() => codeFrom(`${REDIRECT}?error=access_denied&state=s`, "s"), /refused: access_denied/);
  assert.throws(() => codeFrom(`${REDIRECT}?state=s`, "s"), /no code/);
  assert.throws(() => codeFrom(undefined, "s"), /did not finish/);
});

test("signing in exchanges the code with the verifier and keeps the access token for the session and the refresh token", async () => {
  const login = loginWindow();
  const { auth, server, store } = make({ answers: [TOKENS], launch: login.launch });

  await auth.signIn();

  const challenge = new URL(login.seen[0]).searchParams.get("code_challenge");
  assert.equal(server.calls.length, 1);
  const [call] = server.calls;
  assert.deepEqual([call.host, call.path], [COGNITO.domain, "/oauth2/token"]);
  assert.deepEqual({ ...call.body, code_verifier: "x" }, {
    client_id: COGNITO.client_id, grant_type: "authorization_code", code: "code-1", redirect_uri: REDIRECT, code_verifier: "x",
  });
  assert.equal(createHash("sha256").update(call.body.code_verifier).digest("base64url"), challenge);
  assert.deepEqual(store.areas.session.get("auth_access"), { token: "access-1", expires_at: NOW + 720_000 });
  assert.equal(store.areas.local.get("auth_refresh"), "refresh-1");
  assert.equal(store.areas.local.has("auth_access"), false, "the access token is not kept across browser restarts");
  assert.equal(await auth.isSignedIn(), true);
});

test("an answer that is not ours stops the sign-in before any token request", async () => {
  const { auth, server, store } = make({ launch: loginWindow({ state: "forged" }).launch });
  await assert.rejects(auth.signIn(), /did not match/);
  assert.deepEqual([server.calls.length, store.areas.local.size, store.areas.session.size], [0, 0, 0]);
});

test("a refused code exchange says why without any token and keeps nothing", async () => {
  const { auth, store } = make({ answers: [{ status: 400, json: { error: "invalid_grant" } }] });
  await assert.rejects(auth.signIn(), (error) => /sign-in failed: 400 invalid_grant/.test(error.message));
  assert.equal(store.areas.local.size + store.areas.session.size, 0);
});

test("a token with more than a minute left is used as it is, without a request", async () => {
  const store = memory();
  store.areas.session.set("auth_access", { token: "access-1", expires_at: NOW + RENEW_BEFORE_MS + 1000 });
  const { auth, server } = make({ store });
  assert.equal(await auth.accessToken(), "access-1");
  assert.equal(server.calls.length, 0);
});

test("a token ending within a minute is renewed with the refresh token", async () => {
  const store = memory();
  store.areas.session.set("auth_access", { token: "access-old", expires_at: NOW + RENEW_BEFORE_MS - 1000 });
  store.areas.local.set("auth_refresh", "refresh-1");
  const { auth, server } = make({ store, answers: [{ status: 200, json: { access_token: "access-2", expires_in: 720 } }] });

  assert.equal(await auth.accessToken(), "access-2");

  assert.deepEqual(server.calls[0].body, { client_id: COGNITO.client_id, grant_type: "refresh_token", refresh_token: "refresh-1" });
  assert.deepEqual(store.areas.session.get("auth_access"), { token: "access-2", expires_at: NOW + 720_000 });
  assert.equal(store.areas.local.get("auth_refresh"), "refresh-1", "the refresh token stays unless the pool sends a new one");
});

test("a new refresh token from the pool replaces the old one", async () => {
  const store = memory();
  store.areas.local.set("auth_refresh", "refresh-1");
  const { auth } = make({ store, answers: [{ status: 200, json: { access_token: "access-2", refresh_token: "refresh-2", expires_in: 720 } }] });
  await auth.accessToken();
  assert.equal(store.areas.local.get("auth_refresh"), "refresh-2");
});

test("a refresh token that is refused ends the sign-in: signed out, tokens forgotten", async () => {
  const store = memory();
  store.areas.local.set("auth_refresh", "refresh-1");
  store.areas.session.set("auth_access", { token: "access-old", expires_at: NOW - 1 });
  const { auth } = make({ store, answers: [{ status: 400, json: { error: "invalid_grant" } }] });

  await assert.rejects(auth.accessToken(), (error) => error instanceof SignedOut && error.signedOut === true && /sign in again/.test(error.message));

  assert.equal(store.areas.local.size + store.areas.session.size, 0);
  assert.equal(await auth.isSignedIn(), false);
});

test("a server problem while renewing is not a sign-out: the refresh token is kept for the next check", async () => {
  const store = memory();
  store.areas.local.set("auth_refresh", "refresh-1");
  const { auth } = make({ store, answers: [{ status: 503 }] });

  await assert.rejects(auth.accessToken(), (error) => !(error instanceof SignedOut) && /503/.test(error.message));

  assert.equal(store.areas.local.get("auth_refresh"), "refresh-1");
});

test("with no refresh token there is nothing to renew: signed out, no request", async () => {
  const { auth, server } = make();
  await assert.rejects(auth.accessToken(), (error) => error instanceof SignedOut && /not signed in/.test(error.message));
  assert.equal(server.calls.length, 0);
});

test("signing out revokes the refresh token and forgets both tokens", async () => {
  const store = memory();
  store.areas.local.set("auth_refresh", "refresh-1");
  store.areas.session.set("auth_access", { token: "access-1", expires_at: NOW + 600_000 });
  const { auth, server } = make({ store, answers: [{ status: 200 }] });

  assert.deepEqual(await auth.signOut(), { revoked: true });

  assert.deepEqual([server.calls[0].path, server.calls[0].body], ["/oauth2/revoke", { client_id: COGNITO.client_id, token: "refresh-1" }]);
  assert.equal(store.areas.local.size + store.areas.session.size, 0);
});

test("signing out works when the revoke fails, and does nothing when not signed in", async () => {
  const store = memory();
  store.areas.local.set("auth_refresh", "refresh-1");
  const down = make({ store, answers: [{ throws: true }] });
  assert.deepEqual(await down.auth.signOut(), { revoked: false });
  assert.equal(store.areas.local.size, 0);

  const idle = make();
  assert.deepEqual(await idle.auth.signOut(), { revoked: false });
  assert.equal(idle.server.calls.length, 0);
});

test("no error message or thrown text ever holds a token", async () => {
  const store = memory();
  const messages = [];
  for (const answer of [{ status: 400, json: { error: "invalid_grant", access_token: "access-1" } }, { status: 500, json: { refresh_token: "refresh-1" } }]) {
    const { auth } = make({ store, answers: [answer] });
    store.areas.local.set("auth_refresh", "refresh-1");
    await auth.accessToken().catch((error) => messages.push(error.message));
  }
  const { auth } = make({ answers: [{ status: 400, json: { error: "invalid_grant", refresh_token: "refresh-1" } }] });
  await auth.signIn().catch((error) => messages.push(error.message));
  assert.equal(messages.length, 3);
  assert.ok(messages.every((text) => !/access-1|refresh-1|id-1/.test(text)), messages.join(" | "));
});
