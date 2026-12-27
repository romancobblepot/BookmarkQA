// theme.js: the choice is one of three values and is applied as an attribute (11.274).
import assert from "node:assert/strict";
import test from "node:test";

import { applyTheme, normalizeTheme, savedTheme } from "../theme.js";

const fakeRoot = () => { const attrs = {}; return { attrs, setAttribute: (k, v) => { attrs[k] = v; }, removeAttribute: (k) => { delete attrs[k]; } }; };
const fakeStorage = (data = {}) => ({ data, getItem: (k) => data[k] ?? null, setItem: (k, v) => { data[k] = v; } });

test("only system, light and dark are themes; anything else is system", () => {
  assert.equal(normalizeTheme("dark"), "dark");
  assert.equal(normalizeTheme("light"), "light");
  for (const bad of [null, undefined, "", "Dark", "blue", 3]) assert.equal(normalizeTheme(bad), "system");
});

test("the saved choice is read back, and a missing or unreadable store gives system", () => {
  assert.equal(savedTheme(fakeStorage({ theme: "dark" })), "dark");
  assert.equal(savedTheme(fakeStorage({ theme: "junk" })), "system");
  assert.equal(savedTheme(fakeStorage()), "system");
  assert.equal(savedTheme({ getItem() { throw new Error("blocked"); } }), "system");
});

test("a theme is set as the attribute, system removes it, and saving is only on request", () => {
  const root = fakeRoot(), storage = fakeStorage();
  assert.equal(applyTheme("dark", { root, storage }), "dark");
  assert.deepEqual(root.attrs, { "data-theme": "dark" });
  assert.deepEqual(storage.data, {});  // not saved: this was the start-up call
  applyTheme("light", { root, storage, save: true });
  assert.deepEqual([root.attrs["data-theme"], storage.data.theme], ["light", "light"]);
  applyTheme("system", { root, storage, save: true });
  assert.deepEqual([root.attrs["data-theme"], storage.data.theme], [undefined, "system"]);
  applyTheme("nonsense", { root, storage: { setItem() { throw new Error("blocked"); } }, save: true });  // a blocked store does not stop the page
  assert.equal(root.attrs["data-theme"], undefined);
});
