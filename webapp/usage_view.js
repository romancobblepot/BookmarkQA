// The usage popup's data (11.281): the reply of GET /usage (docs/chat_client.md) turned into rows with a percentage, a colour level, a tooltip and the renewal
// text. Plain functions, tested in node; app.js draws them.

export const METERS = {
  tokens: { title: "Chat", unit: "tokens" },
  jobs: { title: "Bookmarks sent for indexing", unit: "addresses" },
  uploads: { title: "File uploads", unit: "files" },
};
const WINDOWS = { hour: "This hour", day: "Today" };
const WARN_AT = 80;  // percent: the bar turns amber from here, red when the allowance is used up

/** The server's reply in a form the page can trust, or null for anything that is not a usage reply. `resetsAt` is null while no window is running. */
export function readUsage(reply) {
  if (!reply || typeof reply !== "object" || !Number.isFinite(reply.now) || !reply.meters || typeof reply.meters !== "object") return null;
  const meters = {};
  for (const [meter, windows] of Object.entries(reply.meters)) {
    if (!(meter in METERS) || !windows || typeof windows !== "object") continue;
    const read = {};
    for (const [name, found] of Object.entries(windows)) {
      if (!(name in WINDOWS) || !found || typeof found !== "object") continue;
      const { used, limit, resets_at: resetsAt } = found;
      if (!Number.isFinite(used) || used < 0 || !Number.isFinite(limit) || limit <= 0) continue;
      read[name] = { used, limit, resetsAt: Number.isFinite(resetsAt) ? resetsAt : null };
    }
    if (Object.keys(read).length) meters[meter] = read;
  }
  return { now: reply.now, meters };
}

/** Whole percent used (rounded down, so 100 only when the allowance is really used up). */
export const percent = (used, limit) => (limit > 0 ? Math.min(100, used >= limit ? 100 : Math.floor((used * 100) / limit)) : 0);

/** "ok", "warn" (from 80%) or "full". */
export const level = (used, limit) => (used >= limit ? "full" : percent(used, limit) >= WARN_AT ? "warn" : "ok");

/** When a window renews, in words: "Renews in 41 min (15:05)", "Renews in 19 h (tomorrow 14:05)", "Not used yet" while no window runs. `now` and `resetsAt` are
 *  seconds since 1970 on the server's clock (the caller adds the time that has passed since the reply). `locale` and `timeZone` are for the tests. */
export function renewText(resetsAt, now, { locale, timeZone } = {}) {
  if (resetsAt === null || resetsAt === undefined) return "Not used yet";
  const left = resetsAt - now;
  if (left <= 0) return "Renews now";
  const duration = left <= 60 ? "under a minute" : left <= 90 * 60 ? `${Math.ceil(left / 60)} min` : `${Math.ceil(left / 3600)} h`;
  const at = new Date(resetsAt * 1000);
  const time = new Intl.DateTimeFormat(locale, { hour: "2-digit", minute: "2-digit", timeZone }).format(at);
  const dayKey = (date) => new Intl.DateTimeFormat("en-CA", { year: "numeric", month: "2-digit", day: "2-digit", timeZone }).format(date);
  const today = new Date(now * 1000);
  const when = dayKey(at) === dayKey(today) ? time
    : dayKey(at) === dayKey(new Date((now + 86_400) * 1000)) ? `tomorrow ${time}`
    : `${new Intl.DateTimeFormat(locale, { weekday: "short", timeZone }).format(at)} ${time}`;
  return `Renews in ${duration} (${when})`;
}

/** The popup's content: groups {meter, title, rows: [{key, label, percent, level, tip, renew}]}. Chat always shows; bookmarks and uploads only once something
 *  was used in one of their windows (they are rarely near a limit). */
export function usageGroups(usage, now, options = {}) {
  const groups = [];
  for (const [meter, info] of Object.entries(METERS)) {
    const windows = usage?.meters?.[meter];
    if (!windows) continue;
    if (meter !== "tokens" && !Object.values(windows).some((w) => w.used > 0)) continue;
    const rows = Object.entries(WINDOWS).filter(([name]) => windows[name]).map(([name, label]) => {
      const { used, limit, resetsAt } = windows[name];
      return { key: `${meter}-${name}`, label, percent: percent(used, limit), level: level(used, limit),
               tip: `${used.toLocaleString("en-US")} of ${limit.toLocaleString("en-US")} ${info.unit}`, renew: renewText(resetsAt, now, options) };
    });
    groups.push({ meter, title: info.title, rows });
  }
  return groups;
}

/** The earliest renewal of a window that is running (seconds), or null: when the popup should ask again. */
export function nextReset(usage) {
  const times = Object.values(usage?.meters ?? {}).flatMap((windows) => Object.values(windows).map((w) => w.resetsAt)).filter((t) => t !== null);
  return times.length ? Math.min(...times) : null;
}
