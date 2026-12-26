// stream.js: the event stream of POST /chat, cut at every possible place.
import assert from "node:assert/strict";
import test from "node:test";
import { SseParser, readEvents } from "../stream.js";

const SAMPLE =
  ': keep-alive\n\n' +
  'event: meta\ndata: {"turn":1,"searched":true}\n\n' +
  'event: delta\ndata: {"text":"Hello **wor"}\n\n' +
  ': keep-alive\n\n' +
  'event: delta\ndata: {"text":"ld** 日本語 😀\\n- a"}\n\n' +
  'event: done\ndata: {"session_id":"s1","turn":1,"answer":"Hello **world**","searched":true,"cached":false,"sources":[{"url":"https://e.com/a","title":"A"}],"confidence":"low"}\n\n';
const EXPECTED = [
  { event: "meta", data: { turn: 1, searched: true } },
  { event: "delta", data: { text: "Hello **wor" } },
  { event: "delta", data: { text: "ld** 日本語 😀\n- a" } },
  { event: "done", data: { session_id: "s1", turn: 1, answer: "Hello **world**", searched: true, cached: false, sources: [{ url: "https://e.com/a", title: "A" }], confidence: "low" } },
];

function parseAll(chunks) {
  const parser = new SseParser();
  return chunks.flatMap((chunk) => parser.feed(chunk));
}

test("a whole stream gives its events; keep-alive comments are ignored", () => {
  assert.deepEqual(parseAll([SAMPLE]), EXPECTED);
});

test("the same events come out wherever the stream is cut", () => {
  for (let cut = 0; cut <= SAMPLE.length; cut++) assert.deepEqual(parseAll([SAMPLE.slice(0, cut), SAMPLE.slice(cut)]), EXPECTED, `cut at ${cut}`);
  assert.deepEqual(parseAll([...SAMPLE]), EXPECTED);  // one character at a time
});

test("carriage returns (CRLF) work, also when \\r and \\n arrive in different pieces", () => {
  const crlf = SAMPLE.replace(/\n/g, "\r\n");
  assert.deepEqual(parseAll([crlf]), EXPECTED);
  for (let cut = 0; cut <= crlf.length; cut += 3) assert.deepEqual(parseAll([crlf.slice(0, cut), crlf.slice(cut)]), EXPECTED, `cut at ${cut}`);
});

test("data on several lines is joined; unknown fields and a missing space are fine; a block with no data is skipped", () => {
  assert.deepEqual(parseAll(['event: delta\ndata: {"text":\ndata: "a"}\n\n']), [{ event: "delta", data: { text: "a" } }]);
  assert.deepEqual(parseAll(['id: 7\nretry: 100\nevent:delta\ndata:{"text":"b"}\n\n']), [{ event: "delta", data: { text: "b" } }]);
  assert.deepEqual(parseAll(["event: meta\n\n"]), []);
  assert.deepEqual(parseAll(['data: {"x":1}\n\n']), [{ event: "message", data: { x: 1 } }]);
});

test("data that is not JSON becomes an invalid event, and the stream goes on", () => {
  assert.deepEqual(parseAll(["event: delta\ndata: {broken\n\n", 'event: delta\ndata: {"text":"ok"}\n\n']),
    [{ event: "invalid", data: "{broken" }, { event: "delta", data: { text: "ok" } }]);
});

test("an unfinished block waits for its end and is never delivered half", () => {
  const parser = new SseParser();
  assert.deepEqual(parser.feed('event: delta\ndata: {"text":"a"}\n'), []);
  assert.deepEqual(parser.feed("\n"), [{ event: "delta", data: { text: "a" } }]);
});

function streamOf(chunks) {
  return new ReadableStream({ start(controller) { for (const chunk of chunks) controller.enqueue(chunk); controller.close(); } });
}

test("readEvents reads bytes, even when a character is cut between two chunks", async () => {
  const bytes = new TextEncoder().encode(SAMPLE);
  for (const size of [1, 2, 3, 5, 64]) {
    const chunks = [];
    for (let at = 0; at < bytes.length; at += size) chunks.push(bytes.slice(at, at + size));
    const seen = [];
    await readEvents(streamOf(chunks), { meta: (d) => seen.push(["meta", d]), delta: (d) => seen.push(["delta", d]), done: (d) => seen.push(["done", d]) });
    assert.deepEqual(seen, EXPECTED.map(({ event, data }) => [event, data]), `chunks of ${size} bytes`);
  }
});

test("readEvents ignores an event nobody listens for, and rejects when the connection breaks", async () => {
  await readEvents(streamOf([SAMPLE]), {});
  let sent = false;  // the first read gets a block, the second read fails
  const broken = new ReadableStream({ pull(controller) { if (sent) controller.error(new TypeError("network error")); else { sent = true; controller.enqueue('event: delta\ndata: {"text":"a"}\n\n'); } } });
  const seen = [];
  await assert.rejects(readEvents(broken, { delta: (d) => seen.push(d) }), TypeError);
  assert.deepEqual(seen, [{ text: "a" }]);
});
