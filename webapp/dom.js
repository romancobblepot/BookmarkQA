// The tree from markdown.js -> page elements (11.191 M1). The only way text reaches the page is createTextNode, and only the tags and
// attributes listed here are ever created, whatever the tree holds (a second check after the parser, so a parser bug cannot become a script).
import { safeHref } from "./markdown.js";

export const ALLOWED_TAGS = new Set([
  "p", "h1", "h2", "h3", "h4", "h5", "h6", "strong", "em", "del", "code", "pre", "ul", "ol", "li", "blockquote",
  "table", "thead", "tbody", "tr", "th", "td", "hr", "br", "a", "div",
]);
const AUTO_DIRECTION = new Set(["p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "td", "th", "blockquote"]);  // Arabic or Hebrew text aligns right
const CLASS = /^(language-[a-z0-9_+#.-]{1,30}|align-(left|center|right)|table-wrap)$/;
const MAX_DEPTH = 40;

/** A fragment holding `nodes` (the tree from parseMarkdown). `doc` is the page's document, or a stand-in in tests. */
export function render(nodes, doc = document) {
  const fragment = doc.createDocumentFragment();
  for (const node of nodes) append(fragment, node, doc, 0);
  return fragment;
}

function append(parent, node, doc, depth) {
  if (typeof node === "string") { parent.appendChild(doc.createTextNode(node)); return; }
  if (depth > MAX_DEPTH || !node || typeof node !== "object" || !Array.isArray(node.children)) return;
  if (!ALLOWED_TAGS.has(node.tag)) {  // an unknown tag: keep its content, drop the element
    for (const child of node.children) append(parent, child, doc, depth + 1);
    return;
  }
  const attrs = node.attrs ?? {};
  const element = doc.createElement(node.tag);
  if (node.tag === "a") {
    const href = safeHref(attrs.href ?? "");
    if (!href) {
      for (const child of node.children) append(parent, child, doc, depth + 1);
      return;
    }
    element.setAttribute("href", href);
    element.setAttribute("rel", "noopener noreferrer nofollow");
    element.setAttribute("target", "_blank");
    element.setAttribute("title", href);  // the real destination is always visible on hover
    if (node.children.length === 1 && typeof node.children[0] === "string" && /^\d{1,2}$/.test(node.children[0])) {  // [2](address): a citation, drawn as a small chip (11.275)
      element.setAttribute("class", "cite");
      element.setAttribute("aria-label", `Source ${node.children[0]}`);
    }
  }
  if (typeof attrs.class === "string" && CLASS.test(attrs.class)) element.setAttribute("class", attrs.class);
  if (node.tag === "ol" && /^\d{1,9}$/.test(attrs.start ?? "")) element.setAttribute("start", attrs.start);
  if (AUTO_DIRECTION.has(node.tag)) element.setAttribute("dir", "auto");
  for (const child of node.children) append(element, child, doc, depth + 1);
  parent.appendChild(element);
}
