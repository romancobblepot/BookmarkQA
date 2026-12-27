// chats_view.js: the sidebar width limits (11.269).
import assert from "node:assert/strict";
import test from "node:test";

import { clampSidebarWidth, SIDEBAR, splitPinned } from "../chats_view.js";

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

test("pinned chats are split off in the server's order and every other chat, also one without the flag, stays in the rest", () => {
  const list = [{ session_id: "a", pinned: true }, { session_id: "b", pinned: true }, { session_id: "c", pinned: false }, { session_id: "d" }, null];
  const { pinned, recent } = splitPinned(list);
  assert.deepEqual(pinned.map((s) => s.session_id), ["a", "b"]);
  assert.deepEqual(recent.map((s) => s?.session_id), ["c", "d", undefined]);
  assert.deepEqual(splitPinned(undefined), { pinned: [], recent: [] });
});
