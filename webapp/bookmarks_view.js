// "My bookmarks" (crawler_architecture.md 11.191 L2-L5, 11.194, 11.197): the folders and bookmark names the extension sent, as the server marks them
// (`GET /outline`: each bookmark has a `state`: "indexed" = in the knowledge base, "pending" = not processed even once yet, "retrying" = a try failed and the
// queue will try again, "failed" = it will not be tried again, `null` = could not be checked; with the `reason` for the last two and the number of `tries`).
// A bookmark that is "indexed" can be removed from the knowledge base (11.202): the rows get a checkbox. "removed" = removed by the person in this app (it stays in
// the browser and the extension does not send it again), "removing" = removed and the worker has not taken it out of the index yet.
// Nothing here writes HTML: text goes in with createTextNode, links only when markdown.js's safeHref accepts the address.
import { safeHref } from "./markdown.js";

const MAX_DEPTH = 25;
const MAX_BOOKMARKS = 60_000;
const MAX_REASON = 200;
const DEFAULT_MAX_TRIES = 5;
const STATES = new Set(["indexed", "pending", "retrying", "failed", "removed", "removing"]);

export const NO_OUTLINE_MESSAGE = "Open the extension once to send your bookmark list.";
export const LABELS = { indexed: "in your knowledge base", pending: "not processed yet", retrying: "will be tried again", failed: "failed to index", removed: "removed by you · stays in your browser", removing: "being removed" };
export const FILTERS = [["all", "All"], ["indexed", "In your knowledge base"], ["pending", "Not processed yet"], ["failed", "Failed to index"], ["removed", "Removed by you"]];
const REASON_PREFIX = "reason:";

/** The server's reply in a form the page can trust, or null for something that is not an outline. `folders: null` = none sent yet. */
export function readOutline(reply) {
  if (!reply || typeof reply !== "object" || !("folders" in reply)) return null;
  const text = (value) => (typeof value === "string" ? value : "");
  const budget = { bookmarks: 0 };
  const folder = (node, depth) => {
    if (!node || typeof node !== "object" || depth > MAX_DEPTH) return null;
    const bookmarks = [];
    for (const item of Array.isArray(node.bookmarks) ? node.bookmarks : []) {
      if (!item || typeof item !== "object" || typeof item.url !== "string" || budget.bookmarks >= MAX_BOOKMARKS) continue;
      budget.bookmarks += 1;
      const state = STATES.has(item.state) ? item.state : null;
      const reason = (state === "retrying" || state === "failed") && typeof item.reason === "string" ? item.reason.trim().slice(0, MAX_REASON) : "";
      const tries = Number.isInteger(item.tries) && item.tries > 0 && item.tries < 1000 ? item.tries : null;
      bookmarks.push({ title: text(item.title), url: item.url, state, reason, tries });
    }
    const folders = (Array.isArray(node.folders) ? node.folders : []).map((child) => folder(child, depth + 1)).filter(Boolean);
    return { name: text(node.name), folders, bookmarks };
  };
  const maxTries = Number.isInteger(reply.max_tries) && reply.max_tries > 0 && reply.max_tries < 100 ? reply.max_tries : DEFAULT_MAX_TRIES;
  if (reply.folders === null) return { updated: null, truncated: false, maxTries, folders: null };
  if (!Array.isArray(reply.folders)) return null;
  return {
    updated: typeof reply.updated === "string" ? reply.updated : null,
    truncated: reply.truncated === true,
    maxTries,
    folders: reply.folders.map((node) => folder(node, 1)).filter(Boolean),
  };
}

/** What to show for a bookmark: its name, or the site when it has none (never the whole address). */
export function displayTitle(item) {
  const title = item.title.trim();
  if (title) return title;
  return hostnameOf(item.url) || "(untitled)";
}

/** The host of an address, or "" when it is not an address. (`URL.parse` is newer: Safari only has it from 18, so `new URL` in a try is used.) */
function hostnameOf(address) {
  try {
    return new URL(address).hostname;
  } catch {
    return "";
  }
}

/** Bookmarks inside a folder, all levels: `{total, ready, pending, failed, retrying, removed, removing, unknown}` (`failed` does not include `retrying`). */
export function counts(folder) {
  const found = { total: 0, ready: 0, pending: 0, failed: 0, retrying: 0, removed: 0, removing: 0, unknown: 0 };
  const walk = (node) => {
    for (const item of node.bookmarks) {
      found.total += 1;
      if (item.state === "indexed") found.ready += 1;
      else if (item.state === "pending") found.pending += 1;
      else if (item.state === "failed") found.failed += 1;
      else if (item.state === "retrying") found.retrying += 1;
      else if (item.state === "removed") found.removed += 1;
      else if (item.state === "removing") found.removing += 1;
      else found.unknown += 1;
    }
    node.folders.forEach(walk);
  };
  walk(folder);
  return found;
}

/** The same counts for a whole list of top folders. */
export function summarize(folders) {
  return counts({ bookmarks: [], folders });
}

/** True while something is still going to change by itself: a page not processed yet, one that will be tried again, or one being removed. */
export function isSettling(folders) {
  const found = summarize(folders);
  return found.pending + found.retrying + found.removing > 0;
}

/** The addresses a "select all" and a "remove" may take: the bookmarks that are in the knowledge base, each address once. */
export function selectableUrls(folders) {
  const found = new Set();
  const walk = (node) => {
    for (const item of node.bookmarks) if (item.state === "indexed") found.add(item.url);
    node.folders.forEach(walk);
  };
  folders.forEach(walk);
  return [...found];
}

/** The selection after the list changed: only addresses that are still in the knowledge base. A new Set. */
export const pruneSelection = (selected, folders) => {
  const ok = new Set(selectableUrls(folders));
  return new Set([...selected].filter((url) => ok.has(url)));
};

export const removeLabel = (n) => `Remove selected (${n})`;
export const confirmText = (n) => `Remove ${n} bookmark${n === 1 ? "" : "s"} from your knowledge base? ${n === 1 ? "It stays" : "They stay"} in your browser; the extension will not send ${n === 1 ? "it" : "them"} again.`;

const fold = (text) => text.normalize("NFKC").toLocaleLowerCase();

const keepBookmarks = (folders, keep) => {
  const walk = (node) => {
    const bookmarks = node.bookmarks.filter(keep);
    const inner = node.folders.map(walk).filter(Boolean);
    return bookmarks.length || inner.length ? { name: node.name, folders: inner, bookmarks } : null;
  };
  return folders.map(walk).filter(Boolean);
};

/** The reason a bookmark is shown with, as a group name: a failure's own reason, or "will be tried again: <cause>"; "" for one with none. */
export function reasonOf(item) {
  if (item.state === "failed") return item.reason || "no reason was recorded";
  if (item.state === "retrying") return `will be tried again: ${item.reason || "no reason was recorded"}`;
  return "";
}

/** The failure reasons with how many bookmarks have each, most first: `[{reason, count}]`. */
export function reasonGroups(folders) {
  const found = new Map();
  const walk = (node) => {
    for (const item of node.bookmarks) {
      const reason = reasonOf(item);
      if (reason) found.set(reason, (found.get(reason) ?? 0) + 1);
    }
    node.folders.forEach(walk);
  };
  folders.forEach(walk);
  return [...found].map(([reason, count]) => ({ reason, count })).sort((a, b) => b.count - a.count || a.reason.localeCompare(b.reason));
}

/** The folders and bookmarks with one state: "all", "indexed", "pending", "failed" (failed and retrying), or "reason:<group name>". A new tree. */
export function filterState(folders, filter) {
  if (!filter || filter === "all") return folders;
  if (filter.startsWith(REASON_PREFIX)) {
    const wanted = filter.slice(REASON_PREFIX.length);
    return keepBookmarks(folders, (item) => reasonOf(item) === wanted);
  }
  if (filter === "failed") return keepBookmarks(folders, (item) => item.state === "failed" || item.state === "retrying");
  if (filter === "removed") return keepBookmarks(folders, (item) => item.state === "removed" || item.state === "removing");
  return keepBookmarks(folders, (item) => item.state === filter);
}

export const reasonFilter = (reason) => REASON_PREFIX + reason;

/** The folders and bookmarks that match `query` (a name, a title or an address): a folder whose own name matches stays whole. A new tree; the old one is not changed. */
export function filterOutline(folders, query) {
  const needle = fold(query.trim());
  if (!needle) return folders;
  const keep = (node) => {
    if (fold(node.name).includes(needle)) return node;
    const bookmarks = node.bookmarks.filter((item) => fold(item.title).includes(needle) || fold(item.url).includes(needle));
    const inner = node.folders.map(keep).filter(Boolean);
    return bookmarks.length || inner.length ? { name: node.name, folders: inner, bookmarks } : null;
  };
  return folders.map(keep).filter(Boolean);
}

const make = (doc, tag, attrs = {}, ...children) => {
  const element = doc.createElement(tag);
  for (const [name, value] of Object.entries(attrs)) element.setAttribute(name, value);
  for (const child of children) element.appendChild(typeof child === "string" ? doc.createTextNode(child) : child);
  return element;
};

/** The words after a bookmark's badge: why it is not indexed, and for a retry which attempt it was. "" when there is nothing to say. */
export function reasonText(item, maxTries = DEFAULT_MAX_TRIES) {
  if (item.state === "retrying") return `${item.reason || "no reason was recorded"}${item.tries ? ` (attempt ${item.tries} of ${maxTries})` : ""}`;
  if (item.state === "failed") return item.reason || "no reason was recorded";
  return "";
}

function bookmarkRow(item, doc, maxTries, selected) {
  const title = displayTitle(item);
  const href = safeHref(item.url);
  const name = href
    ? make(doc, "a", { href, target: "_blank", rel: "noopener noreferrer nofollow", title: item.url, dir: "auto" }, title)
    : make(doc, "span", { title: item.url, dir: "auto" }, title);
  const parts = item.state === "indexed" ? [make(doc, "input", { type: "checkbox", "data-url": item.url, "aria-label": `Select ${title}`, ...(selected.has(item.url) ? { checked: "" } : {}) }), name] : [name];
  if (item.state) parts.push(make(doc, "span", { class: `badge ${item.state}` }, LABELS[item.state]));
  const why = reasonText(item, maxTries);
  if (why) parts.push(make(doc, "span", { class: "reason", dir: "auto" }, why));
  return make(doc, "li", { class: "bookmark" }, ...parts);
}

function folderItem(node, doc, options, depth, path) {
  const found = counts(node);
  const here = path === "" ? node.name : `${path}\u0001${node.name}`;
  const heading = make(doc, "summary", {}, make(doc, "span", { class: "folder-name", dir: "auto" }, node.name.trim() || "(unnamed folder)"),
    make(doc, "span", { class: "folder-count" }, found.unknown === found.total ? `${found.total}` : `${found.ready} of ${found.total} in your knowledge base`));
  const inside = make(doc, "ul", { class: "inside" },
    ...node.folders.map((child) => folderItem(child, doc, options, depth + 1, here)),
    ...node.bookmarks.map((item) => bookmarkRow(item, doc, options.maxTries, options.selected)));
  const open = options.open || (options.openPaths ? options.openPaths.has(here) : depth === 1);
  return make(doc, "li", { class: "folder" }, make(doc, "details", { "data-path": here, ...(open ? { open: "" } : {}) }, heading, inside));
}

/** A fragment with the tree: one collapsible `details` per folder, the bookmarks as links with their state and reason. `open` opens every folder (searching,
 *  filtering); `openPaths` (a Set of the `data-path` of the folders that were open) restores a view after a refresh; with neither, the top folders are open. */
export function buildTree(folders, { doc = document, open = false, openPaths = null, maxTries = DEFAULT_MAX_TRIES, selected = new Set() } = {}) {
  const fragment = doc.createDocumentFragment();
  fragment.appendChild(make(doc, "ul", { class: "tree" }, ...folders.map((node) => folderItem(node, doc, { open, openPaths, maxTries, selected }, 1, ""))));
  return fragment;
}

/** The choices of the filter above the list: the four states with their counts, then each failure reason with its count. `[{value, label, group}]`. */
export function filterChoices(folders) {
  const found = summarize(folders);
  const number = { all: found.total, indexed: found.ready, pending: found.pending, failed: found.failed + found.retrying, removed: found.removed + found.removing };
  const choices = FILTERS.filter(([value]) => value !== "removed" || number.removed > 0).map(([value, label]) => ({ value, label: `${label} (${number[value]})`, group: "" }));
  for (const { reason, count } of reasonGroups(folders)) choices.push({ value: reasonFilter(reason), label: `${reason} (${count})`, group: "Why it failed" });
  return choices;
}

/** One line about the list, for the top of the panel: the three counters, then when the extension sent the list. */
export function summaryLine(outline, now = Date.now()) {
  const found = summarize(outline.folders);
  const parts = [`${found.total} bookmark${found.total === 1 ? "" : "s"}`];
  if (found.unknown === found.total && found.total) {
    parts.push("could not check which are indexed");
  } else if (found.total) {
    parts.push(`${found.ready} in your knowledge base`, `${found.pending} not processed yet`);
    const failing = found.failed + found.retrying;
    parts.push(`${failing} failed to index${found.retrying ? ` (${found.retrying} will be tried again)` : ""}`);
    if (found.removed + found.removing) parts.push(`${found.removed + found.removing} removed by you${found.removing ? ` (${found.removing} being removed)` : ""}`);
    if (found.unknown) parts.push(`${found.unknown} could not be checked`);
  }
  const sent = Date.parse(outline.updated ?? "");
  if (Number.isFinite(sent)) {
    const minutes = Math.max(0, Math.floor((now - sent) / 60_000));
    parts.push(`list sent by the extension ${minutes < 1 ? "just now" : minutes < 60 ? `${minutes} min ago` : minutes < 48 * 60 ? `${Math.floor(minutes / 60)} h ago` : `${Math.floor(minutes / 1440)} d ago`}`);
  }
  return parts.join(" · ");
}

/** The line under the welcome heading of an empty chat (11.278): how many bookmarks are in the knowledge base, or why not. "" when the list could not be read. */
export function welcomeLine(outline) {
  if (!outline) return "";
  if (outline.folders === null) return NO_OUTLINE_MESSAGE;
  const found = summarize(outline.folders);
  if (found.ready > 0) return `${found.ready} bookmark${found.ready === 1 ? " is" : "s are"} in your knowledge base.`;
  if (found.total > 0) return "None of your bookmarks are in your knowledge base yet.";
  return "Your bookmark list is empty.";
}
