// The chat screen (crawler_architecture.md 11.164, 11.191). Plain JavaScript: sign in, list of chats, one chat with a streamed, Markdown-rendered
// answer, sources, the low-confidence note, and a "show source text" switch on every answer. Text from the user, the titles and the sources
// are only ever written with textContent; the answer goes through markdown.js and dom.js.
import { beginLogin, finishLogin, logoutUrl } from "./auth.js";
import { CONFIRMATION, DONE_TEXT, failureText, matches } from "./account_view.js";
import { ApiError, deleteAccount, deleteSession, getFiles, getOutline, getSession, listSessions, removeFiles, removePages, getUsage, renameSession, sendMessage, setArchived, setPinned, uploadFile } from "./api.js";
import {
  buildTree, confirmText as removeConfirmText, filterChoices, filterOutline, filterState, isSettling, NO_OUTLINE_MESSAGE, pruneSelection as pruneBookmarks, readOutline, removeLabel, selectableUrls,
  summaryLine, welcomeLine } from "./bookmarks_view.js";
import {
  buildFileList, checkSelection, confirmText, deleteLabel, isSettling as filesSettling, noticeText, pruneSelection, readFiles, selectableIds, sourceLabel, summaryLine as filesSummaryLine, sourceSite, welcomeFilesLine } from "./files_view.js";
import { MAX_MESSAGE_CHARS, TOKEN_MARGIN_MS } from "./config.js";
import { clampSidebarWidth, SIDEBAR, splitPinned } from "./chats_view.js";
import { render } from "./dom.js";
import { GUIDE_IDS, GUIDES, defaultGuide } from "./extension_guide.js";
import { icon } from "./icons.js";
import { applyTheme, savedTheme } from "./theme.js";
import { nextReset, readUsage, usageGroups } from "./usage_view.js";
import { parseMarkdown, safeHref } from "./markdown.js";
import { buildUploadList, UploadQueue, uploadSummary } from "./uploader.js";

const $ = (id) => document.getElementById(id);
const state = { token: null, expiresAt: 0, sessionId: null, sending: false, controller: null, retry: null, showArchived: false, sessions: [], outline: null, files: null, selected: new Set(), pickedBookmarks: new Set() };

function el(tag, options = {}, ...children) {
  const node = document.createElement(tag);
  if (options.class) node.className = options.class;
  if (options.text !== undefined) node.textContent = options.text;
  for (const [name, value] of Object.entries(options.attrs ?? {})) node.setAttribute(name, value);
  for (const [name, handler] of Object.entries(options.on ?? {})) node.addEventListener(name, handler);
  node.append(...children);
  return node;
}

const button = (text, onClick, cls = "") => el("button", { class: cls, text, attrs: { type: "button" }, on: { click: onClick } });

/** A button that is only an icon: the label is for screen readers and the tooltip. It does not pass the click on to the row it sits in. */
const iconButton = (label, name, onClick, cls = "", extra = {}) => el("button", { class: `icon-button ${cls}`.trim(), attrs: { type: "button", "aria-label": label, title: label, ...extra },
  on: { click: (event) => { event.stopPropagation(); onClick(event.currentTarget); } } }, icon(name));

// ---------------------------------------------------------------- sign-in

function showSignIn(message) {
  $("app").hidden = true;
  $("sign-in").hidden = false;
  $("sign-in-message").textContent = message;
}

async function signIn() {
  sessionStorage.removeItem("signed_out");
  sessionStorage.setItem("attempt", String(Date.now()));
  location.assign(await beginLogin());
}

/** True if the token is good for the next request; otherwise keeps what the user typed and goes to sign in again. */
function tokenOk(draft) {
  if (state.deleted) return false;  // the account was deleted: no more requests and no sign-in (11.203)
  if (state.token && Date.now() < state.expiresAt - TOKEN_MARGIN_MS) return true;
  if (draft) sessionStorage.setItem("draft", JSON.stringify({ text: draft, sessionId: state.sessionId }));
  signIn();
  return false;
}

async function boot() {
  $("sign-in-button").addEventListener("click", signIn);
  if (location.pathname === "/callback") {
    try {
      const { token, expiresAt } = await finishLogin(location.search);
      Object.assign(state, { token, expiresAt });
      sessionStorage.removeItem("attempt");
    } catch (error) {
      history.replaceState(null, "", "/");
      showSignIn(error.message);
      return;
    }
    history.replaceState(null, "", "/");
  }
  if (!state.token) {
    const recent = Date.now() - Number(sessionStorage.getItem("attempt") || 0) < 15_000;
    if (sessionStorage.getItem("signed_out")) return showSignIn("You are signed out.");
    if (recent) return showSignIn("Signing in did not finish. Try again.");
    return signIn();
  }
  start();
}

function signOut() {
  state.token = null;
  sessionStorage.setItem("signed_out", "1");
  location.assign(logoutUrl());
}

// ---------------------------------------------------------------- My bookmarks (11.191 L2-L5, 11.194, 11.197)

const bookmarksOpen = () => !$("bookmarks-panel").hidden;
const REFRESH_MS = 10_000; // while a page is not processed yet or waits for a retry, the panel asks again by itself (11.197 B4)
let bookmarkFilter = "all", refreshTimer = null;

async function openBookmarks() {
  if (filesOpen()) closeFiles();
  if (accountOpen()) closeAccount();
  $("bookmarks-panel").hidden = false;
  document.querySelector(".main").classList.add("showing-bookmarks");
  await loadBookmarks();
}

function closeBookmarks() {
  clearTimeout(refreshTimer);
  $("bookmarks-panel").hidden = true;
  document.querySelector(".main").classList.remove("showing-bookmarks");
  drawWelcome();
  $("input").focus();
}

/** Ask for the list. `quiet` is the automatic refresh: nothing is cleared, the view stays where it is, and a failure only adds a note and tries again. */
async function loadBookmarks({ quiet = false } = {}) {
  clearTimeout(refreshTimer);
  if (!tokenOk()) return;
  if (!quiet) {
    $("bookmarks-summary").textContent = "Loading…";
    $("bookmarks-body").replaceChildren();
  }
  try {
    state.outline = readOutline(await getOutline(state.token));
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) return tokenExpired();
    if (quiet && state.outline) {
      $("bookmarks-summary").textContent = `${summaryLine(state.outline)} · could not refresh, trying again`;
      return scheduleRefresh();
    }
    state.outline = null;
    $("bookmarks-summary").textContent = error instanceof ApiError ? error.message : `Something went wrong: ${error.message}`;
    $("bookmarks-search").hidden = true;
    $("bookmarks-filter").hidden = true;
    return;
  }
  drawBookmarks({ keepView: quiet });
  scheduleRefresh();
}

function scheduleRefresh() {
  clearTimeout(refreshTimer);
  if (bookmarksOpen() && state.outline?.folders && isSettling(state.outline.folders)) {
    refreshTimer = setTimeout(() => (document.hidden ? scheduleRefresh() : loadBookmarks({ quiet: true })), REFRESH_MS);
  }
}

/** The filter's choices: the four states with their counts, then each failure reason with its count. The chosen one stays chosen while it exists. */
function drawFilter(folders) {
  const select = $("bookmarks-filter"), choices = filterChoices(folders);
  if (!choices.some((choice) => choice.value === bookmarkFilter)) bookmarkFilter = "all";
  select.replaceChildren();
  let group = null;
  for (const choice of choices) {
    if (choice.group && (!group || group.label !== choice.group)) {
      group = document.createElement("optgroup");
      group.label = choice.group;
      select.appendChild(group);
    }
    const option = document.createElement("option");
    option.value = choice.value;
    option.textContent = choice.label;
    option.selected = choice.value === bookmarkFilter;
    (choice.group ? group : select).appendChild(option);
  }
  select.hidden = false;
}

/** `keepView`: a refresh of the same list: the folders that were open stay open and the list stays scrolled where it was. */
function drawBookmarks({ keepView = false } = {}) {
  const outline = state.outline, body = $("bookmarks-body"), search = $("bookmarks-search"), filter = $("bookmarks-filter");
  if (!outline) {
    $("bookmarks-summary").textContent = "The list could not be read.";
    search.hidden = true;
    filter.hidden = true;
    return body.replaceChildren();
  }
  if (outline.folders === null) { // none sent yet (11.191 L4): one message, no list of raw addresses
    $("bookmarks-summary").textContent = "";
    search.hidden = true;
    filter.hidden = true;
    return body.replaceChildren(el("p", { class: "empty-note", text: NO_OUTLINE_MESSAGE }));
  }
  state.pickedBookmarks = pruneBookmarks(state.pickedBookmarks, outline.folders);
  $("bookmarks-summary").textContent = summaryLine(outline) + (isSettling(outline.folders) ? " · refreshing every 10 s" : "");
  search.hidden = false;
  drawFilter(outline.folders);
  const query = search.value.trim();
  const shown = filterOutline(filterState(outline.folders, bookmarkFilter), query);
  state.shownBookmarks = shown;
  const openPaths = keepView && body.querySelector(".tree") ? new Set([...body.querySelectorAll("details[open]")].map((node) => node.dataset.path)) : null;
  const top = body.scrollTop;
  body.replaceChildren(shown.length
    ? buildTree(shown, { open: query !== "" || bookmarkFilter !== "all", openPaths, maxTries: outline.maxTries, selected: state.pickedBookmarks })
    : el("p", { class: "empty-note", text: query || bookmarkFilter !== "all" ? "Nothing matches." : "No bookmarks in the list." }));
  if (keepView) body.scrollTop = top;
  drawBookmarkBar();
}

/** The select-all box and the remove button follow the selection; "all" means every selectable bookmark that the list shows now. */
function drawBookmarkBar() {
  const ids = selectableUrls(state.shownBookmarks ?? []), count = state.pickedBookmarks.size, all = $("bookmarks-select-all");
  const shownPicked = ids.filter((url) => state.pickedBookmarks.has(url)).length;
  $("bookmarks-bar").hidden = !state.outline?.folders || (ids.length === 0 && count === 0);
  $("remove-bookmarks").textContent = removeLabel(count);
  $("remove-bookmarks").disabled = count === 0;
  all.checked = ids.length > 0 && shownPicked === ids.length;
  all.indeterminate = shownPicked > 0 && shownPicked < ids.length;
  if (count === 0) $("bookmarks-confirm").hidden = true;
  else if (!$("bookmarks-confirm").hidden) $("bookmarks-confirm-text").textContent = removeConfirmText(count);
}

function bookmarksNotice(text) {
  $("bookmarks-notice").textContent = text;
  $("bookmarks-notice").hidden = !text;
}

async function removeSelectedBookmarks() {
  const urls = [...state.pickedBookmarks];
  if (!urls.length || !tokenOk()) return;
  $("bookmarks-confirm").hidden = true;
  try {
    await removePages(state.token, urls);
    bookmarksNotice(`Removing ${urls.length} bookmark${urls.length === 1 ? "" : "s"} from your knowledge base. ${urls.length === 1 ? "It stays" : "They stay"} in your browser.`);
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) return tokenExpired();
    bookmarksNotice(`Not everything could be removed: ${error.message}. The list shows what is left.`);
  }
  state.pickedBookmarks = new Set();
  await loadBookmarks({ quiet: Boolean(state.outline) });
}

let searchTimer = null;

// ---------------------------------------------------------------- My files (11.200)

const filesOpen = () => !$("files-panel").hidden;
let filesTimer = null;

// Three uploads at a time (user, 2026-12-26). A token that has run out stops the queue and signs in again, like everywhere else on the page.
const uploads = new UploadQueue({
  send: (file, options) => (!state.token || Date.now() >= state.expiresAt - TOKEN_MARGIN_MS
    ? Promise.reject(new ApiError(401, "sign in again"))
    : uploadFile(state.token, file, options)),
  onChange: () => drawUploads(),
  onIdle: () => { if (filesOpen()) loadFiles({ quiet: true }); },
  onUnauthorized: () => tokenExpired(),
});

async function openFiles() {
  if (bookmarksOpen()) closeBookmarks();
  if (accountOpen()) closeAccount();
  $("files-panel").hidden = false;
  document.querySelector(".main").classList.add("showing-files");
  drawUploads();
  await loadFiles();
}

function closeFiles() {
  clearTimeout(filesTimer);
  $("files-panel").hidden = true;
  document.querySelector(".main").classList.remove("showing-files");
  drawWelcome();
  $("input").focus();
}

function filesNotice(text) {
  $("files-notice").textContent = text;
  $("files-notice").hidden = !text;
}

/** Ask for the list. `quiet` is the automatic refresh: nothing is cleared, the view stays where it is, and a failure only adds a note and tries again. */
async function loadFiles({ quiet = false } = {}) {
  clearTimeout(filesTimer);
  if (!tokenOk()) return;
  if (!quiet) {
    $("files-summary").textContent = "Loading…";
    $("files-body").replaceChildren();
  }
  try {
    state.files = readFiles(await getFiles(state.token));
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) return tokenExpired();
    if (quiet && state.files) {
      $("files-summary").textContent = `${filesSummaryLine(state.files)} · could not refresh, trying again`;
      return scheduleFilesRefresh();
    }
    state.files = null;
    $("files-summary").textContent = error instanceof ApiError ? error.message : `Something went wrong: ${error.message}`;
    $("files-bar").hidden = true;
    return;
  }
  drawFiles({ keepView: quiet });
  scheduleFilesRefresh();
}

function scheduleFilesRefresh() {
  clearTimeout(filesTimer);
  if (filesOpen() && state.files && filesSettling(state.files.files)) {
    filesTimer = setTimeout(() => (document.hidden ? scheduleFilesRefresh() : loadFiles({ quiet: true })), REFRESH_MS);
  }
}

function drawFiles({ keepView = false } = {}) {
  const list = state.files, body = $("files-body");
  if (!list) {
    $("files-summary").textContent = "The list could not be read.";
    $("files-bar").hidden = true;
    return body.replaceChildren();
  }
  state.selected = pruneSelection(state.selected, list.files);
  $("files-summary").textContent = filesSummaryLine(list) + (filesSettling(list.files) ? " · refreshing every 10 s" : "");
  const top = body.scrollTop;
  body.replaceChildren(list.files.length
    ? buildFileList(list, { selected: state.selected })
    : el("p", { class: "empty-note", text: "No files yet. Use “Upload files…” or “Upload folder…”." }));
  if (keepView) body.scrollTop = top;
  drawBar();
}

/** The select-all box and the delete button follow the selection. */
function drawBar() {
  const ids = state.files ? selectableIds(state.files.files) : [], count = state.selected.size, all = $("files-select-all");
  $("files-bar").hidden = ids.length === 0;
  $("delete-files").textContent = deleteLabel(count);
  $("delete-files").disabled = count === 0;
  all.checked = count > 0 && count === ids.length;
  all.indeterminate = count > 0 && count < ids.length;
  if (count === 0) $("files-confirm").hidden = true;
  else if (!$("files-confirm").hidden) $("files-confirm-text").textContent = confirmText(count);
}

function drawUploads() {
  const items = uploads.items;
  $("uploads").hidden = items.length === 0;
  $("uploads-summary").textContent = uploadSummary(items);
  $("uploads-body").replaceChildren(buildUploadList(items));
  $("cancel-uploads").hidden = !uploads.busy;
}

/** Files or a folder were chosen in the browser's own dialog: judge the whole choice first, then upload what is allowed. */
function chosen(input, folder) {
  const files = [...input.files];
  input.value = "";  // so choosing the same folder again, after fixing it, is noticed
  if (!files.length || !tokenOk()) return;
  const result = checkSelection(files, { folder, listed: state.files?.files ?? [], maxFiles: state.files?.maxFiles });
  filesNotice(noticeText(result));
  if (result.accepted.length) uploads.add(result.accepted);
}

async function deleteSelected() {
  const ids = [...state.selected];
  if (!ids.length || !tokenOk()) return;
  $("files-confirm").hidden = true;
  try {
    await removeFiles(state.token, ids);
    filesNotice(`Removing ${ids.length} file${ids.length === 1 ? "" : "s"}. ${ids.length === 1 ? "It" : "They"} will leave the list when the removal is done.`);
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) return tokenExpired();
    filesNotice(`Not everything could be removed: ${error instanceof ApiError ? error.message : error.message}. The list shows what is left.`);
  }
  state.selected = new Set();
  await loadFiles({ quiet: Boolean(state.files) });
}

function startFiles() {
  $("show-files").addEventListener("click", openFiles);
  $("close-files").addEventListener("click", closeFiles);
  $("refresh-files").addEventListener("click", () => loadFiles());
  $("upload-files").addEventListener("click", () => $("files-input").click());
  $("upload-folder").addEventListener("click", () => $("folder-input").click());
  $("files-input").addEventListener("change", (event) => chosen(event.target, false));
  $("folder-input").addEventListener("change", (event) => chosen(event.target, true));
  $("files-body").addEventListener("change", (event) => {
    const box = event.target, id = box?.dataset?.id;
    if (!id || box.type !== "checkbox") return;
    if (box.checked) state.selected.add(id); else state.selected.delete(id);
    drawBar();
  });
  $("files-select-all").addEventListener("change", (event) => {
    state.selected = event.target.checked && state.files ? new Set(selectableIds(state.files.files)) : new Set();
    for (const box of $("files-body").querySelectorAll("input[data-id]")) box.checked = state.selected.has(box.dataset.id);
    drawBar();
  });
  $("delete-files").addEventListener("click", () => {
    if (!state.selected.size) return;
    $("files-confirm-text").textContent = confirmText(state.selected.size);
    $("files-confirm").hidden = false;
    $("cancel-delete").focus();
  });
  $("cancel-delete").addEventListener("click", () => { $("files-confirm").hidden = true; });
  $("confirm-delete").addEventListener("click", deleteSelected);
  $("uploads-body").addEventListener("click", (event) => {
    const id = event.target?.dataset?.retry;
    if (id) uploads.retry(Number(id));
  });
  $("cancel-uploads").addEventListener("click", () => uploads.cancel());
  $("clear-uploads").addEventListener("click", () => uploads.clearFinished());
}

// ---------------------------------------------------------------- Delete my account (11.203)

const accountOpen = () => !$("account-panel").hidden;
let deletingAccount = false;

function openAccount() {
  if (bookmarksOpen()) closeBookmarks();
  if (filesOpen()) closeFiles();
  $("account-panel").hidden = false;
  document.querySelector(".main").classList.add("showing-account");
  $("delete-account-text").value = "";
  $("confirm-delete-account").disabled = true;
  $("account-notice").hidden = true;
  $("delete-account-text").focus();
}

function closeAccount() {
  $("account-panel").hidden = true;
  document.querySelector(".main").classList.remove("showing-account");
  $("delete-account-text").value = "";
  $("input").focus();
}

/** The server accepted the deletion: forget everything on this page and make no more requests; the work goes on in the background. */
function accountDeleted() {
  state.deleted = true;
  clearTimeout(refreshTimer);
  clearTimeout(filesTimer);
  uploads.cancel();
  Object.assign(state, { token: null, expiresAt: 0, sessionId: null, sessions: [], outline: null, files: null, selected: new Set(), pickedBookmarks: new Set() });
  sessionStorage.removeItem("draft");
  sessionStorage.setItem("signed_out", "1");
  $("sign-in-button").hidden = true;  // signing in again would make a new account: only a reload offers it
  showSignIn(DONE_TEXT);
}

async function deleteMyAccount() {
  if (deletingAccount || !matches($("delete-account-text").value) || !tokenOk()) return;
  deletingAccount = true;
  $("confirm-delete-account").disabled = true;
  $("account-notice").hidden = true;
  try {
    await deleteAccount(state.token, CONFIRMATION);
  } catch (error) {
    deletingAccount = false;
    if (error instanceof ApiError && error.status === 401) return tokenExpired();
    $("account-notice").textContent = failureText(error);
    $("account-notice").hidden = false;
    $("confirm-delete-account").disabled = !matches($("delete-account-text").value);
    return;
  }
  deletingAccount = false;
  accountDeleted();
}

// ---------------------------------------------------------------- the list of chats

async function refreshSessions() {
  if (!tokenOk()) return;
  try {
    state.sessions = (await listSessions(state.token, { archived: state.showArchived })).sessions;
  } catch (error) {
    return fail(error);
  }
  closeSessionMenu();
  $("sessions-title").textContent = state.showArchived ? "Archived" : "Recents";
  const list = $("sessions");
  list.replaceChildren();
  if (!state.sessions.length) {
    $("pinned").hidden = true;
    $("pinned-list").replaceChildren();
    list.append(el("li", { class: "empty", text: state.showArchived ? "No archived chats." : "No chats yet." }));
    return;
  }
  const { pinned, recent } = splitPinned(state.sessions);  // the pinned chats have their own section above Recents (11.279)
  $("pinned").hidden = !pinned.length;
  $("pinned-list").replaceChildren(...pinned.map(sessionItem));
  list.append(...recent.map(sessionItem));
}

function sessionItem(session) {
  const title = session.title || "(untitled)";
  const actions = el("span", { class: "actions" }, iconButton("Chat options", "dots", (dots) => openSessionMenu(dots, session), "", { "aria-haspopup": "menu", "aria-expanded": "false" }));
  const open = el("button", { class: "open", text: title, attrs: { type: "button", title }, on: { click: () => openSession(session.session_id) } });
  return el("li", { class: session.session_id === state.sessionId ? "session active" : "session" }, open, actions);
}

// The options of one chat, in a menu next to its three dots (Rename, Archive or Unarchive, Delete). One menu element is shared; it is placed with fixed
// coordinates so the scrolling list does not clip it, and flips upward near the bottom of the window.
let sessionMenuFor = null;  // {session, dots}

function closeSessionMenu({ refocus = false } = {}) {
  const menu = $("session-menu");
  if (menu.hidden) return;
  menu.hidden = true;
  if (sessionMenuFor) {
    sessionMenuFor.dots.setAttribute("aria-expanded", "false");
    sessionMenuFor.dots.closest(".session")?.classList.remove("menu-open");
    if (refocus) sessionMenuFor.dots.focus();
  }
  sessionMenuFor = null;
}

function openSessionMenu(dots, session) {
  const wasOpenHere = sessionMenuFor?.session.session_id === session.session_id;
  closeSessionMenu();
  if (wasOpenHere) return;
  const choose = (action) => () => { closeSessionMenu(); action(); };
  const item = (label, name, action, cls = "") => el("button", { class: `nav-button ${cls}`.trim(), attrs: { type: "button", role: "menuitem" }, on: { click: choose(action) } }, icon(name), label);
  const menu = $("session-menu");
  menu.replaceChildren(...(session.archived ? [] : [item(session.pinned ? "Unpin" : "Pin", session.pinned ? "unpin" : "pin", () => pin(session))]),
    item("Rename", "pencil", () => rename(session)),
    item(session.archived ? "Unarchive" : "Archive", session.archived ? "unarchive" : "archive", () => archive(session)),
    item("Delete", "trash", () => remove(session), "danger-item"));
  menu.hidden = false;
  const box = dots.getBoundingClientRect(), height = menu.offsetHeight, width = menu.offsetWidth;
  const top = box.bottom + 4 + height > window.innerHeight - 8 ? Math.max(8, box.top - height - 4) : box.bottom + 4;
  menu.style.top = `${top}px`;
  menu.style.left = `${Math.max(8, Math.min(box.right - width, window.innerWidth - width - 8))}px`;
  dots.setAttribute("aria-expanded", "true");
  dots.closest(".session")?.classList.add("menu-open");
  sessionMenuFor = { session, dots };
  menu.querySelector("button").focus();
}

function wireSessionMenu() {
  const menu = $("session-menu");
  document.addEventListener("click", (event) => { if (!menu.hidden && !menu.contains(event.target)) closeSessionMenu(); });
  document.addEventListener("keydown", (event) => {
    if (menu.hidden) return;
    if (event.key === "Escape") { closeSessionMenu({ refocus: true }); return; }
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      const items = [...menu.querySelectorAll("button")], at = items.indexOf(document.activeElement);
      items[(at + (event.key === "ArrowDown" ? 1 : -1) + items.length) % items.length].focus();
    }
  });
  $("sessions").addEventListener("scroll", () => closeSessionMenu(), { passive: true });
  window.addEventListener("resize", () => closeSessionMenu());
}

// The sidebar can be made wider or narrower: drag the line on its right edge, or focus it and use the arrow keys; a double click gives the default back.
// The width is remembered in this browser.
function wireSidebarCollapse() {
  const app = $("app"), phone = window.matchMedia("(max-width: 700px)");
  // On a phone the sidebar is a drawer (style.css): the same two buttons open and close it, and choosing something in it closes it.
  const setDrawer = (open, { focus = false } = {}) => {
    app.classList.toggle("drawer-open", open);
    $("drawer-backdrop").hidden = !open;
    $("sidebar-expand").setAttribute("aria-expanded", String(open));
    closeSessionMenu();
    if (focus) $(open ? "sidebar-collapse" : "sidebar-expand").focus();
  };
  $("drawer-backdrop").addEventListener("click", () => setDrawer(false, { focus: true }));
  document.addEventListener("keydown", (event) => { if (event.key === "Escape" && app.classList.contains("drawer-open") && $("account-menu").hidden && $("session-menu").hidden) setDrawer(false, { focus: true }); });
  document.querySelector(".sidebar").addEventListener("click", (event) => {
    if (phone.matches && event.target.closest("#new-chat, #show-bookmarks, #show-files, #show-account, #show-usage, #sign-out, .session .open")) setDrawer(false);
  });
  phone.addEventListener("change", () => setDrawer(false));
  const set = (collapsed, { save = true, focus = false } = {}) => {
    app.classList.toggle("sidebar-collapsed", collapsed);
    closeSessionMenu();
    if (save) { try { localStorage.setItem("sidebar_collapsed", collapsed ? "1" : "0"); } catch { /* the choice is just not remembered */ } }
    if (focus) $(collapsed ? "sidebar-expand" : "sidebar-collapse").focus();
  };
  $("sidebar-collapse").addEventListener("click", () => (phone.matches ? setDrawer(false, { focus: true }) : set(true, { focus: true })));
  $("sidebar-expand").addEventListener("click", () => (phone.matches ? setDrawer(true, { focus: true }) : set(false, { focus: true })));
  let saved = null;
  try { saved = localStorage.getItem("sidebar_collapsed"); } catch { /* ignore */ }
  set(saved === "1", { save: false });
}

function wireSidebarResize() {
  const handle = $("sidebar-resizer"), sidebar = document.querySelector(".sidebar");
  const apply = (wanted, save = false) => {
    const width = clampSidebarWidth(wanted, window.innerWidth);
    document.documentElement.style.setProperty("--sidebar-width", `${width}px`);
    handle.setAttribute("aria-valuenow", String(width));
    if (save) { try { localStorage.setItem("sidebar_width", String(width)); } catch { /* storage may be off: the width just is not remembered */ } }
    return width;
  };
  handle.setAttribute("aria-valuemin", String(SIDEBAR.min));
  let saved = null;
  try { saved = localStorage.getItem("sidebar_width"); } catch { /* ignore */ }
  apply(saved === null ? SIDEBAR.default : saved);
  let width = Number(handle.getAttribute("aria-valuenow"));
  handle.addEventListener("pointerdown", (event) => {
    event.preventDefault();
    handle.setPointerCapture(event.pointerId);
    document.body.classList.add("resizing");
  });
  handle.addEventListener("pointermove", (event) => {
    if (!handle.hasPointerCapture(event.pointerId)) return;
    width = apply(event.clientX - sidebar.getBoundingClientRect().left);
  });
  const stop = (event) => {
    if (!handle.hasPointerCapture(event.pointerId)) return;
    handle.releasePointerCapture(event.pointerId);
    document.body.classList.remove("resizing");
    apply(width, true);
  };
  handle.addEventListener("pointerup", stop);
  handle.addEventListener("pointercancel", stop);
  handle.addEventListener("dblclick", () => { width = apply(SIDEBAR.default, true); });
  handle.addEventListener("keydown", (event) => {
    const step = event.shiftKey ? 48 : 16;
    if (event.key === "ArrowLeft") width = apply(width - step, true);
    else if (event.key === "ArrowRight") width = apply(width + step, true);
    else if (event.key === "Home") width = apply(SIDEBAR.default, true);
    else return;
    event.preventDefault();
  });
}

// ---------------------------------------------------------------- the usage popup (B3)

let usageState = null, usageTimer = null;  // {usage, at}: the reply and when it came (performance.now), so the time since can be added to the server's clock
const usageNow = () => usageState.usage.now + (performance.now() - usageState.at) / 1000;

function drawUsage() {
  const box = $("usage-rows");
  const groups = usageGroups(usageState.usage, usageNow());
  box.replaceChildren(...groups.map((group) => el("section", { class: "usage-group" }, el("h3", { text: group.title }), ...group.rows.map((row) => {
    const fill = el("div", { class: `usage-fill ${row.level}` });
    fill.style.width = `${row.percent > 0 ? Math.max(row.percent, 2) : 0}%`;  // a sliver is still visible; the style goes through the DOM, the page allows no style attribute
    return el("div", { class: "usage-row" },
      el("div", { class: "usage-line" }, el("span", { class: "usage-label", text: row.label }), el("span", { class: "usage-percent", text: `${row.percent}%` })),
      el("div", { class: "usage-track", attrs: { role: "progressbar", "aria-label": `${group.title}, ${row.label}`, "aria-valuemin": "0", "aria-valuemax": "100", "aria-valuenow": String(row.percent), title: row.tip } }, fill),
      el("div", { class: "usage-renew", text: row.renew }));
  }))));
}

async function loadUsage() {
  if (!tokenOk()) return;
  try {
    const usage = readUsage(await getUsage(state.token));
    if (!usage) throw new Error("not a usage reply");
    usageState = { usage, at: performance.now() };
    drawUsage();
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) { $("usage-dialog").close(); return tokenExpired(); }
    usageState = null;
    $("usage-rows").replaceChildren(el("p", { class: "usage-message", text: "Usage is not available right now." }));
  }
}

function openUsage() {
  const dialog = $("usage-dialog");
  if (dialog.open) return;
  $("usage-rows").replaceChildren(el("p", { class: "usage-message", text: "Loading…" }));
  dialog.showModal();
  loadUsage();
  // while it is open: the times move on every 15 seconds, and a window that has ended is asked for again
  usageTimer = setInterval(() => {
    if (!usageState) return;
    const next = nextReset(usageState.usage);
    if (next !== null && next <= usageNow()) loadUsage(); else drawUsage();
  }, 15_000);
}

// ---------------------------------------------------------------- Get the extension (extension_guide.js)

/** One step of a guide: its line and, when it has one, its picture (a click opens it full size in a new tab). */
function drawStep({ text, image, alt }) {
  return el("li", {}, text,
    ...(image ? [el("a", { class: "extension-shot", attrs: { href: image, target: "_blank", rel: "noopener" } }, el("img", { attrs: { src: image, alt } }))] : []));
}

function drawGuide(id) {
  const guide = GUIDES[id];
  for (const tab of $("extension-tabs").children) {
    const on = tab.dataset.guide === id;
    tab.setAttribute("aria-selected", String(on));
    tab.tabIndex = on ? 0 : -1;
  }
  const panel = $("extension-panel");
  panel.setAttribute("aria-labelledby", `extension-tab-${id}`);
  panel.replaceChildren(
    el("p", { class: "extension-needs", text: guide.needs }),
    el("a", { class: "extension-download", text: guide.download.label, attrs: { href: guide.download.href, rel: "noopener", ...(guide.download.download ? { download: "" } : {}) } }),
    ...guide.sections.flatMap((section) => [
      el("h3", { text: section.heading }),
      ...(section.paragraphs ?? []).map((text) => el("p", { text })),
      ...(section.steps ? [el("ol", {}, ...section.steps.map(drawStep))] : []),
    ]),
    el("p", { class: "extension-note" }, "Safari is not supported yet. ", el("a", { text: "Privacy policy", attrs: { href: "/privacy" } })));
  panel.scrollTop = 0;
}

function wireExtension() {
  const dialog = $("extension-dialog"), tabs = $("extension-tabs");
  tabs.replaceChildren(...GUIDE_IDS.map((id) => el("button", {
    class: "extension-tab",
    text: GUIDES[id].name,
    attrs: { type: "button", role: "tab", id: `extension-tab-${id}`, "aria-controls": "extension-panel", "data-guide": id },
    on: { click: () => drawGuide(id) },
  })));
  tabs.addEventListener("keydown", (event) => {  // arrow keys move between the browsers, as in any tab list
    const step = { ArrowDown: 1, ArrowRight: 1, ArrowUp: -1, ArrowLeft: -1 }[event.key];
    if (!step) return;
    event.preventDefault();
    const at = GUIDE_IDS.indexOf(document.activeElement?.dataset.guide);
    const next = GUIDE_IDS[(Math.max(at, 0) + step + GUIDE_IDS.length) % GUIDE_IDS.length];
    drawGuide(next);
    $(`extension-tab-${next}`).focus();
  });
  $("show-extension").addEventListener("click", () => {
    if (dialog.open) return;
    dialog.showModal();
    drawGuide(defaultGuide(navigator.userAgent));
  });
  $("extension-close").addEventListener("click", () => dialog.close());
  dialog.addEventListener("click", (event) => { if (event.target === dialog) dialog.close(); });  // the dimmed area around the box
}

function wireUsage() {
  const dialog = $("usage-dialog");
  $("show-usage").addEventListener("click", openUsage);
  $("usage-close").addEventListener("click", () => dialog.close());
  dialog.addEventListener("click", (event) => { if (event.target === dialog) dialog.close(); });  // the dimmed area around the box
  dialog.addEventListener("close", () => { clearInterval(usageTimer); usageTimer = null; });  // also on Escape
}

async function pin(session) {
  if (!tokenOk()) return;
  try { await setPinned(state.token, session.session_id, !session.pinned); } catch (error) { return fail(error); }
  refreshSessions();
}

async function rename(session) {
  const title = prompt("New name for this chat", session.title);
  if (!title || !title.trim() || !tokenOk()) return;
  try { await renameSession(state.token, session.session_id, title.trim()); } catch (error) { return fail(error); }
  refreshSessions();
}

async function archive(session) {
  if (!tokenOk()) return;
  try { await setArchived(state.token, session.session_id, !session.archived); } catch (error) { return fail(error); }
  if (session.session_id === state.sessionId && !session.archived) newChat();
  refreshSessions();
}

async function remove(session) {
  if (!confirm(`Delete the chat "${session.title}"? This cannot be undone.`) || !tokenOk()) return;
  try { await deleteSession(state.token, session.session_id); } catch (error) { return fail(error); }
  if (session.session_id === state.sessionId) newChat();
  refreshSessions();
}

// ---------------------------------------------------------------- one chat

function nearBottom() {
  const box = $("messages");
  return box.scrollHeight - box.scrollTop - box.clientHeight < 80;
}

function scrollDown() {
  const box = $("messages");
  box.scrollTop = box.scrollHeight;
}

// The round arrow above the message bar: shown in an open chat that is scrolled up (the same 80 px as the auto-follow above), never on the welcome page.
// It is re-checked when the chat scrolls, when its content changes (a streaming answer, another chat) and when the window is resized.
function updateJumpButton() {
  const box = $("messages");
  $("jump-down").hidden = Boolean(box.querySelector(".welcome")) || nearBottom();
}

function wireJumpButton() {
  const box = $("messages");
  let queued = false;
  const later = () => {  // at most once a frame, so a streaming answer does not make it work harder
    if (queued) return;
    queued = true;
    requestAnimationFrame(() => { queued = false; updateJumpButton(); });
  };
  box.addEventListener("scroll", later, { passive: true });
  window.addEventListener("resize", later);
  new MutationObserver(later).observe(box, { childList: true, subtree: true, characterData: true });
  $("jump-down").addEventListener("click", () => {
    const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    box.scrollTo({ top: box.scrollHeight, behavior: reduced ? "auto" : "smooth" });
  });
  later();
}

// An ordered list: the numbers are the ones the answer's [n] links use (the server numbers the pages in the order they first appear in `sources`, 11.266).
function sourceList(sources) {
  const seen = new Set();
  const items = [];
  for (const source of sources ?? []) {
    if (!source?.url || seen.has(source.url)) continue;
    seen.add(source.url);
    const label = sourceLabel(source, state.files?.files);
    const href = safeHref(source.url);
    const site = sourceSite(source);
    items.push(el("li", {}, href ? el("a", { text: label, attrs: { href, target: "_blank", rel: "noopener noreferrer nofollow", title: href } }) : document.createTextNode(label),
      ...(site ? [" ", el("span", { class: "source-site", text: site })] : [])));
  }
  return items.length ? el("div", { class: "sources" }, el("div", { class: "sources-title", text: "Sources" }), el("ol", {}, ...items)) : null;
}

/** Copy an answer to the clipboard as Markdown (its page links are Markdown links already) and show a tick on the button for a moment (C1). */
async function copyAnswer(text, node) {
  let label = "Copied";
  try { await navigator.clipboard.writeText(text); } catch { label = "Could not copy"; }
  node.replaceChildren(icon(label === "Copied" ? "check" : "copy"));
  node.setAttribute("aria-label", label);
  node.title = label;
  setTimeout(() => { node.replaceChildren(icon("copy")); node.setAttribute("aria-label", "Copy answer"); node.title = "Copy answer"; }, 1800);
}

/** The welcome of an empty chat: what to ask, how much is in the knowledge base and a way to My bookmarks and My files (C4). Redrawn whenever the chat is empty again. */
function drawWelcome() {
  const box = $("messages");
  box.querySelector(".welcome")?.remove();
  if (state.sessionId !== null || state.sending || box.querySelector(".turn")) return;
  const lines = [welcomeLine(state.outline), welcomeFilesLine(state.files)].filter(Boolean);
  box.append(el("div", { class: "welcome" }, el("h2", { text: "Ask about your bookmarks & files" }), ...lines.map((line) => el("p", { text: line })),
    el("div", { class: "welcome-links" }, button("Open My bookmarks", openBookmarks, "welcome-link"), button("Open My files", openFiles, "welcome-link"))));
}

/** The bookmark list and the file list for the welcome lines only: quiet requests at sign-in; a failure just leaves that line out (the views have their own loading). */
async function loadOutlineQuiet() {
  if (!tokenOk()) return;
  await Promise.all([
    getOutline(state.token).then((reply) => { state.outline = readOutline(reply); }).catch(() => {}),
    getFiles(state.token).then((reply) => { state.files = readFiles(reply); }).catch(() => {}),
  ]);
  drawWelcome();
}

/** One question and its answer on the screen. Returns handles for the stream: add text, finish, or fail. */
function addTurn({ user, answer = "", sources = [], confidence = null, finished = false }) {
  const body = el("div", { class: "answer-body" });
  const note = el("div", { class: "note" });
  const copy = iconButton("Copy answer", "copy", (node) => copyAnswer(turn.text, node), "copy-button");
  const actions = el("div", { class: "answer-actions", attrs: { hidden: "" } }, copy);
  const raw = el("pre", { class: "raw", attrs: { hidden: "" } });
  const extras = el("div", { class: "extras" });
  const toggle = button("Show source text", () => {
    raw.hidden = !raw.hidden;
    toggle.textContent = raw.hidden ? "Show source text" : "Hide source text";
  }, "small");
  toggle.hidden = true;
  const root = el("div", { class: "turn" },
    el("div", { class: "user", text: user, attrs: { dir: "auto" } }),
    el("div", { class: "assistant" }, body, note, actions, extras, toggle, raw));
  $("messages").querySelector(".welcome")?.remove();
  $("messages").append(root);

  const turn = {
    root, text: answer, queued: false,
    draw() {
      const stick = nearBottom();
      body.replaceChildren(render(parseMarkdown(turn.text)));
      if (stick) scrollDown();
    },
    add(chunk) {
      if (!turn.text) turn.status("");  // the first words: the waiting text goes
      turn.text += chunk;
      if (turn.queued) return;
      turn.queued = true;
      requestAnimationFrame(() => { turn.queued = false; turn.draw(); });
    },
    clear() { turn.text = ""; body.replaceChildren(); turn.status("Thinking…"); },
    /** The waiting text above the answer, pulsing softly; "" removes it (C2). */
    status(text) { note.textContent = text; note.classList.toggle("pulse", Boolean(text)); },
    finish({ answer: text, sources: list, confidence: level }) {
      turn.text = text;
      turn.draw();
      turn.status("");
      note.textContent = level === "low" ? "Your saved pages hold little on this, so the answer may be incomplete." : "";
      extras.replaceChildren(...[sourceList(list)].filter(Boolean));
      raw.textContent = text;
      actions.hidden = false;
      toggle.hidden = false;
    },
  };
  if (finished) turn.finish({ answer, sources, confidence });
  else turn.status("Thinking…");
  return turn;
}

function clearMessages() {
  $("messages").replaceChildren();
}

function newChat() {
  state.sessionId = null;
  state.retry = null;
  clearMessages();
  drawWelcome();
  $("banner").hidden = true;
  $("input").focus();
  document.querySelectorAll(".sessions .active").forEach((node) => node.classList.remove("active"));
}

async function openSession(id) {
  if (state.sending || !tokenOk()) return;
  if (bookmarksOpen()) closeBookmarks();
  if (filesOpen()) closeFiles();
  if (accountOpen()) closeAccount();
  clearMessages();
  $("banner").hidden = true;
  state.sessionId = id;
  state.retry = null;
  try {
    let cursor;
    for (let page = 0; page < 5; page++) {
      const reply = await getSession(state.token, id, { cursor });
      for (const t of reply.turns) addTurn({ user: t.user_message, answer: t.answer, sources: t.sources, confidence: t.confidence, finished: true });
      cursor = reply.cursor;
      if (!cursor) break;
    }
  } catch (error) {
    return fail(error);
  }
  scrollDown();
  refreshSessions();
}

function fail(error) {
  if (error instanceof ApiError && error.status === 401) return tokenExpired();
  banner(error instanceof ApiError ? error.message : `Something went wrong: ${error.message}`);
}

function tokenExpired() {
  state.expiresAt = 0;
  tokenOk($("input").value.trim());
}

function banner(message) {
  $("banner").textContent = message;
  $("banner").hidden = false;
}

function setBusy(busy) {
  state.sending = busy;
  $("send").disabled = busy;
  $("stop").hidden = !busy;
}

async function send() {
  if (state.sending) return;
  const text = $("input").value.trim();
  if (!text) return;
  if (text.length > MAX_MESSAGE_CHARS) return banner(`A message can have at most ${MAX_MESSAGE_CHARS} characters.`);
  if (!tokenOk(text)) return;
  $("banner").hidden = true;
  // the same text again after a failure is the same message: the server then replays or finishes it instead of answering twice
  const messageId = state.retry?.text === text ? state.retry.id : crypto.randomUUID();
  state.retry = { text, id: messageId };
  const turn = addTurn({ user: text });
  scrollDown();
  $("input").value = "";
  updateCount();
  state.controller = new AbortController();
  setBusy(true);
  try {
    const done = await sendMessage({
      token: state.token, message: text, messageId, sessionId: state.sessionId, signal: state.controller.signal,
      on: { meta: (data) => turn.status(data.searched ? "Searching your pages…" : "Writing…"), delta: (data) => turn.add(data.text), reset: () => turn.clear() },
    });
    state.sessionId = done.session_id;
    state.retry = null;
    turn.finish(done);
    refreshSessions();
  } catch (error) {
    turn.root.remove();
    $("input").value = text;
    updateCount();
    if (error?.name === "AbortError") banner("Stopped. Nothing was saved.");
    else fail(error);
  } finally {
    setBusy(false);
    $("input").focus();
  }
}

function updateCount() {
  const length = $("input").value.length;
  $("count").textContent = `${length} / ${MAX_MESSAGE_CHARS}`;
  $("count").classList.toggle("over", length > MAX_MESSAGE_CHARS);
}

function start() {
  $("sign-in").hidden = true;
  $("app").hidden = false;
  $("new-chat").addEventListener("click", () => { if (bookmarksOpen()) closeBookmarks(); if (filesOpen()) closeFiles(); if (accountOpen()) closeAccount(); newChat(); });
  startFiles();
  $("show-bookmarks").addEventListener("click", openBookmarks);
  $("close-bookmarks").addEventListener("click", closeBookmarks);
  $("show-account").addEventListener("click", openAccount);
  $("cancel-delete-account").addEventListener("click", closeAccount);
  $("delete-account-text").addEventListener("input", (event) => { $("confirm-delete-account").disabled = deletingAccount || !matches(event.target.value); });
  $("confirm-delete-account").addEventListener("click", deleteMyAccount);
  $("refresh-bookmarks").addEventListener("click", () => loadBookmarks());
  $("bookmarks-search").addEventListener("input", () => { clearTimeout(searchTimer); searchTimer = setTimeout(drawBookmarks, 150); });
  $("bookmarks-filter").addEventListener("change", (event) => { bookmarkFilter = event.target.value; drawBookmarks(); });
  $("bookmarks-body").addEventListener("change", (event) => {
    const box = event.target, url = box?.dataset?.url;
    if (!url || box.type !== "checkbox") return;
    if (box.checked) state.pickedBookmarks.add(url); else state.pickedBookmarks.delete(url);
    for (const other of $("bookmarks-body").querySelectorAll("input[data-url]")) other.checked = state.pickedBookmarks.has(other.dataset.url); // the same address in two folders
    drawBookmarkBar();
  });
  $("bookmarks-select-all").addEventListener("change", (event) => {
    const shown = selectableUrls(state.shownBookmarks ?? []);
    for (const url of shown) if (event.target.checked) state.pickedBookmarks.add(url); else state.pickedBookmarks.delete(url);
    for (const box of $("bookmarks-body").querySelectorAll("input[data-url]")) box.checked = state.pickedBookmarks.has(box.dataset.url);
    drawBookmarkBar();
  });
  $("remove-bookmarks").addEventListener("click", () => {
    if (!state.pickedBookmarks.size) return;
    $("bookmarks-confirm-text").textContent = removeConfirmText(state.pickedBookmarks.size);
    $("bookmarks-confirm").hidden = false;
    $("cancel-remove").focus();
  });
  $("cancel-remove").addEventListener("click", () => { $("bookmarks-confirm").hidden = true; });
  $("confirm-remove").addEventListener("click", removeSelectedBookmarks);
  $("sign-out").addEventListener("click", signOut);
  for (const node of document.querySelectorAll("[data-icon], [data-icon-end]")) {  // the icons of the sidebar buttons (icons.js)
    if (node.querySelector(".icon")) continue;
    if (node.dataset.icon) node.prepend(icon(node.dataset.icon));
    if (node.dataset.iconPhone) {  // a second icon for a phone-sized window; style.css shows one of the two
      const phoneIcon = icon(node.dataset.iconPhone);
      phoneIcon.classList.add("icon-phone");
      node.querySelector(".icon")?.classList.add("icon-wide");
      node.append(phoneIcon);
    }
    if (node.dataset.iconEnd) node.append(el("span", { class: "chevron" }, icon(node.dataset.iconEnd)));
  }
  wireSessionMenu();
  wireJumpButton();
  wireExtension();
  wireUsage();
  wireSidebarResize();
  wireSidebarCollapse();
  const showTheme = (choice) => { for (const node of document.querySelectorAll("[data-theme-choice]")) node.setAttribute("aria-pressed", String(node.dataset.themeChoice === choice)); };
  showTheme(savedTheme());
  for (const node of document.querySelectorAll("[data-theme-choice]")) {
    node.addEventListener("click", (event) => { event.stopPropagation(); showTheme(applyTheme(node.dataset.themeChoice, { save: true })); });  // the menu stays open
  }
  const setAccountMenu = (open) => { $("account-menu").hidden = !open; $("account-menu-button").setAttribute("aria-expanded", String(open)); };
  $("account-menu-button").addEventListener("click", (event) => { event.stopPropagation(); setAccountMenu($("account-menu").hidden); });
  $("account-menu").addEventListener("click", () => setAccountMenu(false));  // an item closes the menu (its own action has run first)
  document.addEventListener("click", (event) => { if (!$("account-menu").hidden && !$("account-menu").contains(event.target)) setAccountMenu(false); });
  document.addEventListener("keydown", (event) => { if (event.key === "Escape" && !$("account-menu").hidden) { setAccountMenu(false); $("account-menu-button").focus(); } });
  $("stop").addEventListener("click", () => state.controller?.abort());
  $("show-archived").addEventListener("change", (event) => { state.showArchived = event.target.checked; refreshSessions(); });
  $("composer").addEventListener("submit", (event) => { event.preventDefault(); send(); });
  $("input").addEventListener("input", updateCount);
  $("input").addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) { event.preventDefault(); send(); }
  });
  const draft = JSON.parse(sessionStorage.getItem("draft") ?? "null");
  sessionStorage.removeItem("draft");
  refreshSessions();
  if (draft?.sessionId) openSession(draft.sessionId);
  drawWelcome();
  loadOutlineQuiet();
  if (draft?.text) { $("input").value = draft.text; $("banner").textContent = "You were signed in again. Your message is back in the box."; $("banner").hidden = false; }
  updateCount();
}

boot();
