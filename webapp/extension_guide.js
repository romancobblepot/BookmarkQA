// The "Get the extension" popup (11.293): what the browser extension does, how to install it and how to use it, once for Firefox and once for Chrome.
// Plain data and two small helpers, so the wording can be tested; app.js draws it. The files are the ones in webapp/firefox and webapp/chrome (docs/extension_release.md).

export const FIREFOX_XPI = "/firefox/bookmarkqa.xpi";
export const CHROME_ZIP = "/chrome/bookmarkqa-chrome.zip";

const WHAT_IT_DOES = {
  heading: "What it does",
  paragraphs: [
    "The extension watches your browser bookmarks and adds those pages to your knowledge base, so you can ask questions about them in this app.",
    "It checks once a minute and sends only what is new or removed. What leaves your browser is each bookmark's address, name, folder names and dates, never the page you are looking at and never your browsing history. The pages themselves are read by the BookmarkQA server.",
    "It only reads your bookmarks: it never creates, edits, moves or deletes one.",
  ],
};

const FIRST_SETUP = (extra = []) => ({
  heading: "First set-up",
  steps: [
    "Click the extension's icon in the toolbar to open its popup (it is called Bookmark watcher).",
    ...extra,
    "Click Sign in and sign in with your BookmarkQA account in the window that opens. When it is done the popup says “Signed in.”",
    "Within a minute your bookmarks start going to your knowledge base. The popup's “Last check” line shows when it last looked. Open My bookmarks in this app to follow the indexing.",
  ],
});

const USING_IT = (updates) => ({
  heading: "Using it",
  steps: [
    "Folders never sent: in the popup's Settings, tick a folder to keep everything in it out. A bookmark that is also saved outside the ticked folders is still sent.",
    "Sites never sent: in Settings, type a site's name (for example drive.google.com), one per line, then click Save. Changes apply within a minute.",
    "On: untick it to pause the extension. Nothing is sent or fetched while it is off.",
    "Check against the server compares your bookmarks with your knowledge base. Retry pages not indexed sends again the bookmarks the server does not have.",
    "If a lot of bookmarks disappear at once, the popup asks first: Delete them removes those pages from your knowledge base, Keep them leaves them there.",
    "Sign out in the popup stops the extension from sending anything until you sign in again.",
    updates,
  ],
});

export const GUIDES = {
  firefox: {
    id: "firefox",
    name: "Firefox",
    needs: "Firefox 140 or newer, on a computer (not on Android).",
    download: { label: "Download for Firefox", href: FIREFOX_XPI, download: false },
    sections: [
      WHAT_IT_DOES,
      {
        heading: "Install",
        steps: [
          "Click Download for Firefox above.",
          "Firefox may say it stopped this site from asking to install an add-on: click Allow. Then, when it asks “Add Bookmark watcher?”, click Add.",
          "To keep the icon in the toolbar, click the puzzle-piece button, then the gear next to Bookmark watcher and choose Pin to Toolbar.",
        ],
      },
      FIRST_SETUP(["If the popup says it is not yet allowed to reach the BookmarkQA server, click Allow access and accept Firefox's question."]),
      USING_IT("Firefox updates the extension by itself when a new version is published."),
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
          "It is not in the Chrome Web Store yet, so it is installed from a folder. Click Download for Chrome above to get a .zip file.",
          "Unzip it into a folder you will keep. Chrome reads the extension from that folder, so do not move or delete it.",
          "Open chrome://extensions (in Edge: edge://extensions) and turn on Developer mode, at the top right.",
          "Click Load unpacked and choose the unzipped folder. Bookmark watcher appears in the list.",
          "To keep the icon in the toolbar, click the puzzle-piece button and then the pin next to Bookmark watcher.",
          "When Chrome starts it may ask whether to keep extensions in developer mode: keep it.",
        ],
      },
      FIRST_SETUP(),
      USING_IT("Chrome does not update this one by itself: when a new version is published, download the new .zip, unzip it over the same folder, and click Reload on its card in chrome://extensions."),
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
