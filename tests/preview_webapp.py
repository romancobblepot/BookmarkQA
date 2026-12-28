"""Look at the web app with made-up data (crawler_architecture_full.md 11.269). Not a test (pytest does not collect this file).

A copy of webapp/ is served with a stub sign-in and a small fake API that answers with invented chats, bookmarks and files, so nothing real is read or sent.
Two ways to use it:

  python tests/preview_webapp.py --shots OUTDIR     takes screenshots (desktop and phone, light and dark) of the main screens into OUTDIR
  python tests/preview_webapp.py --serve            prints an address to open in your own browser and keeps running until Ctrl+C

Needs node (it runs webapp/serve.mjs) and, for --shots, Playwright with Chrome (the same as the browser tests).
"""
import argparse
import json
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LAST_API = None
WEBAPP = ROOT / "webapp"
API = "https://api.bookmarkqa.com"

STUB_AUTH = """// The sign-in of the preview: no Cognito. /callback?code=alice signs in as alice.
export async function beginLogin() { return "/callback?code=alice"; }
export async function finishLogin() { return { token: "TOKEN_alice", expiresAt: Date.now() + 3_600_000 }; }
export function logoutUrl() { return "/"; }
"""

ANSWER = ("Speculative decoding makes a large model faster without changing its output. A small **draft model** guesses several tokens ahead and the large "
          "**target model** checks them all in one pass [1](https://example.com/speculative) [2](https://example.com/inside-vllm).\n\n- Accepted guesses are kept.\n- The first wrong guess is corrected by the target model.\n\n"
          "The page \"What is Speculative Decoding and How Does It Make LLMs Faster?\" has the most complete walk-through [1](https://example.com/speculative).")
SOURCES = [{"url": "https://example.com/speculative", "title": "What is Speculative Decoding and How Does It Make LLMs Faster?", "heading_path": "", "rerank_score": 0.91},
           {"url": "https://example.com/inside-vllm", "title": "Inside vLLM: Anatomy of a High-Throughput LLM Inference System", "heading_path": "", "rerank_score": 0.62},
           {"url": "upload://" + "a" * 32, "title": "Uploaded PDF", "heading_path": "", "rerank_score": 0.40}]


def hexid(n: int) -> str:
    return f"{n:032x}"


def iso(delta: timedelta) -> str:
    return (datetime.now(timezone.utc) - delta).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def make_sessions() -> list[dict]:
    titles = [(timedelta(minutes=5), "what is speculative decoding"), (timedelta(hours=3), "Compare the two Raft leader election papers"),
              (timedelta(hours=26), "How do I count tokens with tiktoken?"), (timedelta(days=3), "Summarise my PDF about attention and transformers in a few lines please"),
              (timedelta(days=9), "FastAPI path order"), (timedelta(days=40), "Retrieval augmented generation: chunk sizes")]
    return [{"session_id": hexid(index + 1), "title": title, "archived": False, "pinned": index == 4, "turn_count": 2 + index, "created_at": iso(age + timedelta(minutes=10)), "updated_at": iso(age)}
            for index, (age, title) in enumerate(titles)]


def make_outline() -> dict:
    def item(title, url, state="indexed", **extra):
        return {"title": title, "url": url, "state": state, **extra}
    return {"updated": iso(timedelta(hours=2)), "truncated": False, "max_tries": 3, "folders": [
        {"name": "Reading", "bookmarks": [item("What is Speculative Decoding?", "https://example.com/speculative"), item("Inside vLLM", "https://example.com/inside-vllm"),
                                          item("A page that keeps failing", "https://example.com/bad", "failed", reason="the page did not load")],
         "folders": [{"name": "ML", "bookmarks": [item("karpathy - Repositories", "https://github.com/karpathy"), item("T5: Text-to-Text Transformers", "https://example.com/t5", "pending")], "folders": []}]}]}


def make_files() -> dict:
    now = int(time.time())
    return {"max_files": 200, "max_tries": 5, "truncated": False, "files": [
        {"id": hexid(101), "name": "attention-is-all-you-need.pdf", "named": True, "size": 2_100_000, "state": "indexed", "title": "Attention Is All You Need", "uploaded_at": now - 3600},
        {"id": hexid(102), "name": "scan_0042.pdf", "named": True, "size": 800_000, "state": "waiting", "title": "", "uploaded_at": now - 60}]}


class FakeApi:
    def __init__(self, web_origin: str):
        self.web_origin, self.sessions, self.slow_seconds, self.usage_status = web_origin, make_sessions(), 3.0, 200
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def send(self, status, body=None, content_type="application/json"):
                data = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
                self.send_response(status)
                self.send_header("Access-Control-Allow-Origin", api.web_origin)
                self.send_header("Access-Control-Allow-Headers", "authorization, content-type")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, PUT, DELETE, OPTIONS")
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def body(self):
                length = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(length) or b"{}") if length else {}

            def do_OPTIONS(self):
                self.send(204)

            def do_GET(self):
                path, _, query = self.path.partition("?")
                if path == "/chat/sessions":
                    archived = "archived=true" in query
                    shown = [s for s in api.sessions if bool(s["archived"]) == archived]
                    return self.send(200, {"sessions": [s for s in shown if s["pinned"]] + [s for s in shown if not s["pinned"]], "cursor": None})  # pinned first, as the server does
                found = re.fullmatch(r"/chat/sessions/([0-9a-f]{32})", path)
                if found:
                    session = next((s for s in api.sessions if s["session_id"] == found.group(1)), None)
                    if session is None:
                        return self.send(404, {"error": "not found"})
                    turn = {"turn": 1, "created_at": session["created_at"], "user_message": session["title"], "standalone_question": session["title"], "answer": ANSWER,
                            "searched": True, "abstained": False, "sources": SOURCES, "confidence": "high"}
                    return self.send(200, {"session": session, "turns": [turn], "cursor": None})
                if path == "/outline":
                    return self.send(200, make_outline())
                if path == "/files":
                    return self.send(200, make_files())
                if path == "/usage":  # Phase B (11.269): answered with invented numbers so the bar can be tried
                    return self.send(api.usage_status, api.usage() if api.usage_status == 200 else {"error": "usage unavailable"})
                self.send(404, {"error": "not found"})

            def do_PATCH(self):
                found = re.fullmatch(r"/chat/sessions/([0-9a-f]{32})", self.path.split("?")[0])
                session = next((s for s in api.sessions if found and s["session_id"] == found.group(1)), None)
                if session is None:
                    return self.send(404, {"error": "not found"})
                session.update({k: v for k, v in self.body().items() if k in ("title", "archived", "pinned")})
                if session["archived"]:
                    session["pinned"] = False  # archiving unpins
                self.send(200, session)

            def do_DELETE(self):
                found = re.fullmatch(r"/chat/sessions/([0-9a-f]{32})", self.path.split("?")[0])
                before = len(api.sessions)
                api.sessions = [s for s in api.sessions if not (found and s["session_id"] == found.group(1))]
                self.send(200 if len(api.sessions) < before else 404, {"deleted": len(api.sessions) < before})

            def do_POST(self):
                if self.path.split("?")[0] != "/chat":
                    return self.send(404, {"error": "not found"})
                payload = self.body()
                if "slow" in str(payload.get("message", "")).lower():  # a slow answer: the waiting text shows for a while before the first words
                    self.send_response(200)
                    self.send_header("Access-Control-Allow-Origin", api.web_origin)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Connection", "close")
                    self.end_headers()

                    def write(name, data):
                        self.wfile.write(f"event: {name}\ndata: {json.dumps(data)}\n\n".encode())
                        self.wfile.flush()

                    write("meta", {"turn": 2, "searched": True})
                    time.sleep(api.slow_seconds)
                    for i in range(0, len(ANSWER), 40):
                        write("delta", {"text": ANSWER[i:i + 40]})
                    write("done", {"session_id": hexid(1), "turn": 2, "answer": ANSWER, "searched": True, "cached": False, "sources": SOURCES, "confidence": "high"})
                    return
                events = [("meta", {"turn": 2, "searched": True})] + [("delta", {"text": ANSWER[i:i + 40]}) for i in range(0, len(ANSWER), 40)]
                events.append(("done", {"session_id": hexid(1), "turn": 2, "answer": ANSWER, "searched": True, "cached": False, "sources": SOURCES, "confidence": "high"}))
                self.send(200, "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events).encode(), "text/event-stream")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def usage(self) -> dict:  # invented: one of each state (ok, an hour window used up) so the popup can be photographed
        now = int(time.time())
        return {"now": now, "meters": {"tokens": {"hour": {"used": 42_000, "limit": 100_000, "resets_at": now + 41 * 60}, "day": {"used": 180_000, "limit": 600_000, "resets_at": now + 19 * 3600}},
                                       "jobs": {"hour": {"used": 870, "limit": 1_000, "resets_at": now + 30 * 60}, "day": {"used": 870, "limit": 5_000, "resets_at": now + 19 * 3600}},
                                       "uploads": {"hour": {"used": 100, "limit": 100, "resets_at": now + 12 * 60}}}}

def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def build_copy(target: Path, api_base: str) -> None:
    """The web app as it is, with three changes: where the API is, the page's CSP for it, and the sign-in."""
    for path in WEBAPP.iterdir():
        if path.is_file() and path.suffix in (".js", ".mjs", ".css", ".html", ".svg", ".png", ".ico"):
            shutil.copy(path, target / path.name)
    shutil.copytree(WEBAPP / "guide", target / "guide")  # the pictures of the "Get the extension" guide
    config = (target / "config.js").read_text()
    (target / "config.js").write_text(config.replace(f'export const API_BASE = "{API}";', f'export const API_BASE = "{api_base}";'))
    page = (target / "index.html").read_text()
    (target / "index.html").write_text(page.replace(API, api_base))
    (target / "auth.js").write_text(STUB_AUTH)


def start(workdir: Path):
    web_port = free_port()
    web_origin = f"http://localhost:{web_port}"
    api = FakeApi(web_origin)
    global LAST_API
    LAST_API = api  # for tests that change what the fake API answers
    build_copy(workdir, api.base)
    node = shutil.which("node") or "node"
    process = subprocess.Popen([node, "serve.mjs"], cwd=workdir, env={"PORT": str(web_port), "PATH": "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin"},
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", web_port), timeout=0.2).close()
            return web_origin, api, process
        except OSError:
            time.sleep(0.1)
    process.terminate()
    raise SystemExit("the web app's server did not start")


# ---- the screens: each takes the page after sign-in and gets it to the state to photograph
def ensure_sidebar(page):  # on a phone the sidebar is a drawer: open it when a screen needs something in it
    if not page.locator("#sidebar").is_visible() and page.locator("#sidebar-expand").is_visible():
        page.click("#sidebar-expand")
        page.wait_for_timeout(350)


def open_account_menu(page):
    ensure_sidebar(page)
    if page.locator("#account-menu-button").count():  # the sidebar's account menu, when the page has one
        page.click("#account-menu-button")


def screen_chat(page):
    ensure_sidebar(page)
    page.get_by_role("button", name="what is speculative decoding").first.click()
    page.wait_for_selector(".answer-body")


def screen_bookmarks(page):
    ensure_sidebar(page)
    page.click("#show-bookmarks")
    page.wait_for_selector("#bookmarks-body .folder")


def screen_files(page):
    ensure_sidebar(page)
    page.click("#show-files")
    page.wait_for_selector(".file-row")


def screen_account(page):
    open_account_menu(page)
    page.click("#show-account")
    page.wait_for_selector("#account-panel:not([hidden])")


def screen_menu(page):
    open_account_menu(page)


def screen_rowmenu(page):
    ensure_sidebar(page)
    page.locator(".session").nth(1).hover()
    page.locator(".session").nth(1).get_by_role("button", name="Chat options").click()
    page.wait_for_selector("#session-menu:not([hidden])")


def screen_theme_light(page):  # the device may be dark: the choice "Light" wins
    open_account_menu(page)
    page.click('[data-theme-choice="light"]')


def screen_theme_dark(page):
    open_account_menu(page)
    page.click('[data-theme-choice="dark"]')


def screen_drawer(page):  # phone width: the menu button opens the drawer
    screen_chat(page)
    page.click("#sidebar-expand")
    page.wait_for_timeout(350)


def screen_empty(page):  # a new chat: the welcome
    ensure_sidebar(page)
    page.click("#new-chat")


def screen_waiting(page):  # a slow answer, photographed before its first words
    page.fill("#input", "a slow question")
    page.press("#input", "Enter")
    page.wait_for_selector(".note.pulse")


def screen_usage(page):  # Account menu, then Usage
    open_account_menu(page)
    page.click("#show-usage")
    page.wait_for_selector(".usage-row")


def screen_collapsed(page):
    screen_chat(page)
    page.click("#sidebar-collapse")


def screen_wide(page):
    page.focus("#sidebar-resizer")
    for _ in range(6):
        page.keyboard.press("ArrowRight")


SCREENS = {"chat": screen_chat, "rowmenu": screen_rowmenu, "wide": screen_wide, "usage": screen_usage, "empty": screen_empty, "waiting": screen_waiting, "drawer": screen_drawer, "theme_light": screen_theme_light, "theme_dark": screen_theme_dark, "collapsed": screen_collapsed, "bookmarks": screen_bookmarks, "files": screen_files, "account": screen_account, "menu": screen_menu, "empty": lambda page: None}
SIZES = {"desktop": {"width": 1280, "height": 800}, "phone": {"width": 390, "height": 844}}


def take_shots(web_origin: str, out: Path, screens: list[str], sizes: list[str], schemes: list[str]) -> list[Path]:
    from playwright.sync_api import sync_playwright

    out.mkdir(parents=True, exist_ok=True)
    made = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome")
        for size in sizes:
            for scheme in schemes:
                for name in screens:
                    context = browser.new_context(viewport=SIZES[size], color_scheme=scheme)
                    page = context.new_page()
                    errors = []
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.goto(f"{web_origin}/callback?code=alice")
                    page.wait_for_selector("#app:not([hidden])")
                    page.wait_for_selector(".session, .sessions .empty", state="attached")  # attached: on a phone the drawer is closed
                    try:
                        SCREENS[name](page)
                    except Exception as error:  # a screen that cannot be reached is shown as it is, with the reason on stderr
                        print(f"{size}/{scheme}/{name}: {type(error).__name__}: {str(error)[:120]}", file=sys.stderr)
                    page.wait_for_timeout(250)
                    target = out / f"{name}_{size}_{scheme}.png"
                    page.screenshot(path=str(target))
                    made.append(target)
                    if errors:
                        print(f"{size}/{scheme}/{name}: page errors: {errors}", file=sys.stderr)
                    context.close()
        browser.close()
    return made


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--shots", metavar="OUTDIR")
    parser.add_argument("--serve", action="store_true")
    parser.add_argument("--screens", default=",".join(SCREENS))
    parser.add_argument("--sizes", default="desktop,phone")
    parser.add_argument("--schemes", default="light,dark")
    args = parser.parse_args()
    if not args.shots and not args.serve:
        parser.error("use --shots OUTDIR or --serve")
    workdir = Path(tempfile.mkdtemp(prefix="webapp_preview_"))
    web_origin, api, process = start(workdir)
    try:
        if args.shots:
            for path in take_shots(web_origin, Path(args.shots), args.screens.split(","), args.sizes.split(","), args.schemes.split(",")):
                print(path)
        if args.serve:
            print(f"Open {web_origin}/callback?code=alice  (made-up data; Ctrl+C to stop)", flush=True)
            while True:
                time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        process.terminate()
        api.server.shutdown()
        shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    main()
