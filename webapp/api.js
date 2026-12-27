// Calls to the API (docs/chat_client.md). The rules of 11.164 decision 5 live here so they can be tested without a browser:
//  - one message_id per message the user sends, reused on every resend of that message;
//  - 409 "still answering" (the first try is still running): wait 2 seconds, resend once;
//  - a lost connection, or a stream that ends without `done`: wait, resend the same id (the server replays a stored answer, or runs it again);
//  - 401 and every other error is thrown as an ApiError for the page to show (401: sign in again).
// The Retry-After header is not readable from another origin (the server does not expose it), so the wait is the server's own value, 2 s.
import { API_BASE } from "./config.js";
import { readEvents } from "./stream.js";

export class ApiError extends Error {
  /** kind: "http" (the server said no), "network" (no answer or a cut stream), "stream" (the server sent an `error` event). */
  constructor(status, message, kind = "http") {
    super(message);
    this.status = status;
    this.kind = kind;
  }
}

export const BUSY_WAIT_MS = 2000;
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function errorText(response) {
  try {
    const body = await response.json();
    return typeof body?.error === "string" ? body.error : `error ${response.status}`;
  } catch {
    return `error ${response.status}`;
  }
}

/**
 * Send one message and stream the answer. `on` = {meta, delta, done, reset}: `reset()` is called before a resend, so the page can clear
 * the text streamed so far. Resolves with the `done` data; throws ApiError (or the AbortError when `signal` was aborted).
 */
export async function sendMessage({ token, message, messageId, sessionId, on = {}, signal, fetchFn = fetch, wait = sleep, base = API_BASE, networkRetries = 2 }) {
  const body = JSON.stringify({ message, message_id: messageId, ...(sessionId ? { session_id: sessionId } : {}) });
  let networkTries = 0, busyWaited = false;
  for (;;) {
    let response;
    try {
      response = await fetchFn(`${base}/chat`, {
        method: "POST",
        headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json" },
        body,
        signal,
      });
    } catch (error) {
      if (signal?.aborted) throw error;
      if (networkTries++ < networkRetries) { await wait(1000 * 2 ** (networkTries - 1)); continue; }
      throw new ApiError(0, "could not reach the server", "network");
    }
    if (!response.ok) {
      const text = await errorText(response);
      if (response.status === 409 && /still answering/.test(text) && !busyWaited) { busyWaited = true; await wait(BUSY_WAIT_MS); continue; }
      throw new ApiError(response.status, text);
    }
    let result = null, streamError = null;
    try {
      await readEvents(response.body, {
        meta: (data) => on.meta?.(data),
        delta: (data) => on.delta?.(data),
        done: (data) => { result = data; on.done?.(data); },
        error: (data) => { streamError = data; },
        invalid: () => { streamError = { error: "unreadable reply from the server" }; },
      });
    } catch (error) {
      if (signal?.aborted) throw error;  // otherwise the connection dropped: treated like a stream that ended early
    }
    if (streamError) throw new ApiError(0, streamError.error ?? "error", "stream");
    if (result) return result;
    if (networkTries++ < networkRetries) { on.reset?.(); await wait(1000 * 2 ** (networkTries - 1)); continue; }
    throw new ApiError(0, "the connection was lost before the answer was complete", "network");
  }
}

async function request(method, path, { token, body, fetchFn = fetch, base = API_BASE } = {}) {
  let response;
  try {
    response = await fetchFn(`${base}${path}`, {
      method,
      headers: { Authorization: `Bearer ${token}`, ...(body === undefined ? {} : { "Content-Type": "application/json" }) },
      ...(body === undefined ? {} : { body: JSON.stringify(body) }),
    });
  } catch {
    throw new ApiError(0, "could not reach the server", "network");
  }
  if (!response.ok) throw new ApiError(response.status, await errorText(response));
  return response.json();
}

const encode = encodeURIComponent;

export const listSessions = (token, { archived = false, cursor, limit = 50 } = {}, options = {}) =>
  request("GET", `/chat/sessions?archived=${archived}&limit=${limit}${cursor ? `&cursor=${encode(cursor)}` : ""}`, { token, ...options });

export const getSession = (token, id, { cursor, limit = 50 } = {}, options = {}) =>
  request("GET", `/chat/sessions/${encode(id)}?limit=${limit}${cursor ? `&cursor=${encode(cursor)}` : ""}`, { token, ...options });

export const renameSession = (token, id, title, options = {}) => request("PATCH", `/chat/sessions/${encode(id)}`, { token, body: { title }, ...options });

export const setArchived = (token, id, archived, options = {}) => request("PATCH", `/chat/sessions/${encode(id)}`, { token, body: { archived }, ...options });

export const setPinned = (token, id, pinned, options = {}) => request("PATCH", `/chat/sessions/${encode(id)}`, { token, body: { pinned }, ...options });

/** `GET /usage`: what the account has used of each limit and when each window renews (11.280; read it with usage_view.js readUsage). */
export const getUsage = (token, options = {}) => request("GET", "/usage", { token, ...options });

export const deleteSession = (token, id, options = {}) => request("DELETE", `/chat/sessions/${encode(id)}`, { token, ...options });

/** `GET /outline`: the folders and bookmark names the extension sent, each marked in the knowledge base or not (11.194; read it with bookmarks_view.js readOutline). */
export const getOutline = (token, options = {}) => request("GET", "/outline", { token, ...options });

/** `GET /files`: the files the user uploaded and where each one is (11.200; read it with files_view.js readFiles). */
export const getFiles = (token, options = {}) => request("GET", "/files", { token, ...options });

/** Remove uploaded files from the knowledge base: `POST /bookmarks/remove` with `upload://<id>` addresses, 100 at a time (the server's limit). Resolves with how many removals were queued; if a
 *  later group fails, the earlier ones are queued already, so the page should ask for the list again. The file worker does the removing; the list shows "being removed" until it has. */
export async function removeFiles(token, ids, options = {}) {
  let queued = 0;
  for (let start = 0; start < ids.length; start += 100) {
    const reply = await request("POST", "/bookmarks/remove", { token, body: { urls: ids.slice(start, start + 100).map((id) => `upload://${id}`) }, ...options });
    queued += Number.isInteger(reply?.queued) ? reply.queued : 0;
  }
  return queued;
}

/** Delete the account: `POST /account/delete` with the confirmation text. Resolves with the reply (`{status: "queued", id, login}`); a 502 means the data deletion is queued but the login could
 *  not be deleted (repeating is safe). Everything is deleted by the url-worker in the background; there is no undo (11.203). */
export function deleteAccount(token, confirm, options = {}) {
  return request("POST", "/account/delete", { token, body: { confirm }, ...options });
}

/** Remove bookmarked pages from the knowledge base (11.202): `POST /bookmarks/remove` with the addresses and `keep_removed: true` (the server remembers that the person removed them,
 *  so the extension does not send them again), 100 at a time. Resolves with how many removals were queued; if a later group fails the earlier ones are queued already. */
export async function removePages(token, urls, options = {}) {
  let queued = 0;
  for (let start = 0; start < urls.length; start += 100) {
    const reply = await request("POST", "/bookmarks/remove", { token, body: { urls: urls.slice(start, start + 100), keep_removed: true }, ...options });
    queued += Number.isInteger(reply?.queued) ? reply.queued : 0;
  }
  return queued;
}

const MAX_HEADER_NAME = 120;  // characters of a file name that go in the header (percent-encoded it can be 9 times longer, and the server reads 1500 characters of it)

/**
 * Upload one PDF: `POST /upload` with the file as the raw body and its name in the `X-File-Name` header (percent-encoded). `onProgress(loaded, total)` while it goes up.
 * XMLHttpRequest and not fetch, because only it reports how much of an upload has gone (11.200 F9). Resolves with `{id}`; rejects with an ApiError (status 0 and kind "network"
 * when there was no answer) or, when `signal` aborts, an error named AbortError. `makeRequest` is for the tests.
 */
export function uploadFile(token, file, { onProgress, signal, base = API_BASE, makeRequest = () => new XMLHttpRequest() } = {}) {
  return new Promise((resolve, reject) => {
    const aborted = () => Object.assign(new Error("aborted"), { name: "AbortError" });
    if (signal?.aborted) return reject(aborted());
    const xhr = makeRequest();
    xhr.open("POST", `${base}/upload`);
    xhr.setRequestHeader("Authorization", `Bearer ${token}`);
    xhr.setRequestHeader("Content-Type", "application/pdf");
    const name = Array.from(String(file.name ?? ""));
    xhr.setRequestHeader("X-File-Name", encodeURIComponent(name.length > MAX_HEADER_NAME ? `${name.slice(0, MAX_HEADER_NAME - 1).join("")}\u2026` : name.join("")));
    if (xhr.upload) xhr.upload.onprogress = (event) => { if (event.lengthComputable) onProgress?.(event.loaded, event.total); };
    xhr.onload = () => {
      let body = null;
      try { body = JSON.parse(xhr.responseText); } catch { /* not JSON: the message below says so */ }
      if (xhr.status >= 200 && xhr.status < 300 && body && typeof body.id === "string") return resolve(body);
      reject(new ApiError(xhr.status, typeof body?.error === "string" ? body.error : `error ${xhr.status}`));
    };
    xhr.onerror = () => reject(new ApiError(0, "could not reach the server", "network"));
    xhr.ontimeout = xhr.onerror;
    signal?.addEventListener("abort", () => { xhr.abort(); reject(aborted()); }, { once: true });
    xhr.send(file);
  });
}
