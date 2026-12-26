// Sign-in to the hosted API with Amazon Cognito (crawler_architecture.md 11.166 item 9, 11.170): the authorization-code flow with PKCE,
// the same as the tests of 11.112 but run by the extension through chrome.identity.launchWebAuthFlow.
// No Chrome APIs here, so it can be tested: storage, fetch, the login window and the clock are passed in.
//
//   access token (12 minutes)  -> chrome.storage.session  key `auth_access` {token, expires_at}   (gone when the browser closes)
//   refresh token (30 days)    -> chrome.storage.local    key `auth_refresh` "<token>"
//
// A token is never logged, never put in an error message and never shown.

export const COGNITO = {
  domain: "us-east-1qq6e2ugns.auth.us-east-1.amazoncognito.com",
  client_id: "560q8sd1sg7kjbv37ko8tufpju", // public values: the app client has no secret
  scope: "openid email",
};
export const RENEW_BEFORE_MS = 60_000; // renew an access token that ends within a minute
export const DEFAULT_API = "https://api.bookmarkqa.com";
const REPLY_TIMEOUT_MS = 20_000;

/** Not signed in (or the session ended): nothing is sent until the person signs in again. */
export class SignedOut extends Error {
  constructor(message) {
    super(message);
    this.name = "SignedOut";
    this.signedOut = true;
  }
}

const base64url = (bytes) => btoa(String.fromCharCode(...bytes)).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "");

export function randomString(bytes = 32, random = globalThis.crypto) {
  return base64url(random.getRandomValues(new Uint8Array(bytes)));
}

/** A fresh verifier and its S256 challenge. */
export async function pkcePair(random = globalThis.crypto) {
  const verifier = randomString(48, random);
  const digest = await random.subtle.digest("SHA-256", new TextEncoder().encode(verifier));
  return { verifier, challenge: base64url(new Uint8Array(digest)) };
}

export function authorizeUrl(config, redirectUri, challenge, state) {
  const query = new URLSearchParams({
    client_id: config.client_id, response_type: "code", scope: config.scope, redirect_uri: redirectUri,
    code_challenge: challenge, code_challenge_method: "S256", state,
  });
  return `https://${config.domain}/oauth2/authorize?${query}`;
}

/** The code in the address the login window ended on; a refused login or a `state` that is not ours is an error. */
export function codeFrom(redirected, state) {
  const params = URL.parse(redirected ?? "")?.searchParams;
  if (!params) throw new Error("the sign-in did not finish");
  if (params.get("error")) throw new Error(`sign-in refused: ${params.get("error")}`);
  if (params.get("state") !== state) throw new Error("sign-in answer did not match the request");
  const code = params.get("code");
  if (!code) throw new Error("the sign-in gave no code");
  return code;
}

function tokenRequest(fetchImpl, config, path, fields) {
  return fetchImpl(`https://${config.domain}${path}`, {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({ client_id: config.client_id, ...fields }),
    signal: AbortSignal.timeout(REPLY_TIMEOUT_MS),
  });
}

const refusal = async (response) => {
  let code = "";
  try { code = (await response.json()).error ?? ""; } catch { /* no body */ }
  return `${response.status}${code ? ` ${code}` : ""}`;
};

/** Create the sign-in object. `store` is {get(area, key), set(area, key, value), remove(area, key)}; `launch(url)` opens the login window and
 * returns the address it ended on. */
export function createAuth({ store, fetchImpl = fetch, launch, redirectUri, config = COGNITO, clock = Date.now, random = globalThis.crypto }) {
  const saveAccess = (token, seconds) => store.set("session", "auth_access", { token, expires_at: clock() + seconds * 1000 });

  return {
    /** Open the login window and keep the tokens. */
    async signIn() {
      const { verifier, challenge } = await pkcePair(random);
      const state = randomString(16, random);
      const redirected = await launch(authorizeUrl(config, redirectUri, challenge, state));
      const code = codeFrom(redirected, state);
      const response = await tokenRequest(fetchImpl, config, "/oauth2/token", {
        grant_type: "authorization_code", code, redirect_uri: redirectUri, code_verifier: verifier,
      });
      if (!response.ok) throw new Error(`sign-in failed: ${await refusal(response)}`);
      const tokens = await response.json();
      if (!tokens.access_token || !tokens.refresh_token) throw new Error("sign-in gave no tokens");
      await saveAccess(tokens.access_token, tokens.expires_in ?? 720);
      await store.set("local", "auth_refresh", tokens.refresh_token);
    },

    /** A token that is good for at least a minute: the saved one, or a renewed one. Throws SignedOut when there is none to renew. */
    async accessToken() {
      const saved = await store.get("session", "auth_access");
      if (saved?.token && saved.expires_at - clock() > RENEW_BEFORE_MS) return saved.token;
      const refresh = await store.get("local", "auth_refresh");
      if (!refresh) throw new SignedOut("not signed in: open the popup and sign in");
      const response = await tokenRequest(fetchImpl, config, "/oauth2/token", { grant_type: "refresh_token", refresh_token: refresh });
      if (response.status === 400 || response.status === 401) { // revoked or past its life: only signing in again helps
        await store.remove("session", "auth_access");
        await store.remove("local", "auth_refresh");
        throw new SignedOut("the sign-in has ended: open the popup and sign in again");
      }
      if (!response.ok) throw new Error(`could not renew the sign-in: ${await refusal(response)}`); // a server problem: try again next minute
      const tokens = await response.json();
      if (!tokens.access_token) throw new Error("could not renew the sign-in");
      await saveAccess(tokens.access_token, tokens.expires_in ?? 720);
      if (tokens.refresh_token) await store.set("local", "auth_refresh", tokens.refresh_token); // only if the pool rotates them
      return tokens.access_token;
    },

    /** Revoke the refresh token (best effort) and forget both tokens. */
    async signOut() {
      const refresh = await store.get("local", "auth_refresh");
      await store.remove("session", "auth_access");
      await store.remove("local", "auth_refresh");
      if (!refresh) return { revoked: false };
      try {
        const response = await tokenRequest(fetchImpl, config, "/oauth2/revoke", { token: refresh });
        return { revoked: response.ok };
      } catch {
        return { revoked: false }; // signed out here either way; the token ends by itself
      }
    },

    async isSignedIn() {
      return Boolean(await store.get("local", "auth_refresh"));
    },
  };
}
