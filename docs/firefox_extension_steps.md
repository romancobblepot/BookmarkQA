# The extension in Firefox (11.292)

The same `extension/src` folder works in Chrome and Firefox: one manifest, a service worker for Chrome (`background.service_worker`) and the same script for Firefox (`background.scripts`), plus a fixed Firefox add-on ID `bookmarkqa@bookmarkqa.com` (the sign-in return address depends on it). Needs **Firefox 140 or newer** on a computer (Firefox for Android has no bookmarks API).

## Try it (for yourself, temporary)
1. Install Firefox. Open `about:debugging#/runtime/this-firefox` > **Load Temporary Add-on...** > pick `extension/src/manifest.json`. (It disappears when Firefox closes; a permanent install for other people needs Mozilla's signing, which is not done.)
2. Click the extension's toolbar icon (puzzle piece > Bookmark watcher). If the popup says it "is not yet allowed to reach the BookmarkQA server", click **Allow access** and accept Firefox's prompt.
3. **Find the sign-in return address:** on the `about:debugging` page, under the extension, click **Inspect**; in the console that opens, run `browser.identity.getRedirectURL()` and copy the result (an address like `https://<letters and digits>.extensions.allizom.org/`). It is not a secret.
4. Cognito > the app client > Login pages > Edit > **Allowed callback URLs** > add that address. Keep the others (the Chrome `chromiumapp.org` one, `www.bookmarkqa.com/callback`, the two localhost ones). Save.
5. In the popup, **Sign in** with the test user; the popup should then say "Signed in." and, within a minute, "list last sent ...".

## Notes
- A temporary add-on gets the same ID each time because the ID is fixed in the manifest, so step 4 is needed once.
- If sign-in ends on a Cognito `redirect_mismatch` page, the address from step 3 is not in the callback list yet.
- Safari is not covered (needs an Xcode conversion and a paid Apple developer account).
- Checked without a real Firefox on the Mac: `npx web-ext lint --source-dir extension/src` (0 errors; 2 expected warnings: the service worker is ignored by Firefox, and Firefox for Android needs 142), and a temporary install into Firefox 159 with `web-ext run`.
