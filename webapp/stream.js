// Reads the server-sent events of POST /chat (docs/chat_client.md). A browser EventSource cannot send the token or a body, so the reply is read
// with fetch and cut into events here. Chunks may end anywhere: in the middle of a line, between "\r" and "\n", between two blocks.

export class SseParser {
  constructor() {
    this.buffer = "";
  }

  /** Feed the next piece of text; returns the events completed by it: {event, data} (data parsed from JSON) or {event: "invalid", data: raw}. */
  feed(chunk) {
    this.buffer = (this.buffer + chunk).replace(/\r\n/g, "\n").replace(/\r(?!$)/g, "\n");
    const events = [];
    for (let end; (end = this.buffer.indexOf("\n\n")) >= 0;) {
      const block = this.buffer.slice(0, end);
      this.buffer = this.buffer.slice(end + 2);
      const event = parseBlock(block);
      if (event) events.push(event);
    }
    return events;
  }
}

function parseBlock(block) {
  let name = "message";
  const data = [];
  for (const line of block.split("\n")) {
    if (line === "" || line.startsWith(":")) continue;  // a keep-alive comment
    const colon = line.indexOf(":");
    const field = colon < 0 ? line : line.slice(0, colon);
    const value = colon < 0 ? "" : line.slice(colon + 1).replace(/^ /, "");
    if (field === "event") name = value;
    else if (field === "data") data.push(value);
  }
  if (!data.length) return null;  // only comments, or an event without data
  const raw = data.join("\n");
  try {
    return { event: name, data: JSON.parse(raw) };
  } catch {
    return { event: "invalid", data: raw };
  }
}

/**
 * Read a fetch response body to its end, calling `on[event](data)` for each event. `body` is a ReadableStream of bytes (response.body) or
 * of text (tests). Resolves when the stream ends; a broken connection rejects.
 */
export async function readEvents(body, on) {
  const parser = new SseParser();
  const decoder = new TextDecoder();
  const reader = body.getReader();
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    const text = typeof value === "string" ? value : decoder.decode(value, { stream: true });
    for (const { event, data } of parser.feed(text)) on[event]?.(data);
  }
}
