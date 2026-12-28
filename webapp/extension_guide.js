// The "Get the extension" popup (11.293, shortened in 11.295): how to install and use the browser extension, once for Firefox and once for Chrome.
// Plain data and two small helpers, so the wording can be tested; app.js draws it. A step is a short line and, usually, a picture from webapp/guide/
// (real screens with the button circled, or, for the prompts a browser draws itself, a labelled illustration). The files to download are the ones in
// webapp/firefox and webapp/chrome (docs/extension_release.md).

export const FIREFOX_XPI = "/firefox/bookmarkqa.xpi";
export const CHROME_ZIP = "/chrome/bookmarkqa-chrome.zip";

const step = (text, image, alt) => ({ text, ...(image ? { image: `/guide/${image}.png`, alt } : {}) });

const WHAT_IT_DOES = {
  heading: "What it does",
  paragraphs: ["Adds your bookmarks to your knowledge base so you can ask about them here. It only reads them: it never creates, edits, moves or deletes a bookmark."],
};

const FIRST_SETUP = (extra = []) => ({
  heading: "First set-up",
  steps: [
    step("Click the Bookmark watcher icon, then Sign in.", "popup-sign-in", "The extension's popup with the Sign in button circled"),
    ...extra,
    step("Once it says “Signed in”, your bookmarks start syncing within a minute.", "popup-signed-in", "The popup saying Signed in, with the Last check line below"),
  ],
});

const USING_IT = (updates) => ({
  heading: "Using it",
  steps: [
    step("Keep a folder out: tick it under Settings.", "popup-folders", "The popup's Settings with a folder ticked"),
    step("Keep a site out: type it, then click Save.", "popup-sites", "The popup's site box with drive.google.com typed and Save circled"),
    step("Untick On to pause. If many bookmarks vanish at once, it asks: Delete them or Keep them."),
    step("Sign out in the popup stops everything until you sign in again."),
    step(updates),
  ],
});

export const GUIDES = {
  firefox: {
    id: "firefox",
    name: "Firefox",
    needs: "Firefox 140 or newer, on a computer (not Android).",
    download: { label: "Download for Firefox", href: FIREFOX_XPI, download: false },
    sections: [
      WHAT_IT_DOES,
      {
        heading: "Install",
        steps: [
          step("Click Download for Firefox. If Firefox blocks it, click Allow.", "firefox-allow", "Firefox's bar saying it prevented the site, with Allow circled"),
          step("Click Add.", "firefox-add", "Firefox's question “Add Bookmark watcher?” with Add circled"),
          step("To keep the icon visible: puzzle piece, gear, Pin to Toolbar.", "firefox-pin", "Firefox's extensions menu with Pin to Toolbar circled"),
        ],
      },
      FIRST_SETUP([step("If it shows Allow access, click it and accept.", "popup-allow-access", "The popup with the Allow access button circled")]),
      USING_IT("Firefox updates it by itself."),
    ],
  },
  chrome: {
    id: "chrome",
    name: "Chrome",
    needs: "Chrome 126 or newer on a computer. Edge, Brave and other Chromium browsers work the same way.",
    download: { label: "Download for Chrome", href: CHROME_ZIP, download: true },
    sections: [
      WHAT_IT_DOES,
      {
        heading: "Install",
        steps: [
          step("Click Download for Chrome, then unzip the file into a folder you will keep."),
          step("Open chrome://extensions (Edge: edge://extensions) and turn on Developer mode.", "chrome-developer-mode", "Chrome's extensions page with the Developer mode switch circled"),
          step("Click Load unpacked and choose the unzipped folder.", "chrome-load-unpacked", "Chrome's extensions page with Load unpacked circled"),
          step("To keep the icon visible: puzzle piece, pin.", "chrome-pin", "Chrome's extensions menu with the pin circled"),
          step("If Chrome asks at start-up about developer-mode extensions, keep it."),
        ],
      },
      FIRST_SETUP(),
      USING_IT("Chrome does not update it by itself: download the new zip, unzip it over the same folder, click Reload on its card."),
    ],
  },
};

export const GUIDE_IDS = ["firefox", "chrome"];

/** Which guide to open first: the one for the browser being used (Firefox, or anything Chromium-based), else the first. */
export function defaultGuide(userAgent = "") {
  if (/\bFirefox\//.test(userAgent)) return "firefox";
  if (/\b(Chrome|Chromium|Edg|OPR)\//.test(userAgent)) return "chrome";
  return GUIDE_IDS[0];
}
