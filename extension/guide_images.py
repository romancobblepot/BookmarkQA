"""Make the pictures of the "Get the extension" guide (webapp/guide/*.png; log 11.295). Not a test (pytest does not collect this file).

    uv run python extension/guide_images.py [OUTDIR]        (default OUTDIR: webapp/guide)

Needs Playwright with its Chromium (the branded Chrome ignores --load-extension). It loads extension/src, adds made-up bookmarks and a pretend signed-in
state, and photographs the real screens (Chrome's extensions page and the popup) with the button to press circled. What a browser draws itself and a page
cannot photograph (Firefox's install prompts, the puzzle-piece menus) is drawn by hand in HTML and marked "illustration". Nothing real is read or sent.
Run it again after the popup or the extension's wording changes, and look at the pictures before committing them.
"""
import sys, tempfile
from playwright.sync_api import sync_playwright

import pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
ext = str(ROOT / "extension" / "src")
out = sys.argv[1] if len(sys.argv) > 1 else str(ROOT / "webapp" / "guide")
pathlib.Path(out).mkdir(parents=True, exist_ok=True)
PUZZLE = '<svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="#444" stroke-width="1.8" stroke-linejoin="round"><path d="M10 4a2 2 0 1 1 4 0v1h4a1 1 0 0 1 1 1v4h-1a2 2 0 1 0 0 4h1v4a1 1 0 0 1-1 1h-4v-1a2 2 0 1 0-4 0v1H6a1 1 0 0 1-1-1v-4h1a2 2 0 1 0 0-4H5V6a1 1 0 0 1 1-1h4z"/></svg>'
ICON = '<svg viewBox="0 0 24 24" width="22" height="22"><rect width="24" height="24" rx="5" fill="#1f5fbf"/><path d="M7.5 4.2h9v15.6l-4.5-3.4-4.5 3.4z" fill="#fff"/></svg>'

CIRCLE = """([x, y, w, h, pad, round]) => {
  const d = document.createElement('div');
  Object.assign(d.style, {position: 'fixed', left: (x - pad) + 'px', top: (y - pad) + 'px', width: (w + 2 * pad) + 'px', height: (h + 2 * pad) + 'px',
    border: '3px solid #e5301f', borderRadius: round ? '50%' : '10px', boxSizing: 'border-box', zIndex: 2147483647, pointerEvents: 'none'});
  document.body.appendChild(d);
}"""

def ring(page, locator, pad=6, round_=False):
    box = locator.bounding_box()
    page.evaluate(CIRCLE, [box["x"], box["y"], box["width"], box["height"], pad, round_])
    return box

def sketch_page(ctx, body, width, height):
    page = ctx.new_page()
    page.set_viewport_size({"width": width, "height": height})
    page.set_content(f"""<!doctype html><meta charset=utf-8><style>
      *{{box-sizing:border-box}} body{{margin:0;font:14px/1.4 -apple-system,'Segoe UI',system-ui,sans-serif;color:#1c1b22;background:#f0f0f4;width:{width}px;height:{height}px;position:relative;overflow:hidden}}
      .tag{{position:absolute;right:10px;bottom:6px;font-size:11px;color:#8a8a99}}
      .btn{{display:inline-block;padding:7px 18px;border-radius:6px;background:#e0e0e6;font-weight:600}} .primary{{background:#0060df;color:#fff}}
      .ring{{outline:3px solid #e5301f;outline-offset:4px}}
      .bar{{display:flex;align-items:center;gap:10px;height:44px;padding:0 12px;background:#fff;border-bottom:1px solid #d0d0d8}}
      .url{{flex:1;height:28px;border-radius:14px;background:#efeff4;padding:5px 14px;color:#555}}
      .icb{{width:30px;height:30px;display:grid;place-items:center;border-radius:6px}}
      .panel{{position:absolute;background:#fff;border:1px solid #c8c8d0;border-radius:10px;box-shadow:0 6px 22px rgba(0,0,0,.18);padding:12px}}
    </style>{body}<div class=tag>illustration</div>""")
    page.wait_for_timeout(150)
    return page

with sync_playwright() as p:
    ctx = p.chromium.launch_persistent_context(tempfile.mkdtemp(), channel="chromium", headless=True,
        args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}", "--headless=new"])
    worker = ctx.service_workers[0] if ctx.service_workers else ctx.wait_for_event("serviceworker", timeout=15000)
    ext_id = worker.url.split("/")[2]
    page = ctx.new_page()
    page.wait_for_timeout(2500)

    # --- Chrome: the extensions page (real) ---
    page.set_viewport_size({"width": 900, "height": 330})
    page.goto("chrome://extensions")
    page.wait_for_selector("#devMode")
    page.wait_for_timeout(500)
    page.evaluate("document.querySelector('extensions-manager').shadowRoot && 0")
    ring(page, page.locator("#devMode"), 8, True)
    page.screenshot(path=f"{out}/chrome-developer-mode.png")
    page.reload(); page.wait_for_selector("#devMode"); page.locator("#devMode").click(); page.wait_for_timeout(700)
    ring(page, page.locator("#loadUnpacked"), 6)
    page.screenshot(path=f"{out}/chrome-load-unpacked.png")

    # --- the popup (real), with made-up bookmarks ---
    page.set_viewport_size({"width": 380, "height": 900})
    page.goto(f"chrome-extension://{ext_id}/popup.html")
    page.evaluate("""async () => {
      const bar = (await chrome.bookmarks.getTree())[0].children[0];
      const make = (parentId, title, url) => chrome.bookmarks.create({ parentId, title, url });
      const reading = await chrome.bookmarks.create({ parentId: bar.id, title: "AI reading" });
      await make(reading.id, "What is speculative decoding?", "https://example.com/speculative");
      await make(reading.id, "Inside vLLM: how serving works", "https://example.com/vllm");
      await make(reading.id, "Retrieval augmented generation, explained", "https://example.com/rag");
      const cooking = await chrome.bookmarks.create({ parentId: bar.id, title: "Recipes" });
      await make(cooking.id, "Sourdough starter guide", "https://example.org/sourdough");
      await make(cooking.id, "Weeknight dal", "https://example.org/dal");
      const work = await chrome.bookmarks.create({ parentId: bar.id, title: "Work (private)" });
      await make(work.id, "Team wiki", "https://wiki.example.net/home");
    }""")
    page.reload(); page.wait_for_timeout(1000)
    ring(page, page.get_by_role("button", name="Sign in"), 6)
    page.screenshot(path=f"{out}/popup-sign-in.png", clip={"x": 0, "y": 108, "width": 380, "height": 112})

    # the Firefox-only button, shown by pretending the browser has not granted the access yet
    page2 = ctx.new_page()
    page2.add_init_script("chrome.permissions.contains = async () => false;")
    page2.set_viewport_size({"width": 380, "height": 900})
    page2.goto(f"chrome-extension://{ext_id}/popup.html"); page2.wait_for_timeout(800)
    ring(page2, page2.locator("#allow-access"), 6)
    page2.screenshot(path=f"{out}/popup-allow-access.png", clip={"x": 0, "y": 108, "width": 380, "height": 134})
    page2.close()

    # signed in, a check done a moment ago
    page.evaluate("""async () => {
      const now = Date.now();
      await chrome.storage.local.set({ auth_refresh: "demo", last_checked_at: new Date(now - 20000).toISOString(), last_error: null,
        hosted: { sent: ["https://example.com/speculative", "https://example.com/vllm", "https://example.com/rag", "https://example.org/sourdough", "https://example.org/dal"],
                  last: { at: new Date(now - 20000).toISOString(), added: 0, waiting: 0, removed: 0, refused: 0, held: 0 }, activity_at: now - 20000 } });
    }""")
    page.reload(); page.wait_for_timeout(1200)
    page.locator("summary").click(); page.wait_for_timeout(400)
    ring(page, page.get_by_text("Signed in.", exact=True), 5)
    page.screenshot(path=f"{out}/popup-signed-in.png", clip={"x": 0, "y": 60, "width": 380, "height": 240})
    page.reload(); page.wait_for_timeout(1000)
    page.locator("summary").click(); page.wait_for_timeout(400)
    page.get_by_label("Work (private)").check()
    ring(page, page.get_by_label("Work (private)"), 7, True)
    top = page.locator("summary").bounding_box()["y"] - 8
    page.screenshot(path=f"{out}/popup-folders.png", clip={"x": 0, "y": top, "width": 380, "height": 190})
    page.reload(); page.wait_for_timeout(1000)
    page.locator("summary").click(); page.wait_for_timeout(400)
    page.locator("textarea").fill("drive.google.com")
    ring(page, page.get_by_role("button", name="Save"), 6)
    box = page.locator("textarea").bounding_box()
    page.screenshot(path=f"{out}/popup-sites.png", clip={"x": 0, "y": box["y"] - 32, "width": 380, "height": 135})

    # --- sketches of what the browsers show themselves ---
    shot = sketch_page(ctx, f"""<div class=bar><div class=icb>←</div><div class=url>www.bookmarkqa.com</div><div class=icb>{PUZZLE}</div></div>
      <div style="padding:10px 14px;background:#fff7d6;border-bottom:1px solid #e3d48a;display:flex;align-items:center;gap:14px">
        <span style="flex:1">Firefox prevented this site from asking you to install software on your computer.</span><span class="btn ring">Allow</span><span class=btn>×</span></div>""", 620, 130)
    shot.screenshot(path=f"{out}/firefox-allow.png"); shot.close()
    shot = sketch_page(ctx, f"""<div class=bar><div class=url style="flex:1">www.bookmarkqa.com</div><div class=icb>{PUZZLE}</div></div>
      <div class=panel style="left:250px;top:50px;width:340px"><b style="font-size:16px">Add Bookmark watcher?</b>
        <div style="margin:10px 0 4px;color:#555">It requires your permission to:</div>
        <div style="color:#333">• Read and modify bookmarks<br>• …</div>
        <div style="margin-top:14px;text-align:right"><span class=btn style="margin-right:8px">Cancel</span><span class="btn primary ring">Add</span></div></div>""", 620, 250)
    shot.screenshot(path=f"{out}/firefox-add.png"); shot.close()
    shot = sketch_page(ctx, f"""<div class=bar><div class=url style="flex:1">www.bookmarkqa.com</div><div class="icb ring">{PUZZLE}</div></div>
      <div class=panel style="left:230px;top:52px;width:370px"><div style="color:#666;font-size:12px;margin-bottom:6px">Extensions</div>
        <div style="display:flex;align-items:center;gap:10px;padding:6px;border-radius:6px;background:#eef">{ICON}<span style="flex:1;font-weight:600">Bookmark watcher</span><span style="font-size:18px">⚙</span></div></div>
      <div class=panel style="left:420px;top:104px;width:190px;padding:6px"><div style="padding:6px 10px">Manage Extension</div><div style="padding:6px 10px;border-radius:4px;background:#e0e8ff;outline:3px solid #e5301f;outline-offset:1px">Pin to Toolbar</div></div>""", 620, 230)
    shot.screenshot(path=f"{out}/firefox-pin.png"); shot.close()
    shot = sketch_page(ctx, f"""<div class=bar><div class=icb>←</div><div class=url>www.bookmarkqa.com</div><div class="icb ring">{PUZZLE}</div></div>
      <div class=panel style="left:300px;top:52px;width:300px"><div style="font-weight:600;margin-bottom:8px">Extensions</div>
        <div style="display:flex;align-items:center;gap:10px;padding:6px;border-radius:6px">{ICON}<span style="flex:1">Bookmark watcher</span>
          <svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="#444" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" style="outline:3px solid #e5301f;outline-offset:3px;border-radius:50%"><path d="M12 17v5M8 3h8l-1 6 3 4H6l3-4z"/></svg></div></div>""", 620, 160)
    shot.screenshot(path=f"{out}/chrome-pin.png"); shot.close()
    ctx.close()
print("done")
