// chats_view.js: the headings of the chat list (11.269).
import assert from "node:assert/strict";
import test from "node:test";

import { clampSidebarWidth, groupLabel, groupSessions, SIDEBAR } from "../chats_view.js";

const NOON = new Date(2026, 11, 27, 12, 0, 0).getTime();  // 27 December 2026, 12:00 local time
const at = (daysAgo, hour = 9) => new Date(2026, 11, 27 - daysAgo, hour, 0, 0).toISOString();

test("a chat sits under the heading for the day it was last changed, by calendar day and not by 24-hour blocks", () => {
  assert.equal(groupLabel(at(0, 0), NOON), "Today");
  assert.equal(groupLabel(at(0, 11), NOON), "Today");
  assert.equal(groupLabel(at(1, 23), NOON), "Yesterday");  // 13 hours ago, but yesterday
  assert.equal(groupLabel(at(2), NOON), "Previous 7 days");
  assert.equal(groupLabel(at(7), NOON), "Previous 7 days");
  assert.equal(groupLabel(at(8), NOON), "Previous 30 days");
  assert.equal(groupLabel(at(30), NOON), "Previous 30 days");
  assert.equal(groupLabel(at(31), NOON), "Older");
});

test("a time that cannot be read or lies in the future counts as today, so no chat is lost from the list", () => {
  assert.equal(groupLabel("not a time", NOON), "Today");
  assert.equal(groupLabel(undefined, NOON), "Today");
  assert.equal(groupLabel(at(-3), NOON), "Today");
});

test("the groups keep the server's order, newest first, and only the headings in use appear", () => {
  const list = [{ session_id: "a", updated_at: at(0) }, { session_id: "b", updated_at: at(0, 8) }, { session_id: "c", updated_at: at(1) }, { session_id: "d", updated_at: at(40) }];
  const groups = groupSessions(list, NOON);
  assert.deepEqual(groups.map((group) => [group.label, group.items.map((item) => item.session_id)]), [["Today", ["a", "b"]], ["Yesterday", ["c"]], ["Older", ["d"]]]);
  assert.deepEqual(groupSessions([], NOON), []);
  assert.deepEqual(groupSessions(undefined, NOON), []);
});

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
