# Public web app at https://www.bookmarkqa.com (11.283)

Static files, no build: the `webapp/` folder of the `main` branch. **Cloudflare Pages is the plan; do these steps only after the user's yes to it** (Cloudflare's proxy then sees the requests for the page files and the one-time sign-in code in the return address; chat, bookmark and token traffic goes straight to `api.bookmarkqa.com` and AWS). The console labels may differ a little from the names here.

## 1. Cloudflare (as done on 2026-12-27)
Cloudflare's console now creates a Workers-style project (static assets), not the classic Pages one. The repo file `wrangler.jsonc` (root) tells it to serve `./webapp` and to show the app for unknown paths such as `/callback`.
1. Cloudflare dashboard > **Workers & Pages** > **Create** > connect the repo `romancobblepot/BookmarkQA` (public). Project name `bookmarkqa`.
2. **Builds > Production:** branch `main`, build command none, deploy command `npx wrangler deploy` (the default).
3. **Builds > Previews Base:** turn **Builds for Preview branches** off, and leave Preview URLs disabled (their random addresses are not registered in Cognito or CORS, so sign-in cannot work there).
4. **Settings > Domains & Routes > Add > Custom domain** `www.bookmarkqa.com` (not "route"). Cloudflare creates the proxied record itself; the `api` record stays **DNS only** (grey cloud).
5. Optional: a redirect rule from `bookmarkqa.com` to `https://www.bookmarkqa.com` (otherwise the bare name shows nothing).

## 2. Cognito (app client `560q8sd1sg7kjbv37ko8tufpju`)
App client > **Login pages** > edit: add the callback `https://www.bookmarkqa.com/callback` and the sign-out address `https://www.bookmarkqa.com/`; **keep the two `http://localhost:3000` ones**. Save.

## 3. CORS on the two APIs (the task files already say `http://localhost:3000,https://www.bookmarkqa.com`)
After the change is merged to `main`: GitHub > Actions > **Deploy** > Run workflow, `images: all` (or `existing_tag` of the latest tag, if the button offers it for a rollout without a new build). It registers new task revisions for `query-service` and `ingest-api` from `deploy/*.json`.

## 4. Check
- `curl -s -D - -o /dev/null https://www.bookmarkqa.com/` shows 200 and the headers of `webapp/_headers` (`x-frame-options: DENY`, `strict-transport-security`).
- A preflight from the new origin must be allowed: `curl -s -D - -o /dev/null -X OPTIONS -H "Origin: https://www.bookmarkqa.com" -H "Access-Control-Request-Method: GET" -H "Access-Control-Request-Headers: authorization" https://api.bookmarkqa.com/chat/sessions` shows `access-control-allow-origin: https://www.bookmarkqa.com`.
- In a browser: open the site, sign in (test user), the chat list loads, Usage opens, sign out returns to the site.

Rollback: remove the custom domain in Pages (the site disappears); the API is unaffected (the extra CORS origin is harmless).
