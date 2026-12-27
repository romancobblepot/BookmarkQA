// Sidebar helpers that are plain functions, tested in node (11.269, 11.272). The chat list is one list under "Recents" (no day groups).

/** The sidebar's width in pixels: the default 280, never under 220, never over 520 or half of the window. A value that is not a number gives the default. */
export const SIDEBAR = { min: 220, max: 520, default: 280 };
export function clampSidebarWidth(value, viewport = Infinity) {
  const wanted = Number(value);
  if (!Number.isFinite(wanted)) return SIDEBAR.default;
  const top = Math.max(SIDEBAR.min, Math.min(SIDEBAR.max, Math.floor(viewport / 2)));
  return Math.round(Math.min(top, Math.max(SIDEBAR.min, wanted)));
}

/** The chats of the sidebar split into the pinned ones (the "Pinned" section) and the rest ("Recents"); each keeps the server's order (11.279). */
export function splitPinned(sessions) {
  const pinned = [], recent = [];
  for (const session of sessions ?? []) (session?.pinned === true ? pinned : recent).push(session);
  return { pinned, recent };
}
