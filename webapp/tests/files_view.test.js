// files_view.js: what may be chosen to upload (files and folders), the list as the server sends it, the rows, the selection and the delete helpers (11.200).
import assert from "node:assert/strict";
import test from "node:test";

import {
  batches, buildFileList, checkSelection, confirmText, counts, deleteLabel, displayName, extensionOf, formatSize, isJunk, isSettling, noticeText, NOT_NAMED, pruneSelection,
  readFiles, reasonText, selectableIds, sourceLabel, sourceSite, summaryLine, welcomeFilesLine, MAX_FILE_BYTES,
} from "../files_view.js";
import { elements, fakeDocument, textOf } from "./fake_dom.js";

const id = (n) => String(n).padStart(32, "0");
const file = (name, size = 1000, path = "") => ({ name, size, webkitRelativePath: path });
const inFolder = (folder, name, size = 1000) => file(name, size, `${folder}/${name}`);
const wire = (n, extra = {}) => ({ id: id(n), name: `f${n}.pdf`, size: 2048, state: "indexed", reason: null, title: null, tries: null, uploaded_at: 1_000_000 + n, named: true, ...extra });
const listed = (...items) => readFiles({ files: items, max_files: 200, max_tries: 5 }).files;

// ---------------------------------------------------------------- what may be chosen

test("names that are the operating system's own are junk, other names are not", () => {
  for (const name of [".DS_Store", ".ds_store", "Thumbs.db", "THUMBS.DB", "desktop.ini", "._report.pdf", "._"]) assert.equal(isJunk(name), true, name);
  for (const name of ["report.pdf", "DS_Store", "my.DS_Store.pdf", "_x.pdf", ".pdf", "thumbs.db.pdf"]) assert.equal(isJunk(name), false, name);
});

test("an extension is the last dot's tail in lower case, and a name that only starts with a dot has none", () => {
  assert.equal(extensionOf("Report.PDF"), ".pdf");
  assert.equal(extensionOf("a.b.c.txt"), ".txt");
  assert.equal(extensionOf(".pdf"), "");
  assert.equal(extensionOf("noextension"), "");
  assert.equal(extensionOf("trailingdot."), ".");
});

test("PDF files are accepted, in any case of the extension, in the order they were chosen", () => {
  const files = [file("a.pdf"), file("B.PDF"), file("c.Pdf")];
  const result = checkSelection(files);
  assert.equal(result.refused, null);
  assert.deepEqual(result.accepted, files);
  assert.deepEqual(result.skipped, []);
});

test("choosing files: one that is not a PDF is left out with its reason and the PDFs still go", () => {
  const result = checkSelection([file("a.pdf"), file("notes.txt"), file("b.pdf", 2000), file("pic.PNG")]);
  assert.equal(result.refused, null);
  assert.deepEqual(result.accepted.map((f) => f.name), ["a.pdf", "b.pdf"]);
  assert.deepEqual(result.skipped, [{ name: "notes.txt", why: "not a PDF" }, { name: "pic.PNG", why: "not a PDF" }]);
});

test("a folder with one file that is not a PDF is refused whole: nothing is accepted, the first names are given", () => {
  const files = [inFolder("Papers", "a.pdf"), inFolder("Papers", "b.pdf"), inFolder("Papers", "notes.txt"), inFolder("Papers", "x.docx")];
  const result = checkSelection(files, { folder: true });
  assert.deepEqual(result.accepted, []);
  assert.deepEqual(result.skipped, []);
  assert.match(result.refused.message, /not uploaded: it holds 2 files that are not PDFs/);
  assert.deepEqual(result.refused.names, ["Papers/notes.txt", "Papers/x.docx"]);
  assert.match(noticeText(result), /Papers\/notes\.txt, Papers\/x\.docx\.$/);
});

test("a folder with exactly one such file says so in the singular", () => {
  const result = checkSelection([inFolder("P", "a.pdf"), inFolder("P", "a.txt")], { folder: true });
  assert.match(result.refused.message, /it holds 1 file that is not a PDF\./);
});

test("a folder with no PDF in it at all is refused for the same reason, and a folder with a sub-folder is judged on every file in it", () => {
  assert.ok(checkSelection([inFolder("P", "a.txt")], { folder: true }).refused);
  const deep = [file("a.pdf", 10, "Top/one/a.pdf"), file("b.pdf", 10, "Top/one/two/b.pdf"), file("c.md", 10, "Top/one/two/three/c.md")];
  const result = checkSelection(deep, { folder: true });
  assert.deepEqual(result.refused.names, ["Top/one/two/three/c.md"]);
  assert.equal(checkSelection(deep.slice(0, 2), { folder: true }).refused, null);
});

test("a folder is accepted when its only extra files are the system's own, which are ignored and not counted as unsupported", () => {
  const files = [inFolder("P", "a.pdf"), inFolder("P", ".DS_Store"), inFolder("P", "Thumbs.db"), inFolder("P", "desktop.ini"), inFolder("P", "._a.pdf")];
  const result = checkSelection(files, { folder: true });
  assert.equal(result.refused, null);
  assert.deepEqual(result.accepted.map((f) => f.name), ["a.pdf"]);
  assert.equal(result.ignored, 4);
});

test("an empty folder, or one with only system files, is refused with its own message; nothing chosen is refused too", () => {
  assert.equal(checkSelection([], { folder: true }).refused.message, "The folder has no files to upload.");
  assert.equal(checkSelection([inFolder("P", ".DS_Store")], { folder: true }).refused.message, "The folder has no files to upload.");
  assert.equal(checkSelection([], {}).refused.message, "No file was chosen.");
  assert.equal(checkSelection(null).refused.message, "No file was chosen.");
});

test("the refusal names at most five files and counts the rest", () => {
  const files = [inFolder("P", "ok.pdf"), ...Array.from({ length: 8 }, (_, n) => inFolder("P", `bad${n}.txt`))];
  const result = checkSelection(files, { folder: true });
  assert.equal(result.refused.names.length, 5);
  assert.equal(result.refused.more, 3);
  assert.match(noticeText(result), /bad4\.txt and 3 more\.$/);
});

test("a file that is empty or over 25 MB is left out with its reason and the others go, in a folder as well", () => {
  const files = [file("ok.pdf", 5), file("zero.pdf", 0), file("big.pdf", MAX_FILE_BYTES + 1), file("edge.pdf", MAX_FILE_BYTES)];
  for (const folder of [false, true]) {
    const result = checkSelection(folder ? files.map((f) => ({ ...f, webkitRelativePath: `P/${f.name}` })) : files, { folder });
    assert.deepEqual(result.accepted.map((f) => f.name), ["ok.pdf", "edge.pdf"]);
    assert.deepEqual(result.skipped.map((s) => s.why), ["the file is empty", "larger than 25.0 MB"]);
  }
  assert.equal(checkSelection([{ name: "nosize.pdf" }]).skipped[0].why, "the file is empty");
});

test("a file with the name and size of one already listed is skipped, and so is one chosen twice; a failed or removing one does not block", () => {
  const list = listed(wire(1, { name: "same.pdf", size: 1000 }), wire(2, { name: "gone.pdf", size: 1000, state: "failed", reason: "not a PDF" }),
    wire(3, { name: "going.pdf", size: 1000, state: "removing" }), wire(4, { name: "", size: 1000 }));
  const result = checkSelection([file("same.pdf", 1000), file("same.pdf", 1001), file("gone.pdf", 1000), file("going.pdf", 1000), file("new.pdf", 1000), file("new.pdf", 1000)], { listed: list });
  assert.deepEqual(result.accepted.map((f) => `${f.name}:${f.size}`), ["same.pdf:1001", "gone.pdf:1000", "going.pdf:1000", "new.pdf:1000"]);
  assert.deepEqual(result.skipped, [{ name: "same.pdf", why: "already in your files" }, { name: "new.pdf", why: "already in your files" }]);
});

test("nothing is uploaded and the notice says why when every file was left out", () => {
  const result = checkSelection([file("a.txt"), file("b.pdf", 0)]);
  assert.equal(result.refused, null);
  assert.deepEqual(result.accepted, []);
  assert.equal(noticeText(result), "Nothing to upload. Left out: a.txt (not a PDF), b.pdf (the file is empty).");
});

test("the notice for left-out files is short: five names and a count, nothing when nothing was left out", () => {
  const files = [file("ok.pdf"), ...Array.from({ length: 7 }, (_, n) => file(`x${n}.txt`))];
  const text = noticeText(checkSelection(files));
  assert.match(text, /^Left out: x0\.txt \(not a PDF\), .*x4\.txt \(not a PDF\) and 2 more\.$/);
  assert.equal(noticeText(checkSelection([file("a.pdf")])), "");
});

test("more than 100 files in one go is refused whole, 100 is fine", () => {
  const many = (n) => Array.from({ length: n }, (_, k) => file(`f${k}.pdf`, 10 + k));
  assert.equal(checkSelection(many(100), { maxFiles: 500 }).refused, null);
  const refused = checkSelection(many(101), { maxFiles: 500 });
  assert.equal(refused.refused.message, "You can add at most 100 files at a time; you chose 101.");
  assert.deepEqual(refused.accepted, []);
});

test("a choice that does not fit in the 200 files is refused whole, and says how much room there is", () => {
  const stored = listed(...Array.from({ length: 198 }, (_, n) => wire(n + 1, { name: `s${n}.pdf` })));
  const refused = checkSelection([file("a.pdf", 1), file("b.pdf", 2), file("c.pdf", 3)], { listed: stored });
  assert.match(refused.refused.message, /You have 198 files and can have at most 200: there is room for 2 more, and you chose 3\. Delete some files first\./);
  assert.equal(checkSelection([file("a.pdf", 1), file("b.pdf", 2)], { listed: stored }).refused, null);
  const full = listed(...Array.from({ length: 200 }, (_, n) => wire(n + 1)));
  assert.match(checkSelection([file("a.pdf")], { listed: full }).refused.message, /room for 0 more/);
});

test("files left out do not count against the room, and failed and removing files do count (they are rows)", () => {
  const stored = listed(...Array.from({ length: 199 }, (_, n) => wire(n + 1, { state: n % 2 ? "failed" : "removing" })));
  assert.equal(checkSelection([file("a.pdf"), file("a.pdf"), file("x.txt")], { listed: stored }).refused, null);
  assert.ok(checkSelection([file("a.pdf", 1), file("b.pdf", 2)], { listed: stored }).refused);
});

test("hostile names are only ever data here: the check does not read them as anything else", () => {
  const names = ["<img src=x onerror=alert(1)>.pdf", "\u202etxt.fdp", "a\u0000b.pdf", `${"x".repeat(1000)}.pdf`, "日本語.pdf", "../../etc/passwd.pdf"];
  const result = checkSelection(names.map((name) => file(name)));
  assert.deepEqual(result.accepted.map((f) => f.name), names.filter((name) => name.endsWith(".pdf")));
  assert.deepEqual(result.skipped.map((s) => s.name), ["\u202etxt.fdp"]);
});

// ---------------------------------------------------------------- the list

test("the server's list is read into rows the page can trust; anything else is kept out", () => {
  const read = readFiles({ files: [wire(1), wire(2, { state: "failed", reason: "not a PDF", tries: 1 }), wire(3, { state: "retrying", reason: "x".repeat(500), tries: 2 }),
    wire(4, { state: "indexed", reason: "leftover" }), wire(5, { named: false, name: "" }), wire(6, { title: "  A title  " })], max_files: 200, max_tries: 5, truncated: true });
  assert.equal(read.files.length, 6);
  assert.deepEqual(read.files[0], { id: id(1), name: "f1.pdf", title: "", state: "indexed", size: 2048, reason: "", tries: null, uploadedAt: 1_000_001, named: true });
  assert.deepEqual([read.files[1].state, read.files[1].reason, read.files[1].tries], ["failed", "not a PDF", 1]);
  assert.equal(read.files[2].reason.length, 200);
  assert.equal(read.files[3].reason, "");  // a reason means something only for a retry or a failure
  assert.deepEqual([read.files[4].named, read.files[4].name], [false, ""]);
  assert.equal(read.files[5].title, "A title");
  assert.deepEqual([read.maxFiles, read.maxTries, read.truncated], [200, 5, true]);
});

test("rows without a proper id are dropped, and odd values become safe ones", () => {
  const read = readFiles({ files: [null, 3, "x", {}, { id: "short" }, { id: "G".repeat(32) }, { id: "A".repeat(32) },
    { id: id(8), name: 5, size: -1, state: "mystery", tries: 0, uploaded_at: "soon", title: ["x"] }], max_files: "many", max_tries: 0 });
  assert.equal(read.files.length, 1);
  assert.deepEqual(read.files[0], { id: id(8), name: "", title: "", state: null, size: null, reason: "", tries: null, uploadedAt: null, named: false });
  assert.deepEqual([read.maxFiles, read.maxTries, read.truncated], [200, 5, false]);
  for (const bad of [null, "text", 5, [], {}, { files: "x" }, { files: {} }]) assert.equal(readFiles(bad), null);
});

test("a huge list is cut, not followed", () => {
  const read = readFiles({ files: Array.from({ length: 5000 }, (_, n) => wire(n + 1)) });
  assert.equal(read.files.length, 1000);
});

test("counts, the settling test and the summary line", () => {
  const empty = readFiles({ files: [] });
  assert.equal(summaryLine(empty), "No files yet. You can have at most 200.");
  assert.equal(isSettling(empty.files), false);
  const some = readFiles({ files: [wire(1), wire(2), wire(3, { state: "waiting" }), wire(4, { state: "failed", reason: "r" }), wire(5, { state: "retrying", reason: "r", tries: 2 }), wire(6, { state: "removing" })] });
  assert.deepEqual(counts(some.files), { total: 6, indexed: 2, waiting: 1, retrying: 1, failed: 1, removing: 1, unknown: 0 });
  assert.equal(summaryLine(some), "6 files (at most 200) · 2 in your knowledge base · 1 waiting to be indexed · 2 failed to index (1 will be tried again) · 1 being removed");
  assert.equal(isSettling(some.files), true);
  const done = readFiles({ files: [wire(1), wire(2, { state: "failed", reason: "r" })] });
  assert.equal(isSettling(done.files), false);
  assert.equal(summaryLine(done), "2 files (at most 200) · 1 in your knowledge base · 0 waiting to be indexed · 1 failed to index");
  assert.equal(summaryLine(readFiles({ files: [wire(1)] })), "1 file (at most 200) · 1 in your knowledge base · 0 waiting to be indexed · 0 failed to index");
  const odd = readFiles({ files: [wire(1, { state: "mystery" })] });
  assert.match(summaryLine(odd), /1 with a state that could not be read/);
  assert.equal(isSettling(odd.files), false);
});

test("sizes are shown in B, KB and MB", () => {
  assert.deepEqual([0, 1023, 1024, 1536, 1024 * 1024 - 1, 1024 * 1024, 5.5 * 1024 * 1024].map(formatSize), ["0 B", "1023 B", "1 KB", "2 KB", "1024 KB", "1.0 MB", "5.5 MB"]);
  assert.deepEqual([-1, NaN, Infinity].map(formatSize), ["", "", ""]);
});

test("a file with no name is shown by its title, or by a plain note, and a reason says which attempt it was", () => {
  const [named, titled, bare] = readFiles({ files: [wire(1), wire(2, { named: false, name: "", title: "Raft notes" }), wire(3, { named: false, name: "" })] }).files;
  assert.deepEqual([displayName(named), displayName(titled), displayName(bare)], ["f1.pdf", "Raft notes", NOT_NAMED]);
  assert.equal(reasonText({ state: "retrying", reason: "something went wrong while processing the file", tries: 2 }, 5), "something went wrong while processing the file (attempt 2 of 5)");
  assert.equal(reasonText({ state: "retrying", reason: "", tries: null }), "no reason was recorded");
  assert.equal(reasonText({ state: "failed", reason: "not a PDF" }), "not a PDF");
  assert.equal(reasonText({ state: "indexed", reason: "x" }), "");
});

// ---------------------------------------------------------------- the rows

test("each file is a row with a checkbox, its name, size, badge, reason and title, all as text", () => {
  const list = readFiles({ files: [
    wire(1, { title: "Raft notes" }), wire(2, { state: "failed", reason: "not a PDF", size: 0 }), wire(3, { state: "retrying", reason: "r", tries: 3 }),
    wire(4, { state: "removing" }), wire(5, { name: "<img src=x onerror=alert(1)>.pdf" }), wire(6, { named: false, name: "", size: null })], max_tries: 5 });
  const tree = buildFileList(list, { doc: fakeDocument, selected: new Set([id(1), id(4)]) });
  const rows = elements(tree).filter((node) => node.tag === "li");
  assert.equal(rows.length, 6);
  assert.deepEqual(rows.map((row) => row.attributes["data-id"]), list.files.map((f) => f.id));
  const boxes = elements(tree).filter((node) => node.tag === "input");
  assert.deepEqual(boxes.map((b) => [b.attributes.type, "checked" in b.attributes, "disabled" in b.attributes]),
    [["checkbox", true, false], ["checkbox", false, false], ["checkbox", false, false], ["checkbox", true, true], ["checkbox", false, false], ["checkbox", false, false]]);
  assert.equal(boxes[4].attributes["aria-label"], "Select <img src=x onerror=alert(1)>.pdf");
  const first = textOf(rows[0]);
  assert.match(first, /f1\.pdf/);
  assert.match(first, /2 KB/);
  assert.match(first, /in your knowledge base/);
  assert.match(first, /Raft notes/);
  assert.match(textOf(rows[1]), /failed to index.*not a PDF/);
  assert.match(textOf(rows[2]), /will be tried again.*attempt 3 of 5/);
  assert.match(textOf(rows[3]), /being removed/);
  assert.match(textOf(rows[4]), /<img src=x onerror=alert\(1\)>\.pdf/);  // text, not markup
  assert.ok(textOf(rows[5]).includes(NOT_NAMED));
  assert.deepEqual([...new Set(elements(tree).map((n) => n.tag))].sort(), ["input", "li", "span", "ul"]);  // nothing but plain elements
  assert.ok(!elements(tree).some((n) => Object.keys(n.attributes).some((name) => name.startsWith("on"))));
});

test("a title equal to the name is not repeated, and a file with no state has no badge", () => {
  const list = readFiles({ files: [wire(1, { title: "f1.pdf" }), wire(2, { state: "mystery" })] });
  const rows = elements(buildFileList(list, { doc: fakeDocument })).filter((n) => n.tag === "li");
  assert.ok(!rows[0].children.some((c) => c.attributes?.class === "file-title"));
  assert.ok(!rows[1].children.some((c) => c.attributes?.class?.startsWith("badge")));
});

// ---------------------------------------------------------------- selecting and deleting

test("select-all takes every file that is not already being removed", () => {
  const list = readFiles({ files: [wire(1), wire(2, { state: "removing" }), wire(3, { state: "failed", reason: "r" }), wire(4, { state: "waiting" })] });
  assert.deepEqual(selectableIds(list.files), [id(1), id(3), id(4)]);
});

test("a selection loses the ids that left the list or started being removed, and keeps the rest", () => {
  const before = new Set([id(1), id(2), id(3), id(9)]);
  const list = readFiles({ files: [wire(1), wire(2, { state: "removing" }), wire(3)] });
  assert.deepEqual([...pruneSelection(before, list.files)], [id(1), id(3)]);
  assert.deepEqual([...before], [id(1), id(2), id(3), id(9)]);  // the old one is not changed
});

test("the delete button and the question say how many, in the singular and the plural", () => {
  assert.equal(deleteLabel(0), "Delete selected (0)");
  assert.equal(deleteLabel(12), "Delete selected (12)");
  assert.equal(confirmText(1), "Delete 1 file? It will be removed from your knowledge base.");
  assert.equal(confirmText(3), "Delete 3 files? They will be removed from your knowledge base.");
});

test("removals go in groups of at most 100, in order, and nothing is lost or repeated", () => {
  const ids = Array.from({ length: 250 }, (_, n) => id(n));
  const groups = batches(ids);
  assert.deepEqual(groups.map((g) => g.length), [100, 100, 50]);
  assert.deepEqual(groups.flat(), ids);
  assert.deepEqual(batches([]), []);
  assert.deepEqual(batches(ids.slice(0, 100)).map((g) => g.length), [100]);
  assert.deepEqual(batches(ids.slice(0, 101)).map((g) => g.length), [100, 1]);
  assert.deepEqual(batches(ids, 7).map((g) => g.length).slice(-1), [5]);
});

test("an upload source shows its title and file name, the file name when the title is the fallback, and other sources their title", () => {
  const files = [{ id: "f1", name: "1706.03762v7.pdf", named: true, title: "Attention Is All You Need" }, { id: "f2", name: "scan_0042.pdf", named: true, title: "Uploaded PDF" },
                 { id: "f3", name: "", named: false, title: null }, { id: "f4", name: "Same Title", named: true, title: "Same Title" }];
  assert.equal(sourceLabel({ url: "upload://f1", title: "Attention Is All You Need" }, files), "Attention Is All You Need (1706.03762v7.pdf)");
  assert.equal(sourceLabel({ url: "upload://f2", title: "Uploaded PDF" }, files), "scan_0042.pdf");
  assert.equal(sourceLabel({ url: "upload://f3", title: "Uploaded PDF" }, files), NOT_NAMED);  // listed but its name is not kept
  assert.equal(sourceLabel({ url: "upload://f4", title: "Same Title" }, files), "Same Title");  // not twice
  assert.equal(sourceLabel({ url: "upload://gone", title: "A real title" }, files), "A real title");  // no longer listed: the title
  assert.equal(sourceLabel({ url: "upload://gone", title: "Uploaded PDF" }, files), "Uploaded PDF");
  assert.equal(sourceLabel({ url: "upload://f1", title: "Attention Is All You Need" }, undefined), "Attention Is All You Need");  // the list is not loaded
  assert.equal(sourceLabel({ url: "https://e.com/a", title: "A page" }, files), "A page");
  assert.equal(sourceLabel({ url: "https://e.com/a", title: "" }, files), "https://e.com/a");
});

test("the site after a source title is the host without www, and empty where it would only repeat or confuse", () => {
  assert.equal(sourceSite({ url: "https://www.example.com/a/b?x=1", title: "A page" }), "example.com");
  assert.equal(sourceSite({ url: "http://docs.example.org/p", title: "A page" }), "docs.example.org");
  assert.equal(sourceSite({ url: "https://example.com/p", title: "" }), "");  // no title: the label is the address itself
  assert.equal(sourceSite({ url: "https://example.com/p" }), "");
  assert.equal(sourceSite({ url: `upload://${"a".repeat(32)}`, title: "A PDF" }), "");
  assert.equal(sourceSite({ url: "javascript:alert(1)", title: "x" }), "");
  assert.equal(sourceSite({ url: "not a url", title: "x" }), "");
  assert.equal(sourceSite(null), "");
});

test("the welcome line counts the uploaded files that are in the knowledge base, and says so when none are or none were uploaded", () => {
  const list = (...states) => ({ maxFiles: 200, maxTries: 5, truncated: false, files: states.map((state) => ({ state })) });
  assert.equal(welcomeFilesLine(list("indexed", "indexed", "waiting")), "2 files are in your knowledge base.");
  assert.equal(welcomeFilesLine(list("indexed")), "1 file is in your knowledge base.");
  assert.equal(welcomeFilesLine(list("waiting", "failed")), "None of your files are in your knowledge base yet.");
  assert.equal(welcomeFilesLine(list()), "You have not uploaded any files.");
  assert.equal(welcomeFilesLine(null), "");
});
