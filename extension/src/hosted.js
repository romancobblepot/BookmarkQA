// Hosted mode (crawler_architecture.md 11.168): the extension keeps the addresses the API has accepted and sends only the difference.
// No Chrome APIs here, so it can be tested. Chrome's storage and the network are passed in.
//
//   new address     -> POST /bookmarks         {"bookmarks": [{url, title, folder, date_added, date_last_used}]}   (100 at a time)
//   missing address -> POST /bookmarks/remove  {"urls": [...]}                                                      (100 at a time)
//
// Only these five fields leave the browser. A change of title or folder sends nothing.

import { checkServerUrl, listBookmarks } from "./lib.js";
import { buildOutline, hashOutline, isPermanent, OUTLINE_TRIES, outlineDue, outlinePaused } from "./outline.js";

export const BATCH = 100; // the API takes 1 to 100 a request
export const REQUESTS_PER_TICK = 3; // a first run of 2,000 bookmarks takes about 7 minutes and never nears Chrome's 30 s limit
export const TICK_MS = 20_000; // no new request after this long in one check
export const SPLIT_CAP = 30; // extra requests one check may spend finding a refused address
export const WARN_ABOVE = 50_000; // addresses remembered: about 100 bytes each, 10 MB of storage in all
export const LIMITS = { url: 2048, title: 500, folder: 1000 };
const REPLY_TIMEOUT_MS = 25_000;
export const RECONCILE_EVERY_MS = 24 * 3600_000; // ask the server which pages it holds once a day (11.175)
export const QUIET_MS = 10 * 60_000; // ... and only when nothing was sent for this long: a page queued but not indexed yet would look missing

/** An address as the index stores it: the same cleaning as `clean_url` in indexer/pinecone_store.py (query parameters `utm_*` and `ck_subscriber_id` removed,
 * the scheme in lower case when the query was touched, an empty query or fragment dropped). One table of cases is tested in both languages (11.175). */
export function cleanUrl(address) {
  const hash = address.indexOf("#");
  const beforeHash = hash < 0 ? address : address.slice(0, hash);
  const fragment = hash < 0 ? "" : address.slice(hash + 1);
  const mark = beforeHash.indexOf("?");
  if (mark < 0 || mark === beforeHash.length - 1) return address;
  const kept = beforeHash.slice(mark + 1).split("&").filter((pair) => {
    const name = pair.split("=")[0];
    return !(name.startsWith("utm_") || name === "ck_subscriber_id");
  });
  const base = beforeHash.slice(0, mark).replace(/^[A-Za-z][A-Za-z0-9+.-]*:/, (scheme) => scheme.toLowerCase());
  const query = kept.join("&");
  return base + (query ? `?${query}` : "") + (fragment ? `#${fragment}` : "");
}

const clip = (text, limit) => (typeof text === "string" ? Array.from(text).slice(0, limit).join("") : "");

/** The five fields the API accepts, or null for an address it would refuse (spaces or control characters, too long, not http(s), a user name or password). */
export function toJob(bookmark) {
  const url = bookmark?.url;
  if (typeof url !== "string" || !url || Array.from(url).length > LIMITS.url || /[\s\x00-\x1f\x7f]/.test(url)) return null;
  const parsed = URL.parse(url);
  if (!parsed || !["http:", "https:"].includes(parsed.protocol) || !parsed.hostname || parsed.username || parsed.password) return null;
  return {
    url,
    title: clip(bookmark.title, LIMITS.title),
    folder: clip(bookmark.folder, LIMITS.folder),
    date_added: bookmark.date_added ?? null,
    date_last_used: bookmark.date_last_used ?? null,
  };
}

/** The saved state from whatever storage returned. */
/** The two lines under "Last check" in the popup: how many addresses were sent so far, then what the last check did. `ago` is the time since it ("1 min ago"). */
export function lastCheckText(sentCount, last, ago) {
  return `${sentCount} addresses sent so far.\nLast check ${ago}: ${last.added} new added, ${last.waiting} new waiting, ${last.removed} removed, ${last.refused} not accepted, ${last.held} held.`;
}

export function readState(raw) {
  const list = (value) => (Array.isArray(value) ? value.filter((item) => typeof item === "string") : []);
  const time = (value) => (Number.isFinite(value) ? value : null);
  return {
    sent: list(raw?.sent), kept: list(raw?.kept), held: list(raw?.held), confirmed: list(raw?.confirmed), refused: list(raw?.refused), last: raw?.last ?? null,
    removed: list(raw?.removed), // addresses (cleaned) the person removed in the web app: not sent, not retried (11.202)
    reconciled_at: time(raw?.reconciled_at), activity_at: time(raw?.activity_at), // epoch ms of the last comparison with the server, and of the last accepted request
    outline_hash: typeof raw?.outline_hash === "string" ? raw.outline_hash : null, outline_at: time(raw?.outline_at), outline_try_at: time(raw?.outline_try_at), // the outline last accepted (outline.js)
    outline_fail_hash: typeof raw?.outline_fail_hash === "string" ? raw.outline_fail_hash : null, // the list refused for good, how often, and what the server said (11.229)
    outline_fail_count: Number.isInteger(raw?.outline_fail_count) ? raw.outline_fail_count : 0,
    outline_fail_message: typeof raw?.outline_fail_message === "string" ? raw.outline_fail_message : null,
  };
}

/** The addresses the person removed in the web app, from the server's list (cleaned); an older server that does not say keeps what was known. */
function removedOf(listing, state) {
  return Array.isArray(listing.removed) ? [...new Set(listing.removed.map(cleanUrl))].sort() : state.removed;
}

/** Delete them / Keep them for the held addresses (the popup asks, the background applies it at its next check). */
export function answerHeld(state, answer) {
  const held = new Set(state.held);
  if (answer === "confirm") return { ...state, held: [], confirmed: [...new Set([...state.confirmed, ...held])] };
  if (answer === "cancel") return { ...state, held: [], kept: [...new Set([...state.kept, ...held])], sent: state.sent.filter((url) => !held.has(url)) };
  return state;
}

/** What to send: additions, removals, and the addresses to hold. Pure. A bookmark the person removed in the web app (`state.removed`, 11.202) is never added; when it is
 * no longer in the browser a removal is sent for it (the server then forgets the removal, so bookmarking the page again indexes it). */
export function planSync(jobs, state) {
  const current = new Map(jobs.map((job) => [job.url, job]));
  const sent = new Set(state.sent);
  const kept = new Set(state.kept);
  for (const url of [...kept]) {
    if (current.has(url)) { // bookmarked again: it is on the server already and is tracked normally from now on
      kept.delete(url);
      sent.add(url);
    }
  }
  const refused = new Set(state.refused.filter((url) => current.has(url)));
  const confirmed = new Set(state.confirmed);
  const held = new Set(state.held);
  const missing = [...sent].filter((url) => !current.has(url)).sort();
  const confirmedNow = missing.filter((url) => confirmed.has(url));
  const rest = missing.filter((url) => !confirmed.has(url));
  const hold = rest.length > sent.size / 2 || rest.some((url) => held.has(url)); // more than half of what is stored, or any held address still missing
  const removed = new Set(state.removed);
  const here = new Set(jobs.map((job) => cleanUrl(job.url)));
  const forgotten = [...removed].filter((url) => !here.has(url)); // removed in the web app, and the bookmark is gone from the browser too
  return {
    sent, kept, refused, confirmed: new Set(confirmedNow), removed,
    held: hold ? rest : [],
    additions: jobs.filter((job) => !sent.has(job.url) && !refused.has(job.url) && !removed.has(cleanUrl(job.url))),
    removals: [...new Set([...(hold ? confirmedNow : missing), ...forgotten])],
  };
}

/** Compare the browser with the server's list of pages (11.174, 11.175). Pure.
 * - on both sides: marked as already sent (no re-send after a lost memory);
 * - only in the browser: left alone, so the normal plan sends it;
 * - only on the server (not `upload://`, not kept, not remembered, not already confirmed): remembered and put in `held`, which always asks the user,
 *   however few: the extension cannot know the page was not indexed some other way. Not done when the list is `truncated` (it may be incomplete). */
export function reconcile(jobs, state, listing, now) {
  const onServer = new Set(listing.urls);
  const browser = new Set(jobs.map((job) => cleanUrl(job.url)));
  const sent = new Set(state.sent);
  let matched = 0;
  for (const job of jobs) {
    if (onServer.has(cleanUrl(job.url)) && !sent.has(job.url)) {
      sent.add(job.url);
      matched += 1;
    }
  }
  const known = new Set([...sent, ...state.kept, ...state.confirmed].map(cleanUrl));
  const extras = listing.truncated ? [] : [...onServer].filter((url) => !url.startsWith("upload://") && !browser.has(url) && !known.has(url)).sort();
  for (const url of extras) sent.add(url);
  const removed = removedOf(listing, state);
  return {
    state: { ...state, sent: [...sent].sort(), held: [...new Set([...state.held, ...extras])].sort(), reconciled_at: now, removed },
    info: { status: "done", matched, held: extras.length, truncated: listing.truncated, removed: removed.length },
  };
}

/** "Retry pages not indexed" (11.197 B6). Pure. The browser's bookmarks that are not among the server's pages are taken out of the memory of what was sent, so the
 * normal plan sends them again (100 at a time, like any addition); a page that was queued twice is harmless (the index writes each chunk once). Not done when the
 * list is `truncated`: a page missing from a list that was cut off may be there. Nothing is deleted, and addresses the API refused stay refused. */
export function retryMissing(jobs, state, listing) {
  if (listing.truncated) return { state, info: { status: "failed", error: "the server's list of pages was cut off, so it cannot be told which are missing" } };
  const onServer = new Set(listing.urls);
  const removed = removedOf(listing, state);
  const skip = new Set(removed); // removed in the web app: not missing, never sent again (11.202)
  const missing = new Set(jobs.filter((job) => !onServer.has(cleanUrl(job.url)) && !skip.has(cleanUrl(job.url))).map((job) => job.url));
  const sent = state.sent.filter((url) => !missing.has(url));
  return { state: { ...state, sent, removed }, info: { status: "retry", missing: missing.size, resent: state.sent.length - sent.length } };
}

/** Whether to ask the server now, and if not, why (the reason is told only to someone who pressed the button). */
export function reconcileDue(state, now, forced) {
  if (state.last?.waiting > 0) return { due: false, reason: "some bookmarks are still waiting to be sent" };
  if (state.activity_at !== null && now - state.activity_at < QUIET_MS) return { due: false, reason: "something was sent less than 10 minutes ago" };
  if (!forced && state.reconciled_at !== null && now - state.reconciled_at < RECONCILE_EVERY_MS) return { due: false, reason: "" };
  return { due: true };
}

/** One check: plan, then send what the budget allows, saving after every accepted batch. Returns the counts; a failure is in `error`, the progress is kept. */
export async function runTick({ bookmarks, state, post, save, clock = Date.now, extra = {}, probe = null }) {
  const started = clock();
  const jobs = [];
  const invalid = [];
  for (const bookmark of bookmarks) {
    const job = toJob(bookmark);
    if (job) jobs.push(job);
    else if (typeof bookmark?.url === "string") invalid.push(bookmark.url);
  }
  const plan = planSync(jobs, state);
  for (const url of invalid) plan.refused.add(url);
  const counts = { added: 0, removed: 0 };
  let last = state.last;
  let activity = state.activity_at;
  let requests = 0;
  let splits = 0;
  let doorOpen = false; // a 403 is the WAF refusing a request's text, or an address or rate block: one harmless request tells which, once a check (11.229)

  const persist = () => save({
    sent: [...plan.sent].sort(), kept: [...plan.kept].sort(), held: plan.held, confirmed: [...plan.confirmed].sort(), refused: [...plan.refused].sort(), removed: [...plan.removed].sort(), last,
    reconciled_at: state.reconciled_at, activity_at: activity,
    outline_hash: state.outline_hash, outline_at: state.outline_at, outline_try_at: state.outline_try_at,
    outline_fail_hash: state.outline_fail_hash, outline_fail_count: state.outline_fail_count, outline_fail_message: state.outline_fail_message,
  });

  async function attempt(path, field, batch, accepted, rejected) {
    try {
      await post(path, { [field]: batch });
      accepted(batch);
      activity = clock();
      await persist();
    } catch (error) {
      if (error.status === 403 && probe && !doorOpen) { // the same login on a harmless request: if that is refused too, nothing is the page's fault
        try { await probe(); doorOpen = true; } catch { throw error; }
      }
      if (error.status !== 400 && !(error.status === 403 && doorOpen)) throw error;
      if (batch.length === 1) { // the API's message never repeats the content, so the bad address is found by halving
        rejected(batch[0]);
        return persist();
      }
      if (splits + 2 > SPLIT_CAP) throw new Error("too many refused requests in one check");
      splits += 2;
      const middle = batch.length >> 1;
      await attempt(path, field, batch.slice(0, middle), accepted, rejected);
      await attempt(path, field, batch.slice(middle), accepted, rejected);
    }
  }

  async function deliver(path, field, items, accepted, rejected) {
    let rest = items;
    while (rest.length && requests < REQUESTS_PER_TICK && clock() - started <= TICK_MS) {
      requests += 1;
      await attempt(path, field, rest.slice(0, BATCH), accepted, rejected);
      rest = rest.slice(BATCH);
    }
    return rest.length;
  }

  let waiting = 0;
  let error = null;
  try {
    await persist(); // the held list is saved before anything is sent, so the popup shows it even if the first request fails
    waiting += await deliver("/bookmarks", "bookmarks", plan.additions,
      (batch) => { counts.added += batch.length; for (const job of batch) plan.sent.add(job.url); },
      (job) => plan.refused.add(job.url));
    waiting += await deliver("/bookmarks/remove", "urls", plan.removals,
      (batch) => { counts.removed += batch.length; for (const url of batch) { plan.sent.delete(url); plan.confirmed.delete(url); plan.removed.delete(cleanUrl(url)); } },
      (url) => { plan.sent.delete(url); plan.confirmed.delete(url); plan.removed.delete(cleanUrl(url)); }); // an address the API refuses was never accepted: nothing to remove
  } catch (failure) {
    error = failure.message;
    waiting = plan.additions.length + plan.removals.length - counts.added - counts.removed;
  }
  const summary = {
    ...counts, waiting: Math.max(waiting, 0), refused: plan.refused.size, held: plan.held.length,
    ...(plan.sent.size > WARN_ABOVE ? { warn: `${plan.sent.size} addresses are remembered; the browser's storage may run out above ${WARN_ABOVE}` } : {}),
    ...(error ? { error } : {}),
    ...extra,
  };
  last = { at: new Date(clock()).toISOString(), ...summary };
  await persist();
  return summary;
}

/** The request function for the hosted API: the same Bearer header as `poster`, but a failure carries its status (a 400 is told from a 401). */
export function hostedPoster({ server_url, token }, fetchImpl = fetch) {
  return async (path, body) => {
    const url = server_url.replace(/\/+$/, "") + path;
    checkServerUrl(url);
    const response = await fetchImpl(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(REPLY_TIMEOUT_MS),
    });
    if (!response.ok) {
      let said = "";
      if (response.status === 429) { // the account's hourly or daily budget is used up (11.211): the server says when it ends, and the rest waits for a later check
        try { said = (await response.json())?.error; } catch { said = ""; }
      }
      throw Object.assign(new Error(typeof said === "string" && said ? said : `server answered ${response.status}`), { status: response.status });
    }
    return response.json();
  };
}

/** `GET /pages`: the addresses the server holds for this tenant, `{urls, truncated}`. A failure carries its status. */
export function hostedPager({ server_url, token }, fetchImpl = fetch) {
  return async () => {
    const url = server_url.replace(/\/+$/, "") + "/pages";
    checkServerUrl(url);
    const response = await fetchImpl(url, { method: "GET", headers: { Authorization: `Bearer ${token}` }, signal: AbortSignal.timeout(15_000) });
    if (!response.ok) throw Object.assign(new Error(`server answered ${response.status}`), { status: response.status });
    const body = await response.json();
    if (!Array.isArray(body?.urls) || body.urls.some((item) => typeof item !== "string") || typeof body.truncated !== "boolean"
      || ("removed" in body && (!Array.isArray(body.removed) || body.removed.some((item) => typeof item !== "string")))) {
      throw new Error("the page list was not in the expected form");
    }
    return body;
  };
}

/** One background check in hosted mode. `load()` gives the saved state, `save(state)` keeps it, `takeAnswer()` gives and clears the popup's Delete/Keep answer.
 * With `getPages` the server's pages are compared first (when the memory is new, once a day, or when `takeReconcile()` says the button was pressed). */
export async function hostedSyncOnce({ getTree, settings, post, load, save, takeAnswer = async () => null, clock = Date.now, getPages = null, takeReconcile = async () => false,
  putOutline = null, takeRetry = async () => false }) {
  if (!settings.enabled) return { status: "off" };
  const tree = await getTree();
  const bookmarks = listBookmarks(tree, settings);
  let state = readState(await load());
  const answer = await takeAnswer();
  if (answer) {
    state = answerHeld(state, answer);
    await save(state);
  }
  const forced = await takeReconcile();
  const retryAsked = await takeRetry(); // the popup's "Retry pages not indexed": taken here, so it is asked once
  let extra = {};
  const decision = getPages ? reconcileDue(state, clock(), forced) : { due: false, reason: "" };
  if (retryAsked && getPages) { // instead of this check's comparison: the retry needs the same list and the next comparison follows when it is due
    try {
      const result = retryMissing(bookmarks.map(toJob).filter(Boolean), state, await getPages());
      state = result.state;
      await save(state);
      extra = { retry: result.info };
    } catch (failure) {
      extra = { retry: { status: "failed", error: failure.message } };
    }
  } else if (decision.due) {
    try {
      const jobs = bookmarks.map(toJob).filter(Boolean);
      const result = reconcile(jobs, state, await getPages(), clock());
      state = result.state;
      await save(state);
      extra = { reconcile: result.info };
    } catch (failure) { // the normal check goes on; the next one asks again
      extra = { reconcile: { status: "failed", error: failure.message } };
    }
  } else if (forced && decision.reason) {
    extra = { reconcile: { status: "skipped", reason: decision.reason } };
  }
  const summary = await runTick({ bookmarks, state, post, save, clock, extra, probe: getPages });
  const outline = putOutline && !summary.error ? await sendOutline({ tree, settings, putOutline, load, save, clock }) : null; // only when the login and the server just worked
  return { ...summary, status: summary.added || summary.removed ? "sent" : "unchanged", ...(outline ? { outline } : {}) };
}

/** The outline for the web app's "My bookmarks" (outline.js, 11.194): sent when it changed or once a day, never twice within a minute (outline.js RETRY_AFTER_MS), and a failure here
 * never stops the bookmarks themselves. Returns `{status: "sent" | "failed", ...}`, or null when nothing was due. */
export async function sendOutline({ tree, settings, putOutline, load, save, clock = Date.now }) {
  const state = readState(await load());
  const refused = new Set(state.refused); // pages the server would not accept are not listed either: the same text would get the whole list refused (11.229)
  const built = buildOutline(tree, settings, (bookmark) => { const job = toJob(bookmark); return job && !refused.has(job.url) ? job : null; });
  const hash = await hashOutline(built.body);
  const now = clock();
  if (!outlineDue(state, hash, now)) {
    return outlinePaused(state, hash, now) ? { status: "failed", error: state.outline_fail_message } : null; // keeps the reason in the popup while it waits
  }
  await save({ ...state, outline_try_at: now }); // before the request: a crash or a refusal is not retried every minute
  try {
    await putOutline(built.body);
    await save({ ...readState(await load()), outline_hash: hash, outline_at: now, outline_try_at: now, outline_fail_hash: null, outline_fail_count: 0, outline_fail_message: null });
    return { status: "sent", bookmarks: built.bookmarks, folders: built.folders, left_out: built.left_out };
  } catch (failure) {
    const permanent = isPermanent(failure.status);
    const count = permanent ? (state.outline_fail_hash === hash ? state.outline_fail_count : 0) + 1 : 0;
    const error = permanent && count >= OUTLINE_TRIES
      ? `${failure.message}; gave up after ${OUTLINE_TRIES} tries, it is sent again when your bookmarks change` : failure.message;
    await save({ ...readState(await load()), outline_fail_hash: permanent ? hash : null, outline_fail_count: count, outline_fail_message: permanent ? error : null });
    return { status: "failed", error };
  }
}
