// "My files" (crawler_architecture.md 11.200): the PDFs the user uploaded, as the server lists them (`GET /files`), and the rules for what may be chosen to upload.
// Nothing here writes HTML: text goes in with createTextNode (hostile file names stay text). The page (app.js) does the network and the clicks.
//
// What the user may choose (F1-F4, F10): PDF files only, at most 25 MB each, at most 100 in one go, at most 200 stored in all, and a file with the same name and size
// as one that is already listed (or chosen twice) is skipped. A FOLDER is checked whole before anything is sent: one file in it that is not a PDF refuses the whole
// folder. Operating-system leftovers (.DS_Store, Thumbs.db, desktop.ini, ._ files) are ignored, not counted as unsupported. The server checks everything again, by the
// file's first bytes and never by its name.

export const SUPPORTED_EXTENSIONS = [".pdf"];
export const MAX_FILE_BYTES = 25 * 1024 * 1024;
export const MAX_PER_SELECTION = 100;
export const DEFAULT_MAX_FILES = 200;
export const DEFAULT_MAX_TRIES = 5;
export const REMOVE_BATCH = 100;
export const ACCEPT = ".pdf,application/pdf";
export const NOT_NAMED = "Uploaded PDF (name not kept)";

const MAX_LISTED = 1000;
const MAX_TEXT = 200;
const JUNK = new Set([".ds_store", "thumbs.db", "desktop.ini"]);
const STATES = new Set(["waiting", "retrying", "indexed", "failed", "removing"]);
export const LABELS = { waiting: "waiting to be indexed", retrying: "will be tried again", indexed: "in your knowledge base", failed: "failed to index", removing: "being removed" };

/** A file the operating system adds by itself to a folder. */
export const isJunk = (name) => JUNK.has(name.toLowerCase()) || name.startsWith("._");

export function extensionOf(name) {
  const dot = name.lastIndexOf(".");
  return dot > 0 ? name.slice(dot).toLowerCase() : "";
}

export function formatSize(bytes) {
  if (!Number.isFinite(bytes) || bytes < 0) return "";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

// ---------------------------------------------------------------- what may be chosen

/**
 * Judge a choice of files. `files`: File-like objects ({name, size, webkitRelativePath}); `folder`: they came from the folder button; `listed`: what the list shows now
 * (the output of readFiles(...).files). Returns {refused, accepted, skipped, ignored}: `refused` is null, or {message, names, more}: nothing at all is uploaded;
 * `accepted` are the files to upload; `skipped` are [{name, why}] for the ones left out; `ignored` counts operating-system leftovers.
 */
export function checkSelection(files, { folder = false, listed = [], maxFiles = DEFAULT_MAX_FILES, maxBytes = MAX_FILE_BYTES, maxAtOnce = MAX_PER_SELECTION } = {}) {
  const entries = Array.from(files ?? [], (file) => ({ file, name: String(file?.name ?? ""), path: String(file?.webkitRelativePath || file?.name || ""), size: Number(file?.size) }));
  const real = entries.filter((entry) => !isJunk(entry.name));
  const ignored = entries.length - real.length;
  const refuse = (message, names = []) => ({ refused: { message, names: names.slice(0, 5), more: Math.max(0, names.length - 5) }, accepted: [], skipped: [], ignored });
  if (!real.length) return refuse(folder ? "The folder has no files to upload." : "No file was chosen.");
  const unsupported = real.filter((entry) => !SUPPORTED_EXTENSIONS.includes(extensionOf(entry.name)));
  if (folder && unsupported.length) {
    return refuse(`This folder was not uploaded: it holds ${plural(unsupported.length, "file")} that ${unsupported.length === 1 ? "is" : "are"} not ${unsupported.length === 1 ? "a PDF" : "PDFs"}.`, unsupported.map((entry) => entry.path));
  }
  const taken = new Set(listed.filter((item) => item.named && item.state !== "failed" && item.state !== "removing").map((item) => `${item.name}\u0000${item.size}`));
  const accepted = [], skipped = [];
  for (const entry of real) {
    const key = `${entry.name}\u0000${entry.size}`;
    let why = "";
    if (!SUPPORTED_EXTENSIONS.includes(extensionOf(entry.name))) why = "not a PDF";
    else if (!(entry.size > 0)) why = "the file is empty";
    else if (entry.size > maxBytes) why = `larger than ${formatSize(maxBytes)}`;
    else if (taken.has(key)) why = "already in your files";
    if (why) skipped.push({ name: entry.path, why });
    else { taken.add(key); accepted.push(entry.file); }
  }
  if (accepted.length > maxAtOnce) return refuse(`You can add at most ${maxAtOnce} files at a time; you chose ${accepted.length}.`);
  const room = Math.max(0, maxFiles - listed.length);
  if (accepted.length > room) return refuse(`You have ${plural(listed.length, "file")} and can have at most ${maxFiles}: there is room for ${room} more, and you chose ${accepted.length}. Delete some files first.`);
  return { refused: null, accepted, skipped, ignored };
}

/** The text of a refusal or of the files left out, for the notice above the list. */
export function noticeText(result) {
  if (result.refused) {
    const { message, names, more } = result.refused;
    return names.length ? `${message} ${names.join(", ")}${more ? ` and ${more} more` : ""}.` : message;
  }
  if (!result.skipped.length) return "";
  const shown = result.skipped.slice(0, 5).map((item) => `${item.name} (${item.why})`).join(", ");
  const more = result.skipped.length - 5;
  return `${result.accepted.length ? "Left out" : "Nothing to upload. Left out"}: ${shown}${more > 0 ? ` and ${more} more` : ""}.`;
}

// ---------------------------------------------------------------- the list

/** The server's reply in a form the page can trust, or null for something that is not a list of files. */
export function readFiles(reply) {
  if (!reply || typeof reply !== "object" || !Array.isArray(reply.files)) return null;
  const text = (value) => (typeof value === "string" ? value.trim().slice(0, MAX_TEXT) : "");
  const files = [];
  for (const item of reply.files) {
    if (files.length >= MAX_LISTED) break;
    if (!item || typeof item !== "object" || typeof item.id !== "string" || !/^[0-9a-f]{32}$/.test(item.id)) continue;
    const state = STATES.has(item.state) ? item.state : null;
    files.push({
      id: item.id, name: text(item.name), title: text(item.title), state,
      size: Number.isInteger(item.size) && item.size >= 0 ? item.size : null,
      reason: (state === "retrying" || state === "failed") ? text(item.reason) : "",
      tries: Number.isInteger(item.tries) && item.tries > 0 && item.tries < 1000 ? item.tries : null,
      uploadedAt: Number.isInteger(item.uploaded_at) && item.uploaded_at > 0 ? item.uploaded_at : null,
      named: item.named !== false && text(item.name) !== "",
    });
  }
  const whole = (value, low, high, fallback) => (Number.isInteger(value) && value >= low && value <= high ? value : fallback);
  return { files, maxFiles: whole(reply.max_files, 1, 100_000, DEFAULT_MAX_FILES), maxTries: whole(reply.max_tries, 1, 99, DEFAULT_MAX_TRIES), truncated: reply.truncated === true };
}

export function counts(files) {
  const found = { total: files.length, indexed: 0, waiting: 0, retrying: 0, failed: 0, removing: 0, unknown: 0 };
  for (const item of files) found[item.state ?? "unknown"] += 1;
  return found;
}

/** The line under the welcome heading of an empty chat: how many uploaded files are in the knowledge base. "" when the list could not be read. */
export function welcomeFilesLine(list) {
  if (!list) return "";
  const found = counts(list.files);
  if (found.indexed > 0) return `${found.indexed} file${found.indexed === 1 ? " is" : "s are"} in your knowledge base.`;
  if (found.total > 0) return "None of your files are in your knowledge base yet.";
  return "You have not uploaded any files.";
}

/** True while something is still going to change by itself: a file being indexed, waiting for a retry or being removed. */
export const isSettling = (files) => files.some((item) => item.state === "waiting" || item.state === "retrying" || item.state === "removing");

/** One line about the list, for the top of the panel. */
export function summaryLine(list) {
  const found = counts(list.files);
  if (!found.total) return `No files yet. You can have at most ${list.maxFiles}.`;
  const failing = found.failed + found.retrying;
  const parts = [`${plural(found.total, "file")} (at most ${list.maxFiles})`, `${found.indexed} in your knowledge base`, `${found.waiting} waiting to be indexed`,
    `${failing} failed to index${found.retrying ? ` (${found.retrying} will be tried again)` : ""}`];
  if (found.removing) parts.push(`${found.removing} being removed`);
  if (found.unknown) parts.push(`${found.unknown} with a state that could not be read`);
  return parts.join(" · ");
}

/** The name a file is shown with. */
export const displayName = (item) => item.named ? item.name : (item.title || NOT_NAMED);

const UPLOAD_PREFIX = "upload://";
const FALLBACK_TITLE = "Uploaded PDF";  // the title the server gives a PDF that has no title, heading or readable first line (ingest.py DEFAULT_TITLE)

/** The text to show for a source in the Sources list (11.267). An uploaded PDF's source address is `upload://<file id>`; `files` is the list the page holds.
 *  A real title and a file name: "title (file name)" (just the title when the name is the same or unknown); only the fallback title: the file's name from the
 *  list (else what the list shows for it); a file that is no longer listed: its title. Any other source: its title, else its address. At most 200 characters. */
export function sourceLabel(source, files) {
  const url = String(source?.url ?? ""), title = String(source?.title ?? "");
  if (!url.startsWith(UPLOAD_PREFIX)) return (title || url).slice(0, 200);
  const item = (files ?? []).find((file) => file.id === url.slice(UPLOAD_PREFIX.length));
  const name = item?.named ? item.name : "";
  if (title && title !== FALLBACK_TITLE) return (name && name !== title ? `${title} (${name})` : title).slice(0, 200);
  return (item ? displayName(item) : title || url).slice(0, 200);
}

/** The words after a file's badge: why it failed, and for a retry which attempt it was. "" when there is nothing to say. */
export function reasonText(item, maxTries = DEFAULT_MAX_TRIES) {
  if (item.state === "retrying") return `${item.reason || "no reason was recorded"}${item.tries ? ` (attempt ${item.tries} of ${maxTries})` : ""}`;
  if (item.state === "failed") return item.reason || "no reason was recorded";
  return "";
}

const make = (doc, tag, attrs = {}, ...children) => {
  const element = doc.createElement(tag);
  for (const [name, value] of Object.entries(attrs)) element.setAttribute(name, value);
  for (const child of children) element.appendChild(typeof child === "string" ? doc.createTextNode(child) : child);
  return element;
};

/** The ids a "select all" and a "delete" may take: not the files that are already being removed. */
export const selectableIds = (files) => files.filter((item) => item.state !== "removing").map((item) => item.id);

/** The selection after a list changed: only ids that are still there and can still be selected. A new Set. */
export const pruneSelection = (selected, files) => {
  const ok = new Set(selectableIds(files));
  return new Set([...selected].filter((id) => ok.has(id)));
};

/** A fragment with the list: one row per file with a checkbox (`data-id` is the file's id, for one listener on the list), name, size, badge, reason and the PDF's own title. */
export function buildFileList(list, { doc = document, selected = new Set() } = {}) {
  const fragment = doc.createDocumentFragment();
  const rows = list.files.map((item) => {
    const name = displayName(item);
    const box = make(doc, "input", { type: "checkbox", "data-id": item.id, "aria-label": `Select ${name}`, ...(selected.has(item.id) ? { checked: "" } : {}), ...(item.state === "removing" ? { disabled: "" } : {}) });
    const parts = [box, make(doc, "span", { class: "file-name", dir: "auto" }, name)];
    if (item.size !== null) parts.push(make(doc, "span", { class: "file-size" }, formatSize(item.size)));
    if (item.state) parts.push(make(doc, "span", { class: `badge ${item.state}` }, LABELS[item.state]));
    const why = reasonText(item, list.maxTries);
    if (why) parts.push(make(doc, "span", { class: "reason", dir: "auto" }, why));
    if (item.named && item.title && item.title !== item.name) parts.push(make(doc, "span", { class: "file-title", dir: "auto" }, item.title));
    return make(doc, "li", { class: "file-row", "data-id": item.id }, ...parts);
  });
  fragment.appendChild(make(doc, "ul", { class: "file-list" }, ...rows));
  return fragment;
}

export const deleteLabel = (n) => `Delete selected (${n})`;
export const confirmText = (n) => `Delete ${plural(n, "file")}? ${n === 1 ? "It" : "They"} will be removed from your knowledge base.`;

/** The ids in groups of at most `size`, for the removal calls. */
export function batches(ids, size = REMOVE_BATCH) {
  const groups = [];
  for (let start = 0; start < ids.length; start += size) groups.push(ids.slice(start, start + size));
  return groups;
}

/** The site shown in grey after a source's title (11.278): the host of its address without "www.". Empty for an upload, for a source with no title (its label
 *  is then the address itself) and for an address that is not http(s) or cannot be read. */
export function sourceSite(source) {
  if (!source?.url || source.url.startsWith(UPLOAD_PREFIX) || !String(source.title ?? "").trim()) return "";
  try {
    const url = new URL(source.url);
    return url.protocol === "http:" || url.protocol === "https:" ? url.hostname.replace(/^www\./, "") : "";
  } catch {
    return "";
  }
}
