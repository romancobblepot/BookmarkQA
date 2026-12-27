// The colour theme (11.274): "system" (the default: follow the device), "light" or "dark". The choice is kept in this browser and set as the data-theme
// attribute of <html>; style.css does the rest. index.html loads this file in <head> so the saved theme is applied before the first paint.

export const THEMES = ["system", "light", "dark"];
const KEY = "theme";

/** A saved or given value as one of THEMES; anything else (nothing saved, an old or edited value) is "system". */
export const normalizeTheme = (value) => (THEMES.includes(value) ? value : "system");

/** The saved choice ("system" when none, or when the browser will not let the page read its storage). */
export function savedTheme(storage = globalThis.localStorage) {
  try { return normalizeTheme(storage?.getItem(KEY)); } catch { return "system"; }
}

/** Use `choice` on the page (no attribute for "system": the device decides) and, with save, keep it. Returns the choice used. */
export function applyTheme(choice, { save = false, root = globalThis.document?.documentElement, storage = globalThis.localStorage } = {}) {
  const theme = normalizeTheme(choice);
  if (root) { if (theme === "system") root.removeAttribute("data-theme"); else root.setAttribute("data-theme", theme); }
  if (save) { try { storage?.setItem(KEY, theme); } catch { /* storage may be off: the choice just is not remembered */ } }
  return theme;
}

if (globalThis.document?.documentElement) applyTheme(savedTheme());
