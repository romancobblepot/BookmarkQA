// auth.js: sign-in by authorization code with PKCE. A fake storage and a fake token endpoint stand in for the browser and Cognito.
import assert from "node:assert/strict";
import test from "node:test";
import { authorizeUrl, base64url, beginLogin, challengeFor, finishLogin, logoutUrl, randomString } from "../auth.js";
import { addressesFor, CLIENT_ID, COGNITO_DOMAIN, REDIRECT_URI, SIGN_OUT_URI } from "../config.js";

function fakeStorage() {
  const map = new Map();
  return { map, getItem: (k) => map.get(k) ?? null, setItem: (k, v) => map.set(k, String(v)), removeItem: (k) => map.delete(k) };
}

test("the PKCE challenge matches the example in RFC 7636", async () => {
  assert.equal(await challengeFor("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"), "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM");
});

test("random strings are URL-safe, long enough for a verifier, and not repeated", () => {
  const seen = new Set();
  for (let k = 0; k < 50; k++) {
    const text = randomString(64);
    assert.match(text, /^[A-Za-z0-9_-]{86}$/);  // a verifier must be 43 to 128 characters
    seen.add(text);
  }
  assert.equal(seen.size, 50);
  assert.equal(base64url(new Uint8Array([251, 255, 254])), "-__-");
});

test("the sign-in address has every PKCE parameter and the registered callback", () => {
  const url = new URL(authorizeUrl({ challenge: "CH", state: "ST" }));
  assert.equal(`${url.origin}${url.pathname}`, `${COGNITO_DOMAIN}/oauth2/authorize`);
  assert.deepEqual(Object.fromEntries(url.searchParams), {
    client_id: CLIENT_ID, response_type: "code", scope: "openid email", redirect_uri: REDIRECT_URI, code_challenge: "CH", code_challenge_method: "S256", state: "ST",
  });
  assert.equal(REDIRECT_URI, "http://localhost:3000/callback");
});

test("beginLogin keeps the verifier and state for the return, and the address carries the matching challenge", async () => {
  const storage = fakeStorage();
  const url = new URL(await beginLogin(storage));
  const saved = JSON.parse(storage.getItem("login"));
  assert.equal(url.searchParams.get("state"), saved.state);
  assert.equal(url.searchParams.get("code_challenge"), await challengeFor(saved.verifier));
  assert.deepEqual([...storage.map.keys()], ["login"]);
});

function tokenEndpoint(reply, status = 200) {
  const calls = [];
  const fetchFn = async (url, init) => { calls.push({ url, init, form: Object.fromEntries(new URLSearchParams(init.body)) }); return { ok: status < 400, status, json: async () => reply }; };
  fetchFn.calls = calls;
  return fetchFn;
}

test("a good return gives the access token and when it ends, and nothing is stored", async () => {
  const storage = fakeStorage();
  storage.setItem("login", JSON.stringify({ verifier: "VER", state: "STATE" }));
  const fetchFn = tokenEndpoint({ access_token: "ACCESS", id_token: "ID", refresh_token: "REFRESH", expires_in: 720, token_type: "Bearer" });
  const result = await finishLogin("?code=CODE&state=STATE", { storage, fetchFn, now: () => 1_000_000 });
  assert.deepEqual(result, { token: "ACCESS", expiresAt: 1_000_000 + 720_000 });  // the id and refresh tokens are not returned at all
  assert.equal(fetchFn.calls[0].url, `${COGNITO_DOMAIN}/oauth2/token`);
  assert.deepEqual(fetchFn.calls[0].form, { grant_type: "authorization_code", client_id: CLIENT_ID, code: "CODE", redirect_uri: REDIRECT_URI, code_verifier: "VER" });
  assert.equal(storage.map.size, 0);
});

test("a return with the wrong state, no saved login, or a repeated link is refused before any request", async () => {
  const fetchFn = tokenEndpoint({ access_token: "ACCESS", expires_in: 1 });
  const storage = fakeStorage();
  storage.setItem("login", JSON.stringify({ verifier: "VER", state: "STATE" }));
  await assert.rejects(finishLogin("?code=C&state=OTHER", { storage, fetchFn }), /did not match/);
  await assert.rejects(finishLogin("?code=C&state=STATE", { storage, fetchFn }), /did not match/);  // the saved login was used up by the first try
  await assert.rejects(finishLogin("?code=C", { storage, fetchFn }), /did not match/);
  assert.equal(fetchFn.calls.length, 0);
});

test("a refused or failed sign-in gives a plain message", async () => {
  const saved = () => { const s = fakeStorage(); s.setItem("login", JSON.stringify({ verifier: "V", state: "S" })); return s; };
  await assert.rejects(finishLogin("?error=access_denied&error_description=nope&state=S", { storage: saved(), fetchFn: tokenEndpoint({}) }), /sign-in refused: nope/);
  await assert.rejects(finishLogin("?state=S", { storage: saved(), fetchFn: tokenEndpoint({}) }), /no code/);
  await assert.rejects(finishLogin("?code=C&state=S", { storage: saved(), fetchFn: tokenEndpoint({ error: "invalid_grant" }, 400) }), /sign-in failed: invalid_grant/);
  await assert.rejects(finishLogin("?code=C&state=S", { storage: saved(), fetchFn: tokenEndpoint({ no_token: true }) }), /sign-in failed/);
  await assert.rejects(finishLogin("?code=C&state=S", { storage: saved(), fetchFn: async () => { throw new TypeError("down"); } }), /could not reach/);
});

test("the sign-out address returns to the registered sign-out address", () => {
  const url = new URL(logoutUrl());
  assert.equal(`${url.origin}${url.pathname}`, `${COGNITO_DOMAIN}/logout`);
  assert.equal(url.searchParams.get("client_id"), CLIENT_ID);
  assert.equal(url.searchParams.get("logout_uri"), SIGN_OUT_URI);
  assert.equal(SIGN_OUT_URI, "http://localhost:3000/");
});

test("the sign-in and sign-out addresses follow the page's own address, and without a page they are the local ones", () => {
  assert.deepEqual(addressesFor("https://www.bookmarkqa.com"), { redirect: "https://www.bookmarkqa.com/callback", signOut: "https://www.bookmarkqa.com/" });
  assert.deepEqual(addressesFor("http://localhost:3000"), { redirect: "http://localhost:3000/callback", signOut: "http://localhost:3000/" });
  assert.equal(REDIRECT_URI, "http://localhost:3000/callback");  // node has no page
});
