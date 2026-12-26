// Tests of the Markdown renderer (crawler_architecture.md 11.191 M4): a reviewed corpus (special characters, Unicode, special fonts,
// numbers, identifiers, lists, tables, links, hostile input, combinations), a leftover-marker check on every case, hand-written expectations,
// the security rules, streaming prefixes, and random-input tests.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { render, ALLOWED_TAGS } from "../dom.js";
import { findLeftovers } from "../leftovers.js";
import { parseMarkdown, safeHref, toHtml } from "../markdown.js";
import { elements, fakeDocument, textOf } from "./fake_dom.js";

const cases = JSON.parse(readFileSync(new URL("./markdown_cases.json", import.meta.url), "utf8"));
const html = (source) => toHtml(parseMarkdown(source));

/** Every node is an allowed tag with allowed attributes; links are http(s) only; nothing but strings and nodes. */
function assertValid(nodes, where = "") {
  assert.ok(Array.isArray(nodes), `${where}: children must be a list`);
  for (const node of nodes) {
    if (typeof node === "string") continue;
    assert.ok(ALLOWED_TAGS.has(node.tag), `${where}: tag ${node.tag} is not allowed`);
    for (const [name, value] of Object.entries(node.attrs)) {
      assert.ok(["href", "class", "start"].includes(name), `${where}: attribute ${name} is not allowed`);
      assert.equal(typeof value, "string");
    }
    if (node.tag === "a") {
      assert.match(node.attrs.href ?? "", /^https?:\/\/[^\s]+$/i, `${where}: link without an http(s) address`);
      assert.ok(!new URL(node.attrs.href).username, `${where}: link with a user name`);
    }
    assertValid(node.children, where);
  }
}

test("the reviewed corpus renders exactly as reviewed", () => {
  assert.ok(cases.length >= 350, `corpus has ${cases.length} cases`);
  for (const { input, html: expected } of cases) assert.equal(html(input), expected, `input ${JSON.stringify(input.slice(0, 80))}`);
});

test("no raw Markdown is left in any case, except the kinds the case lists (a literal that was typed or an unfinished one)", () => {
  for (const { input, allow } of cases) {
    const left = findLeftovers(parseMarkdown(input)).filter((l) => !allow.includes(l.kind));
    assert.deepEqual(left, [], `input ${JSON.stringify(input.slice(0, 80))}`);
  }
});

test("a leftover marker is found when there is one (the checker itself works)", () => {
  const found = (nodes) => findLeftovers(nodes).map((l) => l.kind);
  assert.deepEqual(found(["a **b** c"]), ["bold-marker"]);
  assert.deepEqual(found([{ tag: "p", attrs: {}, children: ["# heading"] }]), ["heading-marker"]);
  assert.deepEqual(found([{ tag: "li", attrs: {}, children: ["- nested"] }]), ["bullet-marker"]);
  assert.deepEqual(found(["see [x](https://e.com)"]), ["link-syntax"]);
  assert.deepEqual(found(["use `code`"]), ["backtick"]);
  assert.deepEqual(found(["Tom &amp; Jerry"]), ["entity"]);
  assert.deepEqual(found(["| a |\n|---|"]), ["table-rule"]);
  assert.deepEqual(found([{ tag: "code", attrs: {}, children: ["**kept** `as is`"] }]), []);
  assert.deepEqual(found(["2*3*4 and snake_case_name and 5 * 6 and 1,234.56"]), []);
});

const EXPECTED = [
  ["**b**", "<p><strong>b</strong></p>"],
  ["__b__", "<p><strong>b</strong></p>"],
  ["*i* and _i_", "<p><em>i</em> and <em>i</em></p>"],
  ["***x***", "<p><em><strong>x</strong></em></p>"],
  ["`c`", "<p><code>c</code></p>"],
  ["~~s~~", "<p><del>s</del></p>"],
  ["# T\n\ntext", "<h1>T</h1><p>text</p>"],
  ["- a\n- b", "<ul><li>a</li><li>b</li></ul>"],
  ["1. a\n2. b", "<ol><li>a</li><li>b</li></ol>"],
  ["3. a\n4. b", '<ol start="3"><li>a</li><li>b</li></ol>'],
  ["- a\n  - b", "<ul><li>a<ul><li>b</li></ul></li></ul>"],
  ["> q", "<blockquote><p>q</p></blockquote>"],
  ["---", "<hr>"],
  ["a  \nb", "<p>a<br>b</p>"],
  ["a\nb", "<p>a<br>b</p>"],
  ["```js\nlet a = 1 * 2;\n```", '<pre><code class="language-js">let a = 1 * 2;</code></pre>'],
  ["| a | b |\n|---|---|\n| 1 | 2 |", '<div class="table-wrap"><table><thead><tr><th>a</th><th>b</th></tr></thead><tbody><tr><td>1</td><td>2</td></tr></tbody></table></div>'],
  ["[t](https://example.com)", '<p><a href="https://example.com/">t</a></p>'],
  // identifiers and numbers stay as typed
  ["snake_case_name", "<p>snake_case_name</p>"],
  ["my_file_v2.py and a_b_c_d", "<p>my_file_v2.py and a_b_c_d</p>"],
  ["2*3*4 = 24", "<p>2*3*4 = 24</p>"],
  ["2 * 3 * 4", "<p>2 * 3 * 4</p>"],
  ["1,234.56 and 1.5e10 and 3/4 and 50% and $5 and $10", "<p>1,234.56 and 1.5e10 and 3/4 and 50% and $5 and $10</p>"],
  ["version 1.2.3 and 2024-12-24 and +1 (555) 123-4567", "<p>version 1.2.3 and 2024-12-24 and +1 (555) 123-4567</p>"],
  ["The year was\n2024. Good", "<p>The year was<br>2024. Good</p>"],
  ["1.5 is not a list", "<p>1.5 is not a list</p>"],
  ["**$1,299.99** (12.5% off)", "<p><strong>$1,299.99</strong> (12.5% off)</p>"],
  // special characters are text, never markup
  ["Tom & Jerry <3 a < b > c", "<p>Tom &amp; Jerry &lt;3 a &lt; b &gt; c</p>"],
  ["<script>alert(1)</script>", "<p>&lt;script&gt;alert(1)&lt;/script&gt;</p>"],
  ["&lt;b&gt; &amp; &copy; &#65;", "<p>&lt;b&gt; &amp; © A</p>"],
  ["\\*lit\\* \\_x\\_ \\# \\[a](b)", "<p>*lit* _x_ # [a](b)</p>"],
  ["a<br>b", "<p>a<br>b</p>"],
  // scripts and special fonts
  ["日本語 **太字** と *斜体*", "<p>日本語 <strong>太字</strong> と <em>斜体</em></p>"],
  ["**「中文」**很好 和 *“引用”*后面", "<p><strong>「中文」</strong>很好 和 <em>“引用”</em>后面</p>"],
  ["مرحبا **بالعالم** 123", "<p>مرحبا <strong>بالعالم</strong> 123</p>"],
  ["שלום _עולם_", "<p>שלום <em>עולם</em></p>"],
  ["𝐁𝐨𝐥𝐝 **x** 𝘐𝘵𝘢𝘭𝘪𝘤 ＡＢＣ ᴀʙᴄ ⓐⓑⓒ", "<p>𝐁𝐨𝐥𝐝 <strong>x</strong> 𝘐𝘵𝘢𝘭𝘪𝘤 ＡＢＣ ᴀʙᴄ ⓐⓑⓒ</p>"],
  ["**𝐁𝐨𝐥𝐝** and _𝘐𝘵𝘢𝘭𝘪𝘤_", "<p><strong>𝐁𝐨𝐥𝐝</strong> and <em>𝘐𝘵𝘢𝘭𝘪𝘤</em></p>"],
  ["**🎉**party and 👨‍👩‍👧‍👦 and 🇮🇳 and 👍🏽", "<p><strong>🎉</strong>party and 👨‍👩‍👧‍👦 and 🇮🇳 and 👍🏽</p>"],
  ["e\u0301 **e\u0301** x\u0308", "<p>e\u0301 <strong>e\u0301</strong> x\u0308</p>"],
  ["“**quoted**” (**paren**) «**g**»", "<p>“<strong>quoted</strong>” (<strong>paren</strong>) «<strong>g</strong>»</p>"],
  // combinations
  ["- **Qty:** 1,000 × €3,50 = **€3.500,00**\n- _snake_case_ & `a_b`", "<ul><li><strong>Qty:</strong> 1,000 × €3,50 = <strong>€3.500,00</strong></li><li><em>snake_case</em> &amp; <code>a_b</code></li></ul>"],
  ["| 名前 | Price |\n|:--|--:|\n| **café** ☕ | $4.50 |", '<div class="table-wrap"><table><thead><tr><th class="align-left">名前</th><th class="align-right">Price</th></tr></thead><tbody><tr><td class="align-left"><strong>café</strong> ☕</td><td class="align-right">$4.50</td></tr></tbody></table></div>'],
];

test("hand-written expectations", () => {
  for (const [input, expected] of EXPECTED) assert.equal(html(input), expected, JSON.stringify(input));
});

test("control characters and bidirectional overrides are removed", () => {
  assert.equal(html("a\u0000b\u0007c\u202Ed\u202C"), "<p>abcd</p>");
  assert.equal(html("x\r\ny\rz"), "<p>x<br>y<br>z</p>");
});

test("only http(s) links without a user name become links", () => {
  const link = (source) => /<a href="([^"]*)"/.exec(html(source))?.[1] ?? null;
  assert.equal(link("[a](https://example.com/x)"), "https://example.com/x");
  assert.equal(link("[a](http://example.com)"), "http://example.com/");
  for (const bad of ["javascript:alert(1)", "JAVASCRIPT:alert(1)", "data:text/html,x", "vbscript:x", "//evil.com", "/relative", "mailto:a@b.co", "ftp://x.com", "https://u:p@evil.com", "https://google.com@evil.com", "https://", "https://exa\u200bmple.com"]) {
    assert.equal(link(`[a](${bad})`), null, bad);
    assert.equal(link(`<${bad}>`), null, bad);
  }
  assert.equal(safeHref("https://example.com/a b"), null);
  assert.equal(safeHref("https://example.com/\u202e"), null);
  assert.equal(safeHref(`https://example.com/${"a".repeat(3000)}`), null);
});

test("images are not loaded: they become links with their text", () => {
  assert.equal(html("![alt text](https://e.com/i.png)"), '<p><a href="https://e.com/i.png">alt text</a></p>');
  assert.ok(!/<img/.test(html("![a](https://e.com/i.png) <img src=x>")));
});

test("link definitions, reference links and footnotes", () => {
  assert.equal(html("[a][x] and [x]\n\n[x]: https://e.com/p"), '<p><a href="https://e.com/p">a</a> and <a href="https://e.com/p">x</a></p>');
  assert.equal(html("```\n[x]: https://e.com\n```"), "<pre><code>[x]: https://e.com</code></pre>");
  assert.equal(html("[nope][zz]"), "<p>[nope][zz]</p>");
  assert.equal(html("text[^1]\n\n[^1]: the note"), "<p>text[1]</p><p>[1] the note</p>");
});

test("tables keep every cell, a pipe can be escaped", () => {
  assert.equal(html("| a |\n|---|\n| 1 | 2 |"), '<div class="table-wrap"><table><thead><tr><th>a</th><th></th></tr></thead><tbody><tr><td>1</td><td>2</td></tr></tbody></table></div>');
  assert.equal(html("| a | b |\n|---|---|\n| x\\|y | z |"), '<div class="table-wrap"><table><thead><tr><th>a</th><th>b</th></tr></thead><tbody><tr><td>x|y</td><td>z</td></tr></tbody></table></div>');
});

test("every case and every special input gives only allowed tags and attributes, and renders", () => {
  for (const { input } of cases) {
    const tree = parseMarkdown(input);
    assertValid(tree, input.slice(0, 60));
    const fragment = render(tree, fakeDocument);
    for (const element of elements(fragment)) assert.ok(ALLOWED_TAGS.has(element.tag), element.tag);
  }
});

test("every prefix of every case renders (an answer that is still streaming), and the whole text renders as the full case", () => {
  for (const { input, html: expected } of cases) {
    const text = input.slice(0, 400);
    for (let end = 0; end <= text.length; end += end < 60 ? 1 : 7) assertValid(parseMarkdown(text.slice(0, end)));
    if (input.length <= 400) assert.equal(html(text), expected);
  }
});

test("a half-finished answer draws as sensible text and then fixes itself", () => {
  assert.equal(html("**bold"), "<p>**bold</p>");
  assert.equal(html("**bold**"), "<p><strong>bold</strong></p>");
  assert.equal(html("```js\nlet a"), '<pre><code class="language-js">let a</code></pre>');
  assert.equal(html("```js\nlet a\n```"), '<pre><code class="language-js">let a</code></pre>');
  assert.equal(html("[docs](https://exa"), '<p>[docs](<a href="https://exa/">https://exa</a></p>');
  assert.equal(html("[docs](https://example.com)"), '<p><a href="https://example.com/">docs</a></p>');
});

// ---------------------------------------------------------------- random input

function random(seed) {  // mulberry32: the same seed always gives the same strings
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

const WORDS = ["alpha", "Beta", "gamma_delta", "snake_case", "café", "naïve", "日本語", "中文", "한국어", "العربية", "עברית", "Русский", "Ελληνικά", "हिन्दी", "ไทย",
  "𝐁𝐨𝐥𝐝", "𝘐𝘵𝘢𝘭𝘪𝘤", "ＡＢＣ", "ᴀʙᴄ", "😀", "🎉", "👨‍👩‍👧‍👦", "é", "Ünï", "ß", "1,234.56", "3.14", "50%", "$5", "2024-12-24", "v1.2.3", "a1", "b22", "7"];
const SYNTAX_SAFE = [" ", " ", " ", "\n", "\n\n", "**", "*", "_", "__", "~~strike~~", " ` ", " `` ", "\n```\n", "# ", "## ", "> ", "- ", "* ", "+ ", "1. ", "2) ", "\\", "\\*", "|", " | ",
  "\n|---|---|\n", "[", "]", "[w](https://e.com/p)", " https://e.com/a_b ", "<https://e.com/c>", "    ", "  ", "---", "\n---\n", "- - ", "# ", "***"];
const SYNTAX_ANY = [...SYNTAX_SAFE, "&", "&amp;", "&#65;", "&unknown;", "<", ">", "<br>", "<script>", "</b>", "\"", "'", "(", ")", "![", "](", "javascript:", "https://", "\t", "\r\n", "\u0000", "\u202e", "\u200b", "\u200d",
  "0", "1", "10. ", "[x] ", "[ ] ", "[^1]", "[^1]: ", "[a]: https://e.com\n", "\n|", "|:-:|", "~~~", "~", "$", "%", "^", "{", "}", "`", "```", "!", "@", "#"];

function randomText(next, vocabulary, length) {
  let text = "";
  for (let k = 0; k < length; k++) text += next() < 0.45 ? WORDS[Math.floor(next() * WORDS.length)] : vocabulary[Math.floor(next() * vocabulary.length)];
  return text;
}

const lettersOf = (strings) => {
  const counts = new Map();
  for (const ch of strings.join("").toLowerCase()) if (/\p{L}/u.test(ch) && ch !== "x") counts.set(ch, (counts.get(ch) ?? 0) + 1);
  return counts;
};

function everyString(nodes) {
  const out = [];
  const walk = (list) => list.forEach((n) => {
    if (typeof n === "string") out.push(n);
    else { out.push(...Object.values(n.attrs)); walk(n.children); }
  });
  walk(nodes);
  return out;
}

test("random text with Markdown syntax never loses a letter (4,000 strings)", () => {
  const next = random(20261224);
  for (let k = 0; k < 4000; k++) {
    const input = randomText(next, SYNTAX_SAFE, 1 + Math.floor(next() * 40));
    const tree = parseMarkdown(input);
    assertValid(tree, JSON.stringify(input));
    const before = lettersOf([input]), after = lettersOf(everyString(tree));
    for (const [letter, count] of before) assert.ok((after.get(letter) ?? 0) >= count, `lost "${letter}" in ${JSON.stringify(input)}`);
  }
});

test("random hostile input (entities, tags, controls, brackets, quotes) never throws and stays valid, and is fast (4,000 strings)", () => {
  const next = random(7);
  const started = performance.now();
  for (let k = 0; k < 4000; k++) {
    const input = randomText(next, SYNTAX_ANY, 1 + Math.floor(next() * 60));
    const tree = parseMarkdown(input);
    assertValid(tree, JSON.stringify(input));
    const fragment = render(tree, fakeDocument);
    for (const element of elements(fragment)) assert.ok(ALLOWED_TAGS.has(element.tag));
    assert.ok(!/\u0000|\u202e/.test(textOf(fragment)));
  }
  assert.ok(performance.now() - started < 15000, "too slow");
});

test("large and deeply nested input stays fast and bounded", () => {
  const started = performance.now();
  for (const input of ["*".repeat(20000), "_".repeat(20000), "[".repeat(5000), "](".repeat(5000), "`".repeat(5000), "> ".repeat(2000) + "x", "- ".repeat(2000) + "x",
    "**a** ".repeat(5000), "[a](https://e.com) ".repeat(2000), "a *b* ".repeat(5000), "| a |\n|---|\n" + "| x |\n".repeat(5000), "a\n".repeat(20000)]) {
    assertValid(parseMarkdown(input));
  }
  assert.ok(performance.now() - started < 20000, "too slow");
});
