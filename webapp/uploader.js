// The upload queue of "My files" (crawler_architecture.md 11.200, F4, F9): files go up THREE AT A TIME (user, 2026-12-26: keep it at 3), each with its own progress, and
// one failing never stops the others. No network code here: `send(file, {onProgress, signal})` is given (api.js uploadFile in the page, a fake in the tests).
//
// An item is {id, file, name, size, state, percent, error, fileId}. States:
//   queued     waiting for one of the three places
//   uploading  being sent (`percent` is how much of it has gone)
//   uploaded   the server stored it; it is now waiting to be indexed (the list shows the rest)
//   refused    the server said no and a second try would not change that (not a PDF, too large, too many files): no "Try again"
//   failed     it did not get there (no connection, the server had a problem, the sign-in ended): "Try again" works
//   cancelled  the user stopped it
// A sign-in that ended (401) stops the queue: nothing new is started and `onUnauthorized` is called. The server's "you have the most files there can be" (409) refuses
// that file and every file still waiting, without sending them.
import { ApiError } from "./api.js";

export const MAX_CONCURRENT = 3;
const ACTIVE = new Set(["queued", "uploading"]);

export class UploadQueue {
  constructor({ send, onChange = () => {}, onIdle = () => {}, onUnauthorized = () => {}, concurrency = MAX_CONCURRENT }) {
    Object.assign(this, { send, onChange, onIdle, onUnauthorized, concurrency });
    this.items = [];
    this.running = 0;
    this.halted = false;
    this.nextId = 1;
    this.controllers = new Map();
  }

  /** Put files in the queue; returns the new items. */
  add(files) {
    const added = Array.from(files, (file) => ({ id: this.nextId++, file, name: String(file.name ?? ""), size: Number(file.size) || 0, state: "queued", percent: 0, error: "", fileId: null }));
    this.items.push(...added);
    this.onChange();
    this.pump();
    return added;
  }

  get busy() { return this.items.some((item) => ACTIVE.has(item.state)); }

  pump() {
    while (!this.halted && this.running < this.concurrency) {
      const next = this.items.find((item) => item.state === "queued");
      if (!next) break;
      this.start(next);
    }
  }

  async start(item) {
    item.state = "uploading";
    item.percent = 0;
    this.running += 1;
    const controller = new AbortController();
    this.controllers.set(item.id, controller);
    this.onChange();
    try {
      const reply = await this.send(item.file, {
        signal: controller.signal,
        onProgress: (loaded, total) => {
          item.percent = total > 0 ? Math.min(99, Math.floor((loaded / total) * 100)) : 0;
          this.onChange();
        },
      });
      item.state = "uploaded";
      item.percent = 100;
      item.fileId = reply?.id ?? null;
    } catch (error) {
      this.fail(item, error);
    } finally {
      this.controllers.delete(item.id);
      this.running -= 1;
      this.onChange();
      this.pump();
      if (!this.busy && this.running === 0) this.onIdle();
    }
  }

  fail(item, error) {
    if (error?.name === "AbortError") { item.state = "cancelled"; item.error = ""; return; }
    const status = error instanceof ApiError ? error.status : 0;
    const message = error instanceof ApiError ? error.message : "something went wrong";
    if (status === 401) {
      item.state = "failed";
      item.error = "your sign-in ended: sign in again, then choose the file again";
      this.halted = true;
      this.onUnauthorized();
    } else if (status === 409) {  // the most files there can be: nothing waiting can be stored either
      item.state = "refused";
      item.error = message;
      for (const other of this.items) if (other.state === "queued") { other.state = "refused"; other.error = `not sent: ${message}`; }
    } else if (status === 429) {  // the hourly upload budget is used up (11.211): nothing waiting can be sent now, and "Try again" works later
      item.state = "failed";
      item.error = message;
      for (const other of this.items) if (other.state === "queued") { other.state = "failed"; other.error = `not sent: ${message}`; }
    } else if (status === 400 || status === 413) {
      item.state = "refused";
      item.error = message;
    } else {
      item.state = "failed";
      item.error = message;
    }
  }

  /** Try a failed file again. */
  retry(id) {
    const item = this.items.find((entry) => entry.id === id);
    if (!item || item.state !== "failed") return false;
    item.state = "queued";
    item.error = "";
    item.percent = 0;
    this.halted = false;
    this.onChange();
    this.pump();
    return true;
  }

  /** Stop what is being sent and everything waiting. */
  cancel() {
    for (const item of this.items) if (item.state === "queued") { item.state = "cancelled"; item.error = ""; }
    for (const controller of this.controllers.values()) controller.abort();
    this.onChange();
  }

  /** Take the finished lines out of the list (uploaded, refused, cancelled); failed ones stay, so "Try again" is still there. */
  clearFinished() {
    this.items = this.items.filter((item) => ACTIVE.has(item.state) || item.state === "failed");
    this.onChange();
  }
}

/** One line about the uploads: "3 of 5 uploaded · 1 refused · 1 failed". */
export function uploadSummary(items) {
  if (!items.length) return "";
  const n = (state) => items.filter((item) => item.state === state).length;
  const parts = [`${n("uploaded")} of ${items.length} uploaded`];
  if (n("uploading") + n("queued")) parts.push(`${n("uploading") + n("queued")} still to send`);
  if (n("refused")) parts.push(`${n("refused")} refused`);
  if (n("failed")) parts.push(`${n("failed")} failed`);
  if (n("cancelled")) parts.push(`${n("cancelled")} stopped`);
  return parts.join(" · ");
}

const make = (doc, tag, attrs = {}, ...children) => {
  const element = doc.createElement(tag);
  for (const [name, value] of Object.entries(attrs)) element.setAttribute(name, value);
  for (const child of children) element.appendChild(typeof child === "string" ? doc.createTextNode(child) : child);
  return element;
};

const WORDS = { queued: "waiting to start", uploaded: "uploaded: now being indexed", cancelled: "stopped", refused: "refused", failed: "failed" };

/** A fragment with one line per upload: name, state (with a progress bar while it goes up), and the reason for a refusal or a failure. A failed line has a "Try again" button
 *  (`data-retry` is the item's id, for one listener on the list). */
export function buildUploadList(items, { doc = document } = {}) {
  const fragment = doc.createDocumentFragment();
  const rows = items.map((item) => {
    const parts = [make(doc, "span", { class: "file-name", dir: "auto" }, item.name || "(no name)")];
    if (item.state === "uploading") {
      parts.push(make(doc, "progress", { max: "100", value: String(item.percent), "aria-label": `Uploading ${item.name}` }), make(doc, "span", { class: "file-size" }, `${item.percent}%`));
    } else {
      parts.push(make(doc, "span", { class: `badge up-${item.state}` }, WORDS[item.state]));
    }
    if (item.error) parts.push(make(doc, "span", { class: "reason", dir: "auto" }, item.error));
    if (item.state === "failed") parts.push(make(doc, "button", { type: "button", class: "small", "data-retry": String(item.id) }, "Try again"));
    return make(doc, "li", { class: "upload-row", "data-upload": String(item.id) }, ...parts);
  });
  fragment.appendChild(make(doc, "ul", { class: "upload-list" }, ...rows));
  return fragment;
}
