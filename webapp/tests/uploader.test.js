// uploader.js: the upload queue of "My files" (11.200): three at a time, progress, one failure never stops the others, what each kind of server answer means, the lines shown.
import assert from "node:assert/strict";
import test from "node:test";

import { ApiError } from "../api.js";
import { buildUploadList, MAX_CONCURRENT, UploadQueue, uploadSummary } from "../uploader.js";
import { elements, fakeDocument, textOf } from "./fake_dom.js";

const tick = () => new Promise((resolve) => setImmediate(resolve));
const aborted = () => Object.assign(new Error("aborted"), { name: "AbortError" });
const pdfs = (n, start = 1) => Array.from({ length: n }, (_, k) => ({ name: `f${start + k}.pdf`, size: 100 + k }));

/** A `send` that holds every upload until the test settles it, and records what is going on. */
function controlled() {
  const calls = [];
  let active = 0, peak = 0;
  const send = (file, { onProgress, signal }) => new Promise((resolve, reject) => {
    active += 1;
    peak = Math.max(peak, active);
    const call = { file, onProgress, signal, done: false };
    const finish = (settle, value) => { if (!call.done) { call.done = true; active -= 1; settle(value); } };
    call.resolve = (value = { id: String(calls.length).padStart(32, "0") }) => finish(resolve, value);
    call.reject = (error) => finish(reject, error);
    signal.addEventListener("abort", () => finish(reject, aborted()));
    calls.push(call);
  });
  return { calls, send, get peak() { return peak; }, get active() { return active; } };
}

function queue(overrides = {}) {
  const world = controlled(), log = { changes: 0, idle: 0, unauthorized: 0 };
  const uploads = new UploadQueue({ send: world.send, onChange: () => { log.changes += 1; }, onIdle: () => { log.idle += 1; }, onUnauthorized: () => { log.unauthorized += 1; }, ...overrides });
  return { uploads, world, log };
}

const states = (uploads) => uploads.items.map((item) => item.state);

test("three uploads go at a time and the fourth starts when one is done, never more than three", async () => {
  assert.equal(MAX_CONCURRENT, 3);
  const { uploads, world } = queue();
  uploads.add(pdfs(7));
  await tick();
  assert.equal(world.calls.length, 3);
  assert.deepEqual(states(uploads), ["uploading", "uploading", "uploading", "queued", "queued", "queued", "queued"]);
  world.calls[1].resolve();
  await tick();
  assert.equal(world.calls.length, 4);
  assert.deepEqual(states(uploads), ["uploading", "uploaded", "uploading", "uploading", "queued", "queued", "queued"]);
  for (let n = 0; n < 6; n += 1) { world.calls.find((call) => !call.done).resolve(); await tick(); }
  assert.deepEqual(states(uploads), Array(7).fill("uploaded"));
  assert.equal(world.peak, 3);
  assert.equal(world.calls.length, 7);
});

test("files are sent in the order they were added, and ids never repeat across additions", async () => {
  const { uploads, world } = queue();
  const first = uploads.add(pdfs(2));
  const second = uploads.add(pdfs(2, 3));
  await tick();
  assert.deepEqual(world.calls.map((call) => call.file.name), ["f1.pdf", "f2.pdf", "f3.pdf"]);
  assert.deepEqual([...first, ...second].map((item) => item.id), [1, 2, 3, 4]);
});

test("progress is shown as a percentage, never 100 until the server has answered", async () => {
  const { uploads, world } = queue();
  uploads.add(pdfs(1));
  await tick();
  const [item] = uploads.items;
  world.calls[0].onProgress(50, 200);
  assert.equal(item.percent, 25);
  world.calls[0].onProgress(200, 200);
  assert.equal(item.percent, 99);
  world.calls[0].onProgress(0, 0);
  assert.equal(item.percent, 0);
  world.calls[0].resolve({ id: "a".repeat(32) });
  await tick();
  assert.deepEqual([item.state, item.percent, item.fileId], ["uploaded", 100, "a".repeat(32)]);
});

test("one file that fails never stops the others, and it can be tried again", async () => {
  const { uploads, world, log } = queue();
  uploads.add(pdfs(5));
  await tick();
  world.calls[0].reject(new ApiError(0, "could not reach the server", "network"));
  await tick();
  assert.equal(world.calls.length, 4);  // the next one took its place
  for (const call of world.calls.slice(1)) call.resolve();
  await tick();
  world.calls[4].resolve();
  await tick();
  assert.deepEqual(states(uploads), ["failed", "uploaded", "uploaded", "uploaded", "uploaded"]);
  assert.equal(uploads.items[0].error, "could not reach the server");
  assert.equal(log.idle, 1);
  assert.equal(uploads.retry(uploads.items[0].id), true);
  await tick();
  assert.equal(uploads.items[0].state, "uploading");
  assert.equal(uploads.items[0].error, "");
  world.calls[5].resolve();
  await tick();
  assert.equal(uploads.items[0].state, "uploaded");
  assert.equal(log.idle, 2);
});

test("a try again is only for a failed file, and the queue is never over three because of it", async () => {
  const { uploads, world } = queue();
  uploads.add(pdfs(4));
  await tick();
  world.calls[0].reject(new ApiError(503, "login check unavailable"));
  await tick();
  assert.equal(world.active, 3);
  assert.equal(uploads.retry(uploads.items[0].id), true);
  await tick();
  assert.equal(world.active, 3);  // 3 running, the retried one waits its turn
  assert.equal(uploads.items[0].state, "queued");
  assert.equal(uploads.retry(uploads.items[1].id), false);  // uploading
  assert.equal(uploads.retry(999), false);
  assert.equal(world.peak, 3);
});

test("what the server's answer means: 400 and 413 refuse the file for good, other errors can be tried again", async () => {
  const { uploads, world } = queue();
  uploads.add(pdfs(5));
  await tick();
  world.calls[0].reject(new ApiError(400, "only PDF files are accepted"));
  world.calls[1].reject(new ApiError(413, "request too large"));
  world.calls[2].reject(new ApiError(500, "internal error"));
  await tick();
  world.calls[3].reject(new ApiError(0, "could not reach the server", "network"));
  world.calls[4].reject(new TypeError("boom: secret detail"));
  await tick();
  assert.deepEqual(states(uploads), ["refused", "refused", "failed", "failed", "failed"]);
  assert.deepEqual(uploads.items.map((item) => item.error), ["only PDF files are accepted", "request too large", "internal error", "could not reach the server", "something went wrong"]);
  assert.equal(uploads.retry(uploads.items[0].id), false);  // a refusal is not retried
});

test("the server's 409 (the most files there can be) refuses that file and every file still waiting, without sending them", async () => {
  const { uploads, world } = queue();
  uploads.add(pdfs(6));
  await tick();
  world.calls[0].reject(new ApiError(409, "you have 200 files, the most there can be: delete some first"));
  await tick();
  assert.equal(world.calls.length, 3);  // nothing more was started
  assert.deepEqual(states(uploads), ["refused", "uploading", "uploading", "refused", "refused", "refused"]);
  assert.equal(uploads.items[4].error, "not sent: you have 200 files, the most there can be: delete some first");
  world.calls[1].resolve();
  world.calls[2].resolve();
  await tick();
  assert.equal(world.calls.length, 3);
  assert.equal(uploads.busy, false);
});

test("the server's 429 (the hour's upload budget is used up) fails that file and every file still waiting, without sending them, and try again works", async () => {
  const { uploads, world } = queue();
  uploads.add(pdfs(6));
  await tick();
  world.calls[0].reject(new ApiError(429, "You have reached your hourly limit. Try again in 12 minutes."));
  await tick();
  assert.equal(world.calls.length, 3);  // nothing more was started
  assert.deepEqual(states(uploads), ["failed", "uploading", "uploading", "failed", "failed", "failed"]);
  assert.equal(uploads.items[4].error, "not sent: You have reached your hourly limit. Try again in 12 minutes.");
  assert.equal(uploads.retry(uploads.items[4].id), true);  // later, when the hour has passed
  await tick();
  assert.equal(world.calls.length, 4);
});

test("a sign-in that ended (401) stops the queue, tells the page once, and sends nothing more until a try again", async () => {
  const { uploads, world, log } = queue();
  uploads.add(pdfs(6));
  await tick();
  world.calls[0].reject(new ApiError(401, "unknown token"));
  await tick();
  assert.equal(log.unauthorized, 1);
  assert.equal(world.calls.length, 3);
  assert.equal(uploads.items[0].state, "failed");
  assert.match(uploads.items[0].error, /sign-in ended/);
  world.calls[1].resolve();
  world.calls[2].resolve();
  await tick();
  assert.deepEqual(states(uploads), ["failed", "uploaded", "uploaded", "queued", "queued", "queued"]);
  assert.equal(world.calls.length, 3);
  assert.equal(uploads.busy, true);  // the waiting ones are still waiting
  uploads.retry(uploads.items[0].id);  // after signing in again
  await tick();
  assert.equal(world.calls.length, 6);
});

test("a send that throws at once, or rejects with something odd, fails that file only", async () => {
  const { uploads, log } = queue({ send: (file) => { if (file.name === "f1.pdf") throw new Error("sync boom"); return Promise.resolve({ id: "x" }); } });
  uploads.add(pdfs(3));
  await tick();
  assert.deepEqual(states(uploads), ["failed", "uploaded", "uploaded"]);
  assert.equal(uploads.items[0].error, "something went wrong");
  assert.equal(log.idle, 1);
  const odd = queue({ send: () => Promise.reject(undefined) });  // eslint-disable-line prefer-promise-reject-errors
  odd.uploads.add(pdfs(1));
  await tick();
  assert.equal(odd.uploads.items[0].state, "failed");
});

test("stopping aborts what is being sent and cancels everything waiting; nothing starts afterwards", async () => {
  const { uploads, world, log } = queue();
  uploads.add(pdfs(5));
  await tick();
  uploads.cancel();
  await tick();
  assert.deepEqual(states(uploads), Array(5).fill("cancelled"));
  assert.ok(world.calls.every((call) => call.signal.aborted));
  assert.equal(world.calls.length, 3);
  assert.equal(uploads.busy, false);
  assert.equal(log.idle, 1);
  uploads.add(pdfs(1, 9));  // a new choice after stopping works
  await tick();
  assert.equal(world.calls.length, 4);
});

test("the page is told it is idle once, when the last upload ends, and not between uploads", async () => {
  const { uploads, world, log } = queue();
  uploads.add(pdfs(4));
  await tick();
  for (let n = 0; n < 3; n += 1) { world.calls.find((call) => !call.done).resolve(); await tick(); assert.equal(log.idle, 0); }
  world.calls.find((call) => !call.done).resolve();
  await tick();
  assert.equal(log.idle, 1);
  assert.ok(log.changes > 8);
});

test("clearing takes out what is finished, and keeps what is going, waiting or failed", async () => {
  const { uploads, world } = queue();
  uploads.add(pdfs(6));
  await tick();
  world.calls[0].resolve();
  world.calls[1].reject(new ApiError(400, "only PDF files are accepted"));
  world.calls[2].reject(new ApiError(0, "could not reach the server", "network"));
  await tick();
  uploads.clearFinished();
  assert.deepEqual(uploads.items.map((item) => `${item.name}:${item.state}`), ["f3.pdf:failed", "f4.pdf:uploading", "f5.pdf:uploading", "f6.pdf:uploading"]);
  uploads.cancel();
  await tick();
  uploads.clearFinished();
  assert.deepEqual(uploads.items.map((item) => item.state), ["failed"]);
});

test("the summary counts each kind", () => {
  assert.equal(uploadSummary([]), "");
  const item = (state) => ({ state });
  assert.equal(uploadSummary([item("uploaded"), item("uploaded"), item("uploading"), item("queued"), item("refused"), item("failed"), item("cancelled")]),
    "2 of 7 uploaded · 2 still to send · 1 refused · 1 failed · 1 stopped");
  assert.equal(uploadSummary([item("uploaded"), item("uploaded")]), "2 of 2 uploaded");
});

test("each upload is a line with its state, a progress bar while it goes up, the reason, and a button only for a failure", () => {
  const items = [
    { id: 1, name: "a.pdf", state: "uploading", percent: 40, error: "" }, { id: 2, name: "b.pdf", state: "queued", percent: 0, error: "" }, { id: 3, name: "c.pdf", state: "uploaded", percent: 100, error: "" },
    { id: 4, name: "d.pdf", state: "refused", percent: 0, error: "only PDF files are accepted" }, { id: 5, name: "<img src=x onerror=alert(1)>.pdf", state: "failed", percent: 0, error: "could not reach the server" },
    { id: 6, name: "", state: "cancelled", percent: 0, error: "" },
  ];
  const tree = buildUploadList(items, { doc: fakeDocument });
  const rows = elements(tree).filter((node) => node.tag === "li");
  assert.deepEqual(rows.map((row) => row.attributes["data-upload"]), ["1", "2", "3", "4", "5", "6"]);
  const bars = elements(tree).filter((node) => node.tag === "progress");
  assert.equal(bars.length, 1);
  assert.deepEqual([bars[0].attributes.value, bars[0].attributes.max], ["40", "100"]);
  assert.match(textOf(rows[0]), /40%/);
  assert.match(textOf(rows[1]), /waiting to start/);
  assert.match(textOf(rows[2]), /uploaded: now being indexed/);
  assert.match(textOf(rows[3]), /refused.*only PDF files are accepted/);
  assert.match(textOf(rows[4]), /<img src=x onerror=alert\(1\)>\.pdf/);
  assert.match(textOf(rows[4]), /failed.*could not reach the server.*Try again/);
  assert.match(textOf(rows[5]), /\(no name\).*stopped/);
  const buttons = elements(tree).filter((node) => node.tag === "button");
  assert.deepEqual(buttons.map((b) => b.attributes["data-retry"]), ["5"]);
  assert.deepEqual([...new Set(elements(tree).map((n) => n.tag))].sort(), ["button", "li", "progress", "span", "ul"]);
  assert.ok(!elements(tree).some((n) => Object.keys(n.attributes).some((name) => name.startsWith("on"))));
});
