# Releasing the browser extension (11.293)

People get the extension from **Account > Get the extension** in the web app (the popup in `webapp/extension_guide.js` explains install, set-up and use for Firefox and Chrome).

| File on the site | What it is | Made by |
|---|---|---|
| `/chrome/bookmarkqa-chrome.zip` | the extension folder, unzipped by the person and loaded with "Load unpacked" | `python3 extension/package.py chrome` |
| `/firefox/bookmarkqa.xpi` | the extension **signed by Mozilla** (unlisted, self-hosted); Firefox installs it from the link | `python3 extension/package.py firefox SIGNED_FILE` |
| `/firefox/updates.json` | tells installed Firefox copies the newest version, its address and its sha256 | the same command |

`webapp/_headers` serves the `.xpi` as `application/x-xpinstall` (Firefox only installs a link served that way) and `updates.json` as JSON. A test (`tests/test_extension_release.py`) fails if the Chrome zip is older than `extension/src`.

## First Firefox release (0.7.0): your steps
1. The upload zip is made by `python3 extension/package.py amo ~/BookmarkQA-extension-upload` (already there: `bookmarkqa-0.7.0.zip`; make it again if `extension/src` changed).
2. addons.mozilla.org > sign in with a Mozilla account > **Developer Hub** > **Submit a New Add-on** > **On your own** (unlisted: Mozilla signs it by an automatic check and does not list it) > upload the zip. If it asks about source code, say it is not minified or generated. If it asks about data: it sends bookmark addresses, names, folder names and dates to your own server.
3. When it says it is signed, **download the signed `.xpi`** (Mozilla keeps the file under your add-on's "Manage Status & Versions").
4. `python3 extension/package.py firefox ~/Downloads/<the signed file>.xpi` (it refuses an unsigned file, another version or another add-on ID; it writes `webapp/firefox/bookmarkqa.xpi` and `webapp/firefox/updates.json`).
5. Run the tests, commit, push, merge to `main` (Cloudflare serves the files in about a minute). Check: `curl -sI https://www.bookmarkqa.com/firefox/bookmarkqa.xpi` shows `content-type: application/x-xpinstall`.
6. In Firefox open the site, Account > Get the extension > Download for Firefox, and install.

The `update_url` in the manifest must be in this first signed version (installed copies cannot be given one later). Mozilla's own lint rejects it for add-ons it hosts, so lint this one self-hosted: `npx web-ext lint --source-dir extension/src --self-hosted`.

## Every later release
1. Raise `version` in `extension/src/manifest.json` (Firefox and Chrome share it; Firefox needs a higher number each time).
2. `python3 extension/package.py chrome` and `python3 extension/package.py amo ~/BookmarkQA-extension-upload`; upload the new zip to Mozilla, download the signed file, `python3 extension/package.py firefox <signed file>`.
3. Tests, commit, push, merge. Firefox copies update themselves (they ask `updates.json`, about once a day). **Chrome copies do not:** tell the people to download the new zip, unzip it over the same folder and click Reload on the extension's card.

## Chrome Web Store
Listing text, dashboard answers, screenshots and the store zip (`python3 extension/package.py store DIR`, which leaves out the pinned key, the Firefox entries and the localhost addresses) are in `docs/chrome_web_store.md`. Until it is approved, the popup keeps the zip guide for Chrome.

## The guide's pictures
The pictures in the "Get the extension" popup are in `webapp/guide/`. `uv run python extension/guide_images.py` makes them again (real popup and Chrome extensions page with the button circled; Firefox's own prompts and the toolbar menus are drawn by hand and marked "illustration"). Run it after the popup or its wording changes, look at them, commit them. If you take real Firefox screenshots, replace `firefox-allow.png`, `firefox-add.png` and `firefox-pin.png`.

## Notes
- The Chrome extension keeps the same ID everywhere (the `key` in the manifest), so its sign-in return address is always the one registered in Cognito. Firefox's is `https://f24ed9ed5e30080fc2c0660472fc9557bb28f10f.extensions.allizom.org/` (derived from the add-on ID). Both are in the Cognito callback list.
- Sign-up stays closed: anyone you give the link to still needs an account you create for them.
- Not done: the Chrome Web Store (then the Chrome text in the popup changes), Safari, Edge/Firefox store listings.
