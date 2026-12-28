# Chat API for a browser client

Base address `https://api.bookmarkqa.com`. Every request carries `Authorization: Bearer <Cognito token>`. A page on another origin works only if its origin is in
the service's `INDEXER_CORS_ORIGINS` (exact `https://host[:port]`; no cookies are used, so do not send credentials). Details: crawler_architecture.md 11.146, 11.147.

## Send a message: `POST /chat`

Body `{"message": "...", "session_id": "...", "message_id": "..."}`: the message is 1 to 2,000 characters; leave out `session_id` to start a chat (the first
message of a chat answers like `/query`). **Send a new `message_id` with every message the user sends** (a UUID, or 8 to 64 of `A-Z a-z 0-9 _ -`) and reuse it
only when you send that same message again after a timeout or a lost connection: if the first try was stored, the server does not answer again, it replays the
stored answer (`delta` once, then `done` with `"replayed": true`); the same id with different text is a 409; ids are remembered for 24 hours. A try that was
cut off before `done` stored nothing, so resending it simply runs it. A 409 "still answering" on a resend means the first try is still running: wait a moment and
resend with the same id. Nothing else is accepted.

**Before the stream** a failure is an ordinary JSON reply: 400 bad body, 401 bad token, 404 unknown session, 409 `{"error"}` (ten active chats, or the chat is
still answering your last message), 503 storage unavailable. **Otherwise** `200 text/event-stream`:

| event | data | what to do |
|---|---|---|
| `meta` | `{"turn", "searched"}` | the router has decided: show "searching your pages" when `searched` is true |
| `delta` | `{"text"}` | append to the answer (a cached answer arrives as one piece) |
| `done` | `{"session_id", "turn", "answer", "searched", "cached", "sources", "confidence"?, "replayed"?}` | the turn is stored: replace the text with `answer`, keep `session_id`, show `sources` (empty when `searched` is false; `confidence` only when it searched; `"low"` = say the pages hold little on this) |
| `error` | `{"error": "internal error" \| "conflict" \| "could not save the turn"}` | the stream ends and nothing was stored: show it, let the user resend |

**Chat title.** A new chat starts with its first message as the title. After the first answer, once `done` has been sent, the server asks a small model for a short title and, if it succeeds and the chat was not renamed meanwhile, stores it and sends one more event: `title` with `{"session_id", "title"}`. A client that reads the stream to its end and then reloads the chat list needs nothing else; a failed call sends no event and the first-message title stays.

**Links in the answer.** While the answer streams, a page the answer points to shows as a bare number such as `[2]`. The `answer` in `done` has those numbers as Markdown links, `[2](https://page-address)`: replace the streamed text with it and render it as Markdown (allow http and https only, open links in a new tab with `rel="noopener noreferrer nofollow"`). Number *n* is the *n*-th distinct page in `sources`, so number the Sources list in order of first appearance of each `url`. The model never sees or writes an address: the server makes the links, and a number that is not a page of that answer is removed. A turn that did not search has `sources: []` but its answer can still carry links to the pages it was answered from.

Lines starting with `:` are keep-alive comments (every 15 s while the server is working): ignore them. A browser cannot use `EventSource` here (it cannot send the
token or a POST body): read the response with `fetch`. Aborting the request (`AbortController`) stops the work and stores nothing.

```js
async function sendMessage(message, messageId, sessionId, token, on) {   // on = {meta, delta, done, error}
  const controller = new AbortController();
  const response = await fetch("https://api.bookmarkqa.com/chat", {
    method: "POST",
    headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json" },
    body: JSON.stringify({ message, message_id: messageId, ...(sessionId ? { session_id: sessionId } : {}) }),   // messageId = crypto.randomUUID(), once per message the user sends
    signal: controller.signal,
  });
  if (!response.ok) throw Object.assign(new Error((await response.json()).error), { status: response.status });
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += value;
    let end;
    while ((end = buffer.indexOf("\n\n")) >= 0) {
      const block = buffer.slice(0, end); buffer = buffer.slice(end + 2);
      const name = /^event: (.*)$/m.exec(block)?.[1], data = /^data: (.*)$/m.exec(block)?.[1];
      if (name && data) on[name]?.(JSON.parse(data));          // a block with only a ": keep-alive" line has neither
    }
  }
  return controller;   // call controller.abort() earlier (keep it before awaiting) to stop
}
```

## Sessions

- `GET /chat/sessions?archived=false&limit=20&cursor=` newest first, 1 to 50: `{"sessions": [{session_id, title, archived, pinned, turn_count, created_at, updated_at}], "cursor"}`. The active list starts with all the pinned chats (`pinned: true`, newest first) on the first page, so that page can hold more than `limit`; pages after it (with a cursor) hold unpinned chats only.
- `GET /chat/sessions/{id}?limit=50&cursor=` the turns, oldest first: `{"session", "turns": [{turn, created_at, user_message, standalone_question, answer, searched, abstained, sources, confidence?}], "cursor"}`.
- `PATCH /chat/sessions/{id}` `{"title"?, "archived"?, "pinned"?}`: 200 with the session; 409 if un-archiving would make eleven active chats; 400 for pinning an archived chat (archiving a chat unpins it; `{"archived": false, "pinned": true}` does both, in that order).
- `DELETE /chat/sessions/{id}`: 200 `{"deleted": true}`, 404 if there is none. Another user's session is always a 404.
- A session nobody writes to for 180 days is deleted; the 20 newest turns stay until then, older turns after 30 days.

## Limits (429)

Every account has a token budget for chat and queries together: **100,000 tokens an hour and 600,000 a day** (about 28 messages an hour). Each window starts with the account's first message after the previous window ended. Over a budget the answer is `429` before anything is streamed: header `Retry-After` (seconds) and body `{"error": "You have reached your hourly limit. Try again in 12 minutes.", "retry_after": 720, "resets_at": 1766750400}`; show the `error` text, do not resend automatically. A resend of a message that was already stored (same `message_id`) is never charged. `Retry-After` is readable from another origin. Details: crawler_architecture.md 11.211, 11.212.


## Usage: `GET /usage`

Token needed. How much of each limit the account has used and when each window renews; it only reads, it never charges and never starts a window.

```
{"now": 1800000000,
 "meters": {"tokens":  {"hour": {"used": 42000, "limit": 100000, "resets_at": 1800002460}, "day": {"used": 180000, "limit": 600000, "resets_at": 1800068400}},
            "jobs":    {"hour": {...}, "day": {...}},
            "uploads": {"hour": {...}}}}
```

`tokens` is what chats and `/query` use (router, title and answer tokens, input and output), `jobs` is one per address sent to `/bookmarks` or `/bookmarks/remove`, `uploads` one per uploaded file. A window with no limit is left out. `resets_at` (seconds since 1970) is `null` while no window is running (nothing used in it yet, or the last one ended), and then `used` is 0. Use `now` (the server's clock) for "renews in N minutes", not the device clock. 401 without a valid token; 503 `{"error": "usage unavailable"}` when the counters cannot be read (hide the bars); 404 when the deployment has no limits.

## Scroll-to-latest button
A round arrow-down button (`#jump-down`, inside the message bar's form, placed just above it) shows when an open chat is scrolled more than 80 px away from its bottom (the same threshold the streaming auto-follow uses). It never shows on the welcome page, and it is hidden with the message bar on the My bookmarks and My files screens. Clicking it scrolls smoothly to the bottom (instantly with reduced motion); the auto-follow of a streaming answer then works again. Checked again on scroll, resize and any change of the chat's content (`wireJumpButton` in `app.js`).

## Browsers
The page uses only standard web features and no framework. Minimum versions (set by `light-dark()` colours and `:has()`): **Chrome 123, Firefox 121, Safari 17.5** (the heading's `text-wrap: balance` is cosmetic). The browser tests (`tests/test_e2e_chat_ui.py`, `tests/test_e2e_files.py`) run in Chrome by default; `E2E_BROWSER=firefox` or `E2E_BROWSER=webkit` (Playwright's build of Safari's engine, not Safari itself) runs the same tests there; install once with `uv run playwright install firefox webkit`. Known differences: WebKit cannot read the clipboard back to a script (the Copy test checks only the tick there), and it leaves hidden files out of a picked folder (a folder of only `.DS_Store` gives no change event, so no message); Firefox has no mobile emulation (the phone tests use a narrow touch window).
