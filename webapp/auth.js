// Sign-in with the Cognito hosted page, authorization code with PKCE (11.164 decision 4). The access token is kept in memory by the page,
// never in storage; the refresh token and the ID token are discarded as soon as they arrive. Only the one-time login secret (verifier and
// state) waits in sessionStorage while the browser is away on the login page.
import { CLIENT_ID, COGNITO_DOMAIN, REDIRECT_URI, SCOPE, SIGN_OUT_URI } from "./config.js";

const KEY = "login";

export function base64url(bytes) {
  let text = "";
  for (const byte of bytes) text += String.fromCharCode(byte);
  return btoa(text).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

export function randomString(length = 32, cryptoApi = globalThis.crypto) {
  return base64url(cryptoApi.getRandomValues(new Uint8Array(length)));
}

export async function challengeFor(verifier, cryptoApi = globalThis.crypto) {
  return base64url(new Uint8Array(await cryptoApi.subtle.digest("SHA-256", new TextEncoder().encode(verifier))));
}

export function authorizeUrl({ challenge, state }) {
  const query = new URLSearchParams({
    client_id: CLIENT_ID, response_type: "code", scope: SCOPE, redirect_uri: REDIRECT_URI,
    code_challenge: challenge, code_challenge_method: "S256", state,
  });
  return `${COGNITO_DOMAIN}/oauth2/authorize?${query}`;
}

/** The address to send the browser to for signing in; keeps the verifier and state for the return. */
export async function beginLogin(storage = sessionStorage, cryptoApi = globalThis.crypto) {
  const verifier = randomString(64, cryptoApi), state = randomString(16, cryptoApi);
  storage.setItem(KEY, JSON.stringify({ verifier, state }));
  return authorizeUrl({ challenge: await challengeFor(verifier, cryptoApi), state });
}

/**
 * Called on the callback page with its query string. Returns {token, expiresAt} (epoch ms). Throws an Error with a plain message when
 * the login was refused, the state does not match (a forged or old link), or the code could not be exchanged.
 */
export async function finishLogin(search, { storage = sessionStorage, fetchFn = fetch, now = Date.now } = {}) {
  const params = new URLSearchParams(search);
  const saved = JSON.parse(storage.getItem(KEY) ?? "null");
  storage.removeItem(KEY);  // a login secret is good for one return only
  if (params.get("error")) throw new Error(`sign-in refused: ${params.get("error_description") || params.get("error")}`);
  if (!saved || !params.get("state") || params.get("state") !== saved.state) throw new Error("sign-in did not match this browser tab: try again");
  const code = params.get("code");
  if (!code) throw new Error("sign-in returned no code: try again");
  let response;
  try {
    response = await fetchFn(`${COGNITO_DOMAIN}/oauth2/token`, {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({ grant_type: "authorization_code", client_id: CLIENT_ID, code, redirect_uri: REDIRECT_URI, code_verifier: saved.verifier }),
    });
  } catch {
    throw new Error("could not reach the sign-in service: try again");
  }
  const body = await response.json().catch(() => ({}));
  if (!response.ok || typeof body.access_token !== "string") throw new Error(`sign-in failed: ${body.error ?? response.status}`);
  return { token: body.access_token, expiresAt: now() + Number(body.expires_in || 0) * 1000 };
}

/** Cognito's sign-out address: ends the hosted-page session and returns to the app's own address. */
export function logoutUrl() {
  return `${COGNITO_DOMAIN}/logout?${new URLSearchParams({ client_id: CLIENT_ID, logout_uri: SIGN_OUT_URI })}`;
}
