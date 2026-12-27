// api.js: the sending rules of 11.164 decision 5 (same message_id on every resend, one wait on 409 "still answering", resend after a lost
// connection, errors thrown for the page) and the session calls. A fake fetch stands in for the server.
import assert from "node:assert/strict";
import test from "node:test";
import { ApiError, BUSY_WAIT_MS, deleteSession, getFiles, getSession, listSessions, removeFiles, removePages, renameSession, sendMessage, setArchived, uploadFile } from "../api.js";

const encoder = new TextEncoder();
const block = (event, data) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;
const DONE = { session_id: "s1", turn: 1, answer: "Hello **world**", searched: false, cached: false, sources: [] };

function streamResponse(text, { breakAfter = null } = {}) {
  let sent = false;
  const body = new ReadableStream({
    pull(controller) {
      if (!sent) { sent = true; controller.enqueue(encoder.encode(text)); return; }
      if (breakAfter) controller.error(new TypeError("network error")); else controller.close();
    },
  });
  return { ok: true, status: 200, body };
}

const jsonResponse = (status, body) => ({ ok: status < 400, status, json: async () => body });
const textResponse = (status) => ({ ok: false, status, json: async () => { throw new SyntaxError("not json"); } });

/** A fetch that answers from a list of steps (a Response-like object, or an Error to reject with) and records every call. */
function fakeFetch(steps) {
  const calls = [];
  const fetchFn = async (url, init) => {
    calls.push({ url, ...init, parsed: init.body ? JSON.parse(init.body) : undefined });
    const step = steps[Math.min(calls.length - 1, steps.length - 1)];
    if (step instanceof Error) throw step;
    return typeof step === "function" ? step(init) : step;
  };
  fetchFn.calls = calls;
  return fetchFn;
}

function recorder() {
  const waits = [];
  return { waits, wait: async (ms) => { waits.push(ms); } };
}

const send = (fetchFn, extra = {}) => sendMessage({ token: "TOKEN", message: "hi", messageId: "id-1", sessionId: null, fetchFn, base: "https://api.test", ...extra });

test("a message is sent with the token and its id, and the stream is read to done", async () => {
  const events = [];
  const fetchFn = fakeFetch([streamResponse(block("meta", { turn: 1, searched: false }) + block("delta", { text: "Hello " }) + block("delta", { text: "**world**" }) + block("done", DONE))]);
  const result = await send(fetchFn, { on: { meta: (d) => events.push(["meta", d]), delta: (d) => events.push(["delta", d.text]), done: (d) => events.push(["done", d.answer]) } });
  assert.deepEqual(result, DONE);
  assert.deepEqual(events, [["meta", { turn: 1, searched: false }], ["delta", "Hello "], ["delta", "**world**"], ["done", "Hello **world**"]]);
  const [call] = fetchFn.calls;
  assert.equal(call.url, "https://api.test/chat");
  assert.equal(call.method, "POST");
  assert.equal(call.headers.Authorization, "Bearer TOKEN");
  assert.deepEqual(call.parsed, { message: "hi", message_id: "id-1" });  // no session_id for a new chat
});

test("a session id is sent when there is one", async () => {
  const fetchFn = fakeFetch([streamResponse(block("done", DONE))]);
  await send(fetchFn, { sessionId: "s1" });
  assert.deepEqual(fetchFn.calls[0].parsed, { message: "hi", message_id: "id-1", session_id: "s1" });
});

test("a lost connection is retried with the same message id, waiting 1 s then 2 s", async () => {
  const { waits, wait } = recorder();
  const fetchFn = fakeFetch([new TypeError("failed to fetch"), new TypeError("failed to fetch"), streamResponse(block("done", DONE))]);
  assert.deepEqual(await send(fetchFn, { wait }), DONE);
  assert.equal(fetchFn.calls.length, 3);
  assert.deepEqual(fetchFn.calls.map((c) => c.parsed.message_id), ["id-1", "id-1", "id-1"]);
  assert.deepEqual(waits, [1000, 2000]);
});

test("after the retries the page gets a network error", async () => {
  const { wait } = recorder();
  const fetchFn = fakeFetch([new TypeError("failed to fetch")]);
  await assert.rejects(send(fetchFn, { wait }), (error) => error instanceof ApiError && error.kind === "network" && error.status === 0);
  assert.equal(fetchFn.calls.length, 3);
});

test("a stream that ends without done is resent with the same id, and the streamed text is cleared first", async () => {
  const { wait } = recorder();
  const log = [];
  const fetchFn = fakeFetch([streamResponse(block("meta", { turn: 1, searched: true }) + block("delta", { text: "half" })), streamResponse(block("delta", { text: "whole" }) + block("done", DONE))]);
  const result = await send(fetchFn, { wait, on: { delta: (d) => log.push(d.text), reset: () => log.push("RESET") } });
  assert.deepEqual(result, DONE);
  assert.deepEqual(log, ["half", "RESET", "whole"]);
  assert.deepEqual(fetchFn.calls.map((c) => c.parsed.message_id), ["id-1", "id-1"]);
});

test("a connection that breaks in the middle of the stream is resent like a short stream", async () => {
  const { wait } = recorder();
  const fetchFn = fakeFetch([streamResponse(block("delta", { text: "half" }), { breakAfter: true }), streamResponse(block("done", DONE))]);
  assert.deepEqual(await send(fetchFn, { wait }), DONE);
  assert.equal(fetchFn.calls.length, 2);
});

test("409 'still answering' waits 2 seconds and resends once; a second 409 is shown", async () => {
  const { waits, wait } = recorder();
  const busy = jsonResponse(409, { error: "this chat is still answering your last message" });
  assert.deepEqual(await send(fakeFetch([busy, streamResponse(block("done", DONE))]), { wait }), DONE);
  assert.deepEqual(waits, [BUSY_WAIT_MS]);
  const second = fakeFetch([busy]);
  await assert.rejects(send(second, { wait }), (error) => error.status === 409 && /still answering/.test(error.message));
  assert.equal(second.calls.length, 2);
});

test("other 409s, 400, 401, 404 and 503 are not retried and carry the server's words", async () => {
  const { wait } = recorder();
  for (const [status, error] of [[409, "too many active chats: archive or delete one first"], [409, "this message id was already used for a different message"], [400, "bad body"], [429, "You have reached your hourly limit. Try again in 12 minutes."], [401, "invalid token"], [404, "no such chat"], [503, "storage unavailable"]]) {
    const fetchFn = fakeFetch([jsonResponse(status, { error })]);
    await assert.rejects(send(fetchFn, { wait }), (e) => e instanceof ApiError && e.status === status && e.message === error && e.kind === "http");
    assert.equal(fetchFn.calls.length, 1, `${status} ${error}`);
  }
  await assert.rejects(send(fakeFetch([textResponse(502)]), { wait }), (e) => e.status === 502 && e.message === "error 502");
});

test("an `error` event from the server is shown and not retried", async () => {
  const { wait } = recorder();
  const fetchFn = fakeFetch([streamResponse(block("delta", { text: "x" }) + block("error", { error: "could not save the turn" }))]);
  await assert.rejects(send(fetchFn, { wait }), (e) => e.kind === "stream" && e.message === "could not save the turn");
  assert.equal(fetchFn.calls.length, 1);
  await assert.rejects(send(fakeFetch([streamResponse("event: delta\ndata: {broken\n\n")]), { wait }), (e) => e.kind === "stream");
});

test("stopping aborts the request and is not retried", async () => {
  const { wait } = recorder();
  const controller = new AbortController();
  const fetchFn = fakeFetch([(init) => new Promise((_, reject) => init.signal.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError"))))]);
  const pending = send(fetchFn, { wait, signal: controller.signal });
  controller.abort();
  await assert.rejects(pending, (e) => e.name === "AbortError");
  assert.equal(fetchFn.calls.length, 1);
});

test("the session calls use the right method, address and body", async () => {
  const fetchFn = fakeFetch([jsonResponse(200, { sessions: [], cursor: null })]);
  assert.deepEqual(await listSessions("T", { archived: true, cursor: "a b/c" }, { fetchFn, base: "https://api.test" }), { sessions: [], cursor: null });
  assert.equal(fetchFn.calls[0].url, "https://api.test/chat/sessions?archived=true&limit=50&cursor=a%20b%2Fc");
  assert.equal(fetchFn.calls[0].method, "GET");
  assert.equal(fetchFn.calls[0].headers.Authorization, "Bearer T");

  const one = fakeFetch([jsonResponse(200, { session: {}, turns: [] })]);
  await getSession("T", "a/b", {}, { fetchFn: one, base: "https://api.test" });
  assert.equal(one.calls[0].url, "https://api.test/chat/sessions/a%2Fb?limit=50");

  const patch = fakeFetch([jsonResponse(200, {})]);
  await renameSession("T", "s1", "New name", { fetchFn: patch, base: "https://api.test" });
  await setArchived("T", "s1", true, { fetchFn: patch, base: "https://api.test" });
  assert.deepEqual(patch.calls.map((c) => [c.method, c.url, c.parsed]), [
    ["PATCH", "https://api.test/chat/sessions/s1", { title: "New name" }],
    ["PATCH", "https://api.test/chat/sessions/s1", { archived: true }],
  ]);
  assert.equal(patch.calls[0].headers["Content-Type"], "application/json");

  const del = fakeFetch([jsonResponse(200, { deleted: true })]);
  assert.deepEqual(await deleteSession("T", "s1", { fetchFn: del, base: "https://api.test" }), { deleted: true });
  assert.equal(del.calls[0].method, "DELETE");
  assert.equal(del.calls[0].headers["Content-Type"], undefined);
});

test("session calls turn errors into ApiError", async () => {
  await assert.rejects(deleteSession("T", "x", { fetchFn: fakeFetch([jsonResponse(404, { error: "not found" })]), base: "https://api.test" }), (e) => e.status === 404 && e.message === "not found");
  await assert.rejects(listSessions("T", {}, { fetchFn: fakeFetch([new TypeError("down")]), base: "https://api.test" }), (e) => e.kind === "network");
  await assert.rejects(setArchived("T", "s", false, { fetchFn: fakeFetch([jsonResponse(409, { error: "too many active chats: archive or delete one first" })]), base: "https://api.test" }), (e) => e.status === 409);
});

// ---- My files (11.200): the list, the removal, and the upload with progress ----

test("the list of files is a GET of /files with the token, and errors become ApiError", async () => {
  const fetchFn = fakeFetch([jsonResponse(200, { files: [], counts: {} })]);
  assert.deepEqual(await getFiles("T", { fetchFn, base: "https://api.test" }), { files: [], counts: {} });
  assert.deepEqual([fetchFn.calls[0].method, fetchFn.calls[0].url, fetchFn.calls[0].headers.Authorization], ["GET", "https://api.test/files", "Bearer T"]);
  await assert.rejects(getFiles("T", { fetchFn: fakeFetch([jsonResponse(401, { error: "unknown token" })]), base: "https://api.test" }), (e) => e.status === 401);
  await assert.rejects(getFiles("T", { fetchFn: fakeFetch([jsonResponse(404, { error: "not found" })]), base: "https://api.test" }), (e) => e.status === 404 && e.message === "not found");
  await assert.rejects(getFiles("T", { fetchFn: fakeFetch([new TypeError("down")]), base: "https://api.test" }), (e) => e.kind === "network");
});

test("removing files posts upload:// addresses to /bookmarks/remove, 100 at a time, and adds up what was queued", async () => {
  const ids = Array.from({ length: 250 }, (_, n) => String(n).padStart(32, "0"));
  const fetchFn = fakeFetch([(init) => jsonResponse(202, { queued: JSON.parse(init.body).urls.length, ids: [] })]);
  assert.equal(await removeFiles("T", ids, { fetchFn, base: "https://api.test" }), 250);
  assert.deepEqual(fetchFn.calls.map((c) => [c.method, c.url, c.parsed.urls.length]), Array(3).fill(0).map((_, n) => ["POST", "https://api.test/bookmarks/remove", [100, 100, 50][n]]));
  assert.deepEqual(fetchFn.calls.flatMap((c) => c.parsed.urls), ids.map((id) => `upload://${id}`));
  assert.ok(fetchFn.calls.every((c) => c.headers.Authorization === "Bearer T" && c.headers["Content-Type"] === "application/json" && Object.keys(c.parsed).join() === "urls"));
  assert.equal(await removeFiles("T", [], { fetchFn, base: "https://api.test" }), 0);
  assert.equal(fetchFn.calls.length, 3);  // nothing to remove: no call
});

test("a removal that fails part-way throws, and the earlier groups are already sent", async () => {
  const ids = Array.from({ length: 150 }, (_, n) => String(n).padStart(32, "0"));
  const fetchFn = fakeFetch([jsonResponse(202, { queued: 100, ids: [] }), jsonResponse(500, { error: "internal error" })]);
  await assert.rejects(removeFiles("T", ids, { fetchFn, base: "https://api.test" }), (e) => e instanceof ApiError && e.status === 500);
  assert.equal(fetchFn.calls.length, 2);
  await assert.rejects(removeFiles("T", ids.slice(0, 1), { fetchFn: fakeFetch([new TypeError("down")]), base: "https://api.test" }), (e) => e.kind === "network");
});

/** An XMLHttpRequest stand-in: records what was set and sent, and lets the test play the server's answer. */
class FakeXhr {
  constructor() { this.headers = {}; this.upload = {}; this.aborted = false; this.sent = undefined; }
  open(method, url) { this.method = method; this.url = url; }
  setRequestHeader(name, value) { this.headers[name] = value; }
  send(body) { this.sent = body; }
  abort() { this.aborted = true; }
  answer(status, text) { this.status = status; this.responseText = text; this.onload(); }
  progress(loaded, total, lengthComputable = true) { this.upload.onprogress({ lengthComputable, loaded, total }); }
}

function upload(file = { name: "Report.pdf", size: 10 }, options = {}) {
  const xhr = new FakeXhr();
  const done = uploadFile("T", file, { base: "https://api.test", makeRequest: () => xhr, ...options });
  return { xhr, done };
}

test("an upload is a POST of the raw file to /upload with the token, the PDF type and the name, percent-encoded, in a header", async () => {
  const file = { name: "Résumé <b>.pdf", size: 10 };
  const { xhr, done } = upload(file);
  assert.deepEqual([xhr.method, xhr.url], ["POST", "https://api.test/upload"]);
  assert.deepEqual(xhr.headers, { Authorization: "Bearer T", "Content-Type": "application/pdf", "X-File-Name": encodeURIComponent("Résumé <b>.pdf") });
  assert.equal(xhr.sent, file);  // the file itself, not a form and not JSON
  xhr.answer(201, JSON.stringify({ id: "a".repeat(32) }));
  assert.deepEqual(await done, { id: "a".repeat(32) });
});

test("a long name is cut for the header so that it cannot be cut by the server in the middle of a character", async () => {
  const name = `${"日".repeat(300)}.pdf`;
  const { xhr, done } = upload({ name, size: 1 });
  const sent = xhr.headers["X-File-Name"];
  assert.ok(sent.length < 1500, `${sent.length}`);
  assert.equal(decodeURIComponent(sent), `${"日".repeat(119)}\u2026`);
  xhr.answer(201, JSON.stringify({ id: "b".repeat(32) }));
  await done;
  const short = upload({ name: "😀".repeat(200), size: 1 });  // characters outside the basic plane are not cut in half
  assert.equal(Array.from(decodeURIComponent(short.xhr.headers["X-File-Name"])).length, 120);
  short.xhr.answer(201, JSON.stringify({ id: "c".repeat(32) }));
  await short.done;
});

test("progress is reported while the file goes up, and only when the browser knows the total", async () => {
  const seen = [];
  const { xhr, done } = upload({ name: "a.pdf", size: 1 }, { onProgress: (loaded, total) => seen.push([loaded, total]) });
  xhr.progress(10, 100);
  xhr.progress(50, 100, false);
  xhr.progress(100, 100);
  xhr.answer(201, JSON.stringify({ id: "a".repeat(32) }));
  await done;
  assert.deepEqual(seen, [[10, 100], [100, 100]]);
});

test("the server's refusals reach the page with their own words and status", async () => {
  for (const [status, body, message] of [
    [400, { error: "only PDF files are accepted" }, "only PDF files are accepted"], [401, { error: "unknown token" }, "unknown token"],
    [409, { error: "you have 200 files, the most there can be: delete some first" }, "you have 200 files, the most there can be: delete some first"],
    [413, { error: "request too large" }, "request too large"], [500, { error: "internal error" }, "internal error"], [503, { error: "login check unavailable" }, "login check unavailable"],
  ]) {
    const { xhr, done } = upload();
    xhr.answer(status, JSON.stringify(body));
    await assert.rejects(done, (e) => e instanceof ApiError && e.status === status && e.message === message && e.kind === "http");
  }
});

test("an answer that is not what the server sends is an error and never a success", async () => {
  for (const [status, text, message] of [[502, "<html>Bad gateway</html>", "error 502"], [201, "not json", "error 201"], [200, JSON.stringify({ ok: true }), "error 200"],
    [201, JSON.stringify({ id: 5 }), "error 201"], [403, JSON.stringify({ error: 7 }), "error 403"], [201, "", "error 201"]]) {
    const { xhr, done } = upload();
    xhr.answer(status, text);
    await assert.rejects(done, (e) => e instanceof ApiError && e.message === message, `${status} ${text}`);
  }
});

test("no connection, or a timeout, is a network error with status 0", async () => {
  const lost = upload();
  lost.xhr.onerror();
  await assert.rejects(lost.done, (e) => e instanceof ApiError && e.status === 0 && e.kind === "network" && e.message === "could not reach the server");
  const slow = upload();
  slow.xhr.ontimeout();
  await assert.rejects(slow.done, (e) => e.status === 0 && e.kind === "network");
});

test("stopping aborts the request and rejects with AbortError; a signal that is already stopped sends nothing", async () => {
  const controller = new AbortController();
  const { xhr, done } = upload({ name: "a.pdf", size: 1 }, { signal: controller.signal });
  controller.abort();
  await assert.rejects(done, (e) => e.name === "AbortError");
  assert.equal(xhr.aborted, true);
  const already = new AbortController();
  already.abort();
  let made = 0;
  await assert.rejects(uploadFile("T", { name: "a.pdf" }, { signal: already.signal, makeRequest: () => { made += 1; return new FakeXhr(); } }), (e) => e.name === "AbortError");
  assert.equal(made, 0);
});

test("a name that is missing is sent as an empty header, never as the word undefined", async () => {
  const { xhr, done } = upload({ size: 1 });
  assert.equal(xhr.headers["X-File-Name"], "");
  xhr.answer(201, JSON.stringify({ id: "d".repeat(32) }));
  await done;
});

// ---- removing bookmarks from the knowledge base (11.202) ----

test("removing bookmarks posts the addresses with keep_removed, 100 at a time, and adds up what was queued", async () => {
  const urls = Array.from({ length: 230 }, (_, n) => `https://a.example/${n}`);
  const fetchFn = fakeFetch([(init) => jsonResponse(202, { queued: JSON.parse(init.body).urls.length, ids: [] })]);
  assert.equal(await removePages("T", urls, { fetchFn, base: "https://api.test" }), 230);
  assert.deepEqual(fetchFn.calls.map((c) => [c.method, c.url, c.parsed.urls.length]), [["POST", "https://api.test/bookmarks/remove", 100], ["POST", "https://api.test/bookmarks/remove", 100], ["POST", "https://api.test/bookmarks/remove", 30]]);
  assert.deepEqual(fetchFn.calls.flatMap((c) => c.parsed.urls), urls);
  assert.ok(fetchFn.calls.every((c) => c.parsed.keep_removed === true && Object.keys(c.parsed).sort().join() === "keep_removed,urls" && c.headers.Authorization === "Bearer T"));
  assert.equal(await removePages("T", [], { fetchFn, base: "https://api.test" }), 0);
  assert.equal(fetchFn.calls.length, 3);
});

test("a bookmark removal that fails says what the server said, and a lost connection is a network error", async () => {
  await assert.rejects(removePages("T", ["https://a.example/"], { fetchFn: fakeFetch([jsonResponse(500, { error: "internal error" })]), base: "https://api.test" }), (e) => e.status === 500 && e.message === "internal error");
  await assert.rejects(removePages("T", ["https://a.example/"], { fetchFn: fakeFetch([jsonResponse(401, { error: "unknown token" })]), base: "https://api.test" }), (e) => e.status === 401);
  await assert.rejects(removePages("T", ["https://a.example/"], { fetchFn: fakeFetch([new TypeError("down")]), base: "https://api.test" }), (e) => e.kind === "network");
});
