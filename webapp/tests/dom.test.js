// dom.js: the second check between the parsed tree and the page. Whatever tree it is given, only allowed tags and attributes are created,
// text is only ever text, and a link without a safe address is not a link.
import assert from "node:assert/strict";
import test from "node:test";
import { ALLOWED_TAGS, render } from "../dom.js";
import { parseMarkdown } from "../markdown.js";
import { elements, fakeDocument, textOf } from "./fake_dom.js";

const node = (tag, attrs = {}, children = []) => ({ tag, attrs, children });
const draw = (tree) => render(tree, fakeDocument);

test("a rendered answer becomes the matching elements, text as text", () => {
  const fragment = draw(parseMarkdown("# T\n\n**b** <script>alert(1)</script>\n\n- a\n- b"));
  assert.deepEqual(elements(fragment).map((e) => e.tag), ["h1", "p", "strong", "ul", "li", "li"]);
  assert.equal(textOf(fragment), "Tb <script>alert(1)</script>ab");
});

test("a link gets its safe address, rel, target and the address as title", () => {
  const a = elements(draw(parseMarkdown("[x](https://example.com/p)"))).find((e) => e.tag === "a");
  assert.ok(a);
  assert.deepEqual(a.attributes, { href: "https://example.com/p", rel: "noopener noreferrer nofollow", target: "_blank", title: "https://example.com/p" });
});

test("a link whose text is only a number is a citation chip; any other link is not", () => {
  const link = (md) => elements(draw(parseMarkdown(md))).find((e) => e.tag === "a");
  assert.equal(link("see [2](https://example.com/p)").attributes.class, "cite");
  assert.equal(link("see [2](https://example.com/p)").attributes["aria-label"], "Source 2");
  for (const md of ["[page 2](https://example.com/p)", "[123](https://example.com/p)", "[**2**](https://example.com/p)"]) assert.equal(link(md).attributes.class, undefined, md);
});

test("a link tree with a bad address becomes plain text", () => {
  for (const href of ["javascript:alert(1)", "data:text/html,x", "//evil.com", "", "https://u:p@evil.com", undefined]) {
    const fragment = draw([node("p", {}, [node("a", { href }, ["click"])])]);
    assert.deepEqual(elements(fragment).map((e) => e.tag), ["p"], String(href));
    assert.equal(textOf(fragment), "click");
  }
});

test("unknown tags are dropped but their text stays; no unknown tag is ever created", () => {
  const fragment = draw([node("script", {}, ["alert(1)"]), node("iframe", { src: "x" }, [node("b", {}, ["inner"])]), node("img", { src: "x", onerror: "x()" }, []), node("p", {}, ["ok"])]);
  assert.deepEqual(elements(fragment).map((e) => e.tag), ["p"]);
  assert.equal(textOf(fragment), "alert(1)innerok");
  for (const tag of ["script", "iframe", "img", "style", "object", "embed", "form", "input", "svg", "math", "link", "meta", "base"]) assert.ok(!ALLOWED_TAGS.has(tag), tag);
});

test("only allowed attributes survive: no event handlers, no style, no ids, no free classes", () => {
  const fragment = draw([node("p", { onclick: "x()", style: "color:red", id: "a", class: "evil", href: "https://e.com" }, ["t"]),
    node("div", { class: "table-wrap", onmouseover: "x()" }, []), node("code", { class: "language-js" }, []), node("code", { class: "language-<script>" }, []),
    node("ol", { start: "5", onclick: "x" }, []), node("ol", { start: "5; alert(1)" }, []), node("td", { class: "align-center" }, [])]);
  const [p, div, code1, code2, ol1, ol2, td] = elements(fragment);
  assert.deepEqual(p.attributes, { dir: "auto" });
  assert.deepEqual(div.attributes, { class: "table-wrap" });
  assert.deepEqual(code1.attributes, { class: "language-js" });
  assert.deepEqual(code2.attributes, {});
  assert.deepEqual(ol1.attributes, { start: "5" });
  assert.deepEqual(ol2.attributes, {});
  assert.deepEqual(td.attributes, { class: "align-center", dir: "auto" });
});

test("text blocks align by their own script (right-to-left text aligns right)", () => {
  for (const element of elements(draw(parseMarkdown("مرحبا\n\n- שלום\n\n> نص\n\n| a |\n|---|\n| b |")))) {
    if (["p", "li", "blockquote", "th", "td"].includes(element.tag)) assert.equal(element.attributes.dir, "auto", element.tag);
  }
});

test("a hostile or broken tree does not throw or run away", () => {
  assert.doesNotThrow(() => draw([null, undefined, 42, {}, { tag: "p" }, { tag: "p", children: "x" }, node("p", null, ["x"])]));
  let deep = ["bottom"];
  for (let k = 0; k < 500; k++) deep = [node("blockquote", {}, deep)];
  const fragment = draw(deep);
  assert.ok(elements(fragment).length <= 42);  // stops at its depth limit instead of recursing without end
});
