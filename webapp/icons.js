// Small line icons for the buttons (11.269). Drawn as SVG elements with createElementNS, so nothing is parsed from text and the page's CSP (no inline style)
// is not touched: the look comes from style.css (`.icon`). Every icon is decoration: the button that holds it carries the label (aria-label and title).
const NS = "http://www.w3.org/2000/svg";

const WIDTH = { dots: "3.5" };  // stroke width where it is not the default 2

const PATHS = {
  plus: ["M12 5v14", "M5 12h14"],
  bookmark: ["M6 3h12v18l-6-4-6 4z"],
  file: ["M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z", "M14 3v5h5"],
  pencil: ["M4 20h4L19 9l-4-4L4 16z", "M13.5 6.5l4 4"],
  archive: ["M4 7h16v3H4z", "M5 10v9h14v-9", "M10 14h4"],
  unarchive: ["M4 7h16v3H4z", "M5 10v9h14v-9", "M12 17v-5", "M9.5 14.5L12 12l2.5 2.5"],
  trash: ["M4 7h16", "M10 11v6", "M14 11v6", "M6 7l1 13h10l1-13", "M9 7V4h6v3"],
  user: ["M12 12a4 4 0 1 0 0-8 4 4 0 0 0 0 8z", "M4 21c0-4 4-6 8-6s8 2 8 6"],
  chevron: ["M6 15l6-6 6 6"],
  dots: ["M5 12h.01", "M12 12h.01", "M19 12h.01"],
  puzzle: ["M10 4a2 2 0 1 1 4 0v1h4a1 1 0 0 1 1 1v4h-1a2 2 0 1 0 0 4h1v4a1 1 0 0 1-1 1h-4v-1a2 2 0 1 0-4 0v1H6a1 1 0 0 1-1-1v-4h1a2 2 0 1 0 0-4H5V6a1 1 0 0 1 1-1h4z"],  // the Get the extension item
  arrowdown: ["M12 5v14", "M5 12l7 7 7-7"],  // the jump-to-the-latest-message button
  menu: ["M4 6h16", "M4 12h16", "M4 18h16"],  // three lines: the open-the-drawer button on a phone
  panel: ["M5 4h14a1 1 0 0 1 1 1v14a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1z", "M9 4v16"],
  send: ["M12 19V5", "M5 12l7-7 7 7"],
  copy: ["M8 8h11v12H8z", "M16 8V4H5v12h3"],
  check: ["M5 12.5l5 5L19 7"],
  pin: ["M9 4h6", "M10 4v5l-3 4h10l-3-4V4", "M12 13v7"],
  unpin: ["M9 4h6", "M10 4v5l-3 4h10l-3-4V4", "M12 13v7", "M4 4l16 16"],
  chart: ["M5 21V11", "M12 21V4", "M19 21v-7"],
  close: ["M6 6l12 12", "M18 6L6 18"],
  logout: ["M9 21H5V3h4", "M16 17l5-5-5-5", "M21 12H9"],
};

/** The SVG element for `name` (a key of PATHS); an unknown name gives an empty icon, so a typo shows as a gap and not as an error. */
export function icon(name) {
  const svg = document.createElementNS(NS, "svg");
  for (const [key, value] of Object.entries({ viewBox: "0 0 24 24", fill: "none", stroke: "currentColor", "stroke-width": WIDTH[name] ?? "2", "stroke-linecap": "round", "stroke-linejoin": "round", "aria-hidden": "true", class: "icon" })) {
    svg.setAttribute(key, value);
  }
  for (const d of PATHS[name] ?? []) {
    const path = document.createElementNS(NS, "path");
    path.setAttribute("d", d);
    svg.append(path);
  }
  return svg;
}

export const ICON_NAMES = Object.keys(PATHS);
