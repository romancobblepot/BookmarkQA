// Markdown -> a tree of plain objects (11.191 M1, M2). No HTML is ever parsed or produced here: text stays text, so a model answer cannot
// run code whatever it contains. dom.js turns the tree into page elements, writing text with createTextNode only.
//
// A node is a string (text) or {tag, attrs, children}. Tags used: p h1-h6 strong em del code pre ul ol li blockquote table thead tbody tr th td
// hr br a div. Links only for http(s) addresses without a user name; anything else shows its label as plain text. Images are not loaded
// (shown as a link with their alt text). Raw HTML shows as literal text, except <br> (models write it inside table cells).
//
// Follows CommonMark/GFM where that matters (emphasis flanking rules, so snake_case_name stays as it is), with these deliberate differences:
//  - a single line break inside a paragraph is a line break (<br>), as in chat apps;
//  - "digit*digit" is not emphasis (2*3*4 stays as typed);
//  - full-width and CJK punctuation, and emoji, count as letters for emphasis, and next to Chinese, Japanese or Korean text the word-edge
//    rules are off (those scripts have no spaces), so **「中文」**很好, *“引用”*后面, 和_斜体_。 and **🎉**party work;
//  - lists nest by any deeper indentation (models use 2, 3 or 4 spaces), tight lists have no paragraphs;
//  - a table row with more cells than the header keeps them all;
//  - indented code blocks, setext headings and footnotes are not supported (a "---" line under text is a rule).

const MAX_DEPTH = 6;
const MAX_URL = 2048;

const h = (tag, attrs = {}, children = []) => ({ tag, attrs, children });
const BR = () => h("br");

/** Line endings, control characters and bidirectional overrides (they can disguise link text) removed; tabs become four spaces. */
export function normalize(source) {
  return String(source ?? "")
    .replace(/\r\n?/g, "\n")
    .replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F\u007F\u202A-\u202E]/g, "")
    .replace(/\t/g, "    ");
}

const DEFINITION = /^ {0,3}\[(?!\^)([^\]\n]+)\]:[ ]*<?([^\s>]+)>?(?:[ ]+(?:"[^"]*"|'[^']*'|\([^)]*\)))?[ ]*$/;
const FOOTNOTE = /^ {0,3}\[\^([^\]\s]+)\]:[ ]*/;  // a footnote text line: shown as "[1] text", and a reference [^1] as "[1]" (no jump links)
const refKey = (label) => label.trim().toLowerCase().replace(/\s+/g, " ");
let references = new Map();  // [label]: address lines of the text being parsed (the parser is synchronous, so one table at a time is safe)

export function parseMarkdown(source) {
  const lines = normalize(source).split("\n");
  references = new Map();
  let open = null;  // the fence we are inside, if any: a definition shown inside code is only code
  for (const line of lines) {
    const fence = isFence(line);
    if (open) { if (fence && fence[2][0] === open[0] && fence[2].length >= open.length && fence[3].trim() === "") open = null; continue; }
    if (fence) { open = fence[2]; continue; }
    const definition = DEFINITION.exec(line);
    if (definition && !references.has(refKey(definition[1]))) references.set(refKey(definition[1]), definition[2]);
  }
  return blocks(lines, 0);
}

// ---------------------------------------------------------------- blocks

const FENCE = /^( {0,3})(`{3,}|~{3,})(.*)$/;
const HEADING = /^ {0,3}(#{1,6})(?: +(.*))?$/;
const HR = /^ {0,3}([-*_])(?: *\1){2,} *$/;
const QUOTE = /^ {0,3}> ?/;
const BULLET = /^( *)([-*+])( +|$)(.*)$/;
const ORDERED = /^( *)(\d{1,9})([.)])( +|$)(.*)$/;

const blank = (line) => /^\s*$/.test(line);
const indentOf = (line) => /^ */.exec(line)[0].length;
const dedent = (line, n) => line.slice(Math.min(indentOf(line), n));

function isFence(line) {
  const m = FENCE.exec(line);
  return m && !(m[2][0] === "`" && m[3].includes("`")) ? m : null;
}

function contentIndent(indent, markerLength, spaces) {
  return indent + markerLength + (spaces.length >= 1 && spaces.length <= 4 ? spaces.length : 1);
}

function listMarker(line) {
  if (HR.test(line)) return null;
  let m = BULLET.exec(line);
  if (m) return { indent: m[1].length, ordered: false, kind: m[2], num: 0, text: m[4], content: contentIndent(m[1].length, 1, m[3]) };
  m = ORDERED.exec(line);
  if (m) return { indent: m[1].length, ordered: true, kind: m[3], num: Number(m[2]), text: m[5], content: contentIndent(m[1].length, m[2].length + 1, m[4]) };
  return null;
}

function startsBlock(line) {
  return Boolean(isFence(line) || HEADING.test(line) || HR.test(line) || QUOTE.test(line) || listMarker(line));
}

function startsTable(line, next) {
  return next !== undefined && line.includes("|") && isDelimiterRow(next) && splitRow(line).length === splitRow(next).length;
}

/** A line that ends a paragraph without a blank line. A list can interrupt only if it has text and (for a numbered one) starts at 1. */
function interrupts(line, next) {
  if (isFence(line) || HEADING.test(line) || HR.test(line) || QUOTE.test(line) || FOOTNOTE.test(line)) return true;
  const definition = DEFINITION.exec(line);
  if (definition && references.has(refKey(definition[1]))) return true;
  const marker = listMarker(line);
  if (marker && marker.text.trim() !== "" && (!marker.ordered || marker.num === 1)) return true;
  return startsTable(line, next);
}

function splitRow(line) {
  let s = line.trim();
  if (s.startsWith("|")) s = s.slice(1);
  if (s.endsWith("|") && !s.endsWith("\\|")) s = s.slice(0, -1);
  const cells = [];
  let cell = "";
  for (let k = 0; k < s.length; k++) {
    if (s[k] === "\\" && s[k + 1] === "|") { cell += "|"; k++; }
    else if (s[k] === "|") { cells.push(cell.trim()); cell = ""; }
    else cell += s[k];
  }
  cells.push(cell.trim());
  return cells;
}

function isDelimiterRow(line) {
  return line.includes("|") && line.includes("-") && splitRow(line).every((cell) => /^:?-+:?$/.test(cell));
}

function alignment(cell) {
  const left = cell.startsWith(":"), right = cell.endsWith(":");
  return left && right ? "align-center" : right ? "align-right" : left ? "align-left" : null;
}

function codeBlock(body, info) {
  const language = info.trim().split(/\s+/)[0] ?? "";
  const attrs = /^[A-Za-z0-9_+#.-]{1,30}$/.test(language) ? { class: `language-${language.toLowerCase()}` } : {};
  return h("pre", {}, [h("code", attrs, body.length ? [body.join("\n")] : [])]);
}

function table(lines, start) {
  const head = splitRow(lines[start]);
  const aligns = splitRow(lines[start + 1]).map(alignment);
  const rows = [];
  let i = start + 2;
  while (i < lines.length && !blank(lines[i]) && lines[i].includes("|")) rows.push(splitRow(lines[i++]));
  const width = Math.max(head.length, ...rows.map((cells) => cells.length));  // a row with extra cells keeps them (GFM would drop them)
  const cell = (tag, text, k) => h(tag, aligns[k] ? { class: aligns[k] } : {}, inline(text));
  const row = (tag, cells) => h("tr", {}, Array.from({ length: width }, (_, k) => cell(tag, cells[k] ?? "", k)));
  const parts = [h("thead", {}, [row("th", head)])];
  if (rows.length) parts.push(h("tbody", {}, rows.map((cells) => row("td", cells))));
  return { node: h("div", { class: "table-wrap" }, [h("table", {}, parts)]), next: i };
}

function list(lines, start, depth) {
  const first = listMarker(lines[start]);
  const items = [];
  let i = start, loose = false;
  for (;;) {
    const marker = listMarker(lines[i]);
    const itemLines = [marker.text.replace(/^\[( |x|X)\] (?=\S)/, (_, box) => (box === " " ? "☐ " : "☑ "))];
    i++;
    while (i < lines.length) {
      const line = lines[i];
      if (blank(line)) {
        let j = i;
        while (j < lines.length && blank(lines[j])) j++;
        if (j < lines.length && indentOf(lines[j]) > marker.indent) { while (i < j) { itemLines.push(""); i++; } continue; }
        break;
      }
      if (indentOf(line) > marker.indent) { itemLines.push(dedent(line, marker.content)); i++; continue; }
      if (startsBlock(line) || itemLines.at(-1) === "") break;
      itemLines.push(line.trim());  // a line of the item's paragraph that was not indented
      i++;
    }
    items.push(itemLines);
    let j = i;
    while (j < lines.length && blank(lines[j])) j++;
    const next = j < lines.length ? listMarker(lines[j]) : null;
    if (next && next.ordered === first.ordered && (first.ordered || next.kind === first.kind)) {
      if (j > i) loose = true;
      i = j;
      continue;
    }
    break;
  }
  const lis = items.map((itemLines) => {
    let nodes = blocks(itemLines, depth + 1);
    if (!loose) nodes = nodes.flatMap((node, k) => (node.tag === "p" ? [...(k > 0 ? [BR()] : []), ...node.children] : [node]));
    return h("li", {}, nodes);
  });
  const attrs = first.ordered && first.num !== 1 ? { start: String(first.num) } : {};
  return { node: h(first.ordered ? "ol" : "ul", attrs, lis), next: i };
}

function blocks(lines, depth) {
  const out = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (blank(line)) { i++; continue; }
    if (depth >= MAX_DEPTH) { out.push(h("p", {}, inline(lines.slice(i).join("\n").trim()))); break; }

    const fence = isFence(line);
    if (fence) {
      const indent = fence[1].length, mark = fence[2][0], size = fence[2].length;
      const closing = new RegExp(`^ {0,3}\\${mark}{${size},} *$`);
      const strip = new RegExp(`^ {0,${indent}}`);
      const body = [];
      for (i++; i < lines.length && !closing.test(lines[i]); i++) body.push(lines[i].replace(strip, ""));
      i++;  // the closing fence; an unclosed block runs to the end (an answer still streaming)
      out.push(codeBlock(body, fence[3]));
      continue;
    }
    if (DEFINITION.test(line) && references.has(refKey(DEFINITION.exec(line)[1]))) { i++; continue; }  // a link definition: not shown
    const heading = HEADING.exec(line);
    if (heading) {
      const text = (heading[2] ?? "").replace(/ +#+ *$/, "").replace(/^#+ *$/, "").trim();
      out.push(h(`h${heading[1].length}`, {}, inline(text)));
      i++;
      continue;
    }
    if (HR.test(line)) { out.push(h("hr")); i++; continue; }
    if (QUOTE.test(line)) {
      const inner = [];
      while (i < lines.length) {
        if (QUOTE.test(lines[i])) inner.push(lines[i].replace(QUOTE, ""));
        else if (!blank(lines[i]) && inner.length && !blank(inner.at(-1)) && !startsBlock(lines[i])) inner.push(lines[i]);
        else break;
        i++;
      }
      out.push(h("blockquote", {}, blocks(inner, depth + 1)));
      continue;
    }
    if (listMarker(line)) {
      const result = list(lines, i, depth);
      out.push(result.node);
      i = result.next;
      continue;
    }
    if (startsTable(line, lines[i + 1])) {
      const result = table(lines, i);
      out.push(result.node);
      i = result.next;
      continue;
    }
    const plain = (l) => l.replace(FOOTNOTE, "[$1] ").replace(/^ +/, "");
    const paragraph = [plain(line)];
    for (i++; i < lines.length && !blank(lines[i]) && !interrupts(lines[i], lines[i + 1]); i++) paragraph.push(plain(lines[i]));
    out.push(h("p", {}, inline(paragraph.join("\n").replace(/ +$/, ""))));
  }
  return out;
}

// ---------------------------------------------------------------- inline

const ESCAPABLE = /[!-/:-@[-`{-~]/;
const ASCII_PUNCTUATION_ESCAPE = /\\([!-/:-@[-`{-~])/g;
const NAMED = {
  amp: "&", lt: "<", gt: ">", quot: '"', apos: "'", nbsp: "\u00a0", copy: "©", reg: "®", trade: "™", hellip: "…", mdash: "—", ndash: "–",
  lsquo: "‘", rsquo: "’", ldquo: "“", rdquo: "”", bull: "•", middot: "·", times: "×", divide: "÷", euro: "€", pound: "£", yen: "¥",
  deg: "°", plusmn: "±", laquo: "«", raquo: "»",
};
const ENTITY = /&(#\d{1,7}|#[xX][0-9a-fA-F]{1,6}|[A-Za-z][A-Za-z0-9]{1,31});/y;
const FOOTNOTE_REF = /\[\^([^\]\s]+)\]/y;
const BR_TAG = /<br[ \t]*\/?>/iy;
const AUTOLINK = /<([A-Za-z][A-Za-z0-9+.-]{1,31}:[^\s<>]*)>/y;
const EMAIL = /<([^\s@<>]+@[^\s@<>]+\.[^\s@<>]+)>/y;
const BARE_URL = /https?:\/\/[^\s<]+/iy;
const WHITESPACE = /[\s\p{Zs}]/u;
const PUNCTUATION = /[\p{P}\p{S}]/u;
const CJK_SIGNS = /[\u3000-\u303F\uFF00-\uFFEF]/u;  // counted as letters: **「中文」**很好 must work
const PICTOGRAPH = /\p{Extended_Pictographic}/u;      // an emoji next to text counts as a letter: **🎉**party
const CJK = /[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}]/u;  // no spaces between words: no word-edge rules
const DIGIT = /\p{N}/u;

const isSpace = (ch) => WHITESPACE.test(ch);
const isPunct = (ch) => PUNCTUATION.test(ch) && !CJK_SIGNS.test(ch) && !PICTOGRAPH.test(ch);

function at(regex, text, i) {
  regex.lastIndex = i;
  return regex.exec(text);
}

function before(text, i) {
  if (i <= 0) return " ";
  const low = text.charCodeAt(i - 1);
  if (low >= 0xdc00 && low <= 0xdfff && i >= 2) {
    const high = text.charCodeAt(i - 2);
    if (high >= 0xd800 && high <= 0xdbff) return text.slice(i - 2, i);
  }
  return text[i - 1];
}

function after(text, i) {
  return i >= text.length ? " " : String.fromCodePoint(text.codePointAt(i));
}

/** The address to use for a link, or null: only http(s), with a host, no user name or password, no control or invisible characters. */
export function safeHref(raw) {
  const s = String(raw).replace(ASCII_PUNCTUATION_ESCAPE, "$1");
  if (s.length === 0 || s.length > MAX_URL || /[\u0000-\u0020\u007f-\u009f\u00ad\u061c\u200b-\u200f\u2028-\u202e\u2060-\u2064\ufeff]/.test(s)) return null;
  if (!/^https?:\/\//i.test(s)) return null;
  try {
    const url = new URL(s);
    if ((url.protocol !== "http:" && url.protocol !== "https:") || !url.hostname || url.username || url.password) return null;
    return url.href;
  } catch {
    return null;
  }
}

function decodeEntity(entity) {
  const body = entity.slice(1, -1);
  if (body[0] !== "#") return NAMED[body] ?? null;
  const code = body[1] === "x" || body[1] === "X" ? parseInt(body.slice(2), 16) : parseInt(body.slice(1), 10);
  if (code === 0 || code > 0x10ffff || (code >= 0xd800 && code <= 0xdfff)) return "\ufffd";
  if (code < 0x20 || (code >= 0x7f && code <= 0x9f) || (code >= 0x202a && code <= 0x202e)) return null;
  return String.fromCodePoint(code);
}

function findRun(text, from, length) {
  for (let k = from; k < text.length;) {
    const p = text.indexOf("`", k);
    if (p < 0) return -1;
    let q = p;
    while (text[q] === "`") q++;
    if (q - p === length) return p;
    k = q;
  }
  return -1;
}

/** The index of the "]" that closes the "[" at `open` (brackets nest, code spans and escapes are skipped), or -1. */
function closeBracket(text, open) {
  let depth = 0, j = open;
  for (; j < text.length; j++) {
    const c = text[j];
    if (c === "\\") { j++; continue; }
    if (c === "`") {
      let e = j;
      while (text[e] === "`") e++;
      const close = findRun(text, e, e - j);
      j = close >= 0 ? close + (e - j) - 1 : e - 1;
      continue;
    }
    if (c === "[") depth++;
    else if (c === "]" && --depth === 0) return j;
  }
  return -1;
}

/** `[label](address "title")`, `[label][name]`, `[name][]` or `[name]` (with a `[name]: address` line) at the "[" at `open`: {label, url, end} or null. */
function parseLink(text, open) {
  const j = closeBracket(text, open);
  if (j < 0) return null;
  if (text[j + 1] !== "(") {
    let key = text.slice(open + 1, j), end = j + 1;
    if (text[j + 1] === "[") {
      const k = closeBracket(text, j + 1);
      if (k < 0) return null;
      key = text.slice(j + 2, k) || key;
      end = k + 1;
    }
    const url = references.get(refKey(key));
    return url === undefined ? null : { label: text.slice(open + 1, j), url, end };
  }
  let p = j + 2;
  while (/[ \n]/.test(text[p] ?? "")) p++;
  let url = "";
  if (text[p] === "<") {
    const end = text.indexOf(">", p);
    if (end < 0 || /[\n<]/.test(text.slice(p + 1, end))) return null;
    url = text.slice(p + 1, end);
    p = end + 1;
  } else {
    let parens = 0;
    for (; p < text.length; p++) {
      const c = text[p];
      if (c === "\\" && p + 1 < text.length) { url += c + text[++p]; continue; }
      if (/\s/.test(c)) break;
      if (c === "(") parens++;
      else if (c === ")") { if (parens === 0) break; parens--; }
      url += c;
    }
  }
  while (/[ \n]/.test(text[p] ?? "")) p++;
  const title = /("([^"\\]|\\.)*"|'([^'\\]|\\.)*'|\(([^()\\]|\\.)*\))/y;
  title.lastIndex = p;
  if (title.exec(text)) p = title.lastIndex;
  while (/[ \n]/.test(text[p] ?? "")) p++;
  if (text[p] !== ")") return null;
  return { label: text.slice(open + 1, j), url, end: p + 1 };
}

function trimUrl(url) {
  for (;;) {
    const last = url.at(-1);
    if (last && "?!.,:;*_~'\"".includes(last)) url = url.slice(0, -1);
    else if (last === ")" && url.split(")").length > url.split("(").length) url = url.slice(0, -1);
    else if (last === "]" && url.split("]").length > url.split("[").length) url = url.slice(0, -1);
    else return url;
  }
}

function link(href, children) {
  return h("a", { href }, children);
}

function emphasis(tokens) {
  let c = 0;
  while (c < tokens.length) {
    const closer = tokens[c];
    if (!(closer.d && closer.close && closer.n > 0)) { c++; continue; }
    let found = -1;
    for (let o = c - 1; o >= 0; o--) {
      const opener = tokens[o];
      if (!(opener.d && opener.ch === closer.ch && opener.open && opener.n > 0)) continue;
      if (closer.ch !== "~" && (opener.close || closer.open) && (opener.orig + closer.orig) % 3 === 0 && !(opener.orig % 3 === 0 && closer.orig % 3 === 0)) continue;
      found = o;
      break;
    }
    if (found < 0) { c++; continue; }
    const opener = tokens[found];
    const use = closer.ch === "~" || (opener.n >= 2 && closer.n >= 2) ? 2 : 1;
    const node = h(closer.ch === "~" ? "del" : use === 2 ? "strong" : "em", {}, flatten(tokens.slice(found + 1, c)));
    opener.n -= use;
    closer.n -= use;
    const replacement = [];
    if (opener.n > 0) replacement.push(opener);
    replacement.push(node);
    if (closer.n > 0) replacement.push(closer);
    tokens.splice(found, c - found + 1, ...replacement);
    c = found + (opener.n > 0 ? 1 : 0) + 1;
  }
}

function flatten(tokens) {
  const out = [];
  const add = (s) => { if (typeof out.at(-1) === "string") out[out.length - 1] += s; else out.push(s); };
  for (const token of tokens) {
    if (typeof token === "string") { if (token) add(token); }
    else if (token.d) { if (token.n > 0) add(token.ch.repeat(token.n)); }
    else out.push(token);
  }
  return out;
}

export function parseInline(text, context = {}) {
  return inline(text, context);
}

function inline(text, context = {}) {
  const tokens = [];
  let buffer = "";
  const flush = () => { if (buffer) { tokens.push(buffer); buffer = ""; } };
  let i = 0;
  while (i < text.length) {
    const c = text[i];
    let m;
    if (c === "\\") {
      const next = text[i + 1];
      if (next === "\n") { flush(); tokens.push(BR()); i += 2; while (text[i] === " ") i++; }
      else if (next !== undefined && ESCAPABLE.test(next)) { buffer += next; i += 2; }
      else { buffer += c; i++; }
    } else if (c === "`") {
      let j = i;
      while (text[j] === "`") j++;
      const close = findRun(text, j, j - i);
      if (close >= 0) {
        let code = text.slice(j, close).replace(/\n/g, " ");
        if (code.startsWith(" ") && code.endsWith(" ") && /[^ ]/.test(code)) code = code.slice(1, -1);
        flush();
        tokens.push(h("code", {}, code ? [code] : []));
        i = close + (j - i);
      } else { buffer += text.slice(i, j); i = j; }
    } else if (c === "<") {
      if ((m = at(BR_TAG, text, i))) { flush(); tokens.push(BR()); i += m[0].length; }
      else if ((m = at(AUTOLINK, text, i))) {
        const href = context.inLink ? null : safeHref(m[1]);
        if (href) { flush(); tokens.push(link(href, [m[1]])); } else buffer += m[1];
        i += m[0].length;
      } else if ((m = at(EMAIL, text, i))) { buffer += m[1]; i += m[0].length; }
      else { buffer += c; i++; }
    } else if (c === "[" || (c === "!" && text[i + 1] === "[")) {
      const image = c === "!";
      const parsed = parseLink(text, image ? i + 1 : i);
      if (!parsed && !image && (m = at(FOOTNOTE_REF, text, i))) { buffer += `[${m[1]}]`; i += m[0].length; continue; }
      if (!parsed) { buffer += c; i++; continue; }
      const href = safeHref(parsed.url);
      const children = inline(parsed.label, { inLink: true });
      flush();
      if (href && !context.inLink) tokens.push(link(href, children.length ? children : [parsed.url.replace(ASCII_PUNCTUATION_ESCAPE, "$1")]));
      else tokens.push(...children);
      i = parsed.end;
    } else if ((c === "h" || c === "H") && !context.inLink && (m = at(BARE_URL, text, i)) && !/[\p{L}\p{N}]/u.test(before(text, i))) {
      const url = trimUrl(m[0]);
      const href = safeHref(url);
      if (href) { flush(); tokens.push(link(href, [url])); i += url.length; }
      else { buffer += c; i++; }
    } else if (c === "&") {
      const decoded = (m = at(ENTITY, text, i)) ? decodeEntity(m[0]) : null;
      if (decoded !== null) { buffer += decoded; i += m[0].length; }
      else { buffer += c; i++; }
    } else if (c === "*" || c === "_" || c === "~") {
      let j = i;
      while (text[j] === c) j++;
      const n = j - i;
      const prev = before(text, i), next = after(text, j);
      if ((c === "~" && n !== 2) || (c === "*" && DIGIT.test(prev) && DIGIT.test(next))) { buffer += text.slice(i, j); i = j; continue; }
      const cjk = CJK.test(prev) || CJK.test(next);
      const left = !isSpace(next) && (cjk || !isPunct(next) || isSpace(prev) || isPunct(prev));
      const right = !isSpace(prev) && (cjk || !isPunct(prev) || isSpace(next) || isPunct(next));
      const open = c === "_" && !cjk ? left && (!right || isPunct(prev)) : left;
      const close = c === "_" && !cjk ? right && (!left || isPunct(next)) : right;
      flush();
      tokens.push({ d: true, ch: c, n, orig: n, open, close });
      i = j;
    } else if (c === "\n") {
      buffer = buffer.replace(/ +$/, "");
      flush();
      tokens.push(BR());
      i++;
      while (text[i] === " ") i++;
    } else { buffer += c; i++; }
  }
  flush();
  emphasis(tokens);
  return flatten(tokens);
}

// ---------------------------------------------------------------- text form (tests, "copy")

const VOID = new Set(["br", "hr"]);
const escapeText = (s) => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");

/** A compact HTML text of the tree, for tests: attributes in the order they were made, text and values escaped. */
export function toHtml(nodes) {
  return nodes.map((node) => {
    if (typeof node === "string") return escapeText(node);
    const attrs = Object.entries(node.attrs).map(([k, v]) => ` ${k}="${escapeText(String(v)).replace(/"/g, "&quot;")}"`).join("");
    return VOID.has(node.tag) ? `<${node.tag}${attrs}>` : `<${node.tag}${attrs}>${toHtml(node.children)}</${node.tag}>`;
  }).join("");
}
