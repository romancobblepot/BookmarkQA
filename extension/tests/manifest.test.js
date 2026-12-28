import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { test } from "node:test";

import { REQUIRED_ORIGINS } from "../src/lib.js";

const manifest = JSON.parse(readFileSync(new URL("../src/manifest.json", import.meta.url), "utf8"));

test("Chrome's extension ID is pinned by the manifest key (the sign-in return address depends on it)", () => {
  const digest = createHash("sha256").update(Buffer.from(manifest.key, "base64")).digest("hex").slice(0, 32);
  const id = [...digest].map((digit) => String.fromCharCode(97 + Number.parseInt(digit, 16))).join("");
  assert.equal(id, "iiliaebihfoggdconhhhoddkgdklhlcc"); // the address https://<id>.chromiumapp.org/ is in Cognito's callback list
});

test("one manifest serves both browsers: a service worker for Chrome and the same script for Firefox", () => {
  assert.equal(manifest.manifest_version, 3);
  assert.equal(manifest.background.service_worker, "background.js");
  assert.deepEqual(manifest.background.scripts, ["background.js"]);
  assert.equal(manifest.background.type, "module");
});

test("Firefox has a fixed add-on ID (its sign-in return address is derived from it) and says what data leaves the browser", () => {
  const gecko = manifest.browser_specific_settings.gecko;
  assert.equal(gecko.id, "bookmarkqa@bookmarkqa.com");
  assert.equal(gecko.update_url, "https://www.bookmarkqa.com/firefox/updates.json"); // must be in the first signed version: installed copies cannot be given one later
  assert.ok(Number.parseFloat(gecko.strict_min_version) >= 140); // the first version that reads data_collection_permissions
  assert.deepEqual(gecko.data_collection_permissions, { required: ["bookmarksInfo"] });
});

test("the manifest's host permissions cover every address the extension must reach (REQUIRED_ORIGINS), and nothing wider is asked at install", () => {
  for (const origin of REQUIRED_ORIGINS) assert.ok(manifest.host_permissions.includes(origin), origin);
  assert.deepEqual(manifest.host_permissions.filter((origin) => origin.startsWith("https://")).sort(), [...REQUIRED_ORIGINS].sort());
});

test("the icons named in the manifest exist and are PNG files of the size their name says (the Chrome Web Store needs the 128 one)", () => {
  assert.deepEqual(Object.keys(manifest.icons), ["16", "32", "48", "128"]);
  assert.deepEqual(manifest.action.default_icon, manifest.icons);
  for (const [size, path] of Object.entries(manifest.icons)) {
    const bytes = readFileSync(new URL(`../src/${path}`, import.meta.url));
    assert.equal(bytes.subarray(1, 4).toString(), "PNG", path);
    assert.deepEqual([bytes.readUInt32BE(16), bytes.readUInt32BE(20)], [Number(size), Number(size)], path); // width and height, from the PNG header
  }
});

test("the store description is short enough (132 characters at most) and says what the extension is for", () => {
  assert.ok(manifest.description.length <= 132, String(manifest.description.length));
  assert.match(manifest.description, /BookmarkQA/);
});
