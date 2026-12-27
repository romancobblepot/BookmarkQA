// chats_view.js: the sidebar width limits (11.269).
import assert from "node:assert/strict";
import test from "node:test";

import { clampSidebarWidth, SIDEBAR } from "../chats_view.js";

test("the sidebar width stays between 220 and 520 pixels and at most half of the window, and a bad value gives the default", () => {
  assert.equal(clampSidebarWidth(300, 1280), 300);
  assert.equal(clampSidebarWidth(100, 1280), SIDEBAR.min);
  assert.equal(clampSidebarWidth(900, 1920), SIDEBAR.max);
  assert.equal(clampSidebarWidth(900, 800), 400);  // half of a narrow window
  assert.equal(clampSidebarWidth(300, 300), 220);  // a tiny window: the minimum wins
  assert.equal(clampSidebarWidth(280.6, 1280), 281);
  assert.equal(clampSidebarWidth("abc"), SIDEBAR.default);
  assert.equal(clampSidebarWidth(null), SIDEBAR.min);  // null counts as the number 0: the minimum
  assert.equal(clampSidebarWidth(undefined), SIDEBAR.default);
});
