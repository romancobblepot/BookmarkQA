// Shared by the background script and the popup. No Chrome APIs, so it can be tested.

import { COGNITO, DEFAULT_API } from "./auth.js";

// What the extension must be allowed to reach: the API and the sign-in service (the manifest's host_permissions; a browser that does not grant them
// at install, such as Firefox, is asked by the popup's "Allow access" button).
export const REQUIRED_ORIGINS = [`${DEFAULT_API}/*`, `https://${COGNITO.domain}/*`];

// false: the popup does not show Server type, Server address or Token, and the extension always uses the hosted API.
// true (set by hand, for development only): those three settings are shown and used, e.g. for the local test receiver.
export const DEVELOPER_SETTINGS = false;

export const HOSTED = {
  server_url: DEFAULT_API,
  token: "", // the hosted API uses the signed-in token (auth.js), never a typed one
  protocol: "hosted", // "hosted": the API of crawler_architecture.md 11.168 (hosted.js); "receiver": the local test receiver (developer only)
};

export const DEFAULTS = {
  ...HOSTED,
  enabled: true,
  excluded_folders: [], // Chrome folder IDs, so renaming a folder keeps it excluded
  excluded_sites: [],
};

/** The settings to use: anything saved earlier for server type, address or token is ignored unless DEVELOPER_SETTINGS is on. */
export const effectiveSettings = (stored, developer = DEVELOPER_SETTINGS) => (developer ? stored : { ...stored, ...HOSTED });

const LOCAL_HOSTS = new Set(["127.0.0.1", "localhost"]);
const REPLY_TIMEOUT_MS = 25_000; // Chrome may stop the background script after 30 s

const isoDate = (ms) => (ms === undefined ? null : new Date(ms).toISOString());

const isWeb = (url) => /^https?:\/\//.test(url ?? "");

function isExcludedSite(url, sites) {
  const host = URL.parse(url)?.hostname ?? "";
  return sites.some((site) => host === site || host.endsWith(`.${site}`));
}

/** One entry per web URL, sorted by URL, preferring a copy filed in one of your folders. */
export function listBookmarks(tree, { excluded_folders = [], excluded_sites = [] } = {}) {
  const found = new Map();

  const walk = (node, folders) => {
    if (node.url === undefined) {
      if (excluded_folders.includes(node.id)) return;
      const inside = node.id === "0" ? folders : [...folders, node.title ?? ""];
      for (const child of node.children ?? []) walk(child, inside);
      return;
    }
    const folder = folders.join("/");
    if (!isWeb(node.url) || isExcludedSite(node.url, excluded_sites)) return;
    // folders[0] is a Chrome root such as "Bookmarks bar", not one of your folders.
    const category = folders.length > 1 ? folders.at(-1) : null;
    const kept = found.get(node.url);
    if (kept && (kept.category !== null || category === null)) return;
    found.set(node.url, {
      url: node.url,
      title: node.title ?? "",
      folder,
      category,
      date_added: isoDate(node.dateAdded),
      date_last_used: isoDate(node.dateLastUsed),
    });
  };

  for (const root of tree) walk(root, []);
  return [...found.values()].sort((a, b) => (a.url < b.url ? -1 : a.url > b.url ? 1 : 0));
}

/** Every folder in tree order, with the number of web bookmarks inside it. */
export function listFolders(tree) {
  const folders = [];
  const walk = (node, depth) => {
    if (node.url !== undefined) return isWeb(node.url) ? 1 : 0;
    const entry = node.id === "0" ? null : { id: node.id, name: node.title ?? "", depth, count: 0 };
    if (entry) folders.push(entry);
    let count = 0;
    for (const child of node.children ?? []) count += walk(child, entry ? depth + 1 : depth);
    if (entry) entry.count = count;
    return count;
  };
  for (const root of tree) walk(root, 0);
  return folders;
}

/** Parse a server address; only this computer may be reached without https. */
export function checkServerUrl(address) {
  const url = URL.parse(address);
  if (!url?.hostname) throw new Error("enter a valid address");
  if (url.protocol !== "https:" && !(url.protocol === "http:" && LOCAL_HOSTS.has(url.hostname))) {
    throw new Error("the server address must use https");
  }
  return url;
}

/** The Chrome permission needed to reach a server: its host and nothing else. */
export function originPattern(address) {
  const { protocol, hostname } = checkServerUrl(address);
  return `${protocol}//${hostname}/*`;
}

export const isLocal = (address) => LOCAL_HOSTS.has(URL.parse(address)?.hostname);

/** Host names from free text, so a pasted address works too. */
export function parseSites(text) {
  const hosts = text.split(/[\s,]+/).filter(Boolean)
    .map((entry) => entry.replace(/(^|\/\/)\*\./, "$1")) // a site always covers its subdomains
    .map((entry) => URL.parse(entry.includes("://") ? entry : `https://${entry}`)?.hostname);
  return [...new Set(hosts.filter(Boolean))];
}

export const safeLink = (url) => (isWeb(url) ? url : null);

export function timeAgo(iso, now = Date.now()) {
  if (!iso) return "never";
  const minutes = Math.floor((now - Date.parse(iso)) / 60_000);
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes} min ago`;
  if (minutes < 48 * 60) return `${Math.floor(minutes / 60)} h ago`;
  return `${Math.floor(minutes / 1440)} d ago`;
}

/** One SHA-256 for the whole sorted list. Dates are left out, so opening a bookmark changes nothing. */
export async function hashList(bookmarks) {
  const text = JSON.stringify(bookmarks.map((b) => [b.url, b.title, b.folder]));
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

/** Return `post(path, body)` for the configured server. */
export function poster({ server_url, token }, fetchImpl = fetch) {
  return async (path, body) => {
    const url = server_url.replace(/\/+$/, "") + path;
    checkServerUrl(url);
    const response = await fetchImpl(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(REPLY_TIMEOUT_MS),
    });
    if (!response.ok) throw new Error(`server answered ${response.status}`);
    return response.json();
  };
}

/** Send the hash; send the whole list only if the server does not have it. */
export async function syncOnce({ getTree, settings, post }) {
  if (!settings.enabled) return { status: "off" };
  const bookmarks = listBookmarks(await getTree(), settings);
  const hash = await hashList(bookmarks);
  const { need_list: needList } = await post("/sync/check", { hash });
  if (needList === false) return { status: "unchanged" };
  if (needList !== true) throw new Error("unexpected reply from the server");
  const reply = await post("/sync/list", { hash, sent_at: new Date().toISOString(), bookmarks });
  return { ...reply, status: "sent" };
}
