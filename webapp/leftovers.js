// Finds raw, un-rendered Markdown left in a rendered tree (11.191 M4). Text inside code (`code`, `pre`) is skipped: there the characters are
// meant literally. Used by the tests on hundreds of cases and, once, on real answers; a case that really contains such text (an escaped `\*\*`)
// names the kinds it allows.

const INLINE = [
  ["bold-marker", /\*\*/],
  ["underline-marker", /(^|[^\p{L}\p{N}])__|__($|[^\p{L}\p{N}])/u],
  ["strike-marker", /~~/],
  ["backtick", /`/],
  ["link-syntax", /\[[^\]\n]*\]\([^)\n]*\)/],
  ["image-syntax", /!\[/],
  ["html-tag", /<\/?[A-Za-z][^<>\n]*>/],
  ["table-rule", /\|\s*:?-{2,}:?\s*\|/],
  ["emphasis-marker", /(^|[\s(])[*_][^\s*_][^*_]*[*_]($|[\s).,;:!?])/],
  ["entity", /&(?:amp|lt|gt|quot|apos|nbsp|#\d{1,7}|#x[0-9a-f]{1,6});/i],
];
const BLOCK_START = [
  ["heading-marker", /^#{1,6}(\s|$)/],
  ["bullet-marker", /^[-*+]\s/],
  ["number-marker", /^\d{1,9}[.)]\s/],
  ["quote-marker", /^>/],
  ["fence", /^(```|~~~)/],
];
const BLOCKS = new Set(["p", "li", "td", "th", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote"]);

/** [{kind, text}] for every piece of raw Markdown found in the text of `nodes`. */
export function findLeftovers(nodes) {
  const found = [];
  const walk = (list, blockStart) => {
    list.forEach((node, k) => {
      if (typeof node === "string") {
        for (const [kind, pattern] of INLINE) if (pattern.test(node)) found.push({ kind, text: node });
        if (blockStart && k === 0) for (const [kind, pattern] of BLOCK_START) if (pattern.test(node)) found.push({ kind, text: node });
      } else if (node.tag !== "code" && node.tag !== "pre") walk(node.children, BLOCKS.has(node.tag));
    });
  };
  walk(nodes, true);
  return found;
}

/** All text of a tree outside code, joined (for "no letter or digit was lost" checks). */
export function allStrings(nodes) {
  const strings = [];
  const walk = (list) => {
    for (const node of list) {
      if (typeof node === "string") strings.push(node);
      else {
        if (node.attrs?.href) strings.push(node.attrs.href);
        walk(node.children);
      }
    }
  };
  walk(nodes);
  return strings;
}
