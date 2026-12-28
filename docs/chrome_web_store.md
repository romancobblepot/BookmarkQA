# Chrome Web Store listing (11.294)

Goal: people click "Add to Chrome" instead of unzipping a folder. **Unlisted** at first: anyone with the link can install, search does not show it, so it fits the closed sign-up. It can be switched to Public later.

## What is ready (in `~/BookmarkQA-store-listing/`, outside the repo)
| File | Use |
|---|---|
| `bookmarkqa-store-0.7.0.zip` | the package to upload (`python3 extension/package.py store ~/BookmarkQA-store-listing`): no pinned `key`, no Firefox entries, no localhost addresses |
| `1_ask_your_bookmarks.png`, `2_the_extension.png`, `3_your_bookmark_list.png` | screenshots, 1280x800, invented data only |
| the 128x128 icon | inside the zip (`extension/src/icons/icon128.png`); upload the same file as the store icon |

The privacy policy is `https://www.bookmarkqa.com/privacy` (live after the next merge to `main`; the store form needs the address, so merge first). Read it once: it is the page Google and your users will hold you to.

## Your steps (Google's website; no keys or passwords in chat)
1. Open the Chrome Web Store developer dashboard with your Google account, accept the developer agreement, pay the one-time $5 fee. Turn on 2-step verification if it asks. If it asks for a contact email, use one you do not mind being shown to the public (a separate address is better than a personal one).
2. **Add new item**, upload `bookmarkqa-store-0.7.0.zip`.
3. **Store listing** tab: paste the text below, upload the icon and the three screenshots, category **Productivity**, language English.
4. **Privacy** tab: paste the single purpose and the permission reasons below, answer the data questions as below, privacy policy address above.
5. **Distribution** tab: visibility **Unlisted**, all regions.
6. **Submit for review.** The dashboard shows the item's ID (32 letters) on the Package tab as "Item ID"; send it to me. Reviews take from a day to a few weeks.

## Text to paste
**Name:** BookmarkQA Bookmark watcher

**Summary (132 characters at most):** Adds your bookmarks to your BookmarkQA knowledge base so you can ask questions about them. Read-only; sends no browsing history.

**Description:**
Bookmark watcher connects your browser bookmarks to BookmarkQA (www.bookmarkqa.com), a service that answers questions using only the pages you saved and the PDFs you upload.

How it works
• Sign in with your BookmarkQA account (accounts are by invitation).
• The extension sends the address, name, folder and dates of your bookmarks to your account. The server then reads each public page and adds it to your private knowledge base.
• It checks for new, changed and deleted bookmarks about once a minute and keeps your knowledge base in step.
• Ask questions on www.bookmarkqa.com and get answers with links to the pages they came from.

Your control
• Choose folders and sites that are never sent.
• Read-only: the extension never creates, edits, moves or deletes a bookmark.
• It does not send your browsing history, page contents, passwords or cookies.
• Delete everything at any time (Account > Delete my account in the web app).

You need a BookmarkQA account to use it. Privacy policy: https://www.bookmarkqa.com/privacy

## Privacy tab answers
**Single purpose:** Send the user's browser bookmarks (address, name, folder, dates) to their own BookmarkQA account so they can ask questions about the pages they saved.

**Permission reasons**
- `bookmarks`: read the bookmark list and folders so they can be sent to the user's BookmarkQA account and kept in step. It never changes a bookmark.
- `storage`: keep the user's settings (excluded folders and sites), the sign-in token, and the list of addresses already sent.
- `alarms`: run the check for new, changed or deleted bookmarks about once a minute, and retry what failed.
- `identity`: sign the user in to their BookmarkQA account through the Amazon Cognito sign-in page (`launchWebAuthFlow`).
- Host `https://api.bookmarkqa.com/*`: the BookmarkQA service the bookmarks are sent to.
- Host `https://us-east-1qq6e2ugns.auth.us-east-1.amazoncognito.com/*`: the sign-in service (token exchange and sign-out).

**Remote code:** No. All code is in the package.

**Data collected** (my reading of the dashboard's categories; check them against the form):
- **Web history**: the addresses and names of the user's bookmarked pages. (There is no category for bookmarks; this is the closest.)
- **Authentication information**: the user's sign-in token, kept in the browser and sent only to the service.
- Not collected: personal information, health, financial, personal communications, location, user activity, website content from the browser.

**Certify (all three true):** data is not sold to third parties; not used or transferred for purposes unrelated to the single purpose; not used or transferred to judge creditworthiness or for lending.

## After approval (I do this when you send the Item ID)
1. Sign-in return address: `https://<item id>.chromiumapp.org/` goes into Cognito's callback list (you add it, as for Firefox).
2. The popup's Chrome guide changes to "Add to Chrome" with the store link; the zip guide stays as a note for Edge, Brave and other Chrome-based browsers.
3. Optional: put the store's public key in the manifest `key` (Package tab > View public key), so the sideloaded zip also gets the store ID. Not needed.

## Updates
Raise `version` in `extension/src/manifest.json`, `python3 extension/package.py store ~/BookmarkQA-store-listing`, upload the new zip as a new package version in the dashboard, submit. Chrome updates installed copies itself within hours of approval.
