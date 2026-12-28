import assert from "node:assert/strict";
import { test } from "node:test";

import { CHROME_ZIP, FIREFOX_XPI, GUIDES, GUIDE_IDS, defaultGuide } from "../extension_guide.js";

const allText = (guide) => guide.sections.flatMap((section) => [...(section.paragraphs ?? []), ...(section.steps ?? [])]).join("\n");

test("there is a guide for Firefox and one for Chrome, Firefox first, each with a download, a requirement line and the four sections", () => {
  assert.deepEqual(GUIDE_IDS, ["firefox", "chrome"]);
  for (const id of GUIDE_IDS) {
    const guide = GUIDES[id];
    assert.equal(guide.id, id);
    assert.ok(guide.needs && guide.download.label && guide.download.href.startsWith("/"));
    assert.deepEqual(guide.sections.map((section) => section.heading), ["What it does", "Install", "First set-up", "Using it"]);
    for (const section of guide.sections) assert.ok((section.paragraphs?.length ?? 0) + (section.steps?.length ?? 0) > 0, `${id}: ${section.heading} is empty`);
  }
});

test("the downloads point at the files the site serves, and only the Chrome one is saved as a file (Firefox must install it)", () => {
  assert.equal(GUIDES.firefox.download.href, FIREFOX_XPI);
  assert.equal(GUIDES.chrome.download.href, CHROME_ZIP);
  assert.equal(FIREFOX_XPI, "/firefox/bookmarkqa.xpi");
  assert.equal(CHROME_ZIP, "/chrome/bookmarkqa-chrome.zip");
  assert.equal(GUIDES.firefox.download.download, false);
  assert.equal(GUIDES.chrome.download.download, true);
});

test("each guide tells the right install story for its browser and the shared parts are the same", () => {
  assert.match(allText(GUIDES.firefox), /Add Bookmark watcher/);
  assert.match(allText(GUIDES.firefox), /Allow access/);
  assert.doesNotMatch(allText(GUIDES.firefox), /Load unpacked|Developer mode/);
  assert.match(allText(GUIDES.chrome), /Load unpacked/);
  assert.match(allText(GUIDES.chrome), /Developer mode/);
  assert.doesNotMatch(allText(GUIDES.chrome), /Allow access/);  // Chrome grants the access at install
  for (const id of GUIDE_IDS) {
    assert.match(allText(GUIDES[id]), /never creates, edits, moves or deletes/);
    assert.match(allText(GUIDES[id]), /Sign in/);
    assert.match(allText(GUIDES[id]), /Delete them/);
  }
});

test("the guide opens on the browser being used: Firefox, anything Chromium-based, otherwise the first", () => {
  assert.equal(defaultGuide("Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:140.0) Gecko/20100101 Firefox/140.0"), "firefox");
  assert.equal(defaultGuide("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"), "chrome");
  assert.equal(defaultGuide("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36 Edg/130.0.0.0"), "chrome");
  assert.equal(defaultGuide("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Safari/605.1.15"), "firefox");
  assert.equal(defaultGuide(), "firefox");
});
