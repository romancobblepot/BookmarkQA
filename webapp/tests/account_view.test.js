// account_view.js: the exact words for "Delete my account" (crawler_architecture.md 11.203) and the texts for each answer. The server's text is in indexer/config.py.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import { ApiError, deleteAccount } from "../api.js";
import { CONFIRMATION, DONE_TEXT, failureText, matches } from "../account_view.js";

test("the words are the server's own (one source: the Python config)", () => {
  const config = readFileSync(new URL("../../src/indexer/config.py", import.meta.url), "utf8");
  assert.equal(config.match(/^DELETE_CONFIRMATION = "([^"]+)"/m)[1], CONFIRMATION);
});

test("only the exact words, with or without spaces around them, count", () => {
  assert.equal(matches(CONFIRMATION), true);
  assert.equal(matches(`  ${CONFIRMATION}\n`), true);
  for (const wrong of ["", " ", "delete my account", "Delete my account and all my data", CONFIRMATION.toUpperCase(), `${CONFIRMATION}.`, `${CONFIRMATION} please`,
    CONFIRMATION.replace(/ /g, "  "), CONFIRMATION.slice(0, -1), "delete\u00a0my account and all my data", null, undefined, 5]) {
    assert.equal(matches(wrong), false, String(wrong));
  }
});

test("each failure has its own plain words, and a 502 says the data is on its way and that repeating is safe", () => {
  assert.match(failureText(new ApiError(0, "could not reach the server", "network")), /Nothing was deleted/);
  assert.match(failureText(new ApiError(502, "your data deletion is queued, but the login could not be deleted: try again")), /being deleted, but your login could not be removed.*safe/);
  assert.match(failureText(new ApiError(400, "x")), /Nothing was deleted/);
  assert.equal(failureText(new ApiError(500, "internal error")), "Could not delete the account: internal error. Nothing was deleted.");
  assert.equal(failureText(new Error("")), "Could not delete the account. Nothing was deleted.");
  assert.match(DONE_TEXT, /being deleted/);
  assert.match(DONE_TEXT, /new, empty account/);
});

test("deleteAccount posts exactly the confirmation to /account/delete with the token", async () => {
  const calls = [];
  const fetchFn = async (url, init) => { calls.push([url, init.method, init.headers.Authorization, init.body]); return { ok: true, status: 202, json: async () => ({ status: "queued", id: "j1", login: "deleted" }) }; };
  assert.deepEqual(await deleteAccount("T", CONFIRMATION, { fetchFn, base: "https://api.test" }), { status: "queued", id: "j1", login: "deleted" });
  assert.deepEqual(calls, [["https://api.test/account/delete", "POST", "Bearer T", JSON.stringify({ confirm: CONFIRMATION })]]);
  const failing = async () => ({ ok: false, status: 502, json: async () => ({ error: "login could not be deleted" }) });
  await assert.rejects(deleteAccount("T", CONFIRMATION, { fetchFn: failing, base: "https://api.test" }), (error) => error.status === 502);
});
