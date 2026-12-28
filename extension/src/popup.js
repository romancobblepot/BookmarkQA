// Popup: view status and changes, and edit settings. It never sends the bookmark list.

import { DEFAULT_API } from "./auth.js";
import { lastCheckText, readState } from "./hosted.js";
import { DEFAULTS, DEVELOPER_SETTINGS, REQUIRED_ORIGINS, effectiveSettings, isLocal, listFolders, originPattern, parseSites, poster, safeLink, timeAgo } from "./lib.js";

const $ = (id) => document.getElementById(id);
let settings;
let heldHash = null;

function element(tag, text, className = "") {
  const node = document.createElement(tag);
  node.textContent = text; // never HTML: titles and addresses come from outside
  node.className = className;
  return node;
}

const hosted = () => settings.protocol === "hosted";

async function showSync() {
  const state = await chrome.storage.local.get(["last_checked_at", "last_sent_at", "last_error"]);
  $("sync").textContent = settings.enabled
    ? `Checked ${timeAgo(state.last_checked_at)} · list last sent ${timeAgo(state.last_sent_at)}`
    : "Off: nothing is sent or fetched.";
  if (settings.enabled && hosted()) {
    const { last } = readState((await chrome.storage.local.get("hosted")).hosted);
    if (last?.warn) $("sync").textContent += ` · ${last.warn}`;
  }
  $("error").textContent = settings.enabled && state.last_error ? `Last check failed: ${state.last_error}` : "";
}

function changeItem({ url, title, changed_at, change_percent }) {
  const item = document.createElement("li");
  const href = safeLink(url);
  const name = element(href ? "a" : "span", title || url);
  if (href) Object.assign(name, { href, target: "_blank", rel: "noreferrer", title: href });
  item.append(name, element("span", `${change_percent}% changed · ${timeAgo(changed_at)}`, "muted"));
  return item;
}

async function showServer() {
  $("held").hidden = true;
  $("reconcile").hidden = true;
  $("reconcile-note").textContent = "";
  $("retry-missing").hidden = true;
  $("retry-note").textContent = "";
  $("changes").replaceChildren();
  $("changes-title").textContent = hosted() ? "Last check" : "Recent page changes";
  if (!settings.enabled) {
    $("changes-note").textContent = "Turn on to see changes.";
    return;
  }
  if (hosted()) return showHosted();
  try {
    const { changes, held_deletions: held, held_hash: hash } = await poster(settings)("/status", {});
    heldHash = hash;
    $("held").hidden = !held;
    $("held-text").textContent = `The latest list would delete ${held} URLs and their history.`;
    $("changes").replaceChildren(...changes.map(changeItem));
    $("changes-note").textContent = changes.length ? "" : "No changes recorded yet.";
  } catch (error) {
    $("changes-note").textContent = `Could not reach the server: ${error.message}`;
  }
}

async function showAccount() {
  $("account").hidden = !hosted();
  $("token-field").hidden = $("protocol").value === "hosted";
  const allowed = DEVELOPER_SETTINGS || await chrome.permissions.contains({ origins: REQUIRED_ORIGINS });
  $("access").hidden = allowed;  // Chrome grants the manifest's host permissions at install, so this shows only where they were not granted (Firefox)
  if (!hosted()) return;
  const { auth_refresh: refresh } = await chrome.storage.local.get("auth_refresh");
  $("account-text").textContent = refresh ? "Signed in." : "Not signed in: nothing is sent until you sign in.";
  $("sign-in").hidden = Boolean(refresh);
  $("sign-out").hidden = !refresh;
}

async function accountAction(action, waiting) {
  $("account-note").textContent = waiting;
  const answer = await chrome.runtime.sendMessage({ auth: action }).catch((error) => ({ ok: false, error: error.message }));
  $("account-note").textContent = answer?.ok ? "" : `Not done: ${answer?.error ?? "no answer"}`;
  await showAccount();
}

async function showHosted() {
  const { hosted: raw, hosted_answer: answer } = await chrome.storage.local.get(["hosted", "hosted_answer"]);
  const { held, last, sent } = readState(raw);
  $("reconcile").hidden = false;
  $("reconcile-note").textContent = reconcileText(last?.reconcile);
  $("retry-missing").hidden = false;
  $("retry-note").textContent = retryText(last?.retry);
  $("held").hidden = !held.length || Boolean(answer);
  $("held-text").textContent = `The latest list would delete ${held.length} URLs and their history.`;
  $("changes-note").textContent = answer
    ? "Your answer will be applied at the next check, within a minute."
    : last
      ? lastCheckText(sent.length, last, timeAgo(last.at))
      : "Nothing has been checked yet.";
}

function reconcileText(info) {
  if (!info) return "";
  if (info.status === "failed") return `Check against the server did not work: ${info.error}.`;
  if (info.status === "skipped") return `Check against the server not done: ${info.reason}.`;
  const cut = info.truncated ? " The server's list was cut off, so nothing is proposed for deletion." : "";
  if (!info.matched && !info.held) return `Checked against the server: nothing missing and nothing extra. To follow indexing, open "My bookmarks" in the web app.${cut}`;
  const found = [];
  if (info.matched) found.push(`${info.matched} bookmark${info.matched === 1 ? " was" : "s were"} already on the server (not sent again)`);
  if (info.held) found.push(`${info.held} page${info.held === 1 ? " is" : "s are"} on the server but no longer in your browser (you decide what happens to them)`);
  return `Checked against the server: ${found.join("; ")}.${cut}`;
}

function retryText(info) {
  if (!info) return "";
  if (info.status === "failed") return `Retry did not work: ${info.error}.`;
  if (!info.missing) return "Retry: every bookmark you have is already on the server. For why a page is not indexed, open \"My bookmarks\" in the web app.";
  return `Retry: ${info.missing} bookmark${info.missing === 1 ? " is" : "s are"} not on the server and will be sent again. A page that is still waiting in the queue may be queued twice, which does no harm. Follow it in "My bookmarks" in the web app.`;
}

async function askRetry() { // the background script owns the state: it takes the request at its next check
  await chrome.storage.local.set({ hosted_retry: true });
  $("retry-note").textContent = "Asked. The bookmarks that are not on the server are sent again at the next check, within a minute.";
}

async function askReconcile() { // the background script owns the state: it compares at its next check
  await chrome.storage.local.set({ hosted_reconcile: true });
  $("reconcile-note").textContent = "Asked. The result shows after the next check, within a minute.";
}

async function answerDeletion(action) {
  if (hosted()) { // the background script owns the state: it applies the answer at its next check
    await chrome.storage.local.set({ hosted_answer: action === "confirm" ? "confirm" : "cancel" });
    return showHosted();
  }
  try {
    await poster(settings)(`/deletions/${action}`, { hash: heldHash });
    await showServer();
  } catch (error) {
    await showServer();
    $("changes-note").textContent = `Not applied: ${error.message}`;
  }
}

async function showSettings() {
  $("enabled").checked = settings.enabled;
  $("protocol").value = settings.protocol;
  $("server").value = settings.server_url;
  $("token").value = settings.token;
  $("sites").value = settings.excluded_sites.join("\n");
  const folders = listFolders(await chrome.bookmarks.getTree());
  $("folders").replaceChildren(...folders.map(({ id, name, depth, count }) => {
    const label = element("label", ` ${name || "(no name)"} (${count})`);
    label.style.paddingLeft = `${depth * 14}px`;
    const box = Object.assign(document.createElement("input"), { type: "checkbox", value: id });
    box.checked = settings.excluded_folders.includes(id);
    label.prepend(box);
    return label;
  }));
}

async function save(event) {
  event.preventDefault();
  if (!DEVELOPER_SETTINGS) { // server type, address and token are fixed: only the exclusions are saved
    const next = {
      excluded_folders: [...$("folders").querySelectorAll("input:checked")].map((box) => box.value),
      excluded_sites: parseSites($("sites").value),
    };
    await chrome.storage.local.set(next);
    settings = { ...settings, ...next };
    $("sites").value = next.excluded_sites.join("\n");
    $("saved").textContent = "Saved. Applies at the next check, within a minute.";
    await Promise.all([showServer(), showAccount()]);
    return;
  }
  const server_url = $("server").value.trim();
  let origin;
  try {
    origin = originPattern(server_url);
  } catch (error) {
    $("saved").textContent = `Not saved: ${error.message}.`;
    return;
  }
  const previous = settings.server_url;
  const next = {
    protocol: $("protocol").value === "hosted" ? "hosted" : "receiver",
    server_url,
    token: $("token").value,
    excluded_folders: [...$("folders").querySelectorAll("input:checked")].map((box) => box.value),
    excluded_sites: parseSites($("sites").value),
  };
  // Save before asking: Chrome's permission prompt can close the popup.
  // Neither call is awaited first, because the request needs the click.
  const saving = chrome.storage.local.set(next);
  const asking = isLocal(server_url) ? true : chrome.permissions.request({ origins: [origin] });
  await saving;
  const granted = await asking;
  settings = { ...settings, ...next };
  $("sites").value = next.excluded_sites.join("\n");
  if (!isLocal(previous) && originPattern(previous) !== origin) {
    await chrome.permissions.remove({ origins: [originPattern(previous)] });
  }
  $("saved").textContent = granted
    ? "Saved. Applies at the next check, within a minute."
    : "Saved, but Chrome access to that address was not granted, so syncing will fail.";
  await Promise.all([showServer(), showAccount()]);
}

async function start() {
  settings = effectiveSettings(await chrome.storage.local.get(DEFAULTS)); // a saved server type, address or token is ignored unless DEVELOPER_SETTINGS
  $("server-settings").hidden = !DEVELOPER_SETTINGS;
  $("settings").addEventListener("submit", save);
  $("reconcile").addEventListener("click", askReconcile);
  $("retry-missing").addEventListener("click", askRetry);
  $("confirm").addEventListener("click", () => answerDeletion("confirm"));
  $("cancel").addEventListener("click", () => answerDeletion("cancel"));
  $("enabled").addEventListener("change", async () => {
    settings = { ...settings, enabled: $("enabled").checked };
    await chrome.storage.local.set({ enabled: settings.enabled });
    await Promise.all([showSync(), showServer()]);
  });
  chrome.storage.onChanged.addListener(showSync);
  chrome.storage.onChanged.addListener(showAccount);
  $("allow-access").addEventListener("click", async () => {  // the browser's own permission prompt; it needs this click
    await chrome.permissions.request({ origins: REQUIRED_ORIGINS });
    await showAccount();
  });
  $("sign-in").addEventListener("click", () => accountAction("sign-in", "Finish signing in in the window that opened (you can close this popup)."));
  $("sign-out").addEventListener("click", () => accountAction("sign-out", "Signing out…"));
  $("protocol").addEventListener("change", () => {
    if ($("protocol").value === "hosted" && isLocal($("server").value)) $("server").value = DEFAULT_API; // the hosted address, unless one was typed
    showAccount();
  });
  await showSettings();
  await Promise.all([showSync(), showServer(), showAccount()]);
}

start();
