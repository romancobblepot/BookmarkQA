// The outline (crawler_architecture.md 11.191 L1, 11.194): the folders and bookmark names the web app shows under "My bookmarks".
// No Chrome APIs here, so it can be tested. Built from the same rules as the list that is indexed: excluded folders and sites are left out, and so is any
// address the API would refuse (`toJob` of hosted.js, passed in), so the outline shows what the knowledge is built from.
//
//   PUT /bookmarks/outline   {"folders": [{"name", "folders": [...], "bookmarks": [{"title", "url"}]}]}      (one request, at most 4 MiB)
//
// Folders with nothing in them are left out. The same address filed in two folders appears in both: it is the structure you see in the browser.

import { checkServerUrl } from "./lib.js";

export const LIMITS = { name: 300, title: 500, depth: 20, bookmarks: 30_000, folders: 5_000 }; // the API's limits (indexer/outline.py)
export const RESEND_EVERY_MS = 24 * 3600_000; // sent again once a day even when nothing changed: a new account, or a file lost on the server
export const RETRY_AFTER_MS = 60_000; // no second attempt within this long, after a success too (was 10 minutes; 1 minute by the user's decision, 11.228)

const isWeb = (url) => /^https?:\/\//.test(url ?? "");
const clip = (text, limit) => Array.from(typeof text === "string" ? text : "").slice(0, limit).join("");

function isExcludedSite(url, sites) {
  const host = URL.parse(url)?.hostname ?? "";
  return sites.some((site) => host === site || host.endsWith(`.${site}`));
}

/** `{body, bookmarks, folders, left_out}`: the API's body and its counts. `accept(bookmark)` gives the job for an address the API accepts, or null.
 * Folders nested deeper than the API allows give their bookmarks to the last folder it accepts; beyond the API's counts the rest is left out (`left_out`). */
export function buildOutline(tree, { excluded_folders = [], excluded_sites = [] } = {}, accept = (bookmark) => bookmark) {
  const used = { bookmarks: 0, folders: 0, left_out: 0 };

  const walk = (node, depth) => {
    const result = { name: clip(node.title ?? "", LIMITS.name), folders: [], bookmarks: [] };
    const collect = (parent) => { // the folder's own bookmarks, and below the depth limit those of its subfolders too
      for (const child of parent.children ?? []) {
        if (child.url !== undefined) {
          if (!isWeb(child.url) || isExcludedSite(child.url, excluded_sites)) continue;
          const job = accept(child);
          if (!job) continue;
          if (used.bookmarks >= LIMITS.bookmarks) { used.left_out += 1; continue; }
          used.bookmarks += 1;
          result.bookmarks.push({ title: clip(job.title, LIMITS.title), url: job.url });
        } else if (!excluded_folders.includes(child.id)) {
          if (depth >= LIMITS.depth) collect(child);
          else {
            const sub = walk(child, depth + 1);
            if (sub) result.folders.push(sub);
          }
        }
      }
    };
    collect(node);
    if (!result.folders.length && !result.bookmarks.length) return null;
    if (used.folders >= LIMITS.folders) { used.left_out += result.bookmarks.length; return null; }
    used.folders += 1;
    return result;
  };

  const folders = [];
  for (const root of tree) {
    const top = root.id === "0" ? root.children ?? [] : [root]; // Chrome's root is no folder of yours; "Bookmarks bar" and "Other bookmarks" are
    for (const node of top) {
      if (node.url !== undefined || excluded_folders.includes(node.id)) continue;
      const found = walk(node, 1);
      if (found) folders.push(found);
    }
  }
  return { body: { folders }, bookmarks: used.bookmarks, folders: used.folders, left_out: used.left_out };
}

/** One SHA-256 of the outline, to tell whether it changed. Dates are not in it, so opening a bookmark changes nothing. */
export async function hashOutline(body) {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(JSON.stringify(body)));
  return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

export const OUTLINE_TRIES = 3; // a refusal that will not fix itself (below) is tried this many times for the same list, then not again until the list changes (11.229)

/** A refusal more tries cannot fix: a 4xx, except 401 (the login is renewed), 408 and 429 (both pass). Server errors and a missing connection are not permanent. */
export function isPermanent(status) {
  return Number.isInteger(status) && status >= 400 && status < 500 && ![401, 408, 429].includes(status);
}

/** True while this exact list has been refused for good `OUTLINE_TRIES` times: it waits for a change of the list, or for the daily resend. */
export function outlinePaused(state, hash, now) {
  return state.outline_fail_hash === hash && state.outline_fail_count >= OUTLINE_TRIES && state.outline_try_at !== null && now - state.outline_try_at < RESEND_EVERY_MS;
}

/** Whether the outline should be sent now: it changed, or a day has passed, and the last attempt was not within the retry wait. */
export function outlineDue(state, hash, now) {
  if (state.outline_try_at !== null && now - state.outline_try_at < RETRY_AFTER_MS) return false;
  if (outlinePaused(state, hash, now)) return false;
  return state.outline_hash !== hash || state.outline_at === null || now - state.outline_at >= RESEND_EVERY_MS;
}

/** `PUT /bookmarks/outline`: the same Bearer header as the other requests; a failure carries its status. */
export function outlinePutter({ server_url, token }, fetchImpl = fetch) {
  return async (body) => {
    const url = server_url.replace(/\/+$/, "") + "/bookmarks/outline";
    checkServerUrl(url);
    const response = await fetchImpl(url, {
      method: "PUT",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(25_000),
    });
    if (!response.ok) throw Object.assign(new Error(`server answered ${response.status}`), { status: response.status });
    return response.json();
  };
}
