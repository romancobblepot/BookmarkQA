// The list of chats in the sidebar, as data (11.269): which heading each chat sits under. The page (app.js) draws it. Plain functions, tested in node.

const DAY = 24 * 60 * 60 * 1000;

/** Midnight at the start of the local day of `time` (a Date or a number of milliseconds). */
const startOfDay = (time) => { const date = new Date(time); date.setHours(0, 0, 0, 0); return date.getTime(); };

/** The heading for a chat last changed at `updatedAt` (an ISO time), seen at `now`: Today, Yesterday, Previous 7 days, Previous 30 days or Older.
 *  A time that cannot be read, or one in the future, counts as Today (the list must never lose a chat). */
export function groupLabel(updatedAt, now = Date.now()) {
  const then = Date.parse(updatedAt);
  if (!Number.isFinite(then)) return "Today";
  const days = Math.round((startOfDay(now) - startOfDay(then)) / DAY);
  if (days <= 0) return "Today";
  if (days === 1) return "Yesterday";
  if (days <= 7) return "Previous 7 days";
  if (days <= 30) return "Previous 30 days";
  return "Older";
}

/** The sessions (newest first, as the server sends them) as [{label, items}] in the order the headings first appear; the order inside a heading is kept. */
export function groupSessions(sessions, now = Date.now()) {
  const groups = [];
  for (const session of sessions ?? []) {
    const label = groupLabel(session?.updated_at, now);
    let group = groups.find((found) => found.label === label);
    if (!group) groups.push((group = { label, items: [] }));
    group.items.push(session);
  }
  return groups;
}
