"""Test receiver standing in for the server. For this computer only.

Usage: python extension/receiver.py [PORT]   (run from the project folder)
"""

import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

STORE = Path("data/extension_received.json")
TOKEN = "dev"  # the extension's default; not a real secret
MAX_BYTES = 100_000_000


def apply_list(state: dict, data: dict) -> tuple[dict, dict]:
    """Return the new state and the reply for a received list.

    A deletion of more than half of the stored URLs is held until you answer,
    and stays held while any of those URLs is still missing.
    """
    stored = {b["url"]: b for b in state["bookmarks"]}
    new = {b["url"]: b for b in data["bookmarks"]}
    kept = set(state.get("kept", [])) - new.keys()  # you chose to keep these
    missing = stored.keys() - new.keys() - kept
    hold = len(missing) > len(stored) / 2 or bool(missing & set(state.get("held", [])))
    retained = kept | (missing if hold else set())

    def details(bookmark: dict) -> tuple:
        return bookmark.get("title"), bookmark.get("folder")

    reply = {
        "added": len(new.keys() - stored.keys()),
        "deleted": 0 if hold else len(missing),
        "updated": sum(details(stored[url]) != details(new[url]) for url in stored.keys() & new.keys()),
        "held_deletions": len(missing) if hold else 0,
    }
    return {
        **data,
        "bookmarks": [*data["bookmarks"], *(stored[url] for url in sorted(retained))],
        "held": sorted(missing) if hold else [],
        "kept": sorted(kept),
    }, reply


def answer(state: dict, confirmed: bool) -> tuple[dict, dict]:
    """Delete the held URLs, or keep them for good."""
    held = set(state.get("held", []))
    if confirmed:
        bookmarks = [b for b in state["bookmarks"] if b["url"] not in held]
        return {**state, "bookmarks": bookmarks, "held": []}, {"deleted": len(held)}
    kept = sorted(held | set(state.get("kept", [])))
    return {**state, "held": [], "kept": kept}, {"kept": len(held)}


def make_server(port: int = 8765, store: Path = STORE, token: str = TOKEN) -> HTTPServer:
    def load() -> dict:
        if not store.exists():
            return {"hash": None, "bookmarks": []}
        return json.loads(store.read_text(encoding="utf-8"))

    def changes() -> list:
        """Page changes to show. The crawler does not record any yet."""
        source = store.with_name("extension_changes.json")
        return json.loads(source.read_text(encoding="utf-8"))[:20] if source.exists() else []

    def save(data: dict) -> None:
        store.parent.mkdir(parents=True, exist_ok=True)
        partial = store.with_suffix(".tmp")
        partial.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        partial.replace(store)

    class Handler(BaseHTTPRequestHandler):
        def reply(self, status: int, data: dict) -> None:
            body = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            try:
                length = int(self.headers.get("Content-Length", 0))
                if not 0 <= length <= MAX_BYTES:
                    return self.reply(413, {"error": "too large"})
                raw = self.rfile.read(length)
                # Web pages send their own origin; only the extension may talk to this.
                origin = self.headers.get("Origin")
                if origin and not origin.startswith("chrome-extension://"):
                    return self.reply(403, {"error": "not the extension"})
                if self.headers.get("Authorization") != f"Bearer {token}":
                    return self.reply(401, {"error": "wrong token"})
                if self.path == "/sync/check":
                    return self.reply(200, {"need_list": load()["hash"] != json.loads(raw)["hash"]})
                if self.path == "/sync/list":
                    data = json.loads(raw)
                    state, result = apply_list(load(), data)
                    save(state)
                    print(f"received {len(data['bookmarks'])} bookmarks: {result}", flush=True)
                    return self.reply(200, result)
                if self.path == "/status":
                    state = load()
                    held = len(state.get("held", []))
                    return self.reply(200, {"held_deletions": held,
                                            "held_hash": state["hash"] if held else None,
                                            "changes": changes()})
                if self.path in ("/deletions/confirm", "/deletions/cancel"):
                    state = load()
                    # Refuse an answer about a list that has since been replaced.
                    if json.loads(raw)["hash"] != state["hash"]:
                        return self.reply(409, {"error": "the list has changed"})
                    state, result = answer(state, self.path.endswith("confirm"))
                    save(state)
                    print(f"deletion answered: {result}", flush=True)
                    return self.reply(200, result)
                return self.reply(404, {"error": "unknown path"})
            except (ValueError, KeyError, TypeError):
                return self.reply(400, {"error": "malformed request"})

        def log_message(self, *args) -> None:  # one line per list is enough
            pass

    return HTTPServer(("127.0.0.1", port), Handler)


if __name__ == "__main__":
    server = make_server(int(sys.argv[1]) if len(sys.argv) > 1 else 8765)
    print(f"Receiving on http://127.0.0.1:{server.server_port}; lists go to {STORE}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
