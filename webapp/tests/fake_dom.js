// A stand-in for `document`, just enough for dom.js, so the tests run in node without a browser.
class Node {
  constructor() { this.children = []; }
  appendChild(child) { this.children.push(child); return child; }
}

class Element extends Node {
  constructor(tag) { super(); this.tag = tag; this.attributes = {}; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
}

class Text {
  constructor(text) { this.text = text; }
}

export const fakeDocument = {
  createDocumentFragment: () => new Node(),
  createElement: (tag) => new Element(tag),
  createTextNode: (text) => new Text(text),
};

/** Every element in a fake tree, in order. */
export function elements(root) {
  const found = [];
  const walk = (node) => {
    for (const child of node.children ?? []) {
      if (child instanceof Element) { found.push(child); walk(child); }
    }
  };
  walk(root);
  return found;
}

/** All text of a fake tree, in order. */
export function textOf(root) {
  let text = "";
  const walk = (node) => {
    for (const child of node.children ?? []) {
      if (child instanceof Text) text += child.text;
      else walk(child);
    }
  };
  walk(root);
  return text;
}
