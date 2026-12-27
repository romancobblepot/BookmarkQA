// Background script: every minute, sync the bookmark list with your server.

import { createAuth } from "./auth.js";
import { hostedPager, hostedPoster, hostedSyncOnce } from "./hosted.js";
import { DEFAULTS, effectiveSettings, poster, syncOnce } from "./lib.js";
import { outlinePutter } from "./outline.js";

const ALARM = "sync";
const auth = createAuth({
  store: {
    get: async (area, key) => (await chrome.storage[area].get(key))[key],
    set: (area, key, value) => chrome.storage[area].set({ [key]: value }),
    remove: (area, key) => chrome.storage[area].remove(key),
  },
  launch: (url) => chrome.identity.launchWebAuthFlow({ url, interactive: true }),
  redirectUri: chrome.identity.getRedirectURL(), // https://<extension id>.chromiumapp.org/: the address added to the Cognito app client
});
let running = false;

async function sync() {
  if (running) return;
  running = true;
  const now = new Date().toISOString();
  try {
    const settings = effectiveSettings(await chrome.storage.local.get(DEFAULTS)); // server type, address and token are fixed unless DEVELOPER_SETTINGS
    const getTree = () => chrome.bookmarks.getTree();
    const result = settings.protocol === "hosted"
      ? await hostedSyncOnce({
        getTree,
        settings,
        // the token is taken only when a request is needed, and renewed when it ends within a minute (auth.js); signed out = an error, nothing is sent
        post: async (path, body) => hostedPoster({ server_url: settings.server_url, token: await auth.accessToken() })(path, body),
        // the folders and bookmark names for the web app's "My bookmarks" list: when they changed and once a day (outline.js, 11.194)
        putOutline: async (body) => outlinePutter({ server_url: settings.server_url, token: await auth.accessToken() })(body),
        // the server's list of pages, compared when the memory is new, once a day and when the popup's button asks (hosted.js reconcile)
        getPages: async () => hostedPager({ server_url: settings.server_url, token: await auth.accessToken() })(),
        takeReconcile: async () => {
          const { hosted_reconcile: asked } = await chrome.storage.local.get("hosted_reconcile");
          if (asked) await chrome.storage.local.remove("hosted_reconcile");
          return Boolean(asked);
        },
        takeRetry: async () => { // the popup's "Retry pages not indexed" (11.197 B6): asked once, at this check
          const { hosted_retry: asked } = await chrome.storage.local.get("hosted_retry");
          if (asked) await chrome.storage.local.remove("hosted_retry");
          return Boolean(asked);
        },
        load: async () => (await chrome.storage.local.get("hosted")).hosted,
        save: (hosted) => chrome.storage.local.set({ hosted }),
        takeAnswer: async () => { // the popup leaves its Delete/Keep answer here; only this script writes the state
          const { hosted_answer: answer } = await chrome.storage.local.get("hosted_answer");
          if (answer) await chrome.storage.local.remove("hosted_answer");
          return answer ?? null;
        },
      })
      : await syncOnce({ getTree, settings, post: poster(settings) });
    if (result.status === "off") return;
    const state = { last_checked_at: now, last_error: result.error ?? (result.outline?.error ? `bookmark list for the web app: ${result.outline.error}` : null) };
    if (result.status === "sent") state.last_sent_at = now;
    await chrome.storage.local.set(state);
  } catch (error) {
    // Nothing to queue: the next minute tries again with the current list.
    await chrome.storage.local.set({ last_checked_at: now, last_error: error.message });
  } finally {
    running = false;
  }
}

async function ensureAlarm() {
  if (!(await chrome.alarms.get(ALARM))) await chrome.alarms.create(ALARM, { periodInMinutes: 1 });
}

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === ALARM) return sync();
});
// The popup asks for sign-in and sign-out here: a popup closes when the login window takes focus, and this script keeps running.
chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  const actions = { "sign-in": () => auth.signIn().then(() => sync()), "sign-out": () => auth.signOut() };
  const run = sender.id === chrome.runtime.id ? actions[message?.auth] : undefined;
  if (!run) return false;
  run().then(() => sendResponse({ ok: true }), (error) => sendResponse({ ok: false, error: error.message }));
  return true;
});
chrome.runtime.onInstalled.addListener(sync);
chrome.runtime.onStartup.addListener(sync);
ensureAlarm(); // alarms can be cleared by a browser restart
